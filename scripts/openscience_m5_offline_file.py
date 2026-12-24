"""Operator recovery of an owner's project file while its guarded workspace is cold."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from uuid import uuid4

import openscience_per_user_dev as manager
from openscience_m5_backup import BACKUP_FREE_FLOOR, available_bytes, destination_path, digest, private_dir, publish
from openscience_m5_quota_bundle import disk_admission


class CleanupUnavailable(ValueError):
    """The workspace is running or the global low-water restriction has cleared."""


def cold_owner(ws, require_low, *, reclaim_stopped=False):
    registry = ws.registry
    direct = registry.data["format"] == 7 and ws.direct
    if not (direct or (registry.data["format"] == 5 and ws.nfs)) or not (
        (ws.env == "dev-m1" and ws.user in manager.PILOT_USERS)
        or (ws.env in (manager.DEPLOY_ENV, manager.DEV9001) and ws.env + "/" + ws.user in registry.quota_keys())
    ):
        raise ValueError("Expected a registered workspace with a global disk guard")
    if ws.resource("backend") or ws.resource("fixture"):
        # Under the lifecycle lock, retire only the authenticated owner's
        # stopped backend and network companion. Recheck low water after the
        # Docker operation, just before allowing access to the volume.
        if (not reclaim_stopped or registry.disk_watermark()["state"] != "low"
                or not ws.remove_pair(only_stopped_backend=True)):
            raise CleanupUnavailable("Recycle the selected workspace before offline file recovery")
    policy = ws.quota_status()
    if direct:
        if manager.pilot_module("quota_direct").has_consumers([ws.direct], manager.docker):
            raise ValueError("Direct workspace has an attached container")
    else:
        aliases = manager.docker("volume", "ls", "-q", "--filter",
                                 "label=org.nexpoly.m5.filesystem-uuid=" + policy["filesystem_uuid"]).splitlines()
        if ws.volume not in aliases or any(manager.docker("ps", "-aq", "--filter", "volume=" + alias) for alias in aliases):
            raise ValueError("Offline recovery requires a registered workspace volume with no attached containers")
    if require_low and registry.disk_watermark()["state"] != "low":
        raise CleanupUnavailable("Offline cleanup is available only during verified low disk space")
    return {"environment": ws.env, "user_id": ws.user, "uid": ws.row["uid"], "workspace": ws.row["id"],
            "deployment": ws.deployment, "filesystem_uuid": policy["filesystem_uuid"]}


def helper_command(ws, writable, entrypoint, args, *, name=None):
    provider = manager.pilot_module("quota_nfs" if ws.nfs else "quota_direct")
    client = Path(provider.__file__).with_name("offline_file.py").read_text()
    # Run the normal live-mount attestation in the same unprivileged process that
    # reads the file. Keep request data in argv, outside the helper program.
    program = ("import sys\nrequest = sys.argv.pop()\n" + provider.CLIENT_CHECK + "\n" + client
               + "\n" + entrypoint)
    naming = ["--name", name] if name else []
    return ["docker", "run", *naming, "--rm", "--pull=never", "--read-only", "--cap-drop=ALL",
               "--security-opt=no-new-privileges", "--network=none", "--log-driver=none",
               "--memory=96m", "--cpus=0.5", "--pids-limit=32", "--user", ws.identity,
               *ws.label_flags("volume-check"), "--mount", ws.data_mount("/data") + ("" if writable else ",readonly"),
               manager.PYTHON, "python", "-ISB", "-c", program, *provider.client_args(ws.nfs or ws.direct, ws.quota_binding, "/data"),
               json.dumps(args)]


def recover(ws, path, confirmation, target, max_output_bytes=None):
    owner = cold_owner(ws, bool(confirmation))
    command = helper_command(ws, bool(confirmation),
        "owner, path, token, budget = json.loads(request)\n"
        "receipt = project_file(root, path, owner, token, None if token else sys.stdout.buffer, budget)\n"
        "print(json.dumps(receipt), file=sys.stderr)\n", [owner, path, confirmation, max_output_bytes])
    result = subprocess.run(command, stdout=target, stderr=subprocess.PIPE)
    if result.returncode:
        raise ValueError("Offline file helper failed: " + result.stderr.decode(errors="replace").strip()[-500:])
    receipt = json.loads(result.stderr.splitlines()[-1])
    if (any(receipt.get(k) != v for k, v in owner.items()) or receipt.get("path") != path
            or receipt.get("deleted") is not bool(confirmation)
            or (confirmation and receipt.get("confirmation") != confirmation)):
        raise ValueError("Offline file receipt differs from the requested operation")
    return receipt


WEB_PROGRAM = """
import errno
try:
    result = browse_file(root, *json.loads(request))
except TimeoutError:
    reply = {"error": "cleanup_expired"}
except FileExistsError:
    reply = {"error": "cleanup_changed"}
