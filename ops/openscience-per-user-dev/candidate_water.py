"""Sample the registered backing filesystem and lease the workspace quota gates."""

import fcntl
import hashlib
from datetime import datetime
import json
import os
from pathlib import Path
import stat
import sys
import time
from typing import NamedTuple

OPS = Path(__file__).resolve().parent
sys.path.insert(0, str(OPS))
from candidate_gate import LEASE_SECONDS  # noqa: E402
import quota_nfs  # noqa: E402
import water_monitor  # noqa: E402
import water_pool  # noqa: E402
from openscience_per_user_dev import log_diagnostic  # noqa: E402

GUEST = "/opt/nexpoly/ops/openscience-per-user-dev/candidate_gate.py"


class CandidatePool:
    def __init__(self, registry, policy):
        self.registry = registry
        self.policy = policy
        self.keys = registry.quota_keys()
        self.claim = registry.data["native_claim"]
        self.direct = registry.data.get("direct_storage")
        self.control = registry.root / "host-watermark"
        self.environment = "deploy-m6"
        self.receiver = None
        if "dev9001" in registry.data:
            from dev9001_registry import watermark
            from oncall_receiver import dev9001_target

            self.environment = "dev-9001"
            self.receiver = dev9001_target(registry.root, registry.data)
            if policy != watermark(registry.data["dev9001"]) or set(self.keys) != set(self.direct):
                raise ValueError("The dev-9001 disk policy or workspace set changed")
        elif any(owner.get("environment") == "dev-9001" for owner in registry.data.get("candidate_owners", {}).values()):
            raise ValueError("Missing dev-9001 registry profile")

    def check_receiver(self):
        if self.receiver is not None:
            previous = water_monitor.previous_observation(self.control, self.monitor_policy, replay=False)
            water_monitor.water_alerts.require_dev9001(
                self.control, self.receiver, latest=previous.get("sequence", 0)
            )
            return previous.get("sequence", 0)

    @property
    def monitor_policy(self):
        return dict(self.policy, claim=self.claim, environment=self.environment)

    def space(self):
        # The kernel's mount ID, the by-UUID block device and all open image
        # inodes must agree. Never substitute the registry/guest/Docker free space.
        media = [self.registry.data["host_media"][key] for key in self.keys]
        if (
            len({pin["device"] for pin in media}) != 1
            or len({pin["inode"] for pin in media}) != len(media)
            or not self.direct and any(
                self.registry.data["nfs_endpoints"][key]["slot"] != "src-" + role
                for role, key in zip(sorted(self.claim["filesystem_uuids"]), self.keys, strict=True)
            )
        ):
            raise ValueError(
                "Expected distinct source images on the same measured filesystem"
            )
        device = (Path("/dev/disk/by-uuid") / self.policy["filesystem_uuid"]).stat()
        dev = media[0]["device"]
        types = {
            line.split(" - ", 1)[1].split()[0]
            for line in Path("/proc/self/mountinfo").read_text().splitlines()
            if line.split()[2] == dev
        }
        if (
            not stat.S_ISBLK(device.st_mode)
            or types != {"ext4"}
            or dev != f"{os.major(device.st_rdev)}:{os.minor(device.st_rdev)}"
            or self.registry.root.stat().st_dev == device.st_rdev
        ):
            raise ValueError("Unexpected host filesystem UUID, type or control volume")
        samples = [quota_nfs.host_space(pin) for pin in media]
        if (
            len({total for _, total in samples}) != 1
            or self.policy["recover_bytes"] >= samples[0][1]
        ):
            raise ValueError("Invalid target size or recovery threshold")
        inode_sample = {}
        if self.direct:
            from candidate_direct_guard import inode_space

            fd = os.open(media[0]["file"], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                st = os.fstat(fd)
                if st.st_dev != device.st_rdev or st.st_ino != media[0]["inode"]:
                    raise ValueError("Cannot verify outer inode watermark")
                inode_sample = inode_space(os.fstatvfs(fd))
            finally:
                os.close(fd)
        return dict(
            **inode_sample, filesystem_uuid=self.policy["filesystem_uuid"],
            filesystem_type="ext4",
            available_bytes=min(value[0] for value in samples),
            total_bytes=samples[0][1],
        )

    def guest(self, action):
        if self.direct:
            from candidate_direct_guard import request

            endpoint = self.direct[self.keys[0]]
            reply = request(endpoint["socket"], endpoint["claim"], action)
            if (self.environment == "dev-9001" and action != "block"
                    and (reply.get("watchdog_active") is not True
                         or reply["space"]["filesystem_uuid"] != self.policy["filesystem_uuid"]
                         or reply["space"]["filesystem_type"] != "ext4")):
                raise ValueError("Dev-9001 disk or independent watchdog unavailable")
            if any(reply.get(k) != self.claim[k] for k in ("deployment", "registry_sha256")):
                raise ValueError("The direct quota guard is bound to a different registry")
            for role, key in zip(sorted(self.claim["filesystem_uuids"]), self.keys, strict=True):
                pin = self.direct[key]
                row = reply["workspaces"].get(role)
                if (pin["claim"] != endpoint["claim"] or pin["socket"] != endpoint["socket"]
                        or row and any(row[k] != pin[k] for k in
                                       ("source", "workspace_device", "workspace_inode", "filesystem_uuid", "uid"))):
                    raise ValueError("Direct storage guard or workspace identity changed")
            return reply
        endpoint = self.registry.data["nfs_endpoints"][self.keys[0]]
        result = quota_nfs.guest_client(endpoint).run(
            "python3",
            "-IB",
            GUEST,
            action,
            self.claim["deployment"],
            self.claim["registry_sha256"],
            self.policy["filesystem_uuid"],
            capture_output=True,
            timeout=100 if action == "install" else 18,
        )
        return json.loads(result.stdout)

    def gate(self, mode, policy=None):
        # A failed host stat must still disallow allocation independently on each guest disk.
        if mode == "open":
            self.space()
        started = time.clock_gettime(time.CLOCK_BOOTTIME)
        reply = self.guest(mode)
        sample = {**self.space(), "workspaces": reply["workspaces"]}
        if reply["errors"]:
            raise water_pool.IncompleteBlock(sample, reply["errors"])
        if set(reply["workspaces"]) != set(self.claim["filesystem_uuids"]):
            raise ValueError("Candidate quota observation omitted or added a claimed workspace")
        for role, row in reply["workspaces"].items():
            if (
                row["uid"] != self.registry.data["candidate_owners"][role]["uid"]
                or row["user_hard_bytes"] != 2_000_000_000
            ):
                raise ValueError("Different source UID or hard quota")
        if mode == "open" and len(self.keys) in (11, 21):
            sample["resident_confirmation"] = {"boot": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                                               "started": started}
        return sample

    def sample(self):
        return self.gate("inspect")


def prepare_root(pool):
    root = pool.control
    root.mkdir(mode=0o700, exist_ok=True)
    info = root.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise PermissionError("Expected a private candidate monitor directory")
    if info.st_dev != pool.registry.root.stat().st_dev:
        raise ValueError(
            "Monitor state and operator registry must share the control volume"
        )


def polling(root):
    # The updated supervisor owns this lock for the sampling thread's lifetime.
    # A stale file or a stopped/older supervisor must never renew a write lease.
    with (root / "host-watermark-poller.lock").open("a") as fd:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False


def configure(registry, policy, alert_socket):
    current = registry.data.get("disk_watermark")
    if current and current["filesystem_uuid"] != policy["filesystem_uuid"]:
        raise ValueError("Different host filesystem is already registered")
    pool = CandidatePool(registry, policy)
    if pool.receiver is not None:
        from oncall_receiver import confirm_dev9001

        if alert_socket != pool.receiver["socket"]:
            raise ValueError("A dedicated dev-9001 alert socket is required")
        confirm_dev9001(registry.root, pool.receiver)
    if not polling(registry.root):
        raise ValueError(
            "Start the updated candidate supervisor before registering the host monitor"
        )
    pool.space()
    prepare_root(pool)
    with water_monitor.locked(pool.control):
        if alert_socket is not None:
            water_monitor.water_alerts.register(
                pool.control,
                alert_socket,
                policy["filesystem_uuid"],
                deployment=pool.claim["deployment"],
                **({"environment": pool.environment} if pool.receiver is not None else {}),
            )
        pool.check_receiver()
        ready = pool.control / "installed.json"
        # A rebind may have saved the policy before removing the old proof.
        # Explicit configuration must recover that interrupted installation.
        initial = not current or not ready.exists() or (pool.direct and not installation_matches(pool))
        if initial:
            # Commit fail-closed host admission before enabling the guest watchdog.
            registry.data.update(format=7 if pool.direct else 5, disk_watermark=policy)
            registry.save()
            if pool.direct:
                ready.unlink(missing_ok=True)
            result = pool.guest("install")
            if result["errors"] or set(result["workspaces"]) != set(pool.claim["filesystem_uuids"]):
                raise ValueError("All candidate watchdog gates must be available")
            water_monitor.publish(ready, installation_record(pool))
        elif policy != current:
            registry.data["disk_watermark"] = policy
            registry.save()
        return installation_failure(pool) or observe(pool)


def observe(pool):
    return water_monitor.observe(
        pool.control,
        pool.monitor_policy,
        pool,
        refresh=True,
        stopped=not polling(pool.registry.root),
    )


def installation_record(pool):
    record = dict(claim=pool.claim, filesystem_uuid=pool.policy["filesystem_uuid"])
    if pool.receiver is not None:
        record["environment"] = pool.environment
    if pool.direct:
        endpoints = [pool.direct[key] for key in pool.keys]
        revisions = {ep.get("guard_revision", 1) for ep in endpoints}
        if revisions == {2}:
            # A new pair of daemons or changed loop assignment must re-install,
            # even when every persistent UUID and workspace inode is unchanged.
            pins = [(ep["role"], sorted(ep["guard_containers"]), ep["workspace_device"], ep["workspace_inode"])
                    for ep in endpoints]
            record["direct_guard_sha256"] = hashlib.sha256(
                json.dumps(sorted(pins), separators=(",", ":")).encode()
            ).hexdigest()
        elif revisions != {1}:
            raise ValueError("Direct endpoints have incompatible guard revisions")
    return record


def installation_matches(pool):
    try:
        return water_monitor.read(pool.control / "installed.json") == installation_record(pool)
    except (OSError, ValueError, TypeError, KeyError):
        return False


def installation_failure(pool):
    if installation_matches(pool):
        return None
    # The candidate registry pins the event identity. Never contact a guest whose
    # installation cannot be verified; its last kernel allocation lease will expire.
    previous = water_monitor.previous_observation(pool.control, pool.monitor_policy)
    return water_monitor.record_observation(
        pool.control, pool.monitor_policy, previous, "unavailable", "installation_unverified"
    )


def readable_resident(registry):
    """Check the last kernel confirmation for an existing read route. Never grants allocation."""
    pool = CandidatePool(registry, registry.data["disk_watermark"])
    pool.check_receiver()
    if not polling(registry.root) or not installation_matches(pool):
        return False
    current = water_monitor.previous_observation(pool.control, pool.monitor_policy, replay=False)
    if (current.get("write_allowed") is not True or current.get("state") != "normal" or current.get("reason")
            or not all(current.get(key) == value for key, value in pool.policy.items())):
        return False
    confirmation = current.get("resident_confirmation", {})
    if (confirmation.get("boot") != Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            or not 0 <= time.clock_gettime(time.CLOCK_BOOTTIME) - confirmation["started"] < LEASE_SECONDS / 2):
        return False
    space = pool.space()
    rows = current["workspaces"]
    water_monitor.checked_sample(pool.monitor_policy, {**space, "workspaces": rows})
    return not water_monitor.capacity_low(pool.policy, "normal", space) and all(
        row["group_gate"] == "open" and row["group_hard_kib"] == row["group_hard_inodes"] == 0
        and row["user_hard_bytes"] == 2_000_000_000 and row["uid"] == registry.data["candidate_owners"][role]["uid"]
        for role, row in rows.items()
    )


def command(registry, action, policy, *, on_normal=None, since=None):
    pool = CandidatePool(registry, policy)
    confirmed = pool.check_receiver()
    if action == "sample":
        origin = since if since is not None else confirmation_origin(registry.root)
    with water_monitor.locked(pool.control):
        if action in ("alerts", "observed"):
            state = water_monitor.previous_observation(pool.control, pool.monitor_policy, replay=False)
            if not state:
                raise ValueError("The candidate has no recorded disk observation")
            if action == "alerts":
                return water_monitor.alerts_status(pool.control)
            if state["write_allowed"] and not installation_matches(pool):
                raise ValueError("Missing candidate kernel watchdog binding")
            return state
        if action != "sample":
            raise ValueError("Unsupported host monitor operation")
        result = installation_failure(pool)
        if result is None:
            confirmation = overlapping_confirmation(pool, origin)
            result = confirmation[0] if confirmation else observe(pool)
        if confirmed is not None and result["write_allowed"] and result["sequence"] != confirmed:
            # A newly published recovery must reach this inbox before handoff.
            pool.check_receiver()
        if on_normal is not None and result["write_allowed"]:
            # Nonblocking handoff while the just-verified kernel decision is
            # still protected against another observer publishing low water.
            on_normal()
        return result


def poll(registry_root, stop, ready=None):
    from openscience_per_user_dev import locked_registry

    with (registry_root / "host-watermark-poller.lock").open("a") as lock:
        while not stop.is_set():
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                stop.wait(0.05)
                continue
            if ready is not None:
                ready.set()
            _poll(registry_root, stop, locked_registry)
            return


def report_stale(control):
    # The relay must still send queued events during a slow foreground or background
    # sample. Retry the health check next tick if an observer owns the monitor lock.
    with water_monitor.locked(control, blocking=False) as held:
        if not held:
            return
        # The subscription pins the last enrolled disk even when the registry is
        # unreadable. Replay a committed transition whose spool write failed, even
        # if the monitor is already unavailable or its last reading is still fresh.
        receiver = water_monitor.read(control / "receiver.json")
        policy = dict(environment=receiver.get("environment", "deploy-m6"), claim={"deployment": receiver["deployment"]},
                      filesystem_uuid=receiver["filesystem_uuid"])
        state = water_monitor.previous_observation(control, policy)
        if not state or state["state"] == "unavailable":
            return
        try:
            stamp = datetime.fromisoformat(state["sampled_at"])
            age = time.time() - stamp.timestamp() if stamp.tzinfo is not None else None
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            age = None
        if age is not None and 0 <= age < LEASE_SECONDS:
            return
        policy.update(low_bytes=state["low_bytes"], recover_bytes=state["recover_bytes"])
        water_monitor.record_observation(control, policy, state, "unavailable", "sample_expired")


def relay(registry_root, stop):
    # Bind the relay independently of the mutable spool. The supervisor can
    # start before registration. Delivery waits for receiver.json.
    target = None
    try:
        registry = water_monitor.read(registry_root / "registry.json")
    except (OSError, ValueError):
        # Legacy stations can drain the durable spool while the registry is
        # unavailable. Never take that fallback on a dedicated 9001 data source.
        registry = {}
    if "dev9001" in registry:
        from oncall_receiver import dev9001_target

        if registry.get("format") == 6:
            return  # Unbound placeholder. Registering direct storage requires a stopped supervisor.
        target = dev9001_target(registry_root, registry)
    elif (registry_root / "dev9001-source.json").exists() or any(
        row.get("environment") == "dev-9001" for row in registry.get("candidate_owners", {}).values()
    ):
        raise ValueError("The dev-9001 relay requires its registered profile")
    water_monitor.water_alerts.serve(
        registry_root / "host-watermark", water_monitor.HISTORY,
        water_monitor.CADENCE_SECONDS, stop=stop, check_health=report_stale, target=target,
    )


def state_version(path):
    try:
        info = path.stat()
        return info.st_dev, info.st_ino, info.st_mtime_ns
    except OSError:
        return None


class ConfirmationOrigin(NamedTuple):
    path: Path
    version: tuple | None
    wall_clock: float
    monotonic_clock: float


def confirmation_origin(registry_root):
    """Mark the start of this caller's disk admission, before waiting for other owners."""
    path = registry_root / "host-watermark/state.json"
    wall_clock, monotonic_clock = time.time(), time.monotonic()
    return ConfirmationOrigin(path, state_version(path), wall_clock, monotonic_clock)


def overlapping_confirmation(pool, origin):
    """Share a completed, overlapping kernel check, with a fresh host check per caller."""
    path = pool.control / "state.json"
    if origin.path != path or origin.version == state_version(path) or not polling(pool.registry.root):
        return None
    try:
        current = water_monitor.read(path)
        stamp = datetime.fromisoformat(current["sampled_at"])
        if stamp.tzinfo is None:
            return None
        published = stamp.timestamp()
        now = time.time()
        # Estimate publication on the monotonic clock using the offset before and after the wait.
        # The earlier estimate avoids extending a tick across a wall-clock adjustment.
        at_entry = origin.monotonic_clock + (published - origin.wall_clock)
        at_readback = time.monotonic() - (now - published)
        deadline = min(at_entry, at_readback) + water_monitor.CADENCE_SECONDS
        if not (
            origin.wall_clock <= published <= now and time.monotonic() < deadline
            and current["configured"] is True and current["reason"] is None
            and current["state"] == "normal" and current["write_allowed"] is True
            and current["environment"] == pool.environment and current["deployment"] == pool.claim["deployment"]
            and all(current[key] == value for key, value in pool.policy.items())
        ):
            return None
        space = pool.space()
        rows = current["workspaces"]
        water_monitor.checked_sample({**pool.policy, "claim": pool.claim}, {**space, "workspaces": rows})
        if water_monitor.capacity_low(pool.policy, "normal", space) or not all(
            row["group_gate"] == "open" and row["group_hard_kib"] == row["group_hard_inodes"] == 0
            and row["user_hard_bytes"] == 2_000_000_000
            and row["uid"] == pool.registry.data["candidate_owners"][role]["uid"]
            for role, row in rows.items()
        ):
            return None
        water_monitor.deliver(pool.control, current["last_transition"])
        remaining = deadline - time.monotonic()
        if remaining > 0:
            # Keep sampled_at tied to the actual kernel lease. Reuse neither
            # republishes state nor moves the next background tick or its deadline.
            return {**current, "available_bytes": space["available_bytes"], "total_bytes": space["total_bytes"]}, remaining
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        return None  # Recheck both disks and publish the usual state/alert on failure.


def poll_sample(registry):
    registry.check_format()
    pool = CandidatePool(registry, registry.data["disk_watermark"])
    pool.check_receiver()
    origin = confirmation_origin(registry.root)
    with water_monitor.locked(pool.control):
        if installation_failure(pool) is not None:
            return water_monitor.CADENCE_SECONDS
        confirmation = overlapping_confirmation(pool, origin)
        if confirmation:
            return confirmation[1]
        observe(pool)
        return water_monitor.CADENCE_SECONDS


def _poll(registry_root, stop, locked_registry):
    last_error = None
    while not stop.is_set():
        delay = water_monitor.CADENCE_SECONDS
        try:
            with locked_registry(
                registry_root, False, operation="check-write"
            ) as registry:
                if registry.data.get("disk_watermark"):
                    delay = poll_sample(registry)
            last_error = None
        except Exception as exc:
            # This thread holds the poller lock and renews the guest write leases.
            # If it ended, every later sample would report the monitor inactive and
            # writes would stay refused until a restart. Report and retry instead.
            message = f"{type(exc).__name__}: {exc}"
            if message != last_error:
                log_diagnostic(f"Candidate host watermark poll failed: {message}")
            last_error = message
        stop.wait(delay)
