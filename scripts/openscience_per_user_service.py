"""Serve the M1 development supervisor on a private Unix socket and reap idle instances."""

import argparse
from contextlib import contextmanager, nullcontext
import fcntl
import json
import os
from pathlib import Path
import signal
import socketserver
import stat
import subprocess
import sys
import threading
import time
from openscience_per_user_dev import (
    DEFAULT_READY_SECONDS, DEV9001, KNOWN_STATES, Registry, assistant_root, local_engine, locked_registry,
    log_diagnostic, pilot_module,
)
from openscience_m5_offline_file import web_cleanup
from openscience_prepared_residents import DEFAULT_HOLD_SECONDS, MAX_HOLD_SECONDS, PreparedResidents


MANAGER = Path(__file__).with_name("openscience_per_user_dev.py")
WORKSPACE_KEYS = {"operation", "environment", "user_id"}
OPERATIONS = {"ensure", "status", "stop", "touch", "begin", "end", "check-write"}
MAX_REQUEST = 8192
# Keep the historical process bounds for the single- and dual-active profiles.
LIFECYCLE_SLOTS = threading.BoundedSemaphore(4)
WRITE_CHECK_WORKER = threading.Lock()
_WORKSPACE_WORKERS = {}
_WORKSPACE_WORKERS_GUARD = threading.Lock()
CLEANUP_WORKERS = threading.BoundedSemaphore(2)


def ensure_timeout_seconds(root):
    # Admission, Docker setup and checked teardown share the original 120s allowance.
    return 150 + Registry(root).readiness_seconds() - DEFAULT_READY_SECONDS


@contextmanager
def workspace_worker(environment, user_id, slots):
    """Queue one owner's requests before forking; bound the manager processes."""
    key = (environment, user_id)
    with _WORKSPACE_WORKERS_GUARD:
        entry = _WORKSPACE_WORKERS.setdefault(key, [threading.Lock(), 0])
        entry[1] += 1
    try:
        with entry[0], slots:
            yield
    finally:
        with _WORKSPACE_WORKERS_GUARD:
            entry[1] -= 1
            if not entry[1]:
                del _WORKSPACE_WORKERS[key]


def manager(root, *args, admission_receipt=None):
    timeout = 150
    if args[0] == "ensure":
        # Leave the same budget for admission, Docker creation and checked teardown as a normal
        # start, in addition to the guest's explicitly configured readiness allowance.
        timeout = ensure_timeout_seconds(root)
    env = None
    if admission_receipt is not None:
        if args[0] != "ensure":
            raise ValueError("Only admission can borrow a volume probe")
        env = dict(os.environ, NEXPOLY_DEV9001_ADMISSION_RECEIPT=admission_receipt)
    result = subprocess.run(
        [sys.executable, str(MANAGER), "--state-dir", str(root), *args],
        capture_output=True, text=True, timeout=timeout, env=env,
    )
    if result.returncode:
        try:
            message = json.loads(result.stderr)["error"]
        except (ValueError, KeyError, TypeError):
            message = "Workspace supervisor failed"
        raise RuntimeError(message)
    return json.loads(result.stdout)