except OSError as exc:
    if isinstance(exc, FileNotFoundError) or exc.errno in (errno.ENOTDIR, errno.ELOOP, errno.EACCES):
        reply = {"error": "cleanup_not_found"}
    else:
        raise
except ValueError:
    reply = {"error": "cleanup_invalid"}
else:
    reply = {"result": result}
print(json.dumps(reply))
"""


def web_cleanup(root, user, action, data, until_ms, *, environment="dev-m1"):
    # Validate even private socket callers before taking a lifecycle reservation.
    fields = {"list": {"path", "after"}, "read": {"path", "offset"}, "delete": {"path", "version"}}
    valid_fields = fields.get(action)
    allowed_user = ((environment == "dev-m1" and isinstance(user, str) and user in manager.PILOT_USERS)
                    or (environment in (manager.DEPLOY_ENV, manager.DEV9001) and manager.account_uuid(user)))
    if (not allowed_user or not valid_fields or not isinstance(data, dict)
            or (data.keys() != valid_fields and not (action == "read" and data.keys() == valid_fields | {"version"}))):
        raise ValueError("cleanup_invalid")
    path = data["path"]
    if (not isinstance(path, str) or len(path.encode()) > 2048
            or ("offset" in data and (type(data["offset"]) is not int or not 0 <= data["offset"] < 2**53))
            or ("after" in data and (not isinstance(data["after"], str) or len(data["after"].encode()) > 384))
            or ("version" in data and (not isinstance(data["version"], str) or not re.fullmatch("[a-f0-9]{64}", data["version"])))):
        raise ValueError("cleanup_invalid")
    if type(until_ms) is not int or not 0 < until_ms - time.time() * 1000 <= 30_000:
        raise ValueError("cleanup_expired")
    try:
        with manager.locked_registry(root, False, operation="offline-file",
                                     workspace=(environment, user)) as registry:
            if time.time() * 1000 >= until_ms:
                raise ValueError("cleanup_expired")
            ws = registry.workspace(environment, user)
            owner = cold_owner(ws, True, reclaim_stopped=True)
            if time.time() * 1000 >= until_ms:
                raise ValueError("cleanup_expired")
            helper = "nexpoly-m6-cleanup-" + uuid4().hex
            command = helper_command(ws, action == "delete", WEB_PROGRAM, [owner, action, data, until_ms], name=helper)
            try:
                result = subprocess.run(command, capture_output=True, timeout=30, check=True)
            except subprocess.TimeoutExpired:
                # Timing out the Docker client alone does not unmount its container.
                manager.docker("rm", "-f", helper, missing=True)
                raise
    except CleanupUnavailable:
        raise ValueError("cleanup_unavailable") from None
    reply = json.loads(result.stdout)
    if "error" in reply:
        raise ValueError(reply["error"])
    return reply["result"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--environment", choices=("dev-m1", manager.DEPLOY_ENV), default="dev-m1")
    parser.add_argument("--user-id", required=True)
    parser.add_argument("--path", required=True, help="File relative to files/projects, including the project name")
    sub = parser.add_subparsers(dest="action", required=True)
    read = sub.add_parser("read")
    read.add_argument("--output", type=Path, required=True, help="New file in a private (0700) operator directory")
    read.add_argument("--reserve-bytes", type=int, default=BACKUP_FREE_FLOOR,
                      help="Minimum free bytes to retain on the operator copy disk")
    sub.add_parser("delete").add_argument("--confirm", required=True, help="Owner-bound confirmation from read")
    args = parser.parse_args()
    os.umask(0o077)
    manager.local_engine()
    # Hold the lifecycle reservation throughout the operation. Other running
    # users can still submit read-only disk admission checks for their writes.
    with manager.locked_registry(args.state_dir, False, operation="offline-file",
                                 workspace=(args.environment, args.user_id)) as registry:
        ws = registry.workspace(args.environment, args.user_id)
        if args.action == "delete":
            if not re.fullmatch("[a-f0-9]{64}", args.confirm):
                raise ValueError("Expected the complete read confirmation")
            receipt = recover(ws, args.path, args.confirm, subprocess.DEVNULL)
        else:
            if args.reserve_bytes <= 0:
                raise ValueError("A positive operator output disk reserve is required")
            output = destination_path(args.output)
            private_dir(output.parent)
            with disk_admission(output.parent), TemporaryDirectory(dir=output.parent) as stage:
                copy = Path(stage) / "file"
                with copy.open("x+b") as target:
                    fs_block = os.statvfs(output.parent).f_frsize
                    budget = available_bytes(output.parent) - args.reserve_bytes - fs_block
                    receipt = recover(ws, args.path, None, target, budget)
                    target.flush()
                    os.fsync(target.fileno())
                    target.seek(0)
                    if digest(target) != receipt["sha256"] or copy.stat().st_size != receipt["size"]:
                        raise ValueError("Offline copy differs from the source read receipt")
                publish(copy, output)
    print(json.dumps(receipt, sort_keys=True))


if __name__ == "__main__":
    main()
