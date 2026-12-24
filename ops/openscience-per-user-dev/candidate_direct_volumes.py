"""Provision and operate host ext4 volumes for a registered candidate."""
import argparse
from contextlib import ExitStack
import ctypes
import fcntl
import hashlib
import json
import os
import re
from pathlib import Path
import secrets
import stat
import subprocess
import sys
import time
from uuid import UUID, uuid4

import quota

OPS = Path(__file__).resolve().parent
RESERVED_MEDIA = Path("/data/lzq/dev9001-output-workspaces/media")
IMAGE_BYTES = 3 * 1024**3
# Locally staged python:3.12-slim-bookworm used by the live host quota and recovery tests.
IMAGE = "sha256:d50fb7611f86d04a3b0471b46d7557818d88983fc3136726336b2a4c657aa30b"


def run(*args, **kwargs):
    return subprocess.run(list(map(str, args)), check=True, **kwargs)


def device(number):
    return f"{os.major(number)}:{os.minor(number)}"


def fresh_9001(root, registry, data, *, reserved=None):
    # A first enrollment has no existing native_claim or disk_watermark.
    # Reserve the exact target before creating any files. A partial preparation
    # stays closed for inspection and must never silently allocate a second set.
    import dev9001_registry as dev
    dev.check_registry(data, registry)
    if data["format"] != 6 or root.exists() or root.is_symlink():
        raise ValueError("Expected an unbound registry and a new 9001 media directory")
    profile = data["dev9001"]
    policy = dev.watermark(profile)
    parent = root.parent.stat()
    if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid() or parent.st_mode & 0o022
            or not re.fullmatch(r"/[\w./-]+", str(root), re.ASCII)
            or len(os.fsencode(root / "rpc/guard.sock")) > 107):
        raise ValueError("Expected a short canonical development storage parent owned by the operator")
    check_backing(root, registry, data, parent, policy, reserved=reserved)
    owners = profile["owners"]
    dev.create_exclusive(registry / "dev9001-source.json", dev.source_record(root, profile))
    return dict(deployment=profile["deployment"], registry_sha256=hashlib.sha256(os.fsencode(registry)).hexdigest(),
                filesystem_uuids={role: owner["filesystem_uuid"] for role, owner in owners.items()}), policy


def check_backing(root, registry, data, parent, policy, *, reserved=None):
    node = (Path("/dev/disk/by-uuid") / policy["filesystem_uuid"]).stat()
    types = {line.split(" - ", 1)[1].split()[0] for line in Path("/proc/self/mountinfo").read_text().splitlines()
             if line.split()[2] == device(parent.st_dev)}
    if (not stat.S_ISBLK(node.st_mode) or parent.st_dev != node.st_rdev or types != {"ext4"}
            or registry.stat().st_dev == parent.st_dev):
        raise ValueError("Expected the dedicated 9001 ext4 backing disk, separate from the registry")
    free = os.statvfs(root.parent)
    _check_capacity(data, policy, device(parent.st_dev), free.f_bavail * free.f_frsize,
                    in_place=reserved is not None)


def _check_capacity(data, policy, backing_device, available, *, in_place):
    sys.path.insert(0, str(OPS.parents[1] / "scripts"))
    import openscience_per_user_dev as manager
    profile = data["dev9001"]
    capacity = manager.validated_capacity(data["capacity"])
    reserve = max(policy["recover_bytes"], capacity["volume_free_floor_mib"] * 1024**2)
    size = len(profile["owners"]) * IMAGE_BYTES
    if in_place:
        # All pinned inodes are locked and fully allocated. statvfs has already
        # charged their contents. Still budget new directories and extent metadata.
        import dev9001_disk as disk
        available -= disk._budget(size, 0)
    if available < reserve + (0 if in_place else size):
        raise ValueError("Insufficient space for all 9001 volumes and the recovery floor")
    manager.check_candidate_headroom(profile["max_active"], capacity,
                                     [available // 1024**2], [backing_device])


def _rename_new(src, original, dst, target):
    # Linux RENAME_NOREPLACE. Never implement this as exists()+rename().
    rename = ctypes.CDLL(None, use_errno=True).renameat2
    if rename(src, os.fsencode(original), dst, os.fsencode(target), 1) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), target)


