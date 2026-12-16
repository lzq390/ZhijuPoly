"""Prepare each active owner on a dedicated capacity station before any browser requests a ticket."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import socket
import sys
import time

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS / "ci"))
from verify_openscience_m6_ten_capacity import isolated, require
from openscience_per_user_dev import CANDIDATE_ROLES, DIRECT_BACKEND, NFS_BACKEND
from openscience_prepared_residents import DEFAULT_HOLD_SECONDS, MAX_HOLD_SECONDS


def connect_supervisor(deadline):
    # Linux nonblocking AF_UNIX connect reports EAGAIN when an older supervisor's
    # listen queue fills. Retry only before any operation has been submitted.
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Candidate supervisor connection deadline expired")
        client = socket.socket(socket.AF_UNIX)
        try:
            client.settimeout(remaining)
            client.connect("supervisor.sock")
            return client
        except BlockingIOError:
            client.close()
            time.sleep(min(0.03, remaining))
        except BaseException:
            client.close()
            raise


def prepare(role, binding, timeout, hold_seconds, release, resident_only=False, *, expected_backend=NFS_BACKEND):
    start = time.monotonic()
    deadline = start + timeout
    request = {"operation": "release-prepared" if release else "prepare", "environment": "deploy-m6", "user_id": binding["user_id"]}
    if not release:
        request["hold_seconds"] = str(hold_seconds)
        if not resident_only:
            request["warm_sessions"] = "true"
    with connect_supervisor(deadline) as client:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Candidate preparation deadline expired")
        client.settimeout(remaining)
        client.sendall(json.dumps(request).encode() + b"\n")
        with client.makefile("rb") as reply:
            data = json.loads(reply.readline(16385))
    if data.get("ok") is not True:
        raise ValueError(f"Preparation failed for {role}: {data.get('error')}")
    row = data["result"]
    if release:
        require(row == {"released": True}, "Expected confirmation of release")
        return {"role": role, "released": True}
    require(row["environment"] == "deploy-m6" and row["state"] == "running" and row["user_id"] == binding["user_id"]
            and row["workspace"] == binding["workspace"] and row["uid"] == binding["uid"]
            and row["storage_backend"] == expected_backend, f"Unexpected prepared workspace for {role}")
    prepared = {"role": role, "container_id": row["container_id"], "generation": row["generation"],
                "prepare_seconds": round(time.monotonic() - start, 3)}
    if "resident_probe_channel" in row:
        require(type(row["resident_probe_channel"]) is bool, "Invalid resident probe channel status")
        prepared["resident_probe_channel"] = row["resident_probe_channel"]
    if not resident_only:
        duration = row.get("session_list_warm_ms")
        require(type(duration) is int and duration >= 0, f"Missing general session list warmup for {role}")
        prepared["session_list_warm_ms"] = duration
    return prepared


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--active", type=int, choices=(10, 20), default=10)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--hold-seconds", type=int, default=DEFAULT_HOLD_SECONDS,
                        help="Bounded residency from each owner's preparation (default 300s, maximum 900s)")
    parser.add_argument("--release", action="store_true", help="Drop the holds and resume regular idle reclamation")
    parser.add_argument("--parallel", type=int, default=2, help="Preparation workers (default two for the storage VM)")
    parser.add_argument("--resident-only", action="store_true", help="Diagnostic baseline: omit the general session list read")
    args = parser.parse_args()
    if not 1 <= args.hold_seconds <= MAX_HOLD_SECONDS or not 1 <= args.parallel <= args.active:
        parser.error("Expected a preparation window of 1–900s and a worker count within the station capacity")
    stack, registry = isolated(args.state.resolve(strict=True), args.active)
    # The Unix sockaddr limit also applies to Python clients; the private registry
    # already owns the listener. A relative socket name avoids long checkout paths.
    os.chdir(stack["registry"])
    roles = CANDIDATE_ROLES[:args.active]
    backend = DIRECT_BACKEND if registry["format"] == 7 else NFS_BACKEND
    with ThreadPoolExecutor(args.parallel) as pool:
        futures = [pool.submit(prepare, role, registry["candidate_owners"][role], stack["startup_timeout_seconds"],
                               args.hold_seconds, args.release, args.resident_only, expected_backend=backend)
                   for role in roles]
        result = [job.result() for job in futures]
    if not args.release:
        require(len({row["container_id"] for row in result}) == args.active, "Duplicate prepared container")
    print(json.dumps({"released" if args.release else "prepared": result}))


if __name__ == "__main__":
    main()
