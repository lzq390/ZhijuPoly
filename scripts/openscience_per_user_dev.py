"""Local supervisor for the pinned per-user OpenScience development environment."""

import argparse
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
import fcntl
from functools import lru_cache, partial
import hashlib
import hmac
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from typing import NamedTuple
from uuid import UUID, uuid4


BASE = "sha256:a828b3723cdf0ebe067339b88bad1ef9384ad596f50f1d448b7dfa45f28ec853"
PYTHON = "sha256:e031123e3d85762b141ad1cbc56452ba69c6e722ebf2f042cc0dc86c47c0d8b3"
VERSION = "53293fc-m1-v1"
PURPOSE = "openscience-per-user-development"
PREFIX = "org.nexpoly.m1."
FIXTURE = Path(__file__).resolve().parents[1] / "docs/verification/openscience-m0-fixture"
FIXTURE_HASHES = {"config.json": "8cb573057c482ecbc2b7c9efb189c7f084aaf90d810fc2bdefc737e256bd5554",
                  "fixture.py": "3bd6deddf2429e0e9ec0b176157e856bf55da8043beab4bc383fa3eff454c6f1"}
M2_TRANSPORT = Path(__file__).resolve().parents[1] / "ops/openscience-per-user-dev/m2_loopback.py"
# Reuse only the pinned Unix relay. Never start the demonstration model in a
# 9001 workspace. Model requests remain unavailable until a gateway is bound.
DEV9001_RELAY = ["python", "-B", "-c",
                 "import asyncio, runpy; asyncio.run(runpy.run_path('/m2-loopback.py')['main']())"]
M2_TRANSPORT_HASH = "2ee753da4cf136e41732a1a37f4df6d6d6e9b171942f8dd6b9e034854dc05415"
MOUNT = "/openscience"
TOKEN_DIR = "/run/nexpoly-m1"
CONTROL = "/run/nexpoly-m1-control"
BACKEND_MEMORY_MIB = 2048
FIXTURE_MEMORY_MIB = 96
PAIR_MEMORY_MIB = BACKEND_MEMORY_MIB + FIXTURE_MEMORY_MIB
# Local twenty-owner interactive station. The observed cold backend high-water mark
# was 262 MiB; allow 768 MiB for growth and retain the network companion's limit.
INTERACTIVE_BACKEND_MEMORY_MIB = 768
VOLUME_RESERVE_MIB = 2048
TEN_SPLIT_COLD = "OPENSCIENCE_M6_TEN_SPLIT_COLD"
TEN_COLD_DOCKER_RESERVE_MIB = 1024
QUOTA_BACKEND = "ext4-user-quota"
NFS_BACKEND = "nfs-ext4-user-quota"
DIRECT_BACKEND = "direct-ext4-user-quota"
PILOT_USERS = {"test-user-a", "test-user-b"}
DEPLOY_ENV = "deploy-m6"
DEV9001 = "dev-9001"
CANDIDATE_ROLES = "abcdefghijklmnopqrstu"
# Operations that read or change one workspace's processes or registry row.
LIFECYCLE_OPERATIONS = frozenset({"ensure", "status", "restart", "recycle", "reap", "touch", "begin", "end", "list",
                                  "offline-file", "abandon-pending-input"})
WORKSPACE_LOCKS = "workspace-locks"
KNOWN_STATES = frozenset({"running", "exited", "dead", "created"})
# A pair created with the M3 overlay mounts these paths (see Workspace.m3_overlay).
M3_MOUNTS = {"backend": "/m3-code", "fixture": "/m3-model.py"}
DEFAULT_READY_SECONDS = 30
DEFAULT_CAPACITY = {"workspace_memory_mib": 2 * PAIR_MEMORY_MIB, "host_memory_floor_mib": 16384,
                    "volume_free_floor_mib": 32768}
# Ten active test owners share the host with the retained two-owner deployment.
TEN_CAPACITY = {"workspace_memory_mib": 10 * PAIR_MEMORY_MIB,
                "host_memory_floor_mib": DEFAULT_CAPACITY["host_memory_floor_mib"] + 2 * PAIR_MEMORY_MIB,
                "volume_free_floor_mib": DEFAULT_CAPACITY["volume_free_floor_mib"] + 2 * VOLUME_RESERVE_MIB}
TWENTY_CAPACITY = {**TEN_CAPACITY, "workspace_memory_mib": 20 * (INTERACTIVE_BACKEND_MEMORY_MIB + FIXTURE_MEMORY_MIB)}
RUNTIME = ["--pull=never", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
           "--log-opt", "max-size=2m", "--log-opt", "max-file=1"]
ENV = {"HOME": "/openscience/home", "XDG_CONFIG_HOME": "/openscience/config", "XDG_STATE_HOME": "/openscience/state",
       "XDG_CACHE_HOME": "/openscience/cache", "XDG_DATA_HOME": "/openscience/files/.runtime/data",
       "OPENSCIENCE_CONFIG": "/m1-config.json", "OPENSCIENCE_RECORDS_ROOT": "/openscience/records",
       "OPENSCIENCE_FILES_ROOT": "/openscience/files", "OPENSCIENCE_DISABLE_AUTOUPDATE": "1",
       "OPENSCIENCE_DISABLE_PROJECT_CONFIG": "1", "OPENSCIENCE_UMASK": "0077"}

# One helper invocation on a never-initialized, specifically labeled volume. The owner changes last.
INITIALIZE = """
import os, stat, sys
from pathlib import Path
root = Path('/data')
uid, identity = int(sys.argv[1]), sys.argv[2]
if root.stat().st_uid != 0:
    raise ValueError('volume has unexpected owner during initialization')
names = ['files', 'files/general', 'files/projects', 'records', 'home', 'state', 'config', 'cache']
marker = root / '.m1-owner'
allowed = {root / n for n in names} | {marker}
for child in root.rglob('*'):
    if child not in allowed or child.is_symlink():
        raise ValueError('unexpected content in uninitialized volume')
for name in names:
    directory = root / name
    directory.mkdir(exist_ok=True)
    directory.chmod(0o700)
if marker.exists() and marker.read_text() != identity:
    raise ValueError('workspace marker differs')
marker.write_text(identity)
marker.chmod(0o444)
for name in reversed(names):
    os.chown(root / name, uid, uid)
root.chmod(0o700)
os.chown(root, uid, uid)
"""
CHECK_VOLUME = """
import os, stat, sys
from pathlib import Path
root = Path('/data')
info = root.stat()
if (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (os.getuid(), os.getgid(), 0o700):
    sys.exit(2)
fd = os.open(root / '.m1-owner', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
with os.fdopen(fd) as marker:
    if not stat.S_ISREG(os.fstat(marker.fileno()).st_mode) or marker.read(128) != sys.argv[1]:
        sys.exit(3)
"""
VOLUME_FREE_MIB = """
import os
fs = os.statvfs('/data')
print(fs.f_bavail * fs.f_frsize // (1024 * 1024))
"""
QUOTA_HEALTH = """
import http.client, json, sys
with open("/run/nexpoly-m1/token", encoding="ascii") as source:
    token = source.read(128).strip()
conn = http.client.HTTPConnection("127.0.0.1", 4096, timeout=5)
conn.request("GET", "/global/health", headers={"Authorization": "Bearer " + token})
reply = conn.getresponse()
sys.exit(0 if reply.status == 200 and json.loads(reply.read(4096)).get("healthy") is True else 1)
"""
QUOTA_HEALTH_CMD = "exec python3 -ISB -c " + shlex.quote(QUOTA_HEALTH) + " >/dev/null 2>&1"
READY = """
_mark = globals().get("_resident_phase", lambda name: None)
_mark("import_http")
import json, sys, time, urllib.error, urllib.request
from pathlib import Path
_mark("credential")
token = Path('/run/nexpoly-m1/token').read_text().strip()
deadline = time.monotonic() + int(sys.argv[1])
last = 'no response'
while time.monotonic() < deadline:
    try:
        for path,key in [('/global/health', 'healthy'), ('/project/current','id')]:
            _mark("health" if path == "/global/health" else "project")
            req = urllib.request.Request('http://127.0.0.1:4096' + path, headers={'Authorization':'Bearer ' + token})
            with urllib.request.urlopen(req, timeout=2) as response:
                if not json.load(response).get(key):
                    raise ValueError('not ready')
        break
    except (ValueError, OSError) as error:
        last = path + ' ' + ('HTTP ' + str(error.code) if isinstance(error, urllib.error.HTTPError) else type(error).__name__)
        _mark("retry_wait")
        time.sleep(0.15)
else:
    raise SystemExit('workspace readiness timed out: ' + last)
"""


class Problem(RuntimeError):
    pass


def log_diagnostic(message, *, stream=None):
    try:
        print(message, file=sys.stderr if stream is None else stream, flush=True)
    except OSError:
        pass  # A full or disconnected log must not stop a supervisor worker.


class CapacityRefusal(Problem):
    def __init__(self, reason, detail):
        super().__init__(f"workspace_capacity: {reason} ({detail})")
        self.reason, self.detail = reason, detail


class StorageUnattested(Problem):
    """A residual pair was retained because its owner's storage could not be attested."""


# Only a disposable twenty-owner ensure can install this request-local clock.
# Never put owner, generation, credential or path data in the timing record.
_ENSURE_NS = ContextVar("ensure_ns", default=None)
_ENSURE_PHASES = ("lock", "inspect", "layout", "disk", "mount", "quota", "ready", "reload", "readback", "grant")


@contextmanager
def _ensure_phase(name):
    spans = _ENSURE_NS.get()
    if spans is None:
        yield
        return
    start = time.monotonic_ns()
    try:
        yield
    finally:
        spans[name] += time.monotonic_ns() - start


def _assistant_rehearsal():
    return os.getenv("DEV9001_DISPOSABLE_CI") == os.getenv("DEV9001_CHAIN_ASSISTANT") == "1"


@lru_cache(maxsize=8)
def pilot_module(name):
    # The offline guest may stage modules beside the supervisor instead of the repository layout.
    here = Path(__file__).resolve()
    path = here.parents[1] / "ops/openscience-per-user-dev" / (name + ".py")
    if not path.is_file():
        path = here.with_name(name + ".py")
    spec = spec_from_file_location(name, path)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def assistant_root(registry):
    """Bind the supervisor process to the same mode and roster as enrollment."""
    if os.environ.get("OPENSCIENCE_M3_OVERLAY"):
        raise Problem("9001 cannot inherit a legacy development gateway")
    runtime = (os.getenv("NEXPOLY_DEV9001_RUNTIME", "0") != "0"
               and pilot_module("dev9001_assistant").runtime_enabled())
    enabled = runtime or os.environ.get("DEV9001_CHAIN_ASSISTANT") == "1"
    if runtime != ("dev9001_runtime_sha256" in registry.data):
        raise Problem("9001 runtime differs from enrollment")
    if enabled != ("dev9001_assistant" in registry.data):
        raise Problem("9001 assistant mode differs from enrollment")
    if enabled:
        assistant = pilot_module("dev9001_assistant")
        if runtime and registry.data["dev9001_runtime_sha256"] != assistant.runtime_registration(
                registry, pilot_module("dev9001_registry").read):
            raise Problem("9001 runtime plan differs from enrollment")
        return assistant.root(registry)


def new_row(workspace, uid, generation=0):
    return {"id": workspace, "uid": uid, "generation": generation, "initialized": False,
            "last_activity": 0, "leases": [], "failed_starts": 0, "retry_after": 0}


def account_uuid(user):
    try:
        if not isinstance(user, str):
            return False
        value = UUID(user)
        return value.int > 1 and str(value) == user
    except ValueError:
        return False


def validate_candidate_owners(owners):
    if (not isinstance(owners, dict) or not (2 <= len(owners) <= 11 or len(owners) == 21)
            or set(owners) != set(CANDIDATE_ROLES[:len(owners)])):
        raise Problem("Expected consecutive deployment storage slots beginning with a and b")
    fields = {"environment", "user_id", "workspace", "uid", "gid"}
    for owner in owners.values():
        if (not isinstance(owner, dict) or set(owner) != fields or owner["environment"] != DEPLOY_ENV
                or not account_uuid(owner["user_id"]) or not isinstance(owner["workspace"], str)
                or not re.fullmatch("[a-f0-9]{32}", owner["workspace"])
                or type(owner["uid"]) is not int or not 210000 <= owner["uid"] < 100210000
                or type(owner["gid"]) is not int or owner["uid"] != owner["gid"]):
            raise Problem("Invalid deployment storage owner")
    if any(len({owner[field] for owner in owners.values()}) != len(owners) for field in ("user_id", "uid", "workspace")):
        raise Problem("Deployment owners must have distinct accounts, UIDs and workspaces")
    return owners


def candidate_roster(owners, members):
    # The platform authority and the quota provisioner must agree before any volume is claimed.
    validate_candidate_owners(owners)
    if (not isinstance(members, dict) or members.get("environment") != DEPLOY_ENV
            or not isinstance(members.get("members"), list)
            or any(not isinstance(m, dict) or not account_uuid(m.get("user_id"))
                   or m["user_id"] != m.get("workspace_user_id") for m in members["members"])
            or [m["user_id"] for m in members["members"]] != [owners[role]["user_id"] for role in sorted(owners)]):
        raise Problem("Deployment membership does not match the registered storage accounts")
    return owners


def validated_readiness(seconds):
    if type(seconds) is not int or not DEFAULT_READY_SECONDS <= seconds <= 180:
        raise Problem("Quota readiness timeout must be between 30 and 180 seconds")
    return seconds


def validate_quota_binding(binding, *, local=True, direct_9001=False):
    keys = {"mount", "filesystem_uuid", "user_id", "environment", "workspace", "uid", "generation"}
    if (not isinstance(binding, dict) or set(binding) != keys or not isinstance(binding["user_id"], str)
            or not ((binding["environment"] == "dev-m1" and binding["user_id"] in PILOT_USERS)
                    or (binding["environment"] == DEPLOY_ENV and account_uuid(binding["user_id"]))
                    or (direct_9001 and binding["environment"] == DEV9001 and account_uuid(binding["user_id"])))
            or not isinstance(binding["workspace"], str)
            or not re.fullmatch("[0-9a-f]{32}", binding["workspace"]) or type(binding["uid"]) is not int
            or not 210000 <= binding["uid"] < 100210000 or type(binding["generation"]) is not int
            or binding["generation"] < 0):
        raise Problem("Expected a valid quota binding and generation")
    mount, fs_uuid = binding["mount"], binding["filesystem_uuid"]
    if (not isinstance(mount, str) or not re.fullmatch(r"/[\w./-]+", mount, re.ASCII)
            or os.path.normpath(mount) != mount or (local and str(Path(mount).resolve(strict=True)) != mount)
            or not isinstance(fs_uuid, str)
            or str(UUID(fs_uuid)) != fs_uuid):
        raise Problem("Expected a canonical mount path and filesystem UUID")