class ReservedImages:
    """One-shot transition from the pinned blank reservations to the original inodes under media/."""

    def __init__(self, stack, root, profile, plan, plan_sha256, reservations_sha256):
        import dev9001_registry as dev
        sys.path.insert(0, str(OPS.parents[1] / "scripts"))
        import dev9001_disk as disk

        if (root != RESERVED_MEDIA or root.exists() or root.is_symlink() or plan is None
                or not all(re.fullmatch("[a-f0-9]{64}", pin or "") for pin in (plan_sha256, reservations_sha256))
                or dev.read(plan, expected_sha256=plan_sha256) != profile or profile["max_active"] != 20):
            raise ValueError("Expected the pinned 21-owner plan and a new 9001 media target")
        self.root = root
        self.stack = stack
        self.src = root.parent / "reserve"
        ledger = dev.read(root.parent / "reservations.json", expected_sha256=reservations_sha256)
        self.mount_id = disk._mount_id(self._open(disk.DATA, disk.DIR))
        self.base = self.directory(root.parent)
        self.reserve = self.directory(self.src)
        fcntl.flock(self.reserve, fcntl.LOCK_EX | fcntl.LOCK_NB)
        paths = [[s.st_dev, s.st_ino] for s in map(os.fstat, (self.base, self.reserve))]
        if (ledger["kind"] != "blank_capacity_reservations_only" or ledger["environment"] != dev.ENV
                or ledger["backing_uuid"] != profile["backing_uuid"] or ledger["paths"] != paths
                or ledger["media_root_must_remain_absent"] != str(root) or ledger["max_active"] != 20
                or ledger["accounts_bound"] != 0 or ledger["volumes_enrolled"] != 0
                or ledger["quota_enabled"] is not False or ledger["deployment_authorized"] is not False
                or ledger["intended_per_user_quota_bytes"] != quota.PILOT_HARD_BYTES
                or set(ledger["reserved"]) != set(dev.ROLES)
                or set(os.listdir(self.reserve)) != {r + ".raw" for r in dev.ROLES}):
            raise ValueError("Expected the original blank 9001 capacity ledger and directory")
        self.files = {}
        self.formatted = {}
        self.rows = ledger["reserved"]
        for role in dev.ROLES:
            path = self.src / (role + ".raw")
            if not stat.S_ISREG(path.lstat().st_mode):
                raise ValueError("Expected a regular reservation")
            fd = self._open(path.name, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, self.reserve)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.files[role] = fd
            self.blank(role, path, self.rows[role]["ctime_ns"])

    def _open(self, path, flags, parent=None):
        fd = os.open(path, flags, dir_fd=parent)
        self.stack.callback(os.close, fd)
        return fd

    def directory(self, path, parent=None):
        import dev9001_disk as disk
        fd = self._open(path if parent is None else path.name, disk.DIR, parent)
        s = os.fstat(fd)
        if (s.st_uid != os.getuid() or stat.S_IMODE(s.st_mode) != 0o700 or disk._mount_id(fd) != self.mount_id
                or path.resolve(strict=True) != path or not os.path.samestat(s, path.lstat())):
            raise ValueError("Unsafe 9001 media directory")
        return fd

    def verify(self, role, path):
        import dev9001_disk as disk
        from openscience_m5_archive import fiemap_layout
        fd = self.files[role]
        row = self.rows[role]
        s = os.fstat(fd)
        if (not stat.S_ISREG(s.st_mode) or s.st_uid != os.getuid() or s.st_gid != os.getgid()
                or stat.S_IMODE(s.st_mode) != 0o600 or s.st_nlink != 1 or disk._mount_id(fd) != self.mount_id
                or s.st_dev != row["device"] or s.st_ino != row["inode"] or not os.path.samestat(s, path.lstat())
                or path.resolve(strict=True) != path or s.st_size != IMAGE_BYTES or s.st_blocks * 512 < IMAGE_BYTES
                or row["size_bytes"] != IMAGE_BYTES or row["role"] != role.upper()
                or row["purpose"] != ("denied_control" if role == "u" else "tenant")
                or row["path"] != str(self.src / (role + ".raw"))
                or row["future_ext4_path"] != str(self.root / "images" / (role + ".ext4"))):
            raise ValueError("9001 reservation identity or allocation changed")
        layout = fiemap_layout(fd, IMAGE_BYTES)
        if (layout is None or any(start + n > IMAGE_BYTES for ranges in layout for start, n in ranges)
                or sum(n for ranges in layout for _, n in ranges) != IMAGE_BYTES):
            raise ValueError("Incomplete 9001 reservation")
        # flock is advisory. Probe for other open handles, including writers
        # that do not use flock. Release immediately so mkfs may reopen our fd.
        fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_WRLCK)
        fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_UNLCK)
        if s.st_ctime_ns != os.fstat(fd).st_ctime_ns:
            raise ValueError("9001 reservation changed during inspection")
        return s, layout

    def blank(self, role, path, ctime):
        s, layout = self.verify(role, path)
        if (s.st_ctime_ns != ctime or s.st_blocks * 512 != self.rows[role]["allocated_bytes"]
                or layout != ([], [(0, IMAGE_BYTES)])):
            raise ValueError("Expected an unchanged, fully unwritten 9001 reservation")

    def stage(self):
        # Only after a durable, exclusive dev9001-source.json. Keep every inode
        # and the claim in place on any failure, including a partial rename.
        os.mkdir(self.root.name, mode=0o700, dir_fd=self.base)
        media = self.directory(self.root, self.base)
        for name in ("admin", "rpc", "published", "images"):
            os.mkdir(name, mode=0o700, dir_fd=media)
        images = self.directory(self.root / "images", media)
        self.moved = {}
        for role, fd in self.files.items():
            src = self.src / (role + ".raw")
            dst = self.root / "images" / (role + ".ext4")
            self.blank(role, src, self.rows[role]["ctime_ns"])
            _rename_new(self.reserve, src.name, images, dst.name)
            self.moved[role] = os.fstat(fd).st_ctime_ns
            self.blank(role, dst, self.moved[role])
        for fd in (images, media, self.reserve, self.base):
            os.fsync(fd)

    def format(self, role, path, label, fs_uuid):
        fd = self.files[role]
        self.blank(role, path, self.moved[role])
        run("mkfs.ext4", "-q", "-m", "0", "-O", "quota", "-E", "quotatype=usrquota:grpquota,nodiscard",
            "-L", label, "-U", fs_uuid, f"/proc/self/fd/{fd}", pass_fds=(fd,), stdin=subprocess.DEVNULL)
        os.fsync(fd)
        s, _ = self.verify(role, path)
        sb = os.pread(fd, 1024, 1024)
        if (sb[56:58] != b"\x53\xef" or sb[104:120] != UUID(fs_uuid).bytes
                or sb[120:136].rstrip(b"\0") != label.encode() or not int.from_bytes(sb[100:104], "little") & 0x100
                or not all(int.from_bytes(sb[i:i+4], "little") for i in (0x240, 0x244))):
            raise ValueError("Unexpected ext4 identity or missing user/group quota inodes")
        self.formatted[role] = s.st_ctime_ns

    def finish(self, registry, data, config):
        import dev9001_registry as dev
        if (dev.read(registry / "registry.json") != data
                or dev.read(registry / "dev9001-source.json") != dev.source_record(self.root, data["dev9001"])
                or os.listdir(self.reserve)
                or set(os.listdir(self.root / "images")) != {r + ".ext4" for r in self.files}):
            raise ValueError("Unexpected registry or media changes during 9001 enrollment")
        for role, row in config["workspaces"].items():
            s, _ = self.verify(role, Path(row["file"]))
            if s.st_ctime_ns != self.formatted[role] or row["inode"] != s.st_ino:
                raise ValueError("A formatted 9001 image was modified")
        dev.create_exclusive(self.root / "admin/config.json", config)


