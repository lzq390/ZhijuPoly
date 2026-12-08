"""Read-side handoff for already admitted owners on the isolated ten-user station."""

from dataclasses import dataclass
import threading
import time

from openscience_per_user_dev import (
    DEPLOY_ENV, MOUNT, NFS_BACKEND, READY, Problem, docker, locked_registry, log_diagnostic, pilot_module,
)


# Separate from the storage guest's kernel write lease. A hit only serves an existing
# generation. Every write and every new instance still needs its usual live admission.
DEFAULT_HOLD_SECONDS = 300
MAX_HOLD_SECONDS = 900

# Run inside the verified owner's backend. The response stays inside that
# container and is discarded; browser reads still use their own authorization.
WARM_GENERAL_SESSIONS = """
import http.client
from pathlib import Path
token = Path('/run/nexpoly-m1/token').read_text().strip()
conn = http.client.HTTPConnection('127.0.0.1', 4096, timeout=20)
conn.request('GET', '/session?directory=%2Fopenscience%2Ffiles%2Fgeneral',
             headers={'Authorization': 'Bearer ' + token, 'Accept': 'application/json'})
with conn.getresponse() as reply:
    if reply.status != 200 or reply.headers.get_content_type() != 'application/json':
        raise SystemExit('Authenticated general session list unavailable')
    first = last = b''
    while chunk := reply.read(65536):
        data = chunk.strip()
        if data:
            first = first or data[:1]
            last = data[-1:]
    if first != b'[' or last != b']':
        raise SystemExit('Expected a complete general session list')
conn.close()
"""


def clock():
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def inputs(workspace):
    registry = workspace.registry.data
    return (workspace.deployment, workspace.row["id"], workspace.row["generation"], workspace.uid,
            registry["image"], registry["template_version"], workspace.row.get("authorization_digest"),
            workspace.nfs, workspace.quota_binding, registry["native_claim"], registry["disk_watermark"],
            registry["host_media"][workspace.env + "/" + workspace.user])


@dataclass(frozen=True)
class Resident:
    until: float
    binding: tuple
    backend: dict
    fixture: dict
    starts: tuple


class PreparedResidents:
    def __init__(self, root, owners):
        self.root, self.owners = root, owners
        self.records = {}
        self.guard = threading.Lock()

    def require_owner(self, environment, owner):
        if environment != DEPLOY_ENV or owner not in self.owners:
            raise ValueError("Owner is outside the ten-user preparation roster")

    def register(self, owner, result, seconds, *, warm_sessions=False):
        self.require_owner(result["environment"], owner)
        if (not 1 <= seconds <= MAX_HOLD_SECONDS or result["user_id"] != owner or result["state"] != "running"
                or result["storage_backend"] != NFS_BACKEND or not result["container_id"]):
            raise Problem("Expected an admitted private NFS resident and a bounded preparation window")
        with locked_registry(self.root, False, operation="ensure", workspace=(DEPLOY_ENV, owner)) as registry:
            workspace = registry.workspace(DEPLOY_ENV, owner)
            with workspace.owner_probe():
                backend, fixture, starts, _ = workspace.inspect_resident_pair()
                quota = result["quota"]
                if not backend or not fixture:
                    raise Problem("Prepared resident pair was removed before registration")
                if (backend["id"] != result["container_id"] or backend["state"] != "running"
                        or fixture["state"] != "running" or result["generation"] != workspace.row["generation"]):
                    raise Problem("Prepared resident generation changed before registration")
                if (not workspace.nfs or registry.capacity_station_slots() != 10
                        or result["workspace"] != workspace.row["id"] or result["uid"] != workspace.row["uid"]
                        or result["volume"] != workspace.volume or quota["uid"] != workspace.row["uid"]
                        or quota["filesystem_uuid"] != workspace.quota_binding["filesystem_uuid"]
                        or quota["hard_bytes"] != 2_000_000_000 or not quota["accounting"] or not quota["enforced"]):
                    raise Problem("Prepared resident differs from its completed storage attestation")
                warm_ms = None
                if warm_sessions:
                    started = time.monotonic()
                    docker("exec", backend["id"], "python3", "-ISB", "-c", WARM_GENERAL_SESSIONS, timeout=30)
                    warm_ms = round((time.monotonic() - started) * 1000)
                with self.guard:
                    self.records[owner] = Resident(clock() + seconds, inputs(workspace), backend, fixture, starts)
                return warm_ms

    def release(self, environment, owner):
        self.require_owner(environment, owner)
        with self.guard:
            self.records.pop(owner, None)

    def record(self, owner):
        with self.guard:
            entry = self.records.get(owner)
            if entry and clock() >= entry.until:
                del self.records[owner]
                return None
            return entry

    def retained(self, workspace, backend):
        entry = self.record(workspace.user)
        return bool(entry and entry.backend == backend and entry.binding == inputs(workspace)
                    and not (workspace.control / "draining").exists()
                    and workspace.resource("fixture") == entry.fixture and not workspace.removal_pending(backend))

    def attach(self, environment, owner, *, stages=None):
        previous = time.monotonic()

        def finished(name):
            nonlocal previous
            if stages is not None:
                current = time.monotonic()
                stages[name] = round((current - previous) * 1000, 1)
                previous = current

        if environment != DEPLOY_ENV or owner not in self.owners:
            return None
        entry = self.record(owner)
        if not entry:
            return None
        try:
            with locked_registry(self.root, False, operation="ensure", workspace=(environment, owner)) as registry:
                workspace = registry.workspace(environment, owner)
                if (registry.capacity_station_slots() != 10 or inputs(workspace) != entry.binding
                        or (workspace.control / "draining").exists()):
                    return None
                # Release the cross-owner lifecycle lock for checks. The standard owner,
                # configuration and probe locks still exclude offline operations and
                # cross-owner reclaim. The lifecycle lock is reacquired for the touch.
                with workspace.owner_probe():
                    finished("locks")
                    backend, fixture, starts, inspected = workspace.inspect_resident_pair()
                    if (backend != entry.backend or fixture != entry.fixture or starts != entry.starts
                            or workspace.removal_pending(backend, fixture)):
                        return None
                    workspace.verify_template_files()
                    workspace.verify_pair_layout(backend, fixture, inspected=inspected)
                    finished("pair")
                    nfs = pilot_module("quota_nfs")
                    nfs.inspect_volume(workspace.nfs, workspace.quota_binding, docker)
                    finished("volume")
                    # Verify the live mount and both authenticated backend endpoints in one
                    # exec under the owner's UID. A slow/unhealthy resident falls back.
                    check = nfs.CLIENT_CHECK + "\nsys.argv = [sys.argv[0], '2']\n" + READY
                    docker("exec", backend["id"], "python3", "-ISB", "-c", check,
                           *nfs.client_args(workspace.nfs, workspace.quota_binding, MOUNT), timeout=5)
                    finished("live_probe")
                    if not pilot_module("candidate_water").readable_resident(registry):
                        return None
                    finished("water")
                if self.record(owner) is not entry:
                    return None
                workspace = workspace.reload_generation()
                workspace.row["last_activity"] = time.time()
                workspace.registry.save()
                finished("touch")
                return {**workspace.container_state(backend), "storage_backend": NFS_BACKEND, "prepared": True}
        except Exception as error:
            log_diagnostic(f"Prepared workspace requires full verification: {type(error).__name__}")
            return None
