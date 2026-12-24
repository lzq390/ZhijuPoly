#!/usr/bin/env python3
"""Offline 9001 Docker build or tree restore in a disposable, disk-bounded guest."""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import ctypes
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import resource
import selectors
import stat
import struct
import subprocess
import sys
import tarfile
import time

if __package__:
    from . import dev9001_disk as disk
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import dev9001_disk as disk

need = disk._need
MIB = disk.MIB
ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/nonexistent", "LC_ALL": "C"}
BOOT = """#!/bin/busybox sh
set -eu
export PATH=/usr/bin:/bin
/bin/busybox mount -t proc proc /proc
/bin/busybox mount -t sysfs sysfs /sys
/bin/busybox mount -t devtmpfs devtmpfs /dev
exec 3>/dev/ttyS0 </dev/null >/dev/null 2>&1
stage=boot
trap 'echo DEV9001_FAILED "$stage" >&3; /bin/busybox poweroff -f' EXIT
/bin/busybox --install -s /bin
mkdir -p /work /tmp /var /run /dev/pts
mount -t devpts devpts /dev/pts
"""
RESTORE = """
stage=mount
mount -t ext4 -o nodev,nosuid,noexec,nodiscard /dev/vda /work
stage=restore
mkdir /work/tree
/usr/bin/tar -xf /dev/vdb -C /work/tree --numeric-owner --same-permissions --keep-old-files
sync
stage=compare
/usr/bin/tar -df /dev/vdb -C /work/tree --numeric-owner
result=tree
"""
BUILD = """
stage=mount
mount -t ext4 -o nodiscard /dev/vda1 /work
mount -t cgroup2 none /sys/fs/cgroup
ip link set lo up
for d in var tmp run; do mkdir /work/$d; mount --bind /work/$d /$d; done
ln -s /run /var/run
chmod 1777 /tmp
mkdir -p /work/home /var/log /dev/shm
mount -t tmpfs -o size=64m tmpfs /dev/shm
export HOME=/work/home DOCKER_HOST=unix:///run/docker.sock DOCKER_BUILDKIT=1
stage=daemon
dockerd --host "$DOCKER_HOST" --storage-driver=vfs --feature containerd-snapshotter=false \
  --data-root /var/lib/docker --exec-root /run/docker --exec-opt native.cgroupdriver=cgroupfs \
  --bridge=none --iptables=false --ip6tables=false --ip-masq=false --ip-forward=false \
  --userland-proxy=false --log-driver=none >/var/log/daemon 2>&1 &
daemon=$!
i=0
until [ "$(docker info --format '{{.DockerRootDir}} {{.Driver}}')" = '/var/lib/docker vfs' ]; do
  kill -0 "$daemon"
  i=$((i + 1))
  [ "$i" -le 180 ]
  sleep 1
done
stage=bases
docker image load </dev/vdc
stage=build
docker build --network none --pull=false --file "$file" --tag "dev9001:$rev" \
  --label "org.opencontainers.image.revision=$rev" --label "com.nexpoly.source.tree=$tree" \
  - </dev/vdb >/var/log/build 2>&1
stage=export
id=$(docker image inspect --format '{{.Id}}' "dev9001:$rev")
docker image save "dev9001:$rev" > /work/image.tar
len=$(stat -c %s /work/image.tar)
[ "$len" -gt 0 ] && [ "$len" -le "$cap" ] || exit 1
digest=$(sha256sum /work/image.tar)
dd if=/work/image.tar of=/dev/vda2 bs=1M conv=fsync
result="$id $len ${digest%% *}"
stage=stop
kill -TERM "$daemon"
wait "$daemon"
for d in run tmp var; do umount /$d; done
"""
FINISH = """
stage=flush
sync
umount /work
trap - EXIT
echo DEV9001_OK "$result" >&3
/bin/busybox poweroff -f
"""