def dispatch(root, request, lifecycle_slots=LIFECYCLE_SLOTS, write_slots=WRITE_CHECK_WORKER, prepared=None, probe=None):
    if isinstance(request, dict) and request.get("operation") == "cleanup":
        if (request.keys() != WORKSPACE_KEYS | {"action", "data", "until_ms"}
                or request["environment"] not in ("dev-m1", "deploy-m6", DEV9001)):
            raise ValueError("cleanup_invalid")
        if not CLEANUP_WORKERS.acquire(blocking=False):
            raise ValueError("cleanup_busy")
        try:
            return web_cleanup(root, request["user_id"], request["action"], request["data"], request["until_ms"],
                               environment=request["environment"])
        finally:
            CLEANUP_WORKERS.release()
    if not isinstance(request, dict) or not all(isinstance(value, str) for value in request.values()):
        raise ValueError("Expected named string arguments")
    op = request.get("operation")
    resident_operation = op in ("prepare", "release-prepared", "attach") and prepared is not None
    keys = WORKSPACE_KEYS | ({"lease"} if op == "end" else set())
    if op == "prepare" and "hold_seconds" in request:
        keys = keys | {"hold_seconds"}
    if op == "prepare" and request.get("warm_sessions") == "true":
        keys = keys | {"warm_sessions"}
    if (op not in OPERATIONS and not resident_operation) or request.keys() != keys:
        raise ValueError("Unknown workspace operation or arguments")
    args = ["recycle" if op == "stop" else op, "--environment", request["environment"], "--user-id", request["user_id"]]
    if op == "end":
        args.extend(["--lease", request["lease"]])
    if op == "check-write":
        with write_slots:
            return manager(root, *args)
    with workspace_worker(request["environment"], request["user_id"], lifecycle_slots):
        if op == "prepare":
            prepared.require_owner(request["environment"], request["user_id"])
            seconds = int(request.get("hold_seconds", str(DEFAULT_HOLD_SECONDS)))
            if not 1 <= seconds <= MAX_HOLD_SECONDS:
                raise ValueError("Invalid preparation window")
            result = manager(root, "ensure", *args[1:], "--require-disk-watermark")
            warm_ms = prepared.register(request["user_id"], result, seconds, warm_sessions="warm_sessions" in request)
            if prepared.channels_enabled:
                entry = prepared.record(request["user_id"])
                result["resident_probe_channel"] = bool(entry and entry.channel)
            if warm_ms is not None:
                result["session_list_warm_ms"] = warm_ms
            return result
        if op == "release-prepared":
            prepared.release(request["environment"], request["user_id"])
            return {"released": True}
        if op == "attach":
            started = time.monotonic()
            stages, counts = {}, {}
            result = prepared.attach(request["environment"], request["user_id"], stages=stages, counts=counts)
            checked = time.monotonic()
            try:
                return result if result is not None else manager(root, "ensure", *args[1:], "--require-disk-watermark")
            finally:
                if result is None:
                    stages["full_fallback"] = round((time.monotonic() - checked) * 1000, 1)
                log_diagnostic(json.dumps({"event": "openscience_prepared_handoff",
                                           "outcome": "hit" if result is not None else "fallback",
                                           "eligible": request["environment"] == "deploy-m6" and request["user_id"] in prepared.owners,
                                           "check_ms": round((checked - started) * 1000),
                                           "stages_ms": stages, "probe_counts": counts}))
        if probe is not None and op == "ensure" and request["environment"] == DEV9001:
            with probe.admission(Registry(root), request["user_id"]) as receipt:
                return manager(root, *args, admission_receipt=receipt)
        return manager(root, *args)


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(5)
        try:
            line = self.rfile.readline(MAX_REQUEST + 1)
            if len(line) > MAX_REQUEST or not line.endswith(b"\n"):
                raise ValueError("Expected one bounded newline-terminated request")
            reply = {"ok": True, "result": dispatch(self.server.registry, json.loads(line),
                                                    self.server.lifecycle_slots, self.server.write_slots,
                                                    self.server.prepared, getattr(self.server, "probe", None))}
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            reply = {"ok": False, "error": str(error)}
        try:
            self.wfile.write(json.dumps(reply).encode() + b"\n")
        except OSError:
            pass  # The client may disconnect while its idempotent ensure is in progress.


class CapacitySocketServer(socketserver.ThreadingUnixStreamServer):
    # The kernel listen queue must accept the whole ten-login burst while the
    # server thread dispatches it, including concurrent writes by existing users.
    request_queue_size = 32


