"""Kernel attestation and leased allocation gates for dedicated host ext4 candidate volumes."""
import contextlib
import ctypes
import errno
import fcntl
import hmac
import json
import os
from pathlib import Path
import signal
import socket
import stat
import struct
import sys
import time
from uuid import UUID

OPS = str(Path(__file__).resolve().parent)
if OPS not in sys.path:
    sys.path.insert(0, OPS)
import quota  # noqa: E402

ADMIN = Path("/admin")
LEASE_SECONDS = 20
WATCH_FRESH_SECONDS = 3
HARD_KIB = quota.PILOT_HARD_BYTES // 1024
LIB = ctypes.CDLL(None, use_errno=True)
LIB.mount.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_ulong, ctypes.c_char_p]
LIB.umount2.argtypes = [ctypes.c_char_p, ctypes.c_int]


def require(ok, message):
    if not ok:
        raise ValueError(message)


def checked(rc):
    if rc < 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def device(number):
    return f"{os.major(number)}:{os.minor(number)}"


def clock():
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def stamp(name):
    try:
        return float((ADMIN / name).read_text())
    except (OSError, ValueError):
        return 0.


def publish(path, value):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(value)
    tmp.replace(path)


def request(socket_path, claim, action, role=None):
    """Private operator socket; a reply always belongs to the same guard generation."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(4)
        connection.connect(str(socket_path))
        connection.sendall(json.dumps(dict(claim=claim, action=action, role=role)).encode() + b"\n")
        with connection.makefile("rb") as stream:
            reply = json.loads(stream.readline(256_000))
    if reply.get("claim") != claim or "error" in reply:
        raise ValueError("Direct storage guard refused the request: " + str(reply.get("error", "unknown generation")))
    return reply


@contextlib.contextmanager
def locked(*, blocking=True):
    with (ADMIN / "gate.lock").open("a") as fd:
        # Either daemon can be suspended while holding this lock. A live holder
        # must always get back to the heartbeat/expiry check in bounded time.
        until = clock() + .25
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if not blocking or clock() >= until:
                    yield False
                    return
                time.sleep(.01)
        yield True


def quota_at(fd, command, kind, uid, value):
    # Linux quotactl_fd on x86-64. A held ext4 directory pins the filesystem
    # throughout lease expiry, including after the publishing namespace is lost.
    checked(LIB.syscall(443, fd, (command << 8) | kind, uid, ctypes.byref(value)))
    return value


def group(fd, uid, target=None):
    limits = quota_at(fd, quota.Q_GETQUOTA, 1, uid, quota._DiskQuota())
    if target is not None and (limits.block_hard, limits.inode_hard) != (target, target):
        quota_at(fd, quota.Q_SETQUOTA, 1, uid,
                 quota._DiskQuota(block_hard=target, inode_hard=target, valid=5))
        limits = quota_at(fd, quota.Q_GETQUOTA, 1, uid, quota._DiskQuota())
        require((limits.block_hard, limits.inode_hard) == (target, target), "Group quota readback differs")
    require(not limits.block_soft and not limits.inode_soft
            and limits.block_hard == limits.inode_hard and limits.block_hard in (0, 1), "Unexpected group policy")
    return limits


def read_signature(loop):
    sb = os.pread(loop, 1024, 1024)
    require(sb[56:58] == b"\x53\xef", "Invalid ext4 superblock")
    return str(UUID(bytes=sb[104:120])), sb[120:136].rstrip(b"\0").decode("ascii")


def verify_backing(loop, image_fd, path, pin):
    info = bytearray(232)
    fcntl.ioctl(loop, 0x4c05, info, True)  # LOOP_GET_STATUS64
    image = os.fstat(image_fd)
    current = path.lstat()
    require(stat.S_ISREG(current.st_mode) and current.st_nlink == 1 and
            (current.st_dev, current.st_ino) == (image.st_dev, image.st_ino) ==
            struct.unpack_from("=QQ", info) and
            (device(current.st_dev), current.st_ino) == (pin["device"], pin["inode"]), "Loop backing image changed")
    require(read_signature(loop) == (pin["filesystem_uuid"], pin["volume_label"]), "Volume UUID or label changed")


def loop_node(minor):
    node = "/dev/nexpoly-" + str(minor)
    try:
        os.mknod(node, stat.S_IFBLK | 0o600, os.makedev(7, minor))
    except FileExistsError:
        pass
    st = os.lstat(node)
    require(stat.S_ISBLK(st.st_mode) and st.st_rdev == os.makedev(7, minor), "Unexpected loop device node")
    return node


def detached_images(stack, cfg):
    """Lock all backing inodes, then reject a second attachment of any enrolled filesystem."""
    images = {}
    identities = set()
    for role, pin in cfg["workspaces"].items():
        fd = os.open(Path("/images") / (role + ".ext4"), os.O_RDWR | os.O_NOFOLLOW)
        stack.callback(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        st = os.fstat(fd)
        key = (st.st_dev, st.st_ino)
        require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_uid == cfg["operator"] and
                (device(st.st_dev), st.st_ino) == (pin["device"], pin["inode"]) and key not in identities,
                "Different or duplicate backing image inode")
        identities.add(key)
        images[role] = fd
    # Inside another mount namespace the same image can have an unrelated pathname.
    # Only query live loop identity metadata; do not read the payload or alter other devices.
    for entry in Path("/sys/block").glob("loop[0-9]*"):
        if not (entry / "loop").is_dir():
            continue
        minor = int(entry.name[4:])
        try:
            loop = os.open(loop_node(minor), os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
            try:
                info = bytearray(232)
                fcntl.ioctl(loop, 0x4c05, info, True)
                require(struct.unpack_from("=QQ", info) not in identities,
                        "An enrolled backing inode still has a live loop mapping")
            finally:
                os.close(loop)
        except OSError as exc:
            if exc.errno not in (errno.ENXIO, errno.ENODEV):
                raise
    return images


@contextlib.contextmanager
def attach(image):
    with open("/dev/loop-control", "rb+", buffering=0) as ctl:
        for _ in range(16):
            minor = fcntl.ioctl(ctl, 0x4c82, 0)  # LOOP_CTL_GET_FREE
            node = loop_node(minor)
            loop = os.open(node, os.O_RDWR | os.O_NOFOLLOW)
            try:
                cfg = bytearray(304)
                struct.pack_into("=II", cfg, 0, image, 0)
                struct.pack_into("=I", cfg, 60, 4)  # LO_FLAGS_AUTOCLEAR
                fcntl.ioctl(loop, 0x4c0a, cfg)  # LOOP_CONFIGURE
            except OSError as exc:
                os.close(loop)
                if exc.errno == errno.EBUSY:
                    continue
                raise
            try:
                yield node, loop
            finally:
                os.close(loop)
            return
        raise RuntimeError("Could not secure an unused loop for the fresh image")


def initialize_workspace(workspace, pin):
    # Build only in a brand new directory, with no user access until complete.
    uid = pin["uid"]
    workspace.mkdir(mode=0o700)
    if pin["environment"] == "dev-9001":
        paths = ("files", "files/general", "files/projects", "records", "home", "state", "config", "cache")
        for name in paths:
            (workspace / name).mkdir(mode=0o700)
        for name in reversed(paths):
            os.chown(workspace / name, uid, uid)
    marker = workspace / ".m1-owner"
    marker.write_text(pin["workspace"])
    marker.chmod(0o444)
    os.chown(workspace, uid, uid)


class Volume:
    def __init__(self, stack, role, pin, enrolled_inode, image):
        self.pin = pin.copy()
        self.root = Path("/publish") / ("vol-" + role)
        self.path = Path("/images") / (role + ".ext4")
        self.image = image
        node, self.loop = stack.enter_context(attach(image))
        verify_backing(self.loop, self.image, self.path, pin)
        self.root.mkdir(mode=0o755, exist_ok=True)
        checked(LIB.mount(os.fsencode(node), os.fsencode(self.root), b"ext4", 14, b"usrquota,grpquota"))
        stack.callback(lambda: checked(LIB.umount2(os.fsencode(self.root), 0)))
        self.fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        stack.callback(os.close, self.fd)
        uid = pin["uid"]
        workspace = self.root / "workspace"
        if enrolled_inode is not None:
            require(workspace.lstat().st_ino == enrolled_inode, "Previously enrolled workspace inode changed")
        elif not workspace.exists():
            initialize_workspace(workspace, pin)
        elif pin["environment"] == "dev-9001":
            raise ValueError("Do not adopt an existing 9001 directory without an enrolled inode")
        self.pin.update(workspace_device=device(os.fstat(self.fd).st_dev), workspace_inode=workspace.lstat().st_ino)
        previous = quota_at(self.fd, quota.Q_GETQUOTA, 0, uid, quota._DiskQuota())
        require(previous.block_hard in (0, HARD_KIB), "Unexpected existing user quota")
        quota_at(self.fd, quota.Q_SETQUOTA, 0, uid, quota._DiskQuota(block_hard=HARD_KIB, valid=1))
        group(self.fd, uid, 1)
        self.inspect()

    def inspect(self):
        pin, uid = self.pin, self.pin["uid"]
        verify_backing(self.loop, self.image, self.path, pin)
        st = (self.root / "workspace").lstat()
        require(stat.S_ISDIR(st.st_mode) and stat.S_IMODE(st.st_mode) == 0o700 and
                (st.st_uid, st.st_gid) == (uid, uid) and st.st_dev ==
                os.fstat(self.fd).st_dev == os.fstat(self.loop).st_rdev and
                (device(st.st_dev), st.st_ino) == (pin["workspace_device"], pin["workspace_inode"]),
                "Workspace directory no longer matches the pinned owner, device or inode")
        marker = os.open(self.root / "workspace/.m1-owner", os.O_NOFOLLOW | os.O_NONBLOCK | os.O_RDONLY)
        try:
            info = os.fstat(marker)
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_dev == st.st_dev and
                    (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) == (0, 0, 0o444) and
                    os.read(marker, 33) == pin["workspace"].encode("ascii"), "Owner marker changed")
        finally:
            os.close(marker)
        status = quota_at(self.fd, quota.Q_XGETQSTATV, 0, uid, quota._QuotaStatusV1(version=1))
        require(status.version == 1 and status.flags & 15 == 15, "Kernel user/group enforcement disabled")
        user = quota_at(self.fd, quota.Q_GETQUOTA, 0, uid, quota._DiskQuota())
        require((user.block_hard, user.block_soft, user.inode_hard, user.inode_soft) == (HARD_KIB, 0, 0, 0),
                "Kernel user quota changed")
        gates = group(self.fd, uid)
        capacity = os.fstatvfs(self.fd)
        return dict(pin, quota_flags=status.flags, user_used_bytes=user.used_bytes, user_used_inodes=user.used_inodes,
                    volume_available_bytes=capacity.f_bavail * capacity.f_frsize,
                    volume_total_bytes=capacity.f_blocks * capacity.f_frsize,
                    volume_available_inodes=capacity.f_favail, volume_total_inodes=capacity.f_files,
                    user_hard_bytes=user.block_hard * 1024, group_used_bytes=gates.used_bytes,
                    group_used_inodes=gates.used_inodes, group_hard_inodes=gates.inode_hard,
                    group_hard_kib=gates.block_hard, group_gate="block" if gates.block_hard else "open")


def inode_space(vfs):
    # One inode per new entry. Keep 0.1% of the physical pool (at least 1,024)
    # for cleanup/metadata, and a 25% recovery margin to avoid oscillation.
    low = max(1024, (vfs.f_files + 999) // 1000)
    return dict(available_inodes=vfs.f_favail, total_inodes=vfs.f_files,
                low_inodes=low, recover_inodes=(5 * low + 3) // 4)


def space(cfg):
    path = Path("/images")
    number = device(path.stat().st_dev)
    require(number == cfg["host_media"]["device"], "Wrong physical backing mount")
    live = os.statvfs(path)
    return dict(filesystem_uuid=cfg["host_media"]["filesystem_uuid"], filesystem_type="ext4",
                available_bytes=live.f_bavail * live.f_frsize, total_bytes=live.f_blocks * live.f_frsize, **inode_space(live))


def close_all(handles):
    errors = {}
    for role, (fd, uid) in handles.items():
        try:
            group(fd, uid, 1)
        except (OSError, ValueError) as exc:
            errors[role] = str(exc)
    return errors


def fence_stale_lease(handles):
    # Only the RPC holder creates or extends deadlines. The watchdog can only
    # close quotas; closing them here is safe even if it is stuck holding its lock.
    deadline = stamp("deadline")
    now = clock()
    if deadline and (now >= deadline or now - stamp("heartbeat") >= WATCH_FRESH_SECONDS):
        if not close_all(handles):
            (ADMIN / "deadline").unlink(missing_ok=True)


def watch(cfg):
    """An independent process in another mount namespace can fence an orphaned tenant bind."""
    rows = json.loads((ADMIN / "mounted.json").read_bytes())
    handles = {}
    with contextlib.ExitStack() as stack:
        for role, pin in rows.items():
            root = Path("/publish") / ("vol-" + role)
            fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, fd)
            require(device(os.fstat(fd).st_dev) == pin["workspace_device"] and
                    (root / "workspace").lstat().st_ino == pin["workspace_inode"], "Wrong independent fence target")
            handles[role] = (fd, pin["uid"])
        try:
            while True:
                # A suspended RPC process might own the file lock. Even then its
                # lease expires. Allow an in-progress cohort update at most 1s.
                with locked(blocking=False) as held:
                    now = clock()
                    errors = {}
                    if stamp("deadline") <= now and (held or now - stamp("opening") >= 1):
                        errors = close_all(handles)
                    if errors:
                        # Keep retrying each disk independently; a partial fence is
                        # never a healthy heartbeat for the allocation authority.
                        (ADMIN / "heartbeat").unlink(missing_ok=True)
                    else:
                        publish(ADMIN / "heartbeat", str(now))
                time.sleep(.4)
        finally:
            with locked():
                (ADMIN / "heartbeat").unlink(missing_ok=True)
                close_all(handles)


def apply(cfg, volumes, action, role):
    require(action in ("space", "inspect", "open", "install", "block") and
            (role is None or (action == "inspect" and role in volumes)), "Invalid gate action or scope")
    handles = {r: (v.fd, v.pin["uid"]) for r, v in volumes.items()}
    live = space(cfg) if action != "block" else None
    available = 0 <= clock() - stamp("heartbeat") < WATCH_FRESH_SECONDS
    rows, errors = {}, {}
    started = clock()
    if action == "open":
        publish(ADMIN / "opening", str(started))
    if action in ("install", "open", "block"):
        (ADMIN / "deadline").unlink(missing_ok=True)
    try:
        if action == "open":
            require(available and live["available_bytes"] > cfg["low_bytes"]
                    and live["available_inodes"] > live["low_inodes"],
                    "Independent lease watchdog or physical headroom unavailable")
        if action in ("block", "install"):
            errors = close_all(handles)
        if action != "space":
            for key in ([role] if role else volumes):
                volume = volumes[key]
                try:
                    row = volume.inspect()
                    if action == "open" and row["group_gate"] != "open":
                        require(clock() - started < 1, "Opening the cohort exceeded its safety interval")
                        group(volume.fd, row["uid"], 0)
                        row = volume.inspect()
                    rows[key] = row
                except (OSError, ValueError) as exc:
                    errors[key] = str(exc)
        if action == "open":
            final = space(cfg)
            require(not errors and clock() - started < 1 and clock() - stamp("heartbeat") < WATCH_FRESH_SECONDS
                    and final["available_bytes"] > cfg["low_bytes"]
                    and final["available_inodes"] > final["low_inodes"], "Incomplete cohort, watchdog or low disk")
            publish(ADMIN / "deadline", str(started + LEASE_SECONDS))
    except Exception:
        if action == "open":
            close_all(handles)
        raise
    return dict(claim=cfg["claim"], deployment=cfg["deployment"], registry_sha256=cfg["registry_sha256"],
                space=live or space(cfg), watchdog_active=available, workspaces=rows, errors=errors)


def serve(cfg):
    require(os.uname().machine == "x86_64" and len(cfg["workspaces"]) in (2, 6, 11, 21), "Unsupported candidate")
    ident = cfg["host_media"]["device"]
    require(any(line.split()[2:5] == [ident, line.split()[3], "/images"] and " - ext4 " in line
                for line in Path("/proc/self/mountinfo").read_text().splitlines()), "Expected host ext4 data disk")
    with contextlib.ExitStack() as stack:
        images = detached_images(stack, cfg)
        (ADMIN / "deadline").unlink(missing_ok=True)
        (ADMIN / "heartbeat").unlink(missing_ok=True)
        pinfile = ADMIN / "workspace-inodes.json"
        old = json.loads(pinfile.read_bytes()) if pinfile.exists() else {}
        require(not old or set(old) == set(cfg["workspaces"]), "Previously enrolled cohort differs")
        volumes = {role: Volume(stack, role, pin, old.get(role), images[role]) for role, pin in cfg["workspaces"].items()}
        require(len({v.pin["filesystem_uuid"] for v in volumes.values()}) == len(volumes), "Duplicate volume")
        if not old:
            publish(pinfile, json.dumps({role: v.pin["workspace_inode"] for role, v in volumes.items()}))
        publish(ADMIN / "mounted.json", json.dumps({role: v.pin for role, v in volumes.items()}))
        os.chown(ADMIN / "mounted.json", cfg["operator"], -1)
        path = Path("/rpc/guard.sock")
        path.unlink(missing_ok=True)
        server = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
        server.bind(str(path))
        path.chmod(0o600)
        os.chown(path, cfg["operator"], -1)
        stack.callback(path.unlink, missing_ok=True)
        server.listen(128)
        server.settimeout(.5)
        handles = {r: (v.fd, v.pin["uid"]) for r, v in volumes.items()}
        try:
            while True:
                fence_stale_lease(handles)
                try:
                    connection, _ = server.accept()
                except TimeoutError:
                    continue
                with connection:
                    try:
                        connection.settimeout(1)
                        peer = struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                        require(peer[1] in (0, cfg["operator"]), "Unauthorized peer")
                        with connection.makefile("rb") as source:
                            message = json.loads(source.readline(1024))
                        require(hmac.compare_digest(message["claim"], cfg["claim"]), "Wrong guard generation")
                        with locked() as acquired:
                            require(acquired, "Quota gate lock unavailable")
                            result = apply(cfg, volumes, message["action"], message.get("role"))
                    except (ValueError, KeyError, OSError, TypeError) as exc:
                        result = {"error": str(exc)}
                    try:
                        connection.sendall(json.dumps(result).encode() + b"\n")
                    except OSError:
                        pass
        finally:
            with locked():
                close_all(handles)
                (ADMIN / "deadline").unlink(missing_ok=True)


if __name__ == "__main__":
    def stop(*_):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    os.umask(0o077)
    config = json.loads((ADMIN / "config.json").read_bytes())
    {"serve": serve, "watch": watch}[sys.argv[1]](config)