def prepare(root, registry, *, plan=None, plan_sha256=None, reservations_sha256=None):
    if root != root.resolve() or registry != registry.resolve():
        raise ValueError("Expected canonical absolute paths")
    reserved = (any(v is not None for v in (plan, plan_sha256, reservations_sha256))
                or root == RESERVED_MEDIA or any(os.path.lexists(root.parent / name)
                                                for name in ("reservations.json", "reserve")))
    data = None if reserved else json.loads((registry / "registry.json").read_bytes())
    if reserved or "dev9001" in data:
        import dev9001_registry as dev
        if stat.S_IMODE(registry.stat().st_mode) != 0o700 or registry.stat().st_uid != os.getuid():
            raise ValueError("Expected a private 9001 registry")
        with ExitStack() as stack:
            lock = os.open(registry / "supervisor.lock", os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            stack.callback(os.close, lock)
            s = os.fstat(lock)
            if not stat.S_ISREG(s.st_mode) or s.st_nlink != 1 or s.st_uid != os.getuid():
                raise ValueError("Unsafe 9001 supervisor lock")
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            data = dev.read(registry / "registry.json")
            if reserved:
                if "dev9001" not in data or data["format"] != 6:
                    raise ValueError("Reserved media require an unbound 9001 registry")
                dev.check_registry(data, registry)
                images = ReservedImages(stack, root, data["dev9001"], plan, plan_sha256, reservations_sha256)
                claim, policy = fresh_9001(root, registry, data, reserved=images)
                return _prepare(root, registry, data, claim, policy, images)
            claim, policy = fresh_9001(root, registry, data)
            return _prepare(root, registry, data, claim, policy)
    if any(row.get("environment") == "dev-9001" for row in data["candidate_owners"].values()):
        raise ValueError("Missing 9001 storage plan")
    return _prepare(root, registry, data, data["native_claim"], data["disk_watermark"])


def _image_device(root, registry, policy):
    image_device = (root / "images").stat().st_dev
    node = (Path("/dev/disk/by-uuid") / policy["filesystem_uuid"]).stat()
    if not stat.S_ISBLK(node.st_mode) or node.st_rdev != image_device or registry.stat().st_dev == image_device:
        raise ValueError("Physical backing disk differs")
    return image_device


def _prepare(root, registry, data, claim, policy, reserved=None):
    if reserved is None:
        root.mkdir(mode=0o700)  # never format or clean an existing staging directory
        for name in ("admin", "rpc", "published", "images"):
            (root / name).mkdir(mode=0o700)
    else:
        reserved.stage()
    owners = data["candidate_owners"]
    image_device = _image_device(root, registry, policy)
    if (set(owners) != set(claim["filesystem_uuids"])
            or hashlib.sha256(os.fsencode(registry)).hexdigest() != claim["registry_sha256"]):
        raise ValueError("Registry, physical backing disk or candidate roster differs")
    rows = {}
    for role, owner in sorted(owners.items()):
        identity = quota._identity(owner)
        if len(role) != 1 or role not in "abcdefghijklmnopqrstu":
            raise ValueError("Invalid candidate role")
        file = root / "images" / (role + ".ext4")
        fs_uuid = claim["filesystem_uuids"][role] if "dev9001" in data else str(uuid4())
        label = quota.volume_label(identity, "src")
        if reserved is None:
            with file.open("xb") as image:
                image.truncate(IMAGE_BYTES)
            run("mkfs.ext4", "-q", "-m", "0", "-O", "quota", "-E", "quotatype=usrquota:grpquota",
                "-L", label, "-U", fs_uuid, file)
        else:
            reserved.format(role, file, label, fs_uuid)
        rows[role] = dict(identity, filesystem_uuid=fs_uuid, volume_label=label, file=str(file),
                          inode=file.stat().st_ino, device=device(image_device),
                          source=str(root / "published" / ("vol-" + role) / "workspace"))
    config = dict(format=1, claim=secrets.token_hex(32), deployment=claim["deployment"],
                  registry_sha256=claim["registry_sha256"], operator=os.getuid(),
                  socket=str(root / "rpc/guard.sock"), host_media=dict(filesystem_uuid=policy["filesystem_uuid"],
                  filesystem_type="ext4", device=device(image_device)), low_bytes=policy["low_bytes"],
                  name="nexpoly-direct-" + secrets.token_hex(6), workspaces=rows)
    if reserved is None:
        (root / "admin/config.json").write_text(json.dumps(config, indent=2))
    else:
        reserved.finish(registry, data, config)


def bind(src, dst, options=""):
    return ["--mount", f"type=bind,src={src},dst={dst}" + ("," + options if options else "")]


def start(root):
    with (root / "admin/operator.lock").open("a") as lock, ExitStack() as rollback:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        cfg = json.loads((root / "admin/config.json").read_bytes())
        for suffix in ("", "-watch"):
            if run("docker", "ps", "-aq", "--filter", f"name=^/{cfg['name']}{suffix}$",
                   capture_output=True, text=True).stdout.strip():
                raise ValueError("An enrolled holder or watchdog with this name already exists")
        if any(path.is_mount() for path in (root / "published").glob("vol-*")):
            raise ValueError("The existing workspace mounts must be released before reattachment")
        _start(root, cfg, rollback)
        rollback.pop_all()


def _start(root, cfg, rollback):
    def launch(*args):
        ident = run(*args, capture_output=True, text=True).stdout.strip()
        rollback.callback(run, "docker", "rm", ident)
        rollback.callback(run, "docker", "stop", ident)
        return ident

    base = ["docker", "run", "-d", "--pull=never", "--network", "none", "--read-only", "--cap-drop", "ALL",
            "--cap-add", "SYS_ADMIN", "--cap-add", "DAC_OVERRIDE", "--security-opt", "no-new-privileges",
            "--security-opt", "apparmor=unconfined", "--pids-limit", "32",
            "--memory", "128m", "--env", "PYTHONDONTWRITEBYTECODE=1",
            *bind(OPS, "/code", "readonly"), *bind(root / "admin", "/admin")]
    python = [IMAGE, "python3", "-B", "/code/candidate_direct_guard.py"]
    (root / "admin/mounted.json").unlink(missing_ok=True)
    holder = launch(*base, "--name", cfg["name"], "--cap-add", "CHOWN", "--cap-add", "MKNOD", "--device",
        "/dev/loop-control", "--device-cgroup-rule=b 7:* rwm",
        *bind(root / "images", "/images"), *bind(root / "rpc", "/rpc"),
        *bind(root / "published", "/publish", "bind-propagation=rshared"), *python, "serve")
    ready = root / "admin/mounted.json"
    for attempt in range(100):
        if ready.is_file():
            break
        if attempt % 10 == 0 and run("docker", "inspect", "--format", "{{.State.Running}}", holder,
                                     capture_output=True, text=True).stdout.strip() != "true":
            failure = run("docker", "logs", "--tail", "4", holder, capture_output=True, text=True)
            raise RuntimeError("Direct holder exited during enrollment: " + failure.stderr.strip())
        time.sleep(.1)
    else:
        raise RuntimeError("Holder failed to publish mount pins")
    # Separate container, no block-device access. Individual binds and open directory
    # descriptors retain each original filesystem even if the RPC mount namespace dies.
    mounts = []
    for role in cfg["workspaces"]:
        name = "vol-" + role
        mounts.extend(bind(root / "published" / name, "/publish/" + name))
    watcher = launch(*base, "--name", cfg["name"] + "-watch", *mounts, *python, "watch")
    from candidate_direct_guard import request
    for _ in range(60):
        try:
            reply = request(cfg["socket"], cfg["claim"], "inspect")
        except (FileNotFoundError, ConnectionRefusedError):
            reply = {}
        if reply.get("watchdog_active") and not reply["errors"] and set(reply["workspaces"]) == set(cfg["workspaces"]):
            break
        time.sleep(.1)
    else:
        raise RuntimeError("Independent lease watchdog did not start")
    manifest = {k: cfg[k] for k in ("format", "socket", "deployment", "registry_sha256", "claim", "host_media")}
    manifest.update(holder_id=holder, watchdog_id=watcher, workspaces=json.loads(ready.read_bytes()))
    tmp = root / "manifest.tmp"
    tmp.write_text(json.dumps(manifest, indent=2))
    tmp.chmod(0o600)
    tmp.replace(root / "manifest.json")


def stop(root):
    with (root / "admin/operator.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _stop(root)


def _stop(root):
    # Use the same mount-namespace and named-volume census as offline recovery.
    # Only the two full container IDs attested for this manifest may be ignored.
    sys.path.insert(0, str(OPS.parents[1] / "scripts"))
    from candidate_direct_guard import request
    from openscience_per_user_dev import docker
    from quota_direct import has_consumers

    cfg = json.loads((root / "admin/config.json").read_bytes())
    manifest = json.loads((root / "manifest.json").read_bytes())
    ids = [manifest["watchdog_id"], manifest["holder_id"]]
    endpoints = [dict(row, guard_containers=ids) for row in manifest["workspaces"].values()]
    if manifest["claim"] != cfg["claim"] or has_consumers(endpoints, docker):
        raise RuntimeError("A different claim or another consumer still refers to these workspaces")
    reply = request(cfg["socket"], cfg["claim"], "block")
    if (reply["errors"] or set(reply["workspaces"]) != set(manifest["workspaces"])
            or any(row["group_gate"] != "block" for row in reply["workspaces"].values())):
        raise RuntimeError("Cannot confirm kernel gates are closed")
    run("docker", "stop", *ids)
    run("docker", "rm", *ids)
    # Leave images intact; the operator owns any subsequent evidence/data retention.


if __name__ == "__main__":
    os.umask(0o077)
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("action", choices=["prepare", "start", "stop"])
    cli.add_argument("--root", type=Path, required=True)
    cli.add_argument("--registry", type=Path)
    cli.add_argument("--plan", type=Path, help="Approved 21-owner plan for in-place reservation enrollment")
    cli.add_argument("--plan-sha256")
    cli.add_argument("--reservations-sha256", help="Independent SHA256 of the sibling reservations.json")
    args = cli.parse_args()
    if args.action == "prepare":
        if args.registry is None:
            cli.error("prepare requires --registry")
        prepare(args.root, args.registry, plan=args.plan, plan_sha256=args.plan_sha256,
                reservations_sha256=args.reservations_sha256)
    else:
        if any(v is not None for v in (args.plan, args.plan_sha256, args.reservations_sha256)):
            cli.error("Reservation inputs apply only to prepare")
        {"start": start, "stop": stop}[args.action](args.root)