def recently_active(workspace, backend):
    # activity() takes the later of the registry and backend timestamps. A
    # recent registry stamp alone rules out idle removal for this sweep.
    last = workspace.row.get("last_activity")
    idle_seconds = workspace.registry.data.get("idle_seconds")
    now = time.time()
    if (type(last) not in (int, float) or not 0 < last <= now
            or type(idle_seconds) is not int or not 1 <= idle_seconds <= 86400
            or now - last >= idle_seconds):
        return False
    if workspace.row.get("initialized") is not True or (workspace.control / "draining").exists():
        return False
    fixture = workspace.resource("fixture")
    return bool(fixture and fixture["state"] == "running" and not workspace.removal_pending(backend, fixture))


def workspace_label(registry, key):
    row = registry.data["workspaces"].get(key)
    return row.get("id") if isinstance(row, dict) and isinstance(row.get("id"), str) else "binding"


def sweep_candidates(root, prepared=None):
    # Discover candidates from a stable configuration and local Docker labels. Reap
    # reopens the current registry under the owner's lock before deciding to stop it.
    # This runs in the supervisor's reaper thread: a binding that cannot be read, for
    # whatever reason, is retained and reported without ending the others' sweep.
    candidates = []
    with locked_registry(root, False, operation="sweep") as registry:
        registry.check_format()
        for key in list(registry.data["workspaces"]):
            try:
                workspace = registry.workspace(*key.split("/", 1))
                backend = workspace.resource("backend")
                if backend is None:
                    fixture = workspace.resource("fixture")
                    if fixture is None or fixture["state"] not in KNOWN_STATES:
                        continue
                elif backend["state"] not in KNOWN_STATES:
                    continue
            except Exception as error:
                log_diagnostic(f"Workspace {workspace_label(registry, key)} retained: {error}")
                continue
            if backend and backend["state"] == "running":
                try:
                    if (prepared and prepared.retained(workspace, backend)) or recently_active(workspace, backend):
                        continue
                except Exception:
                    pass  # Let the owner's locked reap verify and report the current pair.
            candidates.append((workspace.env, workspace.user, workspace.row["id"]))
    return candidates


def sweep(root, prepared=None):
    for environment, user, workspace_id in (sweep_candidates(root, prepared) if prepared else sweep_candidates(root)):
        try:
            # Preparation may have completed since discovery. Serialize the final
            # recheck and reap against registration for this owner, without using
            # a foreground process slot. Explicit operator recycle still works.
            with workspace_worker(environment, user, nullcontext()) if prepared else nullcontext():
                if prepared and prepared.record(user):
                    with locked_registry(root, False, operation="sweep") as registry:
                        workspace = registry.workspace(environment, user)
                        if prepared.retained(workspace, workspace.resource("backend")):
                            continue
                result = manager(root, "reap", "--environment", environment, "--user-id", user)
            if result.get("reason") == "activity_unknown":
                log_diagnostic(f"Workspace {workspace_id} retained: activity unknown")
        except Exception as error:  # One owner's failed reap must not skip the others.
            log_diagnostic(f"Workspace {workspace_id} retained: {error}")


def reaper(root, interval, stopping, prepared=None):
    # Idle reclamation frees slots for other owners. An unexpected error must not end
    # this thread for the supervisor's lifetime; report it and retry on the next tick.
    while not stopping.wait(interval):
        try:
            if prepared:
                sweep(root, prepared)
            else:
                sweep(root)
        except Exception as error:
            log_diagnostic(f"Workspace sweep failed: {type(error).__name__}: {error}")