def inspect_quota_volume(binding):
    validate_quota_binding(binding)
    mount = Path(binding["mount"])
    payload = mount / "workspace"
    quota = pilot_module("quota")
    observed = quota.read(mount, binding)
    if (observed["filesystem_uuid"] != binding["filesystem_uuid"] or observed["uid"] != binding["uid"]
            or observed["hard_bytes"] != quota.PILOT_HARD_BYTES or not observed["accounting"] or not observed["enforced"]):
        raise Problem("Mounted filesystem UUID, UID or effective hard quota differs from the pilot binding")
    quota.check_source_mount(payload, mount)
    info = payload.stat()
    if (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (binding["uid"], binding["uid"], 0o700):
        raise Problem("Quota workspace directory differs from the registered UID or private mode")
    fd = os.open(payload / ".m1-owner", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as marker:
        meta = os.fstat(fd)
        if (not stat.S_ISREG(meta.st_mode) or meta.st_dev != info.st_dev or meta.st_nlink != 1
                or (meta.st_uid, meta.st_gid, stat.S_IMODE(meta.st_mode)) != (0, 0, 0o444)
                or marker.read(33) != binding["workspace"].encode("ascii")):
            raise Problem("Quota workspace identity marker differs from the registered owner")
    return observed


def host_available_mib():
    meminfo = Path("/proc/meminfo").read_text()
    match = re.search(r"^MemAvailable:\s*(\d+) kB$", meminfo, re.MULTILINE)
    if not match:
        raise ValueError("MemAvailable is missing from /proc/meminfo")
    return int(match[1]) // 1024


def docker_data_root():
    root = Path(docker("info", "--format", "{{.DockerRootDir}}"))
    if not root.is_absolute() or not root.is_dir():
        raise Problem("Cannot identify the local Docker data root")
    return root


def ten_docker_reserve_mib(docker_root, media_devices):
    """The isolated cold/file drill has read-only instances and uses external NFS quota media."""
    devices = set(media_devices)
    if os.environ.get(TEN_SPLIT_COLD) != "1" or not devices:
        return VOLUME_RESERVE_MIB
    from openscience_m5_backup import physical_disk
    dev = docker_root.stat().st_dev
    root_device = f"{os.major(dev)}:{os.minor(dev)}"
    if root_device in devices:
        return VOLUME_RESERVE_MIB
    root_disk, root_hardware = physical_disk(root_device)
    for device in devices:
        media_disk, media_hardware = physical_disk(device)
        if root_disk["device"] == media_disk["device"] or root_hardware == media_hardware:
            return VOLUME_RESERVE_MIB
    return TEN_COLD_DOCKER_RESERVE_MIB


class CandidateDisks(NamedTuple):
    docker_mib: int
    media_mib: int
    docker_reserve_mib: int

    def check(self, count, floor):
        for name, free, reserve in (("Docker", self.docker_mib, self.docker_reserve_mib),
                                    ("workspace media", self.media_mib, VOLUME_RESERVE_MIB)):
            required = floor + count * reserve
            if free < required:
                raise CapacityRefusal("volume_free", f"{name} available_mib={free}, required_mib={required}")


def check_candidate_headroom(count, capacity, media_free_mib, media_devices):
    local_engine()
    root = docker_data_root()
    fs = os.statvfs(root)
    docker_free = fs.f_bavail * fs.f_frsize // 1024**2
    reserve = ten_docker_reserve_mib(root, media_devices) if count == 10 else VOLUME_RESERVE_MIB
    CandidateDisks(docker_free, min(media_free_mib, default=docker_free), reserve).check(
        count, capacity["volume_free_floor_mib"])
    required = capacity["host_memory_floor_mib"] + capacity["workspace_memory_mib"]
    if host_available_mib() < required:
        raise CapacityRefusal("host_memory", f"{count}-owner preflight requires {required} MiB available")


def check_ten_host_headroom(*media_free_mib, media_devices=()):
    check_candidate_headroom(10, TEN_CAPACITY, media_free_mib, media_devices)


def check_twenty_host_headroom(*media_free_mib, media_devices=()):
    check_candidate_headroom(20, TWENTY_CAPACITY, media_free_mib, media_devices)


def validated_capacity(limits):
    if (not isinstance(limits, dict) or limits.keys() != DEFAULT_CAPACITY.keys()
            or any(type(value) is not int or value <= 0 for value in limits.values())):
        raise Problem("Each of the three capacity settings must be a positive integer in MiB")
    return limits


def docker(*arguments, timeout=45, missing=False):
    result = subprocess.run(["docker", *arguments], capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        detail = result.stderr.strip()
        if missing and any(message in detail.lower() for message in ("no such container", "no such volume", "no such object")):
            return None
        raise Problem(f"Docker {arguments[0]} failed: {detail[-500:]}")
    return result.stdout.strip()


def local_engine():
    host = os.environ.get("DOCKER_HOST")
    if not host or os.environ.get("DOCKER_CONTEXT"):
        host = docker("context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
    if not host.startswith("unix://"):
        raise Problem("M1 requires the local Linux Docker Engine over a Unix socket")
    return host.removeprefix("unix://")


def software_image(image):
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", image):
        raise Problem("M1 requires a full local image ID")
    fmt = '{{json .RootFS.Layers}}'
    layers = json.loads(docker("image", "inspect", "--format", fmt, image))
    upstream = json.loads(docker("image", "inspect", "--format", fmt, BASE))
    labels = json.loads(docker("image", "inspect", "--format", "{{json .Config.Labels}}", image))
    if (layers[:len(upstream)] != upstream or len(layers) <= len(upstream)
            or labels.get("org.nexpoly.purpose") != PURPOSE or labels.get("org.nexpoly.template-version") != VERSION
            or labels.get("org.nexpoly.expected-base-image") != BASE):
        raise Problem("Image is not the pinned M1 development template")


def write_atomic(path, contents, mode):
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as target:
            target.write(contents)
            os.fchmod(target.fileno(), mode)
            target.flush()
            os.fsync(target.fileno())
        os.replace(tmp, path)
        directory = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(tmp).unlink(missing_ok=True)


class Registry:
    def __init__(self, root, locks=None):
        self.root = root
        self.file = root / "registry.json"
        self.data = json.loads(self.file.read_text()) if self.file.exists() else None
        self.locks = locks

    @property
    def unlocked(self):
        return self.locks is not None and self.locks.released

    def save(self):
        if self.unlocked:
            raise Problem("Registry changes require the lifecycle lock")
        write_atomic(self.file, json.dumps(self.data, sort_keys=True).encode() + b"\n", 0o600)

    def initialize(self, args):
        settings = dict(image=args.image, template_version=VERSION, max_active=args.max_active,
                        idle_seconds=args.idle_seconds)
        owner_file = getattr(args, "candidate_owners", None)
        member_file = getattr(args, "candidate_members", None)
        plan = getattr(args, "dev9001_plan", None)
        if (owner_file and plan) or bool(owner_file or plan) != bool(member_file):
            raise Problem("Deployment initialization requires both private identity files and a single profile")
        if plan:
            dev = pilot_module("dev9001_registry")
            profile = dev.read(plan)
            owners = dev.enrollment(profile, dev.read(member_file))
            if args.max_active != profile["max_active"] or len(os.fsencode(self.root)) + 1 + 32 + len("/transport/api") > 107:
                raise Problem("Use the planned 9001 active limit and a short private registry path")
            settings.update(dev9001=profile, candidate_owners=owners)
        elif owner_file:
            read_private = pilot_module("quota_nfs").private_content
            settings["candidate_owners"] = candidate_roster(json.loads(read_private(owner_file)),
                                                           json.loads(read_private(member_file)))
        count = len(settings.get("candidate_owners", {})) or 2
        interactive = getattr(args, "memory_profile", None) == "interactive"
        if interactive or count == 21:
            if not interactive or (count, args.max_active) != (21, 20):
                raise Problem("The interactive memory profile requires exactly 20 active slots and 21 registered owners")
            settings["memory_profile"] = "interactive"
        max_slots = 20 if interactive else min(10, count)
        if not 1 <= args.max_active <= max_slots or not 1 <= args.idle_seconds <= 86400:
            raise Problem(f"Expected 1–{max_slots} active instances and 1–86400 idle seconds")
        software_image(args.image)
        docker("image", "inspect", "--format", "{{.Id}}", PYTHON)
        if self.data:
            self.check_format()
            if (any(self.data.get(k) != v for k, v in settings.items())
                    or bool(owner_file or plan) != ("candidate_owners" in self.data)):
                raise Problem("Development registry already initialized with different settings")
        else:
            existing = {p.name for p in self.root.iterdir()} - {"supervisor.lock", "lifecycle.lock", WORKSPACE_LOCKS}
            if existing - FIXTURE_HASHES.keys():
                raise Problem("A new M1 registry requires a dedicated empty state directory")
            for name, expected in FIXTURE_HASHES.items():
                target = self.root / name
                if target.exists() and (target.is_symlink() or hashlib.sha256(target.read_bytes()).hexdigest() != expected):
                    raise Problem("State directory contains an unrelated template file")
                data = (FIXTURE / name).read_bytes()
                if hashlib.sha256(data).hexdigest() != expected:
                    raise Problem("Unexpected synthetic model template input")
                write_atomic(self.root / name, data, 0o444)
            capacity = TEN_CAPACITY if count == 11 and args.max_active == 10 else DEFAULT_CAPACITY
            if interactive:
                capacity = TWENTY_CAPACITY
            self.data = {**settings, "format": 6 if owner_file or plan else 1,
                         "deployment": profile["deployment"] if plan else uuid4().hex, "workspaces": {},
                         "capacity": capacity.copy()}
            if plan:
                self.check_format()
            self.save()
        if plan:
            return {"deployment": self.data["deployment"], "environment": DEV9001,
                    "registered": count, "max_active": args.max_active, "format": self.data["format"]}
        return {**{k: v for k, v in self.data.items() if k != "workspaces"}, "capacity": self.capacity()}

    def capacity(self):
        # Format-1 registries predate admission budgets. Apply the same defaults on first use.
        return validated_capacity(self.data.get("capacity", DEFAULT_CAPACITY))

    def backend_memory_mib(self):
        return INTERACTIVE_BACKEND_MEMORY_MIB if self.data.get("memory_profile") == "interactive" else BACKEND_MEMORY_MIB

    def capacity_station_slots(self):
        maximum = self.data.get("max_active")
        if maximum in (5, 10, 20) and len(self.data.get("candidate_owners", {})) == maximum + 1:
            return maximum
        return 0

    def readiness_seconds(self):
        if self.data and self.data.get("format") in (2, 3, 4, 5, 7):
            return validated_readiness(self.data.get("readiness_seconds", DEFAULT_READY_SECONDS))
        return DEFAULT_READY_SECONDS

    def set_capacity(self, workspace_memory_mib, host_memory_floor_mib, volume_free_floor_mib):
        self.bindings()
        limits = validated_capacity(dict(workspace_memory_mib=workspace_memory_mib,
                                         host_memory_floor_mib=host_memory_floor_mib,
                                         volume_free_floor_mib=volume_free_floor_mib))
        self.data["capacity"] = limits
        self.save()
        return {"deployment": self.data["deployment"], "capacity": limits}

    def quota_keys(self):
        owners = self.data.get("candidate_owners")
        if owners is None:
            return ["dev-m1/test-user-" + role for role in "ab"]
        env = DEV9001 if "dev9001" in self.data else DEPLOY_ENV
        return [env + "/" + owners[role]["user_id"] for role in sorted(owners)]

    def check_format(self, *, allow_unclaimed=False):
        if not self.data or self.data.get("format") not in (1, 2, 3, 4, 5, 6, 7):
            raise Problem("Initialize an M1 development registry first")
        owners = self.data.get("candidate_owners")
        dev = "dev9001" in self.data
        if not dev and os.getenv("NEXPOLY_DEV9001_RUNTIME", "0") != "0":
            raise Problem("The development runtime requires a dev-9001 registry")
        if dev:
            try:
                pilot_module("dev9001_registry").check_registry(self.data, self.root)
            except (ValueError, OSError, KeyError, TypeError) as error:
                raise Problem("Invalid dev-9001 storage registration") from error
        if "nfs_client_mode" in self.data and (
                self.data["nfs_client_mode"] != "per-account" or len(owners or {}) != 21 or self.data["format"] != 5):
            raise Problem("Invalid isolated NFS client configuration")
        if (self.data["format"] == 7) != ("direct_storage" in self.data):
            raise Problem("Direct storage pins require a direct candidate registry")
        if self.data["format"] == 7 and not dev and (self.capacity_station_slots() != 20 or not owners):
            raise Problem("Direct storage requires the isolated twenty-owner station")
        if "candidate_owners" in self.data:
            if not dev:
                validate_candidate_owners(owners)
            if self.data["format"] not in (4, 5, 6, 7):
                raise Problem("Invalid deployment identity registry")
        if "memory_profile" in self.data or self.data.get("max_active", 0) > 10 or len(owners or {}) == 21:
            if self.data.get("memory_profile") != "interactive" or self.capacity_station_slots() != 20:
                raise Problem("Invalid twenty-owner interactive memory profile")
        if self.data["format"] == 6 and (not owners or self.data["workspaces"] or "nfs_endpoints" in self.data):
            raise Problem("Unbound deployment registry requires registered owners and no attached workspaces")
        # Older supervisors must refuse quota registries. A missing pin must never select the Docker backend.
        if self.data["format"] in (2, 3, 4, 5, 7):
            ordered = self.quota_keys()
            expected = set(ordered)
            pins = self.data.get("quota_storage")
            if not isinstance(pins, dict) or set(pins) != expected or set(self.data["workspaces"]) != expected:
                raise Problem("Quota registry identity bindings are incomplete")
            if owners:
                media = self.data.get("host_media")
                if not isinstance(media, dict) or set(media) != expected:
                    raise Problem("Deployment registry requires all host storage pins")
                for role, key in zip(sorted(owners), ordered):
                    owner, binding, row = owners[role], pins[key], self.data["workspaces"][key]
                    if (any(binding[k] != owner[k] for k in ("environment", "user_id", "workspace", "uid"))
                            or row["uid"] != owner["uid"] or row["id"] != owner["workspace"]):
                        raise Problem("Deployment volume differs from its registered account")
            nfs = self.data.get("nfs_endpoints")
            if self.data["format"] in (3, 4, 5):
                if not isinstance(nfs, dict) or set(nfs) != expected or not all(nfs.values()):
                    raise Problem("NFS quota registry endpoint pins are incomplete")
                if self.data["format"] == 3 and not allow_unclaimed:
                    raise Problem("Legacy NFS registry requires exclusive registration; repeat register-quota-nfs while quiescent")
                if self.data["format"] in (4, 5):
                    module = pilot_module("quota_nfs")
                    phase = nfs[ordered[0]]["slot"][:3]
                    roles = sorted(owners) if owners else "ab"
                    if [nfs[key]["slot"] for key in ordered] != [phase + "-" + role for role in roles]:
                        raise Problem("NFS endpoint slots differ from the registered owners")
                    uuids = [pins[key]["filesystem_uuid"] for key in ordered]
                    if self.data.get("native_claim") != module.claim_record(phase, *module.ownership(self), *uuids):
                        raise Problem("NFS owner claim differs from this registry or its location")
            elif self.data["format"] == 7:
                direct = self.data["direct_storage"]
                if nfs is not None or not isinstance(direct, dict) or set(direct) != expected:
                    raise Problem("Direct storage requires distinct pins for all candidate accounts")
                module = pilot_module("quota_nfs")
                uuids = [pins[key]["filesystem_uuid"] for key in ordered]
                if self.data.get("native_claim") != module.claim_record("src", *module.ownership(self), *uuids):
                    raise Problem("Direct storage owner claim differs from this registry or its location")
            elif nfs is not None:
                raise Problem("Unexpected NFS endpoints in a local ext4 registry")
        elif "quota_storage" in self.data:
            raise Problem("Unexpected quota storage in a format-1 registry")

        if self.data["format"] == 5 or (self.data["format"] == 7 and "disk_watermark" in self.data):
            self.validate_watermark(self.data.get("disk_watermark"))
        elif "disk_watermark" in self.data:
            raise Problem("A disk watermark requires a guarded registry")

    def validate_watermark(self, policy):
        if ("dev9001" in self.data
                and policy != pilot_module("dev9001_registry").watermark(self.data["dev9001"])):
            raise Problem("9001 watermark differs from the pinned backing disk and limits")
        if (not isinstance(policy, dict) or set(policy) != {"filesystem_uuid", "low_bytes", "recover_bytes"}
                or self.data.get("native_claim", {}).get("phase") != "src"
                or not isinstance(policy["filesystem_uuid"], str) or str(UUID(policy["filesystem_uuid"])) != policy["filesystem_uuid"]
                or type(policy["low_bytes"]) is not int or type(policy["recover_bytes"]) is not int
                or not 0 < policy["low_bytes"] < policy["recover_bytes"]):
            raise Problem("Invalid global disk watermark policy")

    def pool_command(self, action, policy, *options):
        nfs = pilot_module("quota_nfs")
        endpoint = self.data["nfs_endpoints"][self.quota_keys()[0]]
        claim = self.data["native_claim"]
        raw = nfs.guest_client(endpoint).run(
            "python3", "-IB", "/opt/nexpoly/ops/openscience-per-user-dev/water_monitor.py", action,
            claim["deployment"], claim["registry_sha256"], policy["filesystem_uuid"],
            policy["low_bytes"], policy["recover_bytes"], *options, capture_output=True,
            timeout=120 if action == "configure" else 25,
        ).stdout
        row = json.loads(raw)
        if not isinstance(row, dict) or row.get("filesystem_uuid") != policy["filesystem_uuid"]:
            raise Problem("Unexpected global disk measurement")
        if action not in ("preflight", "alerts") and (
            row.get("configured") is not True or row.get("low_bytes") != policy["low_bytes"]
            or row.get("recover_bytes") != policy["recover_bytes"]
            or row.get("state") not in ("normal", "low", "unavailable")
            or row.get("write_allowed") is not (row["state"] == "normal")
        ):
            raise Problem("Invalid global disk guard observation")
        return row

    def configure_watermark(self, fs_uuid, low_mib, recover_mib, alert_socket=None):
        self.check_format()
        if self.data["format"] not in (4, 5, 7):
            raise Problem("Only the claimed native development quota volumes support the shared pool")
        policy = dict(filesystem_uuid=fs_uuid, low_bytes=low_mib * 1024**2, recover_bytes=recover_mib * 1024**2)
        self.validate_watermark(policy)
        candidate = bool(self.data.get("candidate_owners"))
        if not candidate and self.data.get("disk_watermark", policy) != policy:
            raise Problem("A different global disk policy is already configured")
        if not self.data.get("disk_watermark"):
            if self.resident_ids() or any(docker("ps", "-aq", "--filter", "volume=" + v["volume"])
                                          for v in self.data.get("nfs_endpoints", {}).values()):
                raise Problem("Recycle and detach all workspaces before first registering the shared pool")
        if candidate:
            return pilot_module("candidate_water").configure(self, policy, alert_socket)
        if self.data["format"] != 5:
            self.pool_command("preflight", policy)
            # Pin the required guard before enabling the guest. A failed setup is
            # closed to admissions and can only be retried with the same policy.
            self.data.update(format=5, disk_watermark=policy)
            self.save()
        options = ("--alert-socket", alert_socket) if alert_socket is not None else ()
        return self.pool_command("configure", policy, *options)

    def disk_watermark(self, action="sample", *, on_normal=None, since=None):
        self.check_format()
        policy = self.data.get("disk_watermark")
        if policy is None:
            if self.data.get("format") == 7:
                raise Problem("workspace_disk_monitor_unavailable")
            return {"configured": False, "write_allowed": True}
        try:
            if self.data.get("candidate_owners"):
                host = pilot_module("candidate_water")
                if since is not None:
                    return host.command(self, action, policy, on_normal=on_normal, since=since)
                return host.command(self, action, policy, on_normal=on_normal)
            return self.pool_command(action, policy)
        except (OSError, ValueError, TypeError, KeyError, Problem, subprocess.SubprocessError) as error:
            raise Problem("workspace_disk_monitor_unavailable") from error

    @_ensure_phase("disk")
    def check_disk_admission(self, *, start=False, on_normal=None, since=None):
        if start and self.data.get("format") not in (5, 7) and "disk_watermark" not in self.data:
            return
        try:
            options = {}
            if on_normal is not None:
                options["on_normal"] = on_normal
            if since is not None:
                options["since"] = since
            sample = self.disk_watermark(**options)
            if not sample["write_allowed"]:
                raise Problem("workspace_disk_low_watermark" if sample["state"] == "low" else "workspace_disk_monitor_unavailable")
            return sample
        except Problem as error:
            if start:
                raise CapacityRefusal("global_disk", str(error)) from error
            raise

    def bindings(self):
        self.check_format()
        return [self.workspace(*key.split("/", 1)) for key in self.data["workspaces"]]

    def set_image(self, image):
        self.bindings()
        software_image(image)
        if image != self.data["image"]:
            selector = "label=" + PREFIX + "deployment=" + self.data["deployment"]
            if docker("ps", "-aq", "--filter", selector):
                raise Problem("template_in_use: recycle the registered backend and fixture containers first")
            if "quota_storage" in self.data:
                pilot_module("quota_web_files").prepare(self.root, image)
            self.data["image"] = image
            self.save()
        return {"deployment": self.data["deployment"], "image": image, "template_version": VERSION}

    def register_quota_storage(self, bindings, readiness_seconds=None, *, manifest=None, phase=None):
        if self.data and "dev9001" in self.data:
            raise Problem("9001 requires its registered direct storage")
        if self.data and self.data.get("format") == 3 and manifest is not None:
            self.check_format(allow_unclaimed=True)
        else:
            self.bindings()
        seconds = self.readiness_seconds() if readiness_seconds is None else validated_readiness(readiness_seconds)
        keys = self.quota_keys()
        if not isinstance(bindings, list) or len(bindings) != len(keys):
            raise Problem("Quota bindings are required for every registered account")
        for binding in bindings:
            validate_quota_binding(binding, local=manifest is None)
        if any(len({b[key] for b in bindings}) != len(keys) for key in ("uid", "user_id", "workspace", "mount", "filesystem_uuid")):
            raise Problem("Quota bindings require distinct users, UIDs, workspaces, mounts and filesystem UUIDs")
        pins = {b["environment"] + "/" + b["user_id"]: b for b in bindings}
        if set(pins) != set(keys):
            raise Problem("Supplied volumes do not match the registered accounts")
        owners = self.data.get("candidate_owners")
        if owners:
            if manifest is None:
                raise Problem("The deployment candidate requires claimed NFS quota volumes")
            for role, key in zip(sorted(owners), keys):
                if (any(pins[key][k] != owners[role][k] for k in ("workspace", "uid"))
                        or pins[key]["mount"] != f"/mnt/openscience-m5-quota/{phase}-{role}"):
                    raise Problem("Supplied volume differs from its registered deployment owner or slot")
        nfs = pilot_module("quota_nfs") if manifest is not None else None
        endpoints = nfs.endpoints(manifest, phase, bindings) if nfs else None
        media = {key: nfs.candidate_medium(endpoints[key]) for key in keys} if owners else None
        if owners and self.data.get("host_media", media) != media:
            raise Problem("Deployment storage media changed since registration")
        if self.data["workspaces"] and (self.data.get("quota_storage") != pins or self.data.get("nfs_endpoints") != endpoints):
            raise Problem("Register quota storage on a fresh development registry")
        observed = {key: nfs.attest(endpoints[key], b, docker) if nfs else inspect_quota_volume(b) for key, b in pins.items()}
        claim = nfs.claim_pair(self, endpoints, pins, docker) if nfs else None
        pilot_module("quota_web_files").prepare(self.root, self.data["image"])
        first = "quota_storage" not in self.data
        if first:
            rows = {key: {**new_row(b["workspace"], b["uid"], b["generation"]), "initialized": True}
                    for key, b in pins.items()}
            self.data.update(format=4 if nfs else 2, quota_storage=pins, workspaces=rows)
            if nfs:
                self.data["nfs_endpoints"] = endpoints
            if media:
                self.data["host_media"] = media
        if first or self.readiness_seconds() != seconds or (claim and self.data.get("native_claim") != claim):
            if nfs:
                self.data.update(format=5 if "disk_watermark" in self.data else 4, native_claim=claim)
            self.data["readiness_seconds"] = seconds
            self.save()
        return {"deployment": self.data["deployment"], "storage_backend": NFS_BACKEND if nfs else QUOTA_BACKEND, "volumes": observed,
                "readiness_seconds": seconds, **({"native_claim": claim} if nfs else {})}

    def prepare_dev9001_assistant(self):
        self.check_format()
        assistant = pilot_module("dev9001_assistant")
        if not assistant.runtime_enabled():
            raise Problem("Enable the dedicated development runtime before assistant enrollment")
        with (self.root / "service.lock").open("a") as service:
            try:
                fcntl.flock(service, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise Problem("Stop the candidate supervisor before assistant enrollment") from error
            if self.resident_ids() or any(row["leases"] for row in self.data["workspaces"].values()):
                raise Problem("Assistant enrollment requires an empty station without leases")
            assistant.prepare(self, reader=pilot_module("dev9001_registry").read)
        return {"environment": DEV9001, "deployment": self.data["deployment"], "assistant": True}

    def register_direct(self, manifest, readiness_seconds=None, *, reattach=False):
        self.check_format()
        if self.data["format"] not in (5, 6, 7) or ("dev9001" not in self.data and self.capacity_station_slots() != 20):
            raise Problem("Direct registration requires the isolated twenty-owner capacity station")
        if reattach and self.data["format"] != 7:
            raise Problem("Direct reattachment requires an already registered direct candidate")
        seconds = self.readiness_seconds() if readiness_seconds is None else validated_readiness(readiness_seconds)
        with (self.root / "service.lock").open("a") as service:
            try:
                fcntl.flock(service, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise Problem("Stop the candidate supervisor before registering direct storage") from error
            if self.resident_ids() or any(row["leases"] for row in self.data["workspaces"].values()):
                raise Problem("Direct registration requires a drained candidate with no resident pairs or leases")
            nfs = pilot_module("quota_nfs")
            old_endpoints = self.data.get("nfs_endpoints", {})
            if old_endpoints and (any(docker("ps", "-aq", "--filter", "volume=" + ep["volume"])
                                      for ep in old_endpoints.values())
                                  or nfs.namespace_consumers(old_endpoints.values(), docker)):
                raise Problem("Detach NFS workspace consumers before registering direct storage")

            provider = pilot_module("quota_direct")
            pins, media, direct, claim = provider.register(self, manifest)
            if provider.has_consumers(direct.values(), docker):
                raise Problem("Detach direct workspace consumers before registering storage")
            if self.data["format"] == 7:
                if self.data["quota_storage"] != pins or self.data["host_media"] != media or self.data["native_claim"] != claim:
                    raise Problem("Direct storage differs from this registry's existing pins")
                if self.data["direct_storage"] != direct:
                    if not reattach:
                        raise Problem("Direct mount pins changed; verify cold reattachment before resuming")
                    provider.verify_reattachment(self.data["direct_storage"], direct, docker)
                    self.data["direct_storage"] = direct
                    # The next registration of the watermark must install and observe
                    # all replacement kernel gates before any ensure, attach or write.
                    self.data.pop("disk_watermark", None)
            else:
                pilot_module("quota_web_files").prepare(self.root, self.data["image"])
                if not self.data["workspaces"]:
                    self.data["workspaces"] = {
                        key: dict(new_row(pin["workspace"], pin["uid"], pin["generation"]), initialized=True)
                        for key, pin in pins.items()
                    }
                for key in ("nfs_endpoints", "nfs_client_mode", "disk_watermark"):
                    self.data.pop(key, None)
                self.data.update(format=7, quota_storage=pins, host_media=media, direct_storage=direct, native_claim=claim)
            self.data["readiness_seconds"] = seconds
            self.check_format()
            self.save()
        return {"deployment": self.data["deployment"], "storage_backend": DIRECT_BACKEND, "registered": len(pins),
                "readiness_seconds": seconds}

    def configure_nfs_clients(self, mode):
        self.check_format()
        if mode not in {"shared", "per-account"} or self.data["format"] != 5 or len(self.data.get("candidate_owners", {})) != 21:
            raise Problem("Separate NFS clients require the registered twenty-user candidate")
        nfs = pilot_module("quota_nfs")
        sessions = set()
        for key in self.quota_keys():
            workspace = self.workspace(*key.split("/", 1))
            endpoint = self.data["nfs_endpoints"][key]
            if (workspace.resource("backend") or workspace.resource("fixture")
                    or docker("ps", "-aq", "--filter", "volume=" + endpoint["volume"])):
                raise Problem("Quiesce all registered workspace containers before changing NFS clients")
            if mode == "per-account":
                source, _ = nfs.namespace_mount(endpoint, workspace.quota_binding)
                session = json.loads(nfs.private_content(source.parent / "client.json"))["nfs_session_id"]
                if session in sessions:
                    raise Problem("Multiple registered workspaces share an NFS session")
                sessions.add(session)
        if nfs.namespace_consumers(self.data["nfs_endpoints"].values(), docker):
            raise Problem("A workspace is still attached to a per-account NFS mount")
        if mode == "per-account":
            self.data["nfs_client_mode"] = mode
        else:
            self.data.pop("nfs_client_mode", None)
        self.save()
        return {"nfs_client_mode": mode, "registered": len(self.quota_keys())}

    def workspace(self, env, user, create=False):
        self.check_format()
        if env == DEV9001 and "dev9001" not in self.data:
            raise Problem("9001 requires an explicitly registered direct workspace")
        if "candidate_owners" in self.data:
            if self.data["format"] == 6 or env + "/" + user not in self.quota_keys():
                raise Problem("Deployment workspace requires its registered account and quota volume")
        elif not re.fullmatch(r"dev-[a-z0-9][a-z0-9-]{0,39}", env):
            raise Problem("Only explicitly named dev-* environments are supported")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@-]{0,127}", user):
            raise Problem("Expected a stable user identifier")
        key = env + "/" + user
        rows = self.data["workspaces"]
        if key not in rows:
            if not create or "quota_storage" in self.data:
                raise Problem("Workspace has no registered binding")
            used = {row["uid"] for row in rows.values()}
            uid = 210000 + secrets.randbelow(100000000)
            while uid in used:
                uid = 210000 + secrets.randbelow(100000000)
            rows[key] = new_row(uuid4().hex, uid)
            self.save()
        return Workspace(self, env, user, rows[key])

    def resident_roles(self):
        # Include stopped, paused and partial pairs, including residents missing from the registry.
        output = docker("ps", "-a", "--filter", "label=" + PREFIX + "deployment=" + self.data["deployment"],
                        "--format", '{{.Label "org.nexpoly.m1.role"}}|{{.Label "org.nexpoly.m1.workspace"}}')
        seen_roles = set()
        for line in output.splitlines():
            role, workspace = line.split("|")
            if role == "volume-check":  # Nonresident volume probes, capped at 96 MiB.
                continue
            if (role not in {"backend", "fixture"} or not re.fullmatch(r"[0-9a-f]{32}", workspace)
                    or (workspace, role) in seen_roles):
                raise ValueError("Ambiguous resident Docker container ownership")
            seen_roles.add((workspace, role))
        return seen_roles

    def resident_ids(self):
        return {workspace for workspace, _ in self.resident_roles()}

    def reconcile_residents(self, residents, candidate):
        """Reclaim other owners' residual pairs. Returns the residents still charged and
        how many of them were retained only because their storage could not be attested."""
        self.check_format()
        changed = False
        unattested = 0
        for key, row in self.data["workspaces"].items():
            try:
                if row["id"] == candidate or row["id"] not in residents:
                    continue
                binding = self.workspace(*key.split("/", 1))
                # Readiness holds the owner's probe lock while other owners can admit.
                with workspace_lock(self.root, binding.env, binding.user, kind="probe", blocking=False) as idle:
                    if idle:
                        changed = binding.reclaim() or changed
            except StorageUnattested:
                # Its owner backs off further reclaims; the refusal names the retained pair.
                unattested += 1
            except Exception:
                # A failed binding, inspect or removal leaves this resident charged.
                # The shared registry format and live resident census are checked separately.
                continue
        return (self.resident_ids() if changed else residents), unattested

    def check_capacity(self, free_mib, count, limits):
        if count > self.data["max_active"]:
            raise CapacityRefusal("instance_count", f"required={count}, limit={self.data['max_active']}")
        committed = count * (self.backend_memory_mib() + FIXTURE_MEMORY_MIB)
        budget = limits["workspace_memory_mib"]
        if committed > budget:
            raise CapacityRefusal("workspace_memory", f"required_mib={committed}, limit_mib={budget}")
        # Charge full limits, even for mostly idle workspaces that could still grow to their caps.
        available = host_available_mib()
        required = limits["host_memory_floor_mib"] + committed
        if available < required:
            raise CapacityRefusal("host_memory", f"available_mib={available}, required_mib={required}")
        available = free_mib()
        if isinstance(available, CandidateDisks):
            available.check(count, limits["volume_free_floor_mib"])
            return
        required = limits["volume_free_floor_mib"] + count * VOLUME_RESERVE_MIB
        if available < required:
            raise CapacityRefusal("volume_free", f"available_mib={available}, required_mib={required}")

    def admit(self, workspace):
        self.check_disk_admission(start=True)
        self.admit_capacity(workspace, workspace.volume_free_mib)

    def admit_capacity(self, workspace, free_mib):
        try:
            limits = self.capacity()
            if (os.environ.get(TEN_SPLIT_COLD) == "1" and self.capacity_station_slots() == 10
                    and limits == TEN_CAPACITY and self.data.get("format") == 5 and workspace.nfs
                    and workspace.env == DEPLOY_ENV):
                free_mib = partial(free_mib, ten_cold_disks=True)
            candidate = workspace.row["id"]
            residents = self.resident_ids()
            try:
                self.check_capacity(free_mib, len(residents | {candidate}), limits)
            except CapacityRefusal:
                remaining, unattested = self.reconcile_residents(residents, candidate)
                try:
                    if remaining == residents:
                        raise
                    self.check_capacity(free_mib, len(remaining | {candidate}), limits)
                except CapacityRefusal as final:
                    if not unattested:
                        raise
                    # Distinguish an unreachable owner volume from an active resident.
                    raise CapacityRefusal(final.reason, f"{final.detail}; retained_unattested={unattested}") from final
        except CapacityRefusal:
            raise
        except (Problem, OSError, ValueError, subprocess.SubprocessError) as error:
            raise CapacityRefusal("probe_unavailable", str(error)) from error


class Workspace:
    def __init__(self, registry, env, user, row):
        self.registry, self.env, self.user, self.row = registry, env, user, row
        self.deployment = registry.data["deployment"]
        self.base = f"nexpoly-m1-{self.deployment[:12]}-{row['id']}"
        self.volume = self.base + "-data"
        self.quota_binding = None
        self.nfs = None
        self.direct = None
        if "quota_storage" in registry.data:
            self.quota_binding = registry.data["quota_storage"].get(env + "/" + user)
            b = self.quota_binding
            if (not b or (b["environment"], b["user_id"], b["workspace"], b["uid"]) != (env, user, row["id"], row["uid"])
                    or not row["initialized"]):
                raise Problem("Registered quota storage and workspace identity differ")
            self.volume = "ext4:" + b["filesystem_uuid"]
            if registry.data["format"] == 7:
                self.direct = registry.data["direct_storage"][env + "/" + user]
                claim = registry.data["native_claim"]
                role = self.direct["role"]
                if (self.direct["registry_sha256"] != claim["registry_sha256"]
                        or self.direct["deployment"] != self.deployment
                        or claim["filesystem_uuids"].get(role) != b["filesystem_uuid"]
                        or registry.data["candidate_owners"][role]["user_id"] != user
                        or any(self.direct[field] != registry.data["host_media"][env + "/" + user][field]
                               for field in ("file", "device", "inode"))):
                    raise Problem("Direct workspace differs from its registered account and host medium")
                pilot_module("quota_direct").validate_endpoint(self.direct, b)
            if registry.data["format"] in (3, 4, 5):
                self.nfs = registry.data["nfs_endpoints"][env + "/" + user]
                if registry.data.get("nfs_client_mode") == "per-account":
                    self.nfs = {**self.nfs, "per_account": True}
                self.volume = self.nfs["volume"]
        self.backend, self.fixture = self.base + "-backend", self.base + "-fixture"
        self.uid = str(row["uid"])
        self.identity = self.uid + ":" + self.uid
        self.runtime = registry.root / row["id"]

    def labels(self, role):
        expected = {PREFIX + "deployment": self.deployment, PREFIX + "workspace": self.row["id"],
                    PREFIX + "environment": self.env, PREFIX + "uid": self.uid, PREFIX + "role": role}
        if role in ("fixture", "backend"):
            expected.update({PREFIX + "generation": str(self.row["generation"]), PREFIX + "resident": "yes",
                             PREFIX + "template": self.registry.data["template_version"]})
        return expected

    def label_flags(self, role):
        return [arg for name, value in self.labels(role).items() for arg in ["--label", name + "=" + value]]

    def resource(self, role):
        volume = role == "volume"
        if volume and self.quota_binding:
            self.quota_status()
            return self.volume
        kind = "volume" if volume else "container"
        name = {"volume": self.volume, "backend": self.backend, "fixture": self.fixture}[role]
        fmt = "{{json .Labels}}" if volume else '{{json .Config.Labels}}\n{{.Id}}\n{{.State.Status}}\n{{.Image}}'
        if role == "backend" and self.quota_binding:
            fmt += "\n{{.State.Pid}}"
        result = docker(kind, "inspect", "--format", fmt, name, missing=True)
        if result is None:
            return None
        fields = result.splitlines()
        labels = json.loads(fields[0]) or {}
        if volume:
            if any(labels.get(k) != v for k, v in self.labels(role).items()):
                raise Problem(f"Conflicting volume ownership or generation: {name}")
            driver = docker("volume", "inspect", "--format", "{{.Driver}} {{json .Options}}", name)
            if driver not in ("local null", "local {}"):
                raise Problem("Expected a private Docker local volume with default options")
            return name
        return self.verified_container(role, name, labels, fields[1], fields[2], fields[3],
                                       fields[4] if len(fields) > 4 else None)

    def verified_container(self, role, name, labels, container_id, state, image, pid):
        if any(labels.get(k) != v for k, v in self.labels(role).items()):
            raise Problem(f"Conflicting container ownership or generation: {name}")
        wanted = self.registry.data["image"] if role == "backend" else PYTHON
        if image != wanted:
            raise Problem("Unexpected workspace software image")
        result = {"id": container_id, "state": state}
        if role == "backend" and self.quota_binding and state == "running":
            result["pid"] = int(pid)
        return result

    def dev9001_twenty(self):
        return (self.env == DEV9001 and self.direct is not None and self.registry.data["format"] == 7
                and self.registry.capacity_station_slots() == 20)

    @_ensure_phase("inspect")
    def inspect_resident_pair(self, *, allow_absent=False):
        # One typed snapshot per named container. Avoid fetching or logging unrelated
        # inspect fields such as the application environment or health probe output.
        fields = {"name": "Name", "labels": "Config.Labels", "id": "Id", "state": "State.Status",
                  "image": "Image", "pid": "State.Pid", "started": "State.StartedAt", "mounts": "Mounts",
                  "network": "HostConfig.NetworkMode", "user": "Config.User", "ports": "HostConfig.PortBindings",
                  "cmd": "Config.Cmd"}
        parts = ['"' + key + '":{{json .' + attr + '}}' for key, attr in fields.items()]
        # Docker omits this key on the network companion, which has no healthcheck.
        parts.append('"health":{{json (index .Config "Healthcheck")}}')
        # Retain names for BUN_JSC_ checks. For the 9001 overlay report each
        # exact config match or a fixed invalid marker, never arbitrary values.
        name = '{{json (index (split . "=") 0)}}'
        if self.env == DEV9001:
            name = ('{{if eq (index (split . "=") 0) "OPENSCIENCE_CONFIG"}}'
                    '{{if eq . "OPENSCIENCE_CONFIG=/m3-code/config.json"}}'
                    '"OPENSCIENCE_CONFIG=/m3-code/config.json"{{else}}"OPENSCIENCE_CONFIG="{{end}}'
                    '{{else}}' + name + '{{end}}')
        parts.append('"env": [{{range .Config.Env}}' + name + ',{{end}}null]')
        fmt = "{" + ",".join(parts) + "}"
        output = docker("container", "inspect", "--format", fmt, self.backend, self.fixture,
                        timeout=5, missing=allow_absent)
        if allow_absent and output is None:
            return None
        rows = [json.loads(line) for line in output.splitlines()]
        if len(rows) != 2 or {row["name"] for row in rows} != {"/" + self.backend, "/" + self.fixture}:
            raise Problem("Resident inspection returned a different container pair")
        if allow_absent and any(row["state"] != "running" for row in rows):
            return None
        by_name = {row["name"]: row for row in rows}
        pair = []
        for role, name in (("backend", self.backend), ("fixture", self.fixture)):
            row = by_name["/" + name]
            if not row["started"] or not row["id"] or row["state"] != "running":
                raise Problem("Expected a running resident pair")
            row["env"] = [key for key in row["env"] if key is not None]
            pair.append(self.verified_container(role, name, row["labels"] or {}, row["id"], row["state"],
                                                row["image"], row["pid"]))
        if pair[0]["id"] == pair[1]["id"]:
            raise Problem("Expected distinct backend and fixture")
        if self.dev9001_twenty() and (_assistant_rehearsal() or (
                "dev9001_runtime_sha256" in self.registry.data and os.getenv("NEXPOLY_DEV9001_RUNTIME") == "1")):
            pid = by_name["/" + self.fixture]["pid"]
            if type(pid) is not int or pid <= 0:
                raise Problem("Missing resident relay process identity")
            pair[1]["relay_pid"] = pid
        starts = tuple(by_name["/" + name]["started"] for name in (self.backend, self.fixture))
        return pair[0], pair[1], starts, {row["id"]: row for row in rows}

    @property
    def secret_dir(self):
        return self.runtime / "secret"

    @property
    def control(self):
        return self.runtime / "control"

    @staticmethod
    def bind(path, destination):
        return f"type=bind,src={path},dst={destination},readonly"

    def data_mount(self, destination):
        if self.direct:
            return f"type=bind,src={self.direct['source']},dst={destination},bind-propagation=rprivate"
        if self.nfs and self.nfs.get("per_account"):
            source, _ = pilot_module("quota_nfs").namespace_mount(self.nfs, self.quota_binding)
            return f"type=bind,src={source},dst={destination},bind-propagation=rprivate"
        if self.quota_binding and not self.nfs:
            return f"type=bind,src={self.quota_binding['mount']}/workspace,dst={destination},bind-propagation=rprivate"
        return f"type=volume,src={self.volume},dst={destination},volume-nocopy"

    @_ensure_phase("quota")
    def quota_status(self):
        if self.direct:
            return pilot_module("quota_direct").attest(self.direct, self.quota_binding, docker,
                                                      owner=self.registry.data["native_claim"])
        if self.nfs:
            nfs = pilot_module("quota_nfs")
            return nfs.attest(self.nfs, self.quota_binding, docker, owner=self.registry.data["native_claim"])
        return inspect_quota_volume(self.quota_binding)

    @_ensure_phase("mount")
    def verify_live_quota_mount(self, backend):
        # Docker inspect retains the old source string even if a filesystem was replaced at that path.
        if backend and backend["state"] == "running":
            if self.nfs or self.direct:
                provider = pilot_module("quota_nfs" if self.nfs else "quota_direct")
                docker("exec", backend["id"], "python3", "-ISB", "-c", provider.CLIENT_CHECK,
                       *provider.client_args(self.nfs or self.direct, self.quota_binding, MOUNT))
                return
            live = Path("/proc") / str(backend["pid"]) / "root" / MOUNT.lstrip("/")
            if not live.samefile(Path(self.quota_binding["mount"]) / "workspace"):
                raise Problem("Resident workspace is attached to a different filesystem or payload directory")

    def helper(self, script, *args, initialize=False, anonymous=False):
        flags = ["--cap-add=CHOWN", "--cap-add=FOWNER", "--cap-add=DAC_OVERRIDE"] if initialize else ["--user", self.identity]
        if self.quota_binding and initialize:
            raise Problem("A registered quota workspace must already be initialized")
        mount = "type=volume,dst=/data,volume-nocopy" if anonymous else self.data_mount("/data")
        if not initialize:
            mount += ",readonly"
        return docker("run", "--rm", *RUNTIME, *self.label_flags("volume-check"), "--network", "none",
                      "--memory", "96m", "--cpus", "0.5", "--pids-limit", "32", *flags,
                      "--mount", mount, PYTHON, "python", "-Bc", script, *args)

    def volume_free_mib(self, *, ten_cold_disks=False):
        # Probe the actual named volume when present. For first admission sample an anonymous
        # volume on the same local driver before allocating the user's persistent volume.
        exists = self.resource("volume")
        if not exists and self.row["initialized"]:
            raise Problem("Persistent volume is missing; restore the registered volume before starting")
        # Dedicated ext4 filesystems already reserve private storage. Apply the deployment-wide
        # disk floor to the shared Docker driver, even when this user's quota is saturated.
        return self.driver_free_mib(anonymous=bool(self.quota_binding) or not exists, ten_cold_disks=ten_cold_disks)

    def driver_free_mib(self, *, anonymous=True, ten_cold_disks=False):
        receipt = os.environ.get("DEV9001_CHAIN_FREE_PROBE")
        admission = os.environ.get("NEXPOLY_DEV9001_ADMISSION_RECEIPT")
        if admission is not None:
            if (not anonymous or self.env != DEV9001 or not self.direct or not self.registry.locks
                    or not self.registry.locks.lifecycle_held):
                raise ValueError("Volume sampling requires locked 9001 direct admission")
            probe = pilot_module("dev9001_free_probe")
            probe.check_station(self.registry, assistant_root(self.registry))
            if admission == "unavailable":
                raise CapacityRefusal("volume_free", "9001 admission probe unavailable")
            value = probe.sample(docker, PYTHON, PREFIX, self.deployment, admission, self.identity, VOLUME_FREE_MIB)
        elif (receipt is not None and anonymous and self.env == DEV9001 and self.direct
                and self.registry.capacity_station_slots() == 20 and assistant_root(self.registry)):
            if (not re.fullmatch(r"/tmp/d9\.[a-z0-9_]{8}/edge/workspaces", str(self.registry.root))
                    or not self.registry.locks or not self.registry.locks.lifecycle_held):
                raise ValueError("The anonymous probe requires a locked disposable station")
            value = pilot_module("dev9001_free_probe").sample(
                docker, PYTHON, PREFIX, self.deployment, receipt, self.identity, VOLUME_FREE_MIB)
        else:
            value = self.helper(VOLUME_FREE_MIB, anonymous=anonymous)
        if not value.isascii() or not value.isdecimal():
            raise ValueError("Docker local volume probe returned invalid available MiB")
        if self.registry.data.get("candidate_owners"):
            media = self.registry.data["host_media"][self.env + "/" + self.user]
            media_free = pilot_module("quota_nfs").host_free_mib(media)
            if ten_cold_disks:
                devices = {pin["device"] for pin in self.registry.data["host_media"].values()}
                root = docker_data_root()
                reserve = ten_docker_reserve_mib(root, devices)
                root_fs = os.statvfs(root)
                docker_free = min(int(value), root_fs.f_bavail * root_fs.f_frsize // 1024**2)
                return CandidateDisks(docker_free, media_free, reserve)
            return min(int(value), media_free)
        return int(value)

    def verify_template_files(self):
        for filename, expected in FIXTURE_HASHES.items():
            path = self.registry.root / filename
            if path.is_symlink() or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
                raise Problem("Stored synthetic model template differs from its registered version")

    @_ensure_phase("mount")
    def verify_nfs_client(self):
        provider = pilot_module("quota_nfs" if self.nfs else "quota_direct")
        self.helper(provider.CLIENT_CHECK, *provider.client_args(self.nfs or self.direct, self.quota_binding, "/data"))

    def prepare_volume(self):
        if self.quota_binding:
            self.quota_status()
            if self.nfs or self.direct:
                self.verify_nfs_client()
            return
        if not self.resource("volume"):
            if self.row["initialized"]:
                raise Problem("Persistent volume is missing; restore the registered volume before starting")
            docker("volume", "create", *self.label_flags("volume"), self.volume)
            self.resource("volume")
        if not self.row["initialized"]:
            # A previous process can exit after finalizing the volume and before saving the registry.
            try:
                self.helper(CHECK_VOLUME, self.row["id"])
            except Problem:
                self.helper(INITIALIZE, self.uid, self.row["id"], initialize=True)
        self.helper(CHECK_VOLUME, self.row["id"])
        if not self.row["initialized"]:
            self.row["initialized"] = True
            self.registry.save()

    def transport_program(self):
        # A registry and its live containers may outlast a source checkout.
        path = self.registry.root / "m2-loopback-v1.py"
        if not path.exists() and not path.is_symlink():
            if self.registry.unlocked:
                raise Problem("Stored M2 loopback program disappeared during the workspace probe")
            source = M2_TRANSPORT.read_bytes()
            if hashlib.sha256(source).hexdigest() != M2_TRANSPORT_HASH:
                raise Problem("Unexpected M2 loopback program")
            write_atomic(path, source, 0o444)
        if path.is_symlink() or hashlib.sha256(path.read_bytes()).hexdigest() != M2_TRANSPORT_HASH:
            raise Problem("Stored M2 loopback program differs from its registered version")
        return path

    def m3_root(self):
        if self.env == DEV9001:
            return assistant_root(self.registry)
        root = os.environ.get("OPENSCIENCE_M3_OVERLAY")
        if not root or self.env + "/" + self.user not in self.registry.quota_keys():
            return None
        return Path(root)

    def m3_overlay(self):
        quota_files = (pilot_module("quota_web_files").mounts(self.registry.root, self.registry.data["image"])
                       if self.quota_binding else {})
        base = self.m3_root()
        if base is None:
            return quota_files, {}
        if self.env == DEV9001:
            assistant = pilot_module("dev9001_assistant")
            code = assistant.code_path(self.registry)
            peer = assistant.peer(base, self.row["id"])
        else:
            code, peer = base / "code", base / self.row["id"]
        # Already running November stacks used an overlay with no image marker.
        marker = code / "workspace-image"
        original = "sha256:91c29f44773ef3e82ba7cdbd1a457cc5c0d7065975d4918ae47e21a3e6332859"
        if marker.is_symlink():
            raise Problem("Unexpected scoped workspace image marker")
        scoped_image = marker.read_text().strip() if marker.exists() else original
        if scoped_image != self.registry.data["image"]:
            raise Problem("Scoped workspace overlay belongs to another image; restart the matching stack")
        backend_overlay = {
            "/m3-code": code,
            "/m3-peer": peer,
            "/app/backend/cli/src/session/prompt.ts": code / "prompt.ts",
            "/app/backend/cli/src/server/server.ts": code / "server.ts",
        }
        for target, name in [("session/llm.ts", "llm.ts"), ("provider/provider.ts", "provider.ts"),
                             ("session/processor.ts", "processor.ts"), ("session/summary.ts", "summary.ts"),
                             ("session/index.ts", "session-index.ts"),
                             ("storage/storage.ts", "storage.ts"), ("storage/records.ts", "records.ts"),
                             ("session/message-v2.ts", "message-v2.ts")]:
            if (code / name).is_file():
                backend_overlay["/app/backend/cli/src/" + target] = code / name
        bridge = code / "capability-form-bridge.mjs"
        if bridge.exists():
            backend_overlay["/app/backend/cli/src/server/capability-form-bridge.mjs"] = bridge
        if backend_overlay.keys() & quota_files.keys():
            raise Problem("The development overlays claim the same backend mount")
        backend_overlay.update(quota_files)
        return backend_overlay, {} if self.env == DEV9001 else {"/m3-model.py": code / "model.py"}

    def retire_generation(self, *, residual=False):
        """Retire this workspace's tool authorization, and only its own.

        The marker holds the hash of the token this registry issued. It is ours when it
        matches the token in this workspace's runtime directory or the digest recorded
        in its row when the token was issued (so a lost token does not hide it); then it
        is removed. Any other marker, such as another configuration's after this
        workspace was already removed, stays in place. If neither the token nor a
        recorded digest is left while residual containers with this manager's overlay
        remain (``residual``), the retirement cannot be confirmed and is refused before
        anything changes.
        """
        root = self.m3_root()
        if root is None:
            return
        marker = root / "generations" / self.user
        if marker.is_symlink():
            raise Problem("Unexpected tool authorization marker")
        try:
            if self.env == DEV9001:
                pilot_module("dev9001_assistant").checked(marker, stat.S_IFREG, 0o444)
            recorded = marker.read_bytes()
        except FileNotFoundError:
            recorded = None
        if recorded is not None:
            owned = []
            try:
                owned.append(hashlib.sha256((self.secret_dir / "token").read_bytes()).hexdigest().encode("ascii"))
            except FileNotFoundError:
                pass
            if isinstance(self.row.get("authorization_digest"), str):
                owned.append(self.row["authorization_digest"].encode("ascii"))
            if any(hmac.compare_digest(recorded, digest) for digest in owned):
                marker.unlink(missing_ok=True)
            elif self.env == DEV9001:
                raise Problem("Cannot replace another workspace generation's authorization")
            elif residual and not owned:
                raise Problem("Cannot confirm that this workspace's tool authorization is retired: its token is "
                              "missing and no digest was recorded; check the authorization marker first")
        self.authorization_retired = True

    def rotate_credential(self):
        self.retire_generation()
        token = secrets.token_hex(32).encode("ascii")
        digest = hashlib.sha256(token).hexdigest()
        root = self.m3_root()
        if root:
            # Record the digest before issuing it, so a lost runtime token cannot hide it.
            self.row["authorization_digest"] = digest
            self.registry.save()
        write_atomic(self.secret_dir / "token", token, 0o444)
        if root:
            write_atomic(root / "generations" / self.user, digest.encode("ascii"), 0o444)

    def backend_command(self):
        # File logging can spin on EDQUOT. Keep operational errors in Docker's bounded logs.
        log_flags = ["--print-logs", "--log-level", "ERROR"] if self.quota_binding else []
        return ["bun", "--conditions=browser", "/app/backend/cli/src/index.ts", *log_flags,
                "serve", "--hostname", "127.0.0.1", "--port", "4096", "--project-root",
                "/openscience/files/projects", "--general-workspace", "/openscience/files/general"]

    def overlay_flags(self, bindings):
        return [part for target, source in bindings.items()
                for part in ("--mount", self.bind(source, target))]

    def create_fixture(self, *, create_only=False):
        if self.env == DEV9001 and (base := self.m3_root()):
            pilot_module("dev9001_assistant").peer(base, self.row["id"], listening=True)
        self.runtime.mkdir(mode=0o700, exist_ok=True)
        for path in (self.secret_dir, self.control):
            path.mkdir(mode=0o755, exist_ok=True)
            path.chmod(0o755)
        self.rotate_credential()
        (self.control / "draining").unlink(missing_ok=True)
        secret = self.bind(self.secret_dir, TOKEN_DIR)
        transport = self.runtime / "transport"
        transport.mkdir(exist_ok=True)
        transport.chmod(0o733)  # Only accessible through the deployment owner's private runtime directory.
        backend_overlay, fixture_overlay = self.m3_overlay()

        command = ["python", "-B", "/m3-model.py" if fixture_overlay else "/m2-loopback.py"]
        model = ["--mount", self.bind(self.registry.root / "fixture.py", "/fixture.py")]
        if self.env == DEV9001:
            command, model = DEV9001_RELAY, []
        action = ("create",) if create_only else ("run", "-d")
        fixture_id = docker(*action, *RUNTIME, *self.label_flags("fixture"), "--name", self.fixture,
                            "--network", "none", "--user", "65534:65534", "--memory", f"{FIXTURE_MEMORY_MIB}m",
                            "--memory-swap", f"{FIXTURE_MEMORY_MIB}m",
                            "--cpus", "0.5", "--pids-limit", "32", "--mount", secret, *model, "--mount",
                            self.bind(self.transport_program(), "/m2-loopback.py"), "--mount",
                            f"type=bind,src={transport},dst=/m2-transport", *self.overlay_flags(fixture_overlay), PYTHON, *command)
        model_overlay = "/m3-code" in backend_overlay if self.env == DEV9001 else bool(fixture_overlay)
        return fixture_id, backend_overlay, model_overlay

    def config_file(self, overlay):
        if self.env == DEV9001 and "/m3-code" in overlay:
            return overlay["/m3-code"] / "config.json"
        return self.registry.root / "config.json"

    def create_backend(self, fixture_id, backend_overlay, model_overlay):
        memory = f"{self.registry.backend_memory_mib()}m"
        settings = dict(ENV)
        if model_overlay:
            settings["OPENSCIENCE_CONFIG"] = "/m3-code/config.json"
        env = [arg for key, value in settings.items() for arg in ("--env", key + "=" + value)]
        health = []
        if self.quota_binding:
            # Docker records healthcheck argv and output. Only the probe process reads the rotating secret.
            health = ["--health-cmd", QUOTA_HEALTH_CMD,
                      "--health-interval", "30s", "--health-timeout", "10s", "--health-retries", "3",
                      "--health-start-period", f"{self.registry.readiness_seconds()}s"]
        return docker("run", "-d", *RUNTIME, *self.label_flags("backend"), "--name", self.backend, "--network",
                      "container:" + fixture_id, "--user", self.identity, *health, "--memory", memory,
                      "--memory-swap", memory,
                      "--cpus", "1", "--pids-limit", "256", "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m,mode=1777",
                      "--mount", self.data_mount(MOUNT),
                      "--mount", self.bind(self.secret_dir, TOKEN_DIR), "--mount", self.bind(self.control, CONTROL),
                      "--mount", self.bind(self.config_file(backend_overlay), "/m1-config.json"), *self.overlay_flags(backend_overlay), *env,
                      self.registry.data["image"], *self.backend_command())

    def create_pair(self):
        return self.create_backend(*self.create_fixture())

    def verify_pair(self, backend, fixture, *, require_current=True):
        self.verify_pair_layout(backend, fixture, require_current=require_current)
        if self.quota_binding:
            self.verify_live_quota_mount(backend)

    @_ensure_phase("layout")
    def verify_pair_layout(self, backend, fixture, *, require_current=True, inspected=None):
        def info(container):
            verify_runtime = self.quota_binding and container is backend and require_current
            verify_relay = self.env == DEV9001 and container is fixture
            if inspected is not None:
                row = inspected[container["id"]]
                mounts, network, user, ports = row["mounts"], row["network"], row["user"], row["ports"]
                cmd, env, health = row["cmd"], row["env"], row["health"]
            else:
                fmt = "{{json .Mounts}}\n{{.HostConfig.NetworkMode}}\n{{.Config.User}}\n{{json .HostConfig.PortBindings}}"
                if verify_runtime or verify_relay:
                    fmt += "\n{{json .Config.Cmd}}\n{{json .Config.Env}}\n{{json .Config.Healthcheck}}"
                output = docker("container", "inspect", "--format", fmt, container["id"])
                raw_mounts, network, user, raw_ports, *extra = output.splitlines()
                mounts, ports = json.loads(raw_mounts), json.loads(raw_ports)
                if verify_runtime or verify_relay:
                    cmd, env, health = map(json.loads, extra)
            if verify_relay and cmd != DEV9001_RELAY:
                raise Problem("Expected the dedicated 9001 relay without a synthetic model")
            if verify_runtime and self.env == DEV9001 and self.m3_root():
                if [item for item in env if item.startswith("OPENSCIENCE_CONFIG=")] != [
                        "OPENSCIENCE_CONFIG=/m3-code/config.json"]:
                    raise Problem("The 9001 assistant must use its private model configuration")
            if verify_runtime and (cmd != self.backend_command() or any(item.startswith("BUN_JSC_") for item in env)
                                   or not health or health.get("Test") != ["CMD-SHELL", QUOTA_HEALTH_CMD]):
                raise Problem("Quota backend runtime settings changed; recycle this workspace and ensure it again")
            return {m["Destination"]: m for m in mounts}, network, user, ports
        mounts, net, user, ports = info(backend)
        fm, fnet, fuser, fports = info(fixture)
        if (net != "container:" + fixture["id"] or fnet != "none" or user != self.identity
                or fuser != "65534:65534" or ports or fports):
            raise Problem("Workspace network namespace, user or port bindings differ from the M1 template")
        backend_overlay, fixture_overlay = self.m3_overlay()
        fixture_template = {TOKEN_DIR, "/fixture.py", "/m2-loopback.py", "/m2-transport", *fixture_overlay}
        allowed = ({TOKEN_DIR, "/fixture.py"}, fixture_template)
        if self.env == DEV9001:
            allowed = ({TOKEN_DIR, "/m2-loopback.py", "/m2-transport"},)
        if (set(mounts) != {MOUNT, TOKEN_DIR, CONTROL, "/m1-config.json", *backend_overlay}
                or set(fm) not in allowed
                or not mounts[MOUNT]["RW"]):
            raise Problem("Workspace private mounts differ from the M1 template")
        data = mounts[MOUNT]
        if self.quota_binding and (not self.nfs or self.nfs.get("per_account")):
            source = (pilot_module("quota_nfs").namespace_mount(self.nfs, self.quota_binding)[0] if self.nfs
                      else self.direct["source"] if self.direct else Path(self.quota_binding["mount"]) / "workspace")
            if (data.get("Type"), data.get("Source"), data.get("Propagation")) != ("bind", str(source), "rprivate"):
                raise Problem("Backend data mount differs from the registered ext4 volume")
        elif data.get("Type") != "volume" or data.get("Name") != self.volume:
            raise Problem("Workspace data volume differs from the M1 template")
        bindings = [(mounts[TOKEN_DIR], self.secret_dir), (mounts[CONTROL], self.control),
                    (mounts["/m1-config.json"], self.config_file(backend_overlay)),
                    (fm[TOKEN_DIR], self.secret_dir)]
        if "/fixture.py" in fm:
            bindings.append((fm["/fixture.py"], self.registry.root / "fixture.py"))
        bindings.extend((mounts[dst], src) for dst, src in backend_overlay.items())
        bindings.extend((fm[dst], src) for dst, src in fixture_overlay.items())
        if "/m2-transport" in fm:
            channel = fm["/m2-transport"]
            if channel["Type"] != "bind" or not channel["RW"] or channel["Source"] != str(self.runtime / "transport"):
                raise Problem("Unexpected workspace Unix transport mount")
            bindings.append((fm["/m2-loopback.py"], self.transport_program()))
        if any(m["Type"] != "bind" or m["RW"] or m["Source"] != str(path) for m, path in bindings):
            raise Problem("Unexpected private template or secret binding")

    def _credential(self):
        token = self.secret_dir / "token"
        if token.is_symlink() or not token.is_file():
            raise Problem("Missing private 9001 workspace credential")
        raw = token.read_bytes()
        if not re.fullmatch(rb"[0-9a-f]{64}", raw):
            raise Problem("Invalid private 9001 workspace credential")
        digest = hashlib.sha256(raw).hexdigest()
        if base := self.m3_root():
            pilot_module("dev9001_assistant").verify_grant(base, self.user, self.row, digest)
        return raw, digest

    def _relay_ready(self, pid):
        """Probe the same loopback endpoints via the verified running companion."""
        import http.client
        import socket
        import struct

        # Only a resident pair carries the PID from the fresh Docker snapshot.
        # The caller has verified the pinned command, mounts, shared network
        # namespace and live quota. Authenticate each Unix peer before sending
        # anything. Never let http.client reconnect to a host TCP port.
        raw, _ = self._credential()
        for path, key in (("/global/health", "healthy"), ("/project/current", "id")):
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stream:
                stream.settimeout(2)
                try:
                    stream.connect(str(self.runtime / "transport/api"))
                except OSError:
                    return False
                peer = stream.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
                if struct.unpack("3i", peer) != (pid, 65534, 65534):
                    raise Problem("Unexpected 9001 workspace relay identity")
                conn = http.client.HTTPConnection("127.0.0.1", 4096, timeout=2)
                conn.auto_open = False
                conn.sock = stream
                try:
                    conn.request("GET", path, headers={"Authorization": b"Bearer " + raw, "Connection": "close"})
                    with conn.getresponse() as response:
                        if response.status in (401, 403):
                            raise Problem("Private 9001 workspace readiness denied")
                        if response.status != 200:
                            return False
                        payload = response.read(1024 * 1024 + 1)
                        if len(payload) > 1024 * 1024 or response.length:
                            return False
                        data = json.loads(payload)
                        if not isinstance(data, dict) or not data.get(key):
                            return False
                except (OSError, http.client.HTTPException, ValueError):
                    return False
                finally:
                    conn.close()
        return True

    @_ensure_phase("ready")
    def ready(self, fixture, backend):
        seconds = self.registry.readiness_seconds()
        # A slow or unavailable relay must still pass the original bounded
        # fixture probe. An identity conflict fails without a fallback.
        if "relay_pid" in fixture and self._relay_ready(fixture["relay_pid"]):
            return
        try:
            docker("exec", fixture["id"], "python", "-Bc", READY, str(seconds),
                   timeout=seconds + (15 if self.quota_binding else 5))
        except (Problem, subprocess.TimeoutExpired) as error:
            if not self.quota_binding:
                raise
            # Report only Docker's typed state and recognized error categories. Raw OpenScience
            # logs can contain prompts, filenames and credentials.
            details = {"generation": self.row["generation"], "readiness_seconds": seconds}
            probe = re.search(r"workspace readiness timed out: (/(?:global/health|project/current)) "
                              r"(HTTP [0-9]{3}|URLError|TimeoutError|ValueError|JSONDecodeError)\b", str(error))
            if probe:
                details.update(probe_path=probe[1], probe_result=probe[2])
            elif isinstance(error, subprocess.TimeoutExpired):
                details["probe_result"] = "docker_exec_timeout"
            try:
                state = json.loads(docker("container", "inspect", "--format", "{{json .State}}", backend["id"], timeout=10))
                if state["Status"] in ("running", "exited", "dead", "created", "paused", "restarting"):
                    details["backend_state"] = state["Status"]
                details.update(exit_code=int(state["ExitCode"]), oom_killed=bool(state["OOMKilled"]))
                logs = subprocess.run(["docker", "logs", "--tail", "30", backend["id"]], capture_output=True, timeout=10)
                signals = (b"SIGILL", b"Illegal instruction", b"SIGSEGV", b"SyntaxError", b"Cannot find module",
                           b"EROFS", b"EACCES", b"EDQUOT", b"ENOSPC", b"ENOENT", b"out of memory")
                details["backend_log_signals"] = [s.decode() for s in signals if s in logs.stdout or s in logs.stderr]
            except (Problem, OSError, ValueError, KeyError, subprocess.SubprocessError):
                details["diagnostics_incomplete"] = True
            self.row["last_readiness_failure"] = details
            if not self.registry.unlocked:
                self.registry.save()
            raise Problem("Workspace readiness failed: " + json.dumps(details, sort_keys=True)) from error

    def container_state(self, backend, fixture=None):
        state = "fixture_only" if fixture else "recycled"
        return dict(deployment=self.deployment, environment=self.env, user_id=self.user, workspace=self.row["id"],
                    uid=self.row["uid"], gid=self.row["uid"], volume=self.volume, container=self.backend,
                    fixture=self.fixture, generation=self.row["generation"], template_version=VERSION,
                    state=backend["state"] if backend else state, container_id=backend["id"] if backend else None)

    def state(self, reason=None):
        with _ensure_phase("readback"):
            backend = self.resource("backend")
            result = self.container_state(backend)
        if self.quota_binding:
            result.update(storage_backend=NFS_BACKEND if self.nfs else DIRECT_BACKEND if self.direct else QUOTA_BACKEND,
                          quota=self.quota_status())
            self.verify_live_quota_mount(backend)
        if self.env == DEV9001 and result["state"] == "running":
            # Inside the owner's lifecycle lock, bind the handoff to exactly this
            # credential, including restarts that rotate it without a new pair.
            with _ensure_phase("grant"):
                result["token_sha256"] = self._credential()[1]
        if reason:
            result["reason"] = reason
        return result

    def remove_pair(self, *, only_stopped_backend=False):
        backend, fixture = self.resource("backend"), self.resource("fixture")
        if only_stopped_backend:
            stopped = {"created", "exited", "dead"}
            if ((backend and backend["state"] not in stopped)
                    or (fixture and fixture["state"] not in stopped | {"running"})):
                return False
            if not backend and not fixture:
                return True
        residual = self.check_overlay_source(backend, fixture)
        self.retire_generation(residual=residual)
        for item in (backend, fixture):
            if item:
                if item["state"] == "running":
                    docker("stop", "--time", "10", item["id"])
                docker("rm", item["id"])
        if self.runtime.exists():
            shutil.rmtree(self.runtime)
        return True

    def ensure(self, *, unlocked_readiness=False):
        if self.env == DEV9001 and (base := self.m3_root()):
            if ("dev9001_runtime_sha256" in self.registry.data and
                    self.user == self.registry.data["candidate_owners"]["u"]["user_id"]):
                raise Problem("The control workspace cannot be started")
            pilot_module("dev9001_assistant").peer(base, self.row["id"], listening=True)
        if unlocked_readiness and not (self.registry.locks and self.registry.locks.lifecycle_held):
            raise Problem("An unlocked readiness probe requires the lifecycle lock")
        self.verify_template_files()
        if unlocked_readiness and self.dev9001_twenty() and self.row["generation"] > 0:
            # Docker inspect is read-only. Protect this owner from reclaim and
            # keep its command lock, without serializing all 20 Docker clients.
            # Refresh the registry even on a miss: another owner's admission
            # may have changed it while the lifecycle lock was released.
            with self.owner_probe():
                snapshot = self.inspect_resident_pair(allow_absent=True)
            return self.reload_generation()._ensure_pair(snapshot, unlocked_readiness)
        return self._ensure_pair(None, unlocked_readiness)

    def _ensure_pair(self, snapshot, unlocked_readiness):
        if snapshot is None:
            # A missing or stopped companion needs the ordinary per-role
            # inspection and recovery path. Never infer both roles are absent.
            backend, fixture = self.resource("backend"), self.resource("fixture")
            inspected = None
        else:
            backend, fixture, _, inspected = snapshot
        abandoned = self.pending_removal(backend, fixture)
        if backend and fixture and backend["state"] == fixture["state"] == "running" and not abandoned:
            self.verify_pair_layout(backend, fixture, inspected=inspected)

            def attest():
                if self.direct:
                    self.registry.check_disk_admission(start=True)
                if self.quota_binding:
                    self.verify_live_quota_mount(backend)
                if not self.resource("volume") or not self.row["initialized"]:
                    raise Problem("Active workspace storage is inconsistent with its registry")
                (self.control / "draining").unlink(missing_ok=True)

            # Layout verification can restore the shared loopback program. Only the live
            # kernel mount and volume attestation run outside the lifecycle lock, in the
            # readiness probe's window, so this owner queues for the lock only once more.
            outside = unlocked_readiness and (self.nfs or self.direct)
            if not outside:
                attest()
            if unlocked_readiness:
                current, failure, note = self.probe_unlocked(fixture, backend, prepare=attest if outside else None)
                if failure is not None:
                    current.record_probe_failure(failure, note)
                return current.ensured_state()
            self.ready(fixture, backend)
            return self.state()
        if self.row["retry_after"] > time.time():
            # A failed start can coincide with low water. Let the login enter
            # cold cleanup immediately while retaining the normal start backoff.
            self.registry.check_disk_admission(start=True)
            raise Problem("Workspace start backoff is active; retry shortly")
        if any(item and item["state"] not in KNOWN_STATES for item in (backend, fixture)):
            raise Problem("Workspace process state is unknown; retain its reservation")
        if abandoned:
            # A pair whose removal did not finish, even partly removed: remove it and rebuild.
            self.remove_abandoned(abandoned, backend, raise_error=True)
            backend = fixture = None
        if unlocked_readiness and (self.nfs or self.direct) and not backend and not fixture:
            return self.start_cold_nfs()
        self.registry.admit(self)
        if backend and backend["state"] == "running":
            if not fixture or fixture["state"] not in ("dead", "exited"):
                raise Problem("Workspace network companion state is unknown; retain the active backend")
            self.verify_pair(backend, fixture, require_current=False)
            result = self.drain("recycle")
            if result["state"] != "recycled":
                raise Problem("Workspace companion recovery deferred: " + result.get("reason", "activity_unknown"))
            backend = fixture = None
        if backend or fixture:
            self.remove_pair()
        self.prepare_volume()
        return self.start_pair(unlocked_readiness)

    def start_cold_nfs(self):
        # No resident to reserve or reclaim yet. The owner and configuration locks
        # protect these read-only checks. No stale registry may be saved on relock.
        locks = self.registry.locks
        parallel_start = self.registry.capacity_station_slots() and "disk_watermark" in self.registry.data
        since = pilot_module("candidate_water").confirmation_origin(self.registry.root) if parallel_start else None
        with locks.lifecycle_released():
            try:
                self.quota_status()
                if parallel_start:
                    # Read the owner's marker on a read-only mount concurrently
                    # with other owners. Creating a resident still requires admission.
                    self.verify_nfs_client()
            except (Problem, OSError, ValueError, subprocess.SubprocessError) as error:
                # A low disk must still direct a cold login to file cleanup.
                self.registry.check_disk_admission(start=True)
                raise CapacityRefusal("probe_unavailable", str(error)) from error
            # The water monitor serializes the live disk and kernel gate checks.
            # Let other owners create their admitted pair while this check runs.
            if parallel_start:
                # Wait for the guest outside lifecycle. The monitor hands off each
                # positive decision by acquiring lifecycle nonblocking while it
                # still protects that decision. Never wait for either lock while
                # holding the other; after a lost race wait for progress, then
                # obtain a new decision using the same cold request's origin.
                while not locks.lifecycle_held:
                    self.registry.check_disk_admission(start=True, since=since, on_normal=locks.try_reacquire)
                    if not locks.lifecycle_held:
                        locks.wait_for_turn()
            elif self.registry.data.get("candidate_owners") and self.registry.data.get("disk_watermark"):
                self.registry.check_disk_admission(start=True, on_normal=locks.try_reacquire)
            acquired = locks.lifecycle_held
        current = self.reload_generation()
        if not acquired:
            # We had to queue after sampling. Take a new disk decision under
            # the lifecycle lock before charging or touching the user's volume.
            current.registry.check_disk_admission(start=True)
        # Charge live residents and measure both shared disks under the same
        # lock that creates the new resident. No slot was claimed during I/O.
        current.registry.admit_capacity(current, current.driver_free_mib)
        if not parallel_start:
            current.verify_nfs_client()
        return current.start_pair(True, reserve_with_fixture=parallel_start)

    def start_pair(self, unlocked_readiness, *, reserve_with_fixture=False):
        if "failed_generation" not in self.row:
            # A failure recorded before per-generation tracking belongs to the current generation.
            self.row["failed_generation"] = self.row["generation"] if self.row["failed_starts"] else None
        self.row["generation"] += 1
        # create_pair writes a tool authorization exactly when the M3 overlay is configured.
        self.row["authorized_generation"] = self.row["generation"] if self.m3_root() else None
        self.row["last_activity"] = time.time()
        self.row["leases"] = []
        self.registry.save()
        created = {}
        launch = None
        try:
            if reserve_with_fixture:
                # The census (docker ps -a) charges even a created companion
                # at the full pair budget. Keep creation and identity validation
                # under lifecycle, then start this exact ID under the owner probe.
                deferred = unlocked_readiness and self.dev9001_twenty()
                fixture_id, overlay, model = (self.create_fixture(create_only=True) if deferred
                                               else self.create_fixture())
                created["fixture"] = {"id": fixture_id}
                fixture = self.resource("fixture")
                expected = "created" if deferred else "running"
                if not fixture or fixture["id"] != fixture_id or fixture["state"] != expected:
                    raise Problem("The admitted workspace companion could not be verified")
                created["fixture"] = fixture
                backend = None

                def launch():
                    if deferred:
                        docker("start", fixture_id)
                        running = self.resource("fixture")
                        if not running or running["id"] != fixture_id or running["state"] != "running":
                            raise Problem("The reserved workspace companion did not start as expected")
                        fixture.update(running)
                    identifier = self.create_backend(fixture_id, overlay, model)
                    created["backend"] = {"id": identifier}
                    backend = self.resource("backend")
                    if not backend or backend["id"] != identifier:
                        raise Problem("The newly created workspace backend could not be verified")
                    self.verify_pair(backend, fixture)
                    return backend
            else:
                self.create_pair()
                backend, fixture = self.resource("backend"), self.resource("fixture")
                self.verify_pair(backend, fixture)
                created = {"backend": backend, "fixture": fixture}
            if not unlocked_readiness:
                self.ready(fixture, backend)
        except Exception as error:
            self.fail_start(error, created=created)
        if unlocked_readiness:
            try:
                current, failure, note = self.probe_unlocked(fixture, backend, launch=launch)
            except Exception as error:
                # The registry could not be re-read: keep the stale copy unsaved, but
                # still remove the pair this start created.
                self.fail_start(error, created=created, record=False)
            if failure is not None:
                current.fail_start(failure, note=note, created=created)
            current.start_succeeded()
            return current.ensured_state()
        self.start_succeeded()
        return self.state()

    @contextmanager
    def owner_probe(self, *, reacquire=True):
        """Let other owners use lifecycle while keeping this pair protected from reclaim."""
        with workspace_lock(self.registry.root, self.env, self.user, kind="probe"):
            with self.registry.locks.lifecycle_released(reacquire=reacquire):
                yield

    def ensured_state(self, reason=None):
        args = (reason,) if reason else ()
        if not (self.nfs or self.direct) or not (self.registry.locks and self.registry.locks.lifecycle_held):
            return self.state(*args)
        # The live backend and hard quota are freshly verified even after a slow
        # probe. Protect this owner from cross-owner reclaim during the readback.
        # The readback ends the command and saves nothing, so do not queue for the
        # lifecycle lock again behind other owners' admissions or reaps.
        with self.owner_probe(reacquire=False):
            return self.state(*args)

    @_ensure_phase("reload")
    def reload_generation(self):
        current = Registry(self.registry.root, self.registry.locks).workspace(self.env, self.user)
        if (current.row["id"], current.row["generation"]) != (self.row["id"], self.row["generation"]):
            raise Problem("Workspace registration changed during its probe")
        return current

    def reclaim(self):
        """Remove this owner's reclaimable pair for another owner's admission.

        A live instance is retained without inspecting its companion. Returns whether
        a pair was removed.
        """
        backend = self.resource("backend")
        if backend and backend["state"] not in KNOWN_STATES:
            return False
        pending = None
        if backend and backend["state"] == "running":
            pending = self.pending_removal(backend)
            if not pending:
                return False
        return self.reclaim_resident(backend, self.resource("fixture"), pending)

    def reclaimable(self, backend, fixture):
        return bool((backend or fixture) and self.row["retry_after"] <= time.time()
                    and all(not item or item["state"] in KNOWN_STATES for item in (backend, fixture)))

    def attest_for_reclaim(self, *, unlocked=False):
        """Attest this owner's storage before its residual pair is removed.

        On failure this owner's reclaims back off and StorageUnattested is raised; the pair
        stays charged. With ``unlocked`` the attestation runs under the probe lock without
        the lifecycle lock, and the workspace re-read under the reacquired lock is returned.
        """
        try:
            with self.owner_probe() if unlocked else nullcontext():
                self.quota_status()
        except Exception as error:
            try:
                current = self.reload_generation() if unlocked else self
                current.back_off(failed_start=False)
                current.registry.save()
            except Exception as record:
                raise StorageUnattested(f"{error}; recording the deferred removal also failed: {record}") from error
            raise StorageUnattested(str(error)) from error
        return self.reload_generation() if unlocked else self

    def reap_resident(self, backend, fixture):
        """Idle sweep removal of a stopped or partial pair.

        An NFS attestation can wait for an unreachable guest, so it holds up only this
        owner: it runs without the lifecycle lock, and the pair is re-read and removed under
        the reacquired lock. A failed attestation backs off the following sweeps. The
        final readback also ends the command without the lifecycle lock.
        """
        current = self
        if self.quota_binding:
            unlocked = bool((self.nfs or self.direct) and self.registry.locks and self.registry.locks.lifecycle_held)
            current = self.attest_for_reclaim(unlocked=unlocked)
            if current is not self:
                backend, fixture = current.resource("backend"), current.resource("fixture")
        if not current.reclaim_resident(backend, fixture, attested=True):
            return current.ensured_state("reap_deferred")
        return current.ensured_state()

    def reclaim_resident(self, backend, fixture, pending=None, *, attested=False):
        """Reclaim a residual pair under the lifecycle lock for a sweep or admission.

        Its owner's storage is attested first unless the caller already did.
        """
        if not self.reclaimable(backend, fixture):
            return False
        pending = pending or self.pending_removal(backend, fixture)
        if self.quota_binding and not attested:
            self.attest_for_reclaim()
        if pending:
            stopped = not backend or backend["state"] != "running"
            return self.remove_abandoned(pending, backend, only_stopped_backend=stopped)
        return self.remove_pair(only_stopped_backend=True)

    def removal_pending(self, backend, fixture=None):
        return self.pending_removal(backend, fixture) is not None

    def pending_removal(self, backend, fixture=None):
        """Why a remaining container must be removed rather than reused, or None.

        Any remaining container counts, including a stopped backend or a lone companion
        left by an interrupted removal. "failed_start": the resident generation has a
        recorded failed start (success or a restart clears it), so it never served
        anyone. "interrupted_removal": removal retires the tool authorization first, and
        a pair created with one but now without it may have served its owner, so it is
        removed only once idle. Pairs created without the M3 overlay are not affected.
        """
        if not (backend or fixture):
            return None
        generation = self.row["generation"]
        # Rows written by the deployed manager before per-generation tracking only count
        # failed starts; a recorded failure is attributed to the current generation.
        failed = self.row.get("failed_generation", generation if self.row["failed_starts"] else None)
        if failed == generation:
            # Such rows do not say whether this generation became ready: that version saved
            # a successful start separately, after the pair could already serve. Treat them
            # as possibly having served.
            return "failed_start" if self.row.get("failure_reason") == "failed_start" else "unverified_failure"
        root = self.m3_root()
        if root is None or (root / "generations" / self.user).is_file():
            return None
        return "interrupted_removal" if self.created_with_authorization(root, backend, fixture) else None

    def created_with_authorization(self, root, backend, fixture):
        """Whether the resident generation was created with this manager's M3 authorization."""
        recorded = self.row.get("authorized_generation", self.row["generation"])
        if recorded != self.row["generation"]:
            return False  # Created without the M3 overlay.
        for item in (backend, fixture):
            if item:
                return self.check_overlay_source(backend, fixture)
        return False

    def check_overlay_source(self, backend, fixture):
        """Refuse to change a pair whose M3 mounts come from another overlay directory.

        Reads the remaining containers' actual M3 mounts. A source other than this
        manager's overlay, or an M3 mount while this manager has none, means another
        configuration started the pair: that is reported as a conflict before any
        draining flag, authorization or container changes. Returns whether the pair
        has this manager's M3 mounts.
        """
        root = self.m3_root()
        expected = {} if root is None else {"backend": root / "code", "fixture": root / "code" / "model.py"}
        if root and self.env == DEV9001:
            expected = {"backend": self.registry.root / "assistant-code"}
        mounted = False
        for role, item in (("backend", backend), ("fixture", fixture)):
            if not item:
                continue
            mounts = json.loads(docker("container", "inspect", "--format", "{{json .Mounts}}", item["id"])) or []
            sources = [mount.get("Source") for mount in mounts if mount.get("Destination") == M3_MOUNTS[role]]
            if not sources:
                continue
            if role not in expected or any(not source or os.path.realpath(source) != os.path.realpath(expected[role])
                                           for source in sources):
                raise Problem("Workspace M3 overlay differs from this manager's configuration; "
                              "use the manager that started it")
            mounted = True
        return mounted

    def back_off(self, *, failed_start=True):
        """Space out retries; a failed start also marks its generation as never ready."""
        if "failed_generation" not in self.row:
            self.row["failed_generation"] = self.row["generation"] if self.row["failed_starts"] else None
        if failed_start:
            self.row["failed_generation"] = self.row["generation"]
            self.row["failure_reason"] = "failed_start"
        self.row["failed_starts"] += 1
        self.row["retry_after"] = time.time() + min(60, 2 ** min(6, self.row["failed_starts"]))

    def remove_abandoned(self, reason, backend, *, raise_error=False, only_stopped_backend=False):
        """Remove a pair pending removal; on failure back off so retries are spaced out.

        A running pair whose removal was interrupted may have served its owner: new work
        stays refused, and it is removed only once no lease or activity remains. Returns
        whether the pair was removed. A failure or deferral is raised when raise_error is
        set, with any secondary recording failure, and otherwise reported as False.
        """
        self.check_overlay_source(backend, self.resource("fixture"))
        if reason != "failed_start" and backend and backend["state"] == "running":
            # It may have served its owner: refuse new work and remove it only once the
            # activity probe confirms it is idle. An unreachable probe holds the slot until
            # it answers or an operator stops the backend; a stopped pair is removed.
            if self.control.is_dir():
                write_atomic(self.control / "draining", b"draining\n", 0o444)
            busy = self.activity(backend, False)
            if busy:
                if raise_error:
                    raise Problem("Workspace removal deferred: " + busy)
                return False
        try:
            return self.remove_pair(only_stopped_backend=only_stopped_backend)
        except Exception as error:
            self.back_off(failed_start=reason == "failed_start")
            try:
                self.registry.save()
            except Exception as record:
                if raise_error:
                    raise Problem(f"{error}; recording the deferred removal also failed: {record}") from error
                return False
            if raise_error:
                raise
            return False

    def fail_start(self, failure, *, note=None, created=None, record=True):
        """Record a failed start and remove the pair it created, then raise its error.

        Recording and removal are attempted independently. If either fails, the raised
        error names it and keeps the start failure as its cause. A pair that is no
        longer the one this start created is left in place.
        """
        problems = []
        if record:
            if note is not None:
                self.row["last_readiness_failure"] = note
            self.back_off()
            try:
                self.registry.save()
            except Exception as error:
                problems.append(f"recording the failed start also failed: {error}")
        try:
            pair = {role: self.resource(role) for role in ("backend", "fixture")}
            if created and any(pair[role] and created.get(role) and pair[role]["id"] != created[role]["id"]
                               for role in pair):
                problems.append("the workspace pair changed during its start and was left in place")
            else:
                self.remove_pair()
        except Exception as error:
            problems.append(f"removing the failed workspace pair also failed: {error}")
        if problems:
            raise Problem("; ".join([str(failure), *problems])) from failure
        raise failure

    def record_probe_failure(self, failure, note):
        """Save a running pair's failed readiness diagnostics, then raise the probe error."""
        if note is not None:
            self.row["last_readiness_failure"] = note
            try:
                self.registry.save()
            except Exception as error:
                raise Problem(f"{failure}; recording its diagnostics also failed: {error}") from failure
        raise failure

    def start_succeeded(self):
        self.row.update(last_activity=time.time(), failed_starts=0, retry_after=0, failed_generation=None,
                        failure_reason=None)
        self.registry.save()

    def probe_unlocked(self, fixture, backend, *, prepare=None, launch=None):
        """Probe a created pair's readiness without the cross-workspace lifecycle lock.

        ``prepare`` runs first in the same window. Its error is raised as is, without
        probing or recording a readiness failure.

        The resident pair or its reserved companion is already charged to capacity.
        When supplied, launch creates and verifies the reserved backend. The probe marker keeps
        reconciliation from reclaiming it. This owner's workspace lock still excludes its
        other lifecycle work and offline file access; the shared supervisor lock still
        excludes configuration and backups. Returns this workspace re-read under the
        reacquired lifecycle lock, the probe's exception, and the diagnostics it
        recorded; the caller saves them together with its own outcome.
        """
        before = self.row.get("last_readiness_failure")
        failure = None
        with self.owner_probe():
            if prepare is not None:
                prepare()
            try:
                if launch is not None:
                    backend = launch()
                self.ready(fixture, backend)
            except Exception as error:  # Recorded below under the lifecycle lock.
                failure = error
        note = self.row.get("last_readiness_failure")
        note = note if failure is not None and note is not before else None
        outcome = f"; readiness probe: {failure}" if failure is not None else ""
        # Other owners saved the registry meanwhile; apply this result to a fresh copy.
        try:
            current = self.reload_generation()
        except Exception as error:
            raise Problem(f"Workspace registration could not be re-read after its readiness probe: "
                          f"{error}{outcome}") from failure or error
        return current, failure, note

    def probe(self, backend):
        """The instance's own activity report (see activity.mjs)."""
        return json.loads(docker("exec", backend["id"], "bun", "/app/backend/cli/src/server/nexpoly-m1-activity.mjs",
                                 "--probe", timeout=12))

    def activity(self, backend, idle_only):
        if self.row["leases"]:
            return "busy"
        try:
            data = self.probe(backend)
            if type(data["idle"]) is not bool:
                return "activity_unknown"
            if not data["idle"]:
                return str(data.get("reason") or "busy")
            stamp = data["last_activity_ms"]
            if stamp is not None and (type(stamp) not in (int, float) or not 0 <= stamp <= (time.time()+5)*1000):
                return "activity_unknown"
            last = max(self.row["last_activity"], (stamp or 0) / 1000)
            if idle_only and time.time() - last < self.registry.data["idle_seconds"]:
                return "idle_window"
            return None
        except (Problem, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
            return "activity_unknown"

    def retain_for_disk_recovery(self, command):
        if command == "reap" and self.registry.data.get("format") in (5, 7):
            try:
                self.registry.check_disk_admission(start=True)
            except CapacityRefusal:
                return True
        return False

    def drain(self, command, *, unlocked_readiness=False):
        backend, fixture = self.resource("backend"), self.resource("fixture")
        if command == "reap" and self.row["retry_after"] > time.time():
            # A deferred sweep reports only local container state. Its storage may
            # still be unreachable; the next eligible reap must attest before removal.
            return self.container_state(backend, fixture) | {"reason": "reap_deferred"}
        if any(item and item["state"] not in KNOWN_STATES for item in (backend, fixture)):
            return self.state("activity_unknown")
        if command == "recycle" and self.quota_binding:
            # A previous site startup or login cannot attest the volume for this removal.
            self.quota_status()
        if not backend or backend["state"] != "running":
            if command == "restart":
                if self.quota_binding:
                    self.quota_status()
                return self.ensure(unlocked_readiness=unlocked_readiness)
            if command == "reap" and (backend or fixture):
                return self.reap_resident(backend, fixture)
            if command == "recycle" and (backend or fixture):
                if not self.remove_pair(only_stopped_backend=True):
                    return self.state("activity_unknown")
            else:
                self.remove_pair()
            return self.state()
        if not fixture or fixture["state"] not in ("running", "exited", "dead"):
            return self.state("activity_unknown")
        if fixture["state"] != "running" and command == "restart":
            return self.ensure(unlocked_readiness=unlocked_readiness)
        if command == "restart":
            self.registry.check_disk_admission(start=True)
        if self.retain_for_disk_recovery(command):
            return self.state("disk_recovery")
        self.verify_pair(backend, fixture, require_current=command == "restart")
        reason = self.activity(backend, command == "reap")
        if reason:
            return self.state(reason)
        flag = self.control / "draining"
        write_atomic(flag, b"draining\n", 0o444)
        # Removal and restart retire the tool authorization first. If they stop part-way,
        # keep refusing new work until the pair is removed or restarted.
        keep_draining = False
        try:
            reason = self.activity(backend, command == "reap")
            if reason:
                return self.state(reason)
            if command == "restart":
                self.authorization_retired = False
                # The same ownership check as removal, before the backend stops: a pair
                # whose authorization cannot be confirmed retired is left serving.
                self.retire_generation(residual=self.check_overlay_source(backend, fixture))
                keep_draining = self.authorization_retired
                docker("stop", "--time", "10", backend["id"])
                self.rotate_credential()
                docker("start", backend["id"])
                keep_draining = False
                if unlocked_readiness:
                    current, failure, note = self.probe_unlocked(fixture, backend)
                    if failure is not None:
                        current.record_probe_failure(failure, note)
                    current.row["authorized_generation"] = current.row["generation"] if current.m3_root() else None
                    current.start_succeeded()
                else:
                    self.ready(fixture, backend)
                    self.row["authorized_generation"] = self.row["generation"] if self.m3_root() else None
                    self.start_succeeded()
            else:
                if command == "reap" and self.quota_binding:
                    # Sweep discovery checks only the backend. Refuse removal if
                    # the retiring owner's storage can no longer be attested.
                    self.quota_status()
                # Check again immediately before removing the online read/delete path.
                if self.retain_for_disk_recovery(command):
                    return self.state("disk_recovery")
                self.authorization_retired = False
                try:
                    self.remove_pair()
                except Exception:
                    # Before the authorization was retired the pair is unchanged: resume
                    # service. After it, keep refusing new work until removal finishes.
                    keep_draining = self.authorization_retired
                    raise
        finally:
            if not keep_draining:
                flag.unlink(missing_ok=True)
        if command == "restart" and unlocked_readiness:
            return current.ensured_state()
        return self.state()

    def abandon_pending_input(self, generation):
        """Operator wind-down of a running pair that only unanswered prompts keep alive.

        Pending questions and permission prompts keep a pair from being reaped, recycled
        or reclaimed. The operator names the generation they observed, so a retry never
        reaches a pair started later. The pair is removed only if the instance reports
        that unanswered prompts are all that keeps it busy, across every directory and
        session, with no lease or request: first before new work is refused, then once
        more after (when the prompts may also have been settled meanwhile). Instances
        whose probe cannot tell waiting from running work are kept. Parallel tool calls
        of a waiting turn end with it. The volume is kept and the slot is released.
        """
        if self.row["generation"] != generation:
            raise Problem(f"Workspace generation is now {self.row['generation']}, not {generation}; "
                          "check its status again")
        backend, fixture = self.resource("backend"), self.resource("fixture")
        if any(item and item["state"] not in KNOWN_STATES for item in (backend, fixture)):
            raise Problem("Workspace process state is unknown; retain its reservation")
        if not backend or backend["state"] != "running":
            raise Problem("Workspace backend is not running; use recycle")
        self.check_overlay_source(backend, fixture)

        def only_waiting(*, settled_ok):
            if self.row["leases"]:
                raise Problem("Workspace is not only waiting for input: busy")
            try:
                data = self.probe(backend)
            except (Problem, ValueError, subprocess.TimeoutExpired):
                data = None
            if not isinstance(data, dict):
                raise Problem("Workspace is not only waiting for input: activity_unknown")
            if settled_ok and data.get("idle") is True and data.get("reason") == "idle":
                return
            if data.get("reason") == "pending_input" and data.get("input_only") is not True:
                raise Problem("Workspace is not only waiting for input: other sessions are running, "
                              "or this instance cannot tell them apart; it is kept")
            if data.get("reason") != "pending_input" or data.get("idle") is not False:
                reason = data.get("reason") if isinstance(data.get("reason"), str) else "activity_unknown"
                raise Problem("Workspace is not only waiting for input: " + reason)

        only_waiting(settled_ok=False)
        flag = self.control / "draining"
        # A pair that was already draining stays draining whatever happens here.
        keep_draining = flag.exists()
        if self.control.is_dir():
            write_atomic(flag, b"draining\n", 0o444)
        try:
            only_waiting(settled_ok=True)
            self.authorization_retired = False
            try:
                self.remove_pair()
            except Exception:
                keep_draining = keep_draining or self.authorization_retired
                raise
        finally:
            if not keep_draining:
                flag.unlink(missing_ok=True)
        return self.state("abandoned_pending_input")

    def business(self, command, lease=None):
        if self.state()["state"] != "running":
            raise Problem("Workspace is not running")
        if command == "begin" and ((self.control / "draining").exists()
                                   or self.removal_pending(self.resource("backend"))):
            raise Problem("Workspace removal is pending; start a new workspace session")
        if command == "begin":
            lease = uuid4().hex
            self.row["leases"].append(lease)
        elif command == "end":
            if lease not in self.row["leases"]:
                raise Problem("Unknown lease for this workspace generation")
            self.row["leases"].remove(lease)
        self.row["last_activity"] = time.time()
        self.registry.save()
        result = self.state()
        if command == "begin":
            result["lease"] = lease
        return result


class RegistryLocks:
    """Lock order: one workspace, then the shared supervisor lock, then lifecycle.

    A process that holds the lifecycle lock already holds the supervisor lock and
    never waits for it, so lifecycle work cannot deadlock with configuration changes.
    """

    def __init__(self, serial):
        self.serial = serial
        self.released = False

    @property
    def lifecycle_held(self):
        return self.serial is not None and not self.released

    def try_reacquire(self):
        if not self.released:
            raise Problem("The lifecycle lock has not been released")
        try:
            fcntl.flock(self.serial, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        self.released = False
        return True

    def wait_for_turn(self):
        if not self.released:
            raise Problem("Cannot queue for a lifecycle lock already held")
        fcntl.flock(self.serial, fcntl.LOCK_EX)
        fcntl.flock(self.serial, fcntl.LOCK_UN)

    @contextmanager
    def lifecycle_released(self, *, reacquire=True):
        """Release the lifecycle lock for the block.

        Without ``reacquire`` the lock stays released afterwards: only for work that
        ends the command. The registry then refuses saves, and the lock cannot be
        released again.
        """
        if not self.lifecycle_held:
            raise Problem("The lifecycle lock is not held")
        fcntl.flock(self.serial, fcntl.LOCK_UN)
        self.released = True
        try:
            yield
        finally:
            if self.released and reacquire:
                with _ensure_phase("lock"):
                    fcntl.flock(self.serial, fcntl.LOCK_EX)
                self.released = False


@contextmanager
def workspace_lock(root, env, user, *, kind="lock", blocking=True):
    """Take one owner's lock and yield whether it is held.

    "lock" serializes the owner's lifecycle work. "probe" marks a readiness probe that
    runs without the lifecycle lock; it is taken and released under that lock.
    """
    if kind not in ("lock", "probe"):
        raise Problem("Unknown workspace lock")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", env):
        raise Problem("Unsupported workspace environment")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@-]{0,127}", user):
        raise Problem("Expected a stable user identifier")
    directory = root / WORKSPACE_LOCKS
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.is_symlink() or not directory.is_dir():
        raise Problem("Workspace lock directory is unsafe")
    name = hashlib.sha256((env + "/" + user).encode()).hexdigest()[:32] + "." + kind
    descriptor = os.open(directory / name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True
    finally:
        os.close(descriptor)


@contextmanager
def locked_registry(root, create, *, operation=None, workspace=None):
    if root.is_symlink():
        raise Problem("Registry must reside in a private directory")
    root = root.resolve()
    if "," in str(root):
        raise Problem("Registry path cannot contain a Docker mount delimiter")
    if create:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = root.stat()
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700 or not root.is_dir():
        raise Problem("Registry must be a directory owned by this user with mode 0700")
    # Write checks and sweep discovery read an atomic registry snapshot and must
    # see a stable configuration. Offline backups and configuration changes take LOCK_EX.
    lifecycle = operation in LIFECYCLE_OPERATIONS
    if workspace is not None and not lifecycle:
        raise Problem("Only lifecycle operations select a workspace")
    with ExitStack() as stack:
        if workspace is not None:
            stack.enter_context(workspace_lock(root, *workspace))
        lock = stack.enter_context((root / "supervisor.lock").open("a"))
        fcntl.flock(lock, fcntl.LOCK_SH if lifecycle or operation in ("check-write", "sweep") else fcntl.LOCK_EX)
        serial = None
        if lifecycle:
            # Keep mutations, capacity admission and container creation serialized.
            serial = stack.enter_context((root / "lifecycle.lock").open("a"))
            fcntl.flock(serial, fcntl.LOCK_EX)
        yield Registry(root, RegistryLocks(serial))


def execute(args):
    # One owner's lifecycle commands are serialized; other owners only share admission.
    selected = None
    if args.command in LIFECYCLE_OPERATIONS and hasattr(args, "user_id"):
        selected = (args.environment, args.user_id)
    rehearsal = args.command == "ensure" and args.environment == DEV9001 and _assistant_rehearsal()
    if rehearsal or (args.command == "ensure" and args.environment == DEV9001
                     and os.getenv("NEXPOLY_DEV9001_RUNTIME") == "1"):
        started = time.monotonic_ns()
        # Each request has its own manager process. Compile the modules before
        # competing for lifecycle, never cache registry or attestation results.
        for module in ("dev9001_registry", "quota_nfs", "quota_direct", "dev9001_assistant", "quota_web_files"):
            pilot_module(module)
        locking = time.monotonic_ns()
    with locked_registry(args.state_dir, args.command == "init", operation=args.command,
                         workspace=selected) as registry:
        if rehearsal:
            locked = time.monotonic_ns()
        if args.command == "init":
            output = registry.initialize(args)
        elif args.command == "list":
            output = {"workspaces": [binding.state() for binding in registry.bindings()]}
        elif args.command == "set-image":
            output = registry.set_image(args.image)
        elif args.command == "register-quota-storage":
            output = registry.register_quota_storage(json.loads(args.bindings.read_bytes()), args.readiness_seconds)
        elif args.command == "register-quota-nfs":
            output = registry.register_quota_storage(json.loads(args.bindings.read_bytes()), args.readiness_seconds,
                                                    manifest=args.manifest, phase=args.phase)
        elif args.command == "register-quota-direct":
            output = registry.register_direct(args.manifest, args.readiness_seconds, reattach=args.reattach)
        elif args.command == "prepare-dev9001-assistant":
            output = registry.prepare_dev9001_assistant()
        elif args.command == "set-nfs-client-mode":
            output = registry.configure_nfs_clients(args.mode)
        elif args.command == "set-disk-watermark":
            output = registry.configure_watermark(args.filesystem_uuid, args.low_mib, args.recover_mib, args.alert_socket)
        elif args.command == "disk-watermark":
            action = "observed" if args.observed else "alerts" if args.alerts else "sample"
            output = registry.disk_watermark(action)
        elif args.command == "set-capacity":
            output = registry.set_capacity(args.workspace_memory_mib, args.host_memory_floor_mib,
                                           args.volume_free_floor_mib)
        else:
            # A fresh site starts its supervisor in format 4; that supervisor
            # runs the poller needed to register the watermark. Check the live
            # registry under the lifecycle lock before a prepared request can
            # start a pair, including attach's cold fallback.
            if getattr(args, "require_disk_watermark", False) and not (registry.data or {}).get("disk_watermark"):
                raise Problem("Register the candidate disk watermark before preparing or attaching workspaces")
            project = registry.workspace(args.environment, args.user_id, create=args.command == "ensure")
            if args.command == "ensure":
                if rehearsal and project.dev9001_twenty():
                    spans = dict.fromkeys(_ENSURE_PHASES, 0)
                    spans["lock"] = locked - locking  # Includes reading the initial registry under lock.
                    token = _ENSURE_NS.set(spans)
                    try:
                        output = project.ensure(unlocked_readiness=True)
                    finally:
                        _ENSURE_NS.reset(token)
                    elapsed = time.monotonic_ns() - started
                    spans["other"] = elapsed - sum(spans.values())
                    spans["total"] = elapsed
                    output["ensure_ms"] = {k: round(ns / 1e6, 3) for k, ns in spans.items()}
                else:
                    output = project.ensure(unlocked_readiness=True)
            elif args.command == "check-write":
                result = registry.check_disk_admission()
                output = {"write_allowed": result["write_allowed"], "configured": result["configured"]}
            elif args.command == "status":
                output = project.state()
            elif args.command in ("reap", "recycle", "restart"):
                output = project.drain(args.command, unlocked_readiness=args.command == "restart")
            elif args.command == "abandon-pending-input":
                output = project.abandon_pending_input(args.generation)
            else:
                output = project.business(args.command, getattr(args, "lease", None))
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", required=True, type=Path, help="Persistent local private registry directory")
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init", help="Initialize the development template or a registered deployment candidate")
    init.add_argument("--image", required=True)
    init.add_argument("--candidate-owners", type=Path, help="Private deploy-m6 storage identity file")
    init.add_argument("--dev9001-plan", type=Path, help="Private 9001 direct-storage plan, paired with --candidate-members")
    init.add_argument("--candidate-members", type=Path, help="Matching private platform member registration")
    init.add_argument("--max-active", type=int, default=2)
    init.add_argument("--memory-profile", choices=["interactive"],
                      help="Use the local twenty-owner interactive backend memory limit")
    init.add_argument("--idle-seconds", type=int, default=1800)
    upgrade = commands.add_parser("set-image", help="Change the pinned development image after recycling every instance")
    upgrade.add_argument("--image", required=True)
    capacity = commands.add_parser("set-capacity", help="Configure admission budgets for this development registry")
    capacity.add_argument("--workspace-memory-mib", required=True, type=int)
    capacity.add_argument("--host-memory-floor-mib", required=True, type=int)
    capacity.add_argument("--volume-free-floor-mib", required=True, type=int)
    quota = commands.add_parser("register-quota-storage", help="Attach both restored dev-m1 ext4 workspaces to a fresh registry")
    quota.add_argument("--bindings", type=Path, required=True)
    quota.add_argument("--readiness-seconds", type=int, help="Quota workspace startup probe deadline (30–180 seconds)")
    nfs = commands.add_parser("register-quota-nfs", help="Attach the registered users' NFS quota volumes to a fresh registry")
    nfs.add_argument("--manifest", type=Path, required=True)
    nfs.add_argument("--phase", required=True, choices=("src", "dst"))
    nfs.add_argument("--bindings", type=Path, required=True)
    nfs.add_argument("--readiness-seconds", type=int)
    direct = commands.add_parser("register-quota-direct", help="Attach the registered candidate's dedicated host ext4 mounts")
    direct.add_argument("--manifest", type=Path, required=True)
    direct.add_argument("--readiness-seconds", type=int)
    direct.add_argument("--reattach", action="store_true", help="Rebind cold loop mounts after a verified holder restart")
    commands.add_parser("prepare-dev9001-assistant", help="Enroll the dedicated 20-owner assistant before startup")
    clients = commands.add_parser("set-nfs-client-mode", help="Select the NFS queue layout for a quiescent twenty-user candidate")
    clients.add_argument("mode", choices=("shared", "per-account"))
    water = commands.add_parser("set-disk-watermark", help="Configure free-space monitoring for the registered ext4 storage")
    water.add_argument("--filesystem-uuid", required=True, help="Host backing filesystem UUID for deploy-m6, guest pool UUID for dev-m1")
    water.add_argument("--alert-socket", help="Unix HTTP receiver path on the deploy-m6 host or the dev-m1 storage guest")
    water.add_argument("--low-mib", required=True, type=int)
    water.add_argument("--recover-mib", required=True, type=int)
    status = commands.add_parser("disk-watermark", help="Measure the pool or read persisted operator evidence")
    source = status.add_mutually_exclusive_group()
    source.add_argument("--observed", action="store_true", help="Read the last observation without taking a new sample")
    source.add_argument("--alerts", action="store_true", help="Read the delivered transition notifications")
    commands.add_parser("list", help="List known development workspace bindings and their actual process state")
    for operation in ("ensure", "status", "restart", "recycle", "reap", "touch", "begin", "end", "check-write",
                      "abandon-pending-input"):
        sub = commands.add_parser(operation, help=None if operation != "abandon-pending-input" else
                                  "Operator only: remove a running workspace that only unanswered questions or "
                                  "permission prompts keep alive; the prompts are abandoned, the volume is kept")
        sub.add_argument("--environment", required=True)
        sub.add_argument("--user-id", required=True)
        if operation == "ensure":
            sub.add_argument("--require-disk-watermark", action="store_true",
                             help="Require a registered disk watermark for a capacity station handoff")
        if operation == "end":
            sub.add_argument("--lease", required=True)
        if operation == "abandon-pending-input":
            sub.add_argument("--generation", required=True, type=int,
                             help="The generation that status reported for this workspace; any other is refused")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        local_engine()
        output = execute(args)
        print(json.dumps(output))
    except (OSError, ValueError, subprocess.SubprocessError, Problem) as error:
        print(json.dumps({"error": str(error)}), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