def _initrd(stack, script, build):
    """Newc archive in sealed memory. Never copy host configuration or credentials."""
    if build:
        # runc needs pivot_root, which Linux forbids on the initial rootfs.
        script = script.replace("set -eu", """set -eu
if [ "$#" -eq 0 ]; then
  /bin/busybox mkdir /newroot
  /bin/busybox mount -t tmpfs -o size=512m tmpfs /newroot
  /bin/busybox cp -a /bin /usr /lib /lib64 /dev /etc /init /sys /proc /newroot/
  exec /bin/busybox switch_root /newroot /init guest
fi""", 1)
    # Some Linux builds of Python 3.11 omit the memfd macros. Linux x86_64 ABI.
    fd = ctypes.CDLL(None).memfd_create(b"dev9001-init", 3)  # CLOEXEC | ALLOW_SEALING
    need(fd >= 0, "cannot allocate guest initramfs")
    stack.callback(os.close, fd)
    entries = set()

    def add(name, mode, data=b"", major=0, minor=0):
        if name in entries:
            return
        if "/" in name:
            add(name.rsplit("/", 1)[0], stat.S_IFDIR | 0o755)
        entries.add(name)
        fields = (len(entries), mode, 0, 0, 1, 0, len(data), 0, 0, major, minor, len(name) + 1, 0)
        header = ("070701" + "".join(f"{x:08x}" for x in fields) + name).encode() + b"\0"
        for part in (header, data):
            out.write(part)
            out.write(b"\0" * (-len(part) % 4))
        need(out.tell() <= 384 * MIB, "guest initramfs too large")

    def trusted(path, dest=None):
        meta = path.stat()
        need(meta.st_uid == 0 and not meta.st_mode & 0o022 and stat.S_ISREG(meta.st_mode)
             and meta.st_size <= 128 * MIB, "unsafe guest tool")
        add(dest or str(path).lstrip("/"), stat.S_IFREG | 0o755, path.read_bytes())

    with os.fdopen(fd, "wb", closefd=False) as out:
        for name in ("proc", "sys"):
            add(name, stat.S_IFDIR | 0o755)
        add("dev/console", stat.S_IFCHR | 0o600, major=5, minor=1)
        add("etc/passwd", stat.S_IFREG | 0o644, b"root:x:0:0:root:/work/home:/bin/sh\n")
        add("etc/group", stat.S_IFREG | 0o644, b"root:x:0:\ndocker:x:999:\n")
        add("etc/hosts", stat.S_IFREG | 0o644, b"127.0.0.1 localhost\n")
        add("etc/resolv.conf", stat.S_IFREG | 0o644)
        add("etc/mtab", stat.S_IFLNK | 0o777, b"/proc/self/mounts")
        add("init", stat.S_IFREG | 0o755, script.encode())
        trusted(Path("/usr/bin/busybox"), "bin/busybox")
        tools = ["bin/tar"]
        if build:
            tools.extend(["bin/docker", "bin/dockerd", "bin/containerd", "bin/containerd-shim-runc-v2",
                          "bin/runc", "libexec/docker/cli-plugins/docker-buildx"])
        for tool in tools:
            path = Path("/usr") / tool
            trusted(path)
            result = subprocess.run(["/usr/bin/ldd", str(path)], env=ENV, capture_output=True,
                                    text=True, timeout=10)
            need((result.returncode == 0 and "not found" not in result.stdout)
                 or "not a dynamic executable" in result.stderr, "missing guest dependency")
            for library in re.findall(r"(/[^\s()]+) \(0x", result.stdout):
                trusted(Path(library))
        add("TRAILER!!!", 0)
    fcntl.fcntl(fd, 1033, 15)  # F_ADD_SEALS, lock seals/size/contents
    need(fcntl.fcntl(fd, 1034) == 15, "unsealed guest initramfs")
    return fd


def _prepare(fd, work_mib, export_mib):
    # Build uses two non-overlapping partitions on ONE raw disk. The guest cannot
    # grow the file. Restore uses the entire raw as a standalone ext4 filesystem.
    if export_mib:
        table = bytearray(512)
        for i, (start, size) in enumerate(((1, work_mib), (1 + work_mib, export_mib))):
            struct.pack_into("<B3xB3xII", table, 446 + 16 * i, 0, 0x83, start * 2048, size * 2048)
        table[510:] = b"\x55\xaa"
        need(os.pwrite(fd, table, 0) == 512, "short partition table write")
    offset = MIB if export_mib else 0
    subprocess.run(["/usr/sbin/mke2fs", "-q", "-F", "-t", "ext4", "-b", "4096", "-m", "0",
                    "-E", f"nodiscard,offset={offset}", f"/proc/self/fd/{fd}", str(work_mib * 256)],
                   env=ENV, pass_fds=(fd,), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, check=True, timeout=120)