def serve(root, interval, socket_dir=None):
    # The supervisor must already own the private registry. Only one process
    # may own (and replace a stale socket at) this path.
    if root.is_symlink() or root.stat().st_uid != os.getuid() or stat.S_IMODE(root.stat().st_mode) != 0o700:
        raise ValueError("The initialized registry must be private to this Unix user")
    if socket_dir is not None:
        parent = socket_dir.parent
        if (not socket_dir.is_symlink() or parent.resolve(strict=True) != parent or parent.stat().st_uid != os.getuid()
                or stat.S_IMODE(parent.stat().st_mode) != 0o700 or not socket_dir.samefile(root)):
            raise ValueError("Expected a private short alias for the same supervisor registry")
    local_engine()
    # Validate the shared configuration and static owner bindings. Each request
    # attests its own live storage; one unavailable volume must not prevent startup.
    with locked_registry(root, False, operation="sweep") as registry:
        registry.bindings()
        candidate = bool(registry.data.get("candidate_owners"))
        dev9001 = "dev9001" in registry.data
        if dev9001 and (registry.data["format"] != 7 or socket_dir is not None):
            raise ValueError("9001 requires registered direct storage and the real supervisor path")
        assistant = dev9001 and assistant_root(registry)
        if assistant:
            pilot_module("dev9001_assistant").code_path(registry)
        probe = None
        if "NEXPOLY_DEV9001_ADMISSION_RECEIPT" in os.environ:
            raise ValueError("Supervisor cannot inherit a volume probe receipt")
        if "NEXPOLY_DEV9001_ADMISSION_PROBE" in os.environ:
            import openscience_per_user_dev as driver
            module = pilot_module("dev9001_free_probe")
            module.check_station(registry, assistant)
            probe = module.AdmissionProbe(driver, registry.data["deployment"])
        # Size this station's process pools from its registered capacity. Disk
        # checks use a separate pool so a cold login cannot starve live writes.
        slots = registry.capacity_station_slots()
        warm_owners = ({registry.data["candidate_owners"][role]["user_id"]
                        for role in sorted(registry.data["candidate_owners"])[:slots]}
                       if not dev9001 and slots in (10, 20) and registry.data["format"] in (4, 5, 7) else set())
    address = (socket_dir or root) / "supervisor.sock"
    with (root / "service.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if address.is_socket():
            address.unlink()
        if address.exists() or address.is_symlink():
            raise ValueError("Unexpected file at supervisor socket path")
        stopping = threading.Event()
        prepared = PreparedResidents(root, warm_owners) if warm_owners else None
        for signum in (signal.SIGINT, signal.SIGTERM):
            signal.signal(signum, lambda *_: stopping.set())
        reaper_args = (root, interval, stopping, prepared) if prepared else (root, interval, stopping)
        workers = [threading.Thread(target=reaper, args=reaper_args)]
        if candidate:
            host = pilot_module("candidate_water")
            ready = threading.Event()
            poller = threading.Thread(target=host.poll, args=(root, stopping, ready))
            workers.extend([poller, threading.Thread(target=host.relay, args=(root, stopping))])
        try:
            for worker in workers:
                worker.start()
            # The site launcher treats the socket inode as its readiness signal.
            if candidate:
                while not ready.wait(0.1):
                    if stopping.is_set():
                        return
                    if not poller.is_alive():
                        raise RuntimeError("Watermark poller exited during startup")
            if stopping.is_set():
                return
            server_type = CapacitySocketServer if slots in (10, 20) else socketserver.ThreadingUnixStreamServer
            with server_type(str(address), Handler) as server:
                try:
                    address.chmod(0o600)
                    server.registry = root
                    server.prepared = prepared
                    server.probe = probe
                    server.lifecycle_slots = threading.BoundedSemaphore(slots) if slots else LIFECYCLE_SLOTS
                    server.write_slots = threading.BoundedSemaphore(slots) if slots else WRITE_CHECK_WORKER
                    server.timeout = 0.5
                    log_diagnostic(f"M1 supervisor listening on {address}", stream=sys.stdout)
                    while not stopping.is_set():
                        server.handle_request()
                finally:
                    address.unlink(missing_ok=True)
        finally:
            stopping.set()
            for worker in workers:
                if worker.ident is not None:
                    worker.join()
            if prepared is not None:
                prepared.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--socket-dir", type=Path, help="Short alias for the same private registry directory")
    parser.add_argument("--sweep-seconds", type=int, default=30)
    args = parser.parse_args()
    if not 1 <= args.sweep_seconds <= 3600:
        parser.error("Expected a sweep interval of 1–3600 seconds")
    os.umask(0o077)
    serve(args.state_dir, args.sweep_seconds, args.socket_dir)


if __name__ == "__main__":
    main()
