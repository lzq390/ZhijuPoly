"""Read-side handoff for already admitted owners on the isolated capacity station."""

from dataclasses import dataclass
import json
import os
import subprocess
import threading
import time

from openscience_resident_probe_channel import ProbeUnavailable, ResidentProbeChannel
from openscience_per_user_dev import (
    DEPLOY_ENV, DIRECT_BACKEND, MOUNT, NFS_BACKEND, READY, Problem, docker, locked_registry, log_diagnostic, pilot_module,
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


# The parent's monotonic clock and the container's CLOCK_MONOTONIC share an
# origin under Docker's default time namespace. Otherwise only report the
# combined outer overhead. Neither workspace input nor HTTP output is logged.
PROBE_PHASES = ("import_mount", "mount", "marker", "import_http", "credential", "health", "project", "retry_wait")
PROBE_HEADER = """
import time
_started = time.monotonic_ns()
_last, _phase = _started, 'import_mount'
_durations, _calls = {}, {}
def _resident_phase(name):
    global _last, _phase
    now = time.monotonic_ns()
    _durations[_phase] = _durations.get(_phase, 0) + now - _last
    _calls[name] = _calls.get(name, 0) + 1
    _phase, _last = name, now
"""
PROBE_FOOTER = """
except (Exception, SystemExit):
    _passed = False
else:
    _passed = True
_resident_phase('done')
import json
globals().get("_emit_metrics", print)(json.dumps([_passed, _started, _last, _durations, _calls]))
"""


def probe_source(client_check):
    check = client_check + "\nimport sys\nsys.argv = [sys.argv[0], '2']\n" + READY
    return PROBE_HEADER + "\ntry:\n    exec(" + repr(check) + ")\n" + PROBE_FOOTER


def probe_metrics(raw, start, end, stages, counts, transport):
    passed, inside_start, inside_end, durations, calls = json.loads(raw)
    if (type(passed) is not bool or type(inside_start) is not int or type(inside_end) is not int
            or inside_end < inside_start or not isinstance(durations, dict) or not isinstance(calls, dict)):
        raise Problem("Invalid resident verification response")
    if stages is not None:
        for key in PROBE_PHASES:
            value = durations.get(key, 0)
            if type(value) is not int or value < 0:
                raise Problem("Invalid resident timing")
            stages["probe_" + key] = round(value / 1e6, 1)
        stages["probe_" + transport + "_overhead"] = round(((end - start) - (inside_end - inside_start)) / 1e6, 1)
        if start <= inside_start <= inside_end <= end:
            stages["probe_launch" if transport == "exec" else "probe_channel_dispatch"] = round((inside_start - start) / 1e6, 1)
            stages["probe_exit" if transport == "exec" else "probe_channel_reply"] = round((end - inside_end) / 1e6, 1)
    if counts is not None:
        for key in ("health", "project", "retry_wait"):
            value = calls.get(key, 0)
            if type(value) is not int or value < 0:
                raise Problem("Invalid resident call count")
            counts[key] = value
    return passed


def live_probe(provider, workspace, backend, stages, counts, channel):
    if channel is not None:
        start = time.monotonic_ns()
        try:
            raw = channel.check()
            end = time.monotonic_ns()
            passed = probe_metrics(raw, start, end, stages, counts, "channel")
        except (OSError, ProbeUnavailable, ValueError, TypeError, Problem):
            # An absent/malformed reply provides no attestation. Re-run all checks
            # via the existing bounded exec; never use a previous reply.
            channel.close()
            if counts is not None:
                counts["channel_fallback"] = 1
        else:
            if stages is not None:
                stages["probe_channel_total"] = round((end - start) / 1e6, 1)
            if counts is not None:
                counts["channel_hit"] = 1
            if not passed:
                raise Problem("Live resident verification unsuccessful")
            return
        finally:
            if stages is not None:
                stages["probe_channel_attempt"] = round((time.monotonic_ns() - start) / 1e6, 1)
    check = probe_source(provider.CLIENT_CHECK)
    args = provider.client_args(workspace.nfs or workspace.direct, workspace.quota_binding, MOUNT)
    start = time.monotonic_ns()
    try:
        raw = docker("exec", backend["id"], "python3", "-ISB", "-c", check, *args, timeout=5)
    finally:
        end = time.monotonic_ns()
        if stages is not None:
            stages["probe_exec_total"] = round((end - start) / 1e6, 1)
    if not probe_metrics(raw, start, end, stages, counts, "exec"):
        raise Problem("Live resident verification unsuccessful")



def clock():
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def inputs(workspace):
    registry = workspace.registry.data
    return (workspace.deployment, workspace.row["id"], workspace.row["generation"], workspace.uid,
            registry["image"], registry["template_version"], workspace.row.get("authorization_digest"),
            workspace.nfs or workspace.direct, workspace.quota_binding, registry["native_claim"], registry["disk_watermark"],
            registry["host_media"][workspace.env + "/" + workspace.user])


@dataclass(frozen=True)
class Resident:
    until: float
    binding: tuple
    backend: dict
    fixture: dict
    starts: tuple
    channel: ResidentProbeChannel | None


class PreparedResidents:
    def __init__(self, root, owners):
        self.root, self.owners = root, owners
        self.channels_enabled = os.environ.get("OPENSCIENCE_M6_TEN_PROBE_CHANNEL") == "1"
        self.records = {}
        self.guard = threading.Lock()

    def require_owner(self, environment, owner):
        if environment != DEPLOY_ENV or owner not in self.owners:
            raise ValueError("Owner is outside the capacity station preparation roster")

    def register(self, owner, result, seconds, *, warm_sessions=False):
        self.require_owner(result["environment"], owner)
        if (not 1 <= seconds <= MAX_HOLD_SECONDS or result["user_id"] != owner or result["state"] != "running"
                or result["storage_backend"] not in (NFS_BACKEND, DIRECT_BACKEND) or not result["container_id"]):
            raise Problem("Expected an admitted private quota resident and a bounded preparation window")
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
                expected_backend = NFS_BACKEND if workspace.nfs else DIRECT_BACKEND
                if ((not workspace.nfs and not workspace.direct) or result["storage_backend"] != expected_backend
                        or registry.capacity_station_slots() not in (10, 20)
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
                channel = None
                if self.channels_enabled:
                    provider = pilot_module("quota_nfs" if workspace.nfs else "quota_direct")
                    args = provider.client_args(workspace.nfs or workspace.direct, workspace.quota_binding, MOUNT)
                    try:
                        channel = ResidentProbeChannel.open(backend["id"], args, probe_source(provider.CLIENT_CHECK), seconds,
                                                            workspace.control, int(workspace.uid))
                    except (OSError, ProbeUnavailable, subprocess.SubprocessError, Problem, ValueError):
                        log_diagnostic("Resident verifier unavailable; using one-shot checks")
                with self.guard:
                    prior = self.records.get(owner)
                    self.records[owner] = Resident(clock() + seconds, inputs(workspace), backend, fixture, starts, channel)
                if prior and prior.channel:
                    prior.channel.close()
                return warm_ms

    def release(self, environment, owner):
        self.require_owner(environment, owner)
        with self.guard:
            entry = self.records.pop(owner, None)
        if entry and entry.channel:
            entry.channel.close()

    def close(self):
        with self.guard:
            entries, self.records = self.records, {}
        for entry in entries.values():
            if entry.channel:
                entry.channel.close()

    def record(self, owner):
        with self.guard:
            entry = self.records.get(owner)
            if not entry or clock() < entry.until:
                return entry
            del self.records[owner]
        if entry.channel:
            entry.channel.close()
        return None

    def retained(self, workspace, backend):
        entry = self.record(workspace.user)
        return bool(entry and entry.backend == backend and entry.binding == inputs(workspace)
                    and not (workspace.control / "draining").exists()
                    and workspace.resource("fixture") == entry.fixture and not workspace.removal_pending(backend))

    def attach(self, environment, owner, *, stages=None, counts=None):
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
                if (registry.capacity_station_slots() not in (10, 20) or inputs(workspace) != entry.binding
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
                    provider = pilot_module("quota_nfs" if workspace.nfs else "quota_direct")
                    provider.inspect_volume(workspace.nfs or workspace.direct, workspace.quota_binding, docker)
                    finished("volume")
                    # Verify the live mount and both authenticated backend endpoints in one
                    # exec under the owner's UID. A slow/unhealthy resident falls back.
                    live_probe(provider, workspace, backend, stages, counts, entry.channel)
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
                return {**workspace.container_state(backend),
                        "storage_backend": NFS_BACKEND if workspace.nfs else DIRECT_BACKEND, "prepared": True}
        except Exception as error:
            log_diagnostic(f"Prepared workspace requires full verification: {type(error).__name__}")
            return None
