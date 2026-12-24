"""Tiny offline fixture archives only. Execute inside one disposable UID's data bind."""
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
import sys
import tarfile

ROOT = Path('/data')
MAX_SIZE = 96 * 1024**2
MAX_ITEMS = 12000
LAYOUT = {"files", "files/general", "files/projects", "records", "home", "state", "config", "cache"}


def check(path):
    st = path.lstat()
    if (st.st_dev != ROOT.stat().st_dev or st.st_uid != os.getuid() or st.st_gid != os.getgid()
            or (not stat.S_ISDIR(st.st_mode) and not (stat.S_ISREG(st.st_mode) and st.st_nlink == 1))
            or st.st_mode & 0o7000):
        raise ValueError("Unexpected test volume entry")
    return st


def inventory():
    total, rows = 0, {}
    for directory, dirs, files in os.walk(ROOT, onerror=fail_walk):
        for name in dirs + files:
            path = Path(directory) / name
            relative = str(path.relative_to(ROOT))
            if relative == '.m1-owner':
                continue
            st = check(path)
            digest = None
            if stat.S_ISREG(st.st_mode):
                total += st.st_size
                if total > MAX_SIZE:
                    raise ValueError("Run limited to small test volumes")
                digest = sha256(path.read_bytes()).hexdigest()
            rows[relative] = [stat.S_IMODE(st.st_mode), digest]
            if len(rows)>MAX_ITEMS:
                raise ValueError("Too many fixture entries")
    return rows


def fail_walk(exc):
    raise exc


def pack():
    rows = inventory()
    with tarfile.open(mode="w|", fileobj=sys.stdout.buffer) as output:
        for name in sorted(rows):
            output.add(ROOT / name, arcname=name, recursive=False)
    if rows != inventory():
        raise ValueError("Source changed during backup")


def restore():
    before = inventory()
    if set(before) != LAYOUT or any(x[1] is not None for x in before.values()):
        raise ValueError("Only restore into the new default layout")
    seen = set()
    total = 0
    os.umask(0o077)
    with tarfile.open(mode="r|", fileobj=sys.stdin.buffer) as stream:
        for member in stream:
            key = member.name
            path = Path(key)
            total += member.size
            if (path.is_absolute() or not path.parts or ".." in path.parts or str(path)!=key
                    or key in seen or key=='.m1-owner' or member.uid!=os.getuid() or member.gid!=os.getgid()
                    or len(seen)>=MAX_ITEMS or member.size<0 or total>MAX_SIZE or member.mode & ~0o777
                    or not (member.isdir() or member.isreg()) or member.linkname or member.sparse):
                raise ValueError("Unexpected test archive member")
            seen.add(key)
            target = ROOT / path
            if member.isdir():
                target.mkdir(mode=0o700, exist_ok=key in before)
            else:
                with stream.extractfile(member) as payload, target.open("xb") as out:
                    while chunk := payload.read(65536):
                        out.write(chunk)
                    out.flush()
                    os.fsync(out.fileno())
            target.chmod(member.mode)
            check(target)
    if not LAYOUT <= seen or set(inventory()) != seen:
        raise ValueError("Incomplete test directory")
    for directory, _, _ in os.walk(ROOT, topdown=False):
        fd = os.open(directory, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def report(rows):
    files = {k: v[1] for k, v in rows.items() if v[1] is not None}
    return dict(files=len(files), entries=len(rows),
                tree=sha256(json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
                visible={x:files.get('files/general/'+x) for x in ('same.txt','extra.txt')})


if __name__ == "__main__":
    op = sys.argv[1]
    sys.argv[1:] = sys.argv[2:]
    if os.getuid() == 0 or sys.argv[1] != '/data':
        raise ValueError("Expected the private UID helper")
    # Validate the actual kernel mount using the same check as the workspace.
    exec(Path('/client.py').read_text(), {})
    if op == 'backup':
        pack()
    elif op == 'checkpoint':
        path = ROOT / 'files/general/same.txt'
        check(path)
        print(sha256(path.read_bytes()).hexdigest())
    elif op in ('restore','inspect'):
        if op == 'restore':
            restore()
        print(json.dumps(report(inventory())))
    else:
        raise ValueError("Unknown fixture archive action")
