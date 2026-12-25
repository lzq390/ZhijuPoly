#!/usr/bin/env python3
"""Read-only host budget checks and a single-output, unprivileged 9001 writer.

Run writers as standalone processes. Only probe/admit are library APIs.
The sibling workspace writer shares the internal anonymous reservation protocol.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import resource
import stat
import subprocess
import sys


MIB = 1024**2
FLOOR = 76 * 1024**3
MEMORY_FLOOR = 37952 * MIB
DATA = Path("/data")
DOCKER = Path("/var/lib/docker")
DIR = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
RESERVATION_STEP = 64 * MIB


class DiskError(RuntimeError):
    pass


def _need(condition, message):
    if not condition:
        raise DiskError(message)


def _devices():
    docker_root = subprocess.run(
        ["/usr/bin/docker", "--host", "unix:///var/run/docker.sock", "info", "--format", "{{.DockerRootDir}}"],
        env={"PATH": "/usr/bin:/bin"}, check=True, capture_output=True, text=True, timeout=10,
    ).stdout.strip()
    _need(docker_root == str(DOCKER) and DOCKER.resolve(strict=True) == DOCKER, "unexpected Docker root")
    docker, data = DOCKER.stat().st_dev, DATA.stat().st_dev
    _need(docker == os.stat("/").st_dev and docker != data, "expected separate Docker and data filesystems")
    mounts = [line.split() for line in Path("/proc/self/mountinfo").read_text().splitlines()]
    for path, dev in (("/", docker), (str(DATA), data)):
        entries = [row for row in mounts if row[4] == path]
        _need(len(entries) == 1, "ambiguous host mount")
        row = entries[0]
        _need(row[2] == f"{os.major(dev)}:{os.minor(dev)}" and row[3] == "/" and
              row[row.index("-") + 1] == "ext4" and "rw" in row[5].split(","), "unexpected host media")
    return docker, data


def _sample(devices):
    mem = re.search(r"^MemAvailable:\s*(\d+) kB$", Path("/proc/meminfo").read_text(), re.MULTILINE)
    _need(mem, "missing MemAvailable")
    result = dict(floor_bytes=FLOOR, memory_floor_bytes=MEMORY_FLOOR,
                  available_memory_bytes=int(mem[1]) * 1024)
    for path, key, device in zip((DOCKER, DATA), ("docker", "data"), devices, strict=True):
        _need(path.stat().st_dev == device, "host filesystem changed")
        fs = os.statvfs(path)
        result[key + "_free_bytes"] = fs.f_bavail * fs.f_frsize
    return result


def probe():
    """Return a point-in-time observation. This does not reserve disk space."""
    return _sample(_devices())


def _check(row, remaining, overhead, memory_extra=0):
    _need(row["docker_free_bytes"] >= FLOOR, "Docker disk below floor")
    _need(row["available_memory_bytes"] >= MEMORY_FLOOR + memory_extra, "MemAvailable below floor")
    _need(row["data_free_bytes"] >= FLOOR + remaining + overhead, "insufficient data disk reserve")


def _budget(data_bytes, docker_bytes):
    _need(type(docker_bytes) is int and docker_bytes == 0, "Docker writes need independent hard limits")
    _need(type(data_bytes) is int and 0 <= data_bytes < 2**63, "invalid data disk budget")
    # Include directory, block rounding and extent metadata outside the file's
    # logical byte limit. Check actual free space again after every reservation.
    return 8 * MIB + (data_bytes + 99) // 100 if data_bytes else 0


def admit(*, data_bytes, docker_bytes=0):
    """Check the full logical peak. This never authorizes unrestricted writers."""
    overhead = _budget(data_bytes, docker_bytes)
    row = probe()
    _check(row, data_bytes, overhead)
    return dict(row, data_bytes=data_bytes, metadata_margin_bytes=overhead)


def admit_outputs(sizes, *, docker_bytes=0):
    """Charge each concurrently retained output, including its own metadata."""
    _budget(0, docker_bytes)
    total = overhead = count = 0
    for size in sizes:
        overhead += _budget(size, 0)
        _need(size > 0, "expected a positive output limit")
        total += size
        count += 1
    _need(count and total + overhead < 2**63, "invalid aggregate output budget")
    row = probe()
    _check(row, total, overhead)
    return dict(row, outputs=count, data_bytes=total, metadata_margin_bytes=overhead,
                data_remaining_above_floor=row["data_free_bytes"] - FLOOR - total - overhead)


def _mount_id(fd):
    match = re.search(r"^mnt_id:\s*(\d+)$", Path(f"/proc/self/fdinfo/{fd}").read_text(), re.M)
    _need(match, "mount identity unavailable")
    return int(match[1])


def _target(stack, data_fd, path):
    _need(path.is_absolute() and path.is_relative_to(DATA) and ".." not in path.parts, "invalid output path")
    parts = path.relative_to(DATA).parts
    _need(len(parts) >= 3 and parts[0] == "lzq" and re.fullmatch(r"dev9001-output-[a-zA-Z0-9_-]+", parts[1])
          and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", parts[-1]), "expected private 9001 output")
    parent = data_fd
    for index, name in enumerate(parts[:-1]):
        parent = os.open(name, DIR, dir_fd=parent)
        stack.callback(os.close, parent)
        meta = os.fstat(parent)
        _need(_mount_id(parent) == _mount_id(data_fd) and meta.st_uid == os.geteuid() and
              (index == 0 or stat.S_IMODE(meta.st_mode) == 0o700), "unsafe output directory")
    _need(not os.path.lexists(path), "output already exists")
    return parent


def _hard_limit(size):
    # Both limits are lowered for this short-lived writer only. A programming
    # error in the streaming loop must still hit a kernel-enforced ceiling.
    for limit in resource.getrlimit(resource.RLIMIT_FSIZE):
        _need(limit == resource.RLIM_INFINITY or limit >= size, "existing file size limit is lower")
    resource.setrlimit(resource.RLIMIT_FSIZE, (size, size))
    _need(resource.getrlimit(resource.RLIMIT_FSIZE) == (size, size), "file size limit not installed")


def _stream(fd, source, limit, expected, check):
    digest = hashlib.sha256()
    count = 0
    while True:
        chunk = source.read(min(MIB, limit - count + 1))
        if chunk == b"":
            break
        _need(chunk and len(chunk) <= limit - count, "input exceeds its reserved limit")
        check()
        _need(os.write(fd, chunk) == len(chunk), "short output write")
        count += len(chunk)
        digest.update(chunk)
    _need(count > 0, "empty input")
    if expected is not None:
        _need(count == limit and digest.hexdigest() == expected, "restore length or digest mismatch")
    os.ftruncate(fd, count)
    return count, digest.hexdigest()


def _require_operator():
    _need(os.getuid() == os.geteuid() == 1001 and os.getgid() == os.getegid() == 1001, "unexpected operator")


def _write(path, kind, size, source, expected=None):
    """Irreversibly lowers RLIMIT_FSIZE. Only call from the dedicated writer CLI."""
    _need(type(size) is int and size > 0 and kind in ("archive", "restore", "media"), "invalid output kind or limit")
    if kind == "restore":
        _need(expected and re.fullmatch("[0-9a-f]{64}", expected), "expected restore SHA-256")
    elif kind == "media":
        _need(size % 4096 == 0, "raw disk size must be a multiple of 4096")

    def fill(fd, check):
        return (size, None) if kind == "media" else _stream(fd, source, size, expected, check)

    return _store(path, kind, size, fill)


def _store(path, kind, size, fill, memory_extra=0):
    """One preallocated anonymous file shared only by the two trusted CLIs."""
    _require_operator()
    overhead = _budget(size, 0)
    _need(size > 0, "invalid output limit")
    devices = _devices()
    with ExitStack() as stack:
        data_fd = os.open(DATA, DIR)
        stack.callback(os.close, data_fd)
        _need(os.fstat(data_fd).st_dev == devices[1], "data device changed")
        fcntl.flock(data_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        parent = _target(stack, data_fd, path)
        _check(_sample(devices), size, overhead, memory_extra)
        _hard_limit(size)
        fd = os.open(".", os.O_TMPFILE | os.O_RDWR | os.O_CLOEXEC, 0o600, dir_fd=parent)
        stack.callback(os.close, fd)
        for offset in range(0, size, RESERVATION_STEP):
            _check(_sample(devices), size - offset, overhead, memory_extra)
            os.posix_fallocate(fd, offset, min(size - offset, RESERVATION_STEP))
        os.fsync(fd)
        meta = os.fstat(fd)
        _need(meta.st_size == size and meta.st_blocks * 512 >= size and meta.st_nlink == 0,
              "incomplete output reservation")

        def check(extra=0):
            _check(_sample(devices), 0, 0, extra)

        check(memory_extra)
        count, sha = fill(fd, check)
        _need(0 < count <= size, "invalid output size")
        os.fsync(fd)
        meta = os.fstat(fd)
        _need(meta.st_size == count and meta.st_blocks * 512 >= count and meta.st_nlink == 0 and
              stat.S_IMODE(meta.st_mode) == 0o600, "output reservation or metadata changed")
        again = _target(stack, data_fd, path)
        _need(os.path.samestat(os.fstat(again), os.fstat(parent)), "output directory changed")
        check()
        # O_TMPFILE disappears on failure or interruption. linkat publishes the
        # complete inode without replacement, even with racing destinations.
        os.link(f"/proc/self/fd/{fd}", path.name, dst_dir_fd=parent, follow_symlinks=True)
        os.fsync(parent)
        _need(os.path.samestat(os.stat(path, follow_symlinks=False), meta) and os.fstat(fd).st_nlink == 1,
              "published output identity changed")
        check()
        return dict(kind=kind, limit_bytes=size, size_bytes=count, sha256=sha,
                    allocated_bytes=meta.st_blocks * 512, device=meta.st_dev, inode=meta.st_ino)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    actions = parser.add_subparsers(dest="kind", required=True)
    budget = actions.add_parser("probe", allow_abbrev=False)
    sizes = budget.add_mutually_exclusive_group()
    sizes.add_argument("--data-bytes", type=int, default=0)
    sizes.add_argument("--output-bytes", type=int, action="append",
                       help="repeat for every output retained at the same time")
    budget.add_argument("--docker-bytes", type=int, default=0)
    for name in ("archive", "restore", "media"):
        action = actions.add_parser(name, allow_abbrev=False)
        action.add_argument("--output", type=Path, required=True)
        action.add_argument("--bytes", type=int, dest="size", required=True)
        if name == "restore":
            action.add_argument("--sha256", required=True)
    args = parser.parse_args()
    try:
        if args.kind == "probe" and args.output_bytes is not None:
            report = admit_outputs(args.output_bytes, docker_bytes=args.docker_bytes)
        elif args.kind == "probe":
            report = admit(data_bytes=args.data_bytes, docker_bytes=args.docker_bytes)
        else:
            report = _write(args.output, args.kind, args.size, sys.stdin.buffer, getattr(args, "sha256", None))
        print(json.dumps(report, sort_keys=True))
        return 0
    except DiskError as exc:
        print(str(exc), file=sys.stderr)
    except (OSError, ValueError, subprocess.SubprocessError):
        print("9001 disk operation failed. Verify retained outputs before retrying.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