def _command(ram, kernel, initrd, drives):
    cmd = ["/usr/bin/qemu-system-x86_64", "-no-user-config", "-nodefaults", "-machine",
           "q35,accel=tcg", "-cpu", "max", "-m", str(ram), "-smp", "2", "-no-reboot", "-net", "none",
           "-display", "none", "-monitor", "none", "-serial", "stdio", "-sandbox",
           "on,obsolete=deny,elevateprivileges=deny,spawn=deny,resourcecontrol=deny",
           "-kernel", f"/proc/self/fd/{kernel}", "-initrd", f"/proc/self/fd/{initrd}",
           "-append", "console=ttyS0 quiet loglevel=0 panic=1 cgroup_no_v1=all"]
    for i, fd in enumerate(drives):
        ro = "on" if i else "off"
        cmd += ["-drive", f"file=/proc/self/fd/{fd},format=raw,if=none,id=d{i},readonly={ro},"
                "cache=none,discard=ignore,detect-zeroes=off",
                "-device", f"virtio-blk-pci,drive=d{i},discard=off,write-zeroes=off"]
    return cmd


def _boot(ram, kernel, initrd, drives, check):
    cmd = _command(ram, kernel, initrd, drives)
    deadline = time.monotonic() + 7200
    transcript = bytearray()
    with subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          env=ENV, pass_fds=(kernel, initrd, *drives)) as guest:
        try:
            with selectors.DefaultSelector() as events:
                events.register(guest.stdout, selectors.EVENT_READ)
                while True:
                    check()
                    need(time.monotonic() < deadline, "guest timeout")
                    if events.select(1):
                        chunk = os.read(guest.stdout.fileno(), 4096)
                        if not chunk:
                            break
                        transcript.extend(chunk)
                        need(len(transcript) <= 65536, "guest console overflow")
            need(guest.wait(timeout=10) == 0, "guest exited unsuccessfully")
        finally:
            if guest.poll() is None:
                guest.kill()
    lines = [line for line in transcript.splitlines() if line.startswith(b"DEV9001_")]
    if len(lines) == 1:
        failure = re.fullmatch(rb"DEV9001_FAILED (boot|mount|restore|compare|daemon|bases|build|export|stop|flush)",
                               lines[0])
        if failure:
            raise disk.DiskError("guest failed at " + failure[1].decode("ascii"))
    need(len(lines) == 1 and lines[0].startswith(b"DEV9001_OK "), "missing guest success receipt")
    return lines[0].removeprefix(b"DEV9001_OK ").decode("ascii")


def _digest(fd, check):
    result = hashlib.sha256()
    offset = 0
    while chunk := os.pread(fd, MIB, offset):
        result.update(chunk)
        offset += len(chunk)
        if offset % disk.RESERVATION_STEP == 0:
            check()
    check()
    return result.hexdigest()


def _input(stack, path, sha, check, kernel=False):
    need(re.fullmatch("[0-9a-f]{64}", sha) and path.is_absolute() and path.resolve(strict=True) == path,
         "expected pinned absolute input")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    stack.callback(os.close, fd)
    meta = os.fstat(fd)
    need(stat.S_ISREG(meta.st_mode) and meta.st_uid in (0, os.getuid()) and meta.st_nlink == 1 and
         not meta.st_mode & 0o077 and meta.st_size > 0 and
         (meta.st_size <= 64 * MIB if kernel else meta.st_size % 512 == 0), "unsafe input file")
    fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)

    def verify():
        now = os.fstat(fd)
        need((meta.st_size, meta.st_ctime_ns) == (now.st_size, now.st_ctime_ns)
             and os.path.samestat(now, path.lstat()), "input changed during operation")

    need(_digest(fd, check) == sha, "input digest mismatch")
    verify()
    return fd, verify


def _tree(fd, capacity, check):
    # Deliberately do not invoke a decompressing parser or extract on this host.
    end = os.fstat(fd).st_size
    pos = used = members = 0
    while pos + 1024 <= end:
        block = os.pread(fd, 512, pos)
        if block == bytes(512):
            need(used and members, "empty tree")
            while pos < end:
                tail = os.pread(fd, MIB, pos)
                need(tail and not any(tail), "trailing data in tree")
                pos += len(tail)
                check()
            return members
        need(block[257:263] == b"ustar\0", "expected plain ustar archive")
        member = tarfile.TarInfo.frombuf(block, "utf-8", "strict")
        need(member.type in (tarfile.REGTYPE, tarfile.DIRTYPE) and member.size >= 0 and
             (member.isfile() or not member.size) and not member.mode & 0o7000 and
             not any(x in ("", ".", "..") for x in member.name.split("/")), "unsafe tree member")
        used += member.size
        pos += 512 + (member.size + 511) // 512 * 512
        members += 1
        need(used <= capacity and members <= 1_000_000, "tree exceeds workspace limits")
        if members % 4096 == 0:
            check()
    raise disk.DiskError("incomplete tree archive")


def _compact(fd, receipt, work, cap, check):
    match = re.fullmatch(r"(sha256:[0-9a-f]{64}) ([1-9][0-9]{0,12}) ([0-9a-f]{64})", receipt)
    need(match and int(match[2]) <= cap, "invalid image export receipt")
    length = int(match[2])

    class Tail:
        consumed = 0

        def read(self, size):
            data = os.pread(fd, min(size, length - self.consumed), work + MIB + self.consumed)
            self.consumed += len(data)
            return data

    os.lseek(fd, 0, os.SEEK_SET)
    size, sha = disk._stream(fd, Tail(), length, match[3], check)
    return size, sha, match[1]


def run(args):
    build = args.kind == "build"
    work = args.workspace_mib
    cap = args.export_mib if build else 0
    size = (work + cap + int(build)) * MIB
    need(work >= (1024 if build else 64) and size < 2**41, "invalid workspace capacity")
    script = RESTORE
    if build:
        need(cap > 0 and re.fullmatch("[0-9a-f]{40}", args.revision) and
             re.fullmatch("[0-9a-f]{40}", args.tree) and
             re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_./-]{0,254}", args.dockerfile) and
             ".." not in args.dockerfile.split("/"), "invalid image build arguments")
        script = (f"rev={args.revision}\ntree={args.tree}\nfile={args.dockerfile}\ncap={cap * MIB}\n" + BUILD)
    ram = 4096 if build else 512
    details = {"input_sha256": args.input_sha256, "kernel_sha256": args.kernel_sha256}
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))

    def fill(fd, check):
        def reserved():
            meta = os.fstat(fd)
            need(meta.st_size == size and meta.st_blocks * 512 >= size and not meta.st_nlink,
                 "lost workspace reservation")
            check()

        with ExitStack() as stack:
            kernel, verify_kernel = _input(stack, args.kernel, args.kernel_sha256, check, True)
            source, verify_source = _input(stack, args.input, args.input_sha256, check)
            drives = [fd, source]
            if build:
                bases, verify_base = _input(stack, args.bases, args.bases_sha256, check)
                drives.append(bases)
            else:
                details["members"] = _tree(source, size, check)
            initrd = _initrd(stack, BOOT + script + FINISH, build)
            _prepare(fd, work, cap)
            reserved()
            check((ram + 1024) * MIB)
            receipt = _boot(ram, kernel, initrd, drives, reserved)
            os.fsync(fd)
            reserved()
            verify_source()
            verify_kernel()
            if build:
                verify_base()
                count, sha, image = _compact(fd, receipt, work * MIB, cap * MIB, check)
                details.update(image_id=image, bases_sha256=args.bases_sha256, revision=args.revision,
                               tree=args.tree, dockerfile=args.dockerfile)
                return count, sha
            need(receipt == "tree", "unexpected tree receipt")
            return size, _digest(fd, check)

    result = disk._store(args.output, args.kind, size, fill, memory_extra=(ram + 2048) * MIB)
    return {**result, **details}


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    actions = parser.add_subparsers(dest="kind", required=True)
    for mode in ("build", "restore-tree"):
        action = actions.add_parser(mode, allow_abbrev=False)
        for key in (("kernel", "input", "bases") if mode == "build" else ("kernel", "input")):
            action.add_argument("--" + key, type=Path, required=True)
            action.add_argument("--" + key + "-sha256", required=True)
        action.add_argument("--workspace-mib", type=int, required=True)
        action.add_argument("--output", type=Path, required=True)
        if mode == "build":
            action.add_argument("--export-mib", type=int, required=True)
            action.add_argument("--revision", required=True)
            action.add_argument("--tree", required=True)
            action.add_argument("--dockerfile", default="Dockerfile")
    args = parser.parse_args()
    try:
        print(json.dumps(run(args), sort_keys=True))
        return 0
    except disk.DiskError as exc:
        print(str(exc), file=sys.stderr)
    except (OSError, ValueError, subprocess.SubprocessError, tarfile.TarError):
        print("9001 offline workspace failed. Verify retained outputs before retrying.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
