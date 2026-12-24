"""Provision and operate disposable host ext4 shadow volumes for a registered candidate."""
import argparse
from contextlib import ExitStack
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
from uuid import uuid4

import quota

OPS = Path(__file__).resolve().parent
# Locally staged python:3.12-slim-bookworm used by the live host quota and recovery tests.
IMAGE = "sha256:d50fb7611f86d04a3b0471b46d7557818d88983fc3136726336b2a4c657aa30b"


def run(*args, **kwargs):
    return subprocess.run(list(map(str, args)), check=True, **kwargs)


def device(number):
    return f"{os.major(number)}:{os.minor(number)}"


def fresh_9001(root, registry, data):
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
    check_backing(root, registry, data, parent, policy)
    owners = profile["owners"]
    dev.create_exclusive(registry / "dev9001-source.json", dev.source_record(root, profile))
    return dict(deployment=profile["deployment"], registry_sha256=hashlib.sha256(os.fsencode(registry)).hexdigest(),
                filesystem_uuids={role: owner["filesystem_uuid"] for role, owner in owners.items()}), policy


def check_backing(root, registry, data, parent, policy):
    profile = data["dev9001"]
    node = (Path("/dev/disk/by-uuid") / policy["filesystem_uuid"]).stat()
    types = {line.split(" - ", 1)[1].split()[0] for line in Path("/proc/self/mountinfo").read_text().splitlines()
             if line.split()[2] == device(parent.st_dev)}
    if (not stat.S_ISBLK(node.st_mode) or parent.st_dev != node.st_rdev or types != {"ext4"}
            or registry.stat().st_dev == parent.st_dev):
        raise ValueError("Expected the dedicated 9001 ext4 backing disk, separate from the registry")
    owners = profile["owners"]
    free = os.statvfs(root.parent)
    reserve = max(policy["recover_bytes"], data["capacity"]["volume_free_floor_mib"] * 1024**2)
    if free.f_bavail * free.f_frsize < reserve + len(owners) * 3 * 1024**3:
        raise ValueError("Insufficient space for all 9001 volumes and the recovery floor")
    sys.path.insert(0, str(OPS.parents[1] / "scripts"))
    import openscience_per_user_dev as manager
    manager.check_candidate_headroom(profile["max_active"], manager.validated_capacity(data["capacity"]),
                                     [free.f_bavail * free.f_frsize // 1024**2], [device(parent.st_dev)])


def prepare(root, registry):
    if root != root.resolve() or registry != registry.resolve():
        raise ValueError("Expected canonical absolute paths")
    data = json.loads((registry / "registry.json").read_bytes())
    if "dev9001" in data:
        import dev9001_registry as dev
        if stat.S_IMODE(registry.stat().st_mode) != 0o700 or registry.stat().st_uid != os.getuid():
            raise ValueError("Expected a private 9001 registry")
        with (registry / "supervisor.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            data = dev.read(registry / "registry.json")
            claim, policy = fresh_9001(root, registry, data)
            return _prepare(root, registry, data, claim, policy)
    if any(row.get("environment") == "dev-9001" for row in data["candidate_owners"].values()):
        raise ValueError("Missing 9001 storage plan")
    return _prepare(root, registry, data, data["native_claim"], data["disk_watermark"])


def _prepare(root, registry, data, claim, policy):
    root.mkdir(mode=0o700)  # never format or clean an existing staging directory
    for name in ("admin", "rpc", "published", "images"):
        (root / name).mkdir(mode=0o700)
    owners = data["candidate_owners"]
    image_device = (root / "images").stat().st_dev
    node = (Path("/dev/disk/by-uuid") / policy["filesystem_uuid"]).stat()
    if (not stat.S_ISBLK(node.st_mode) or node.st_rdev != image_device
            or registry.stat().st_dev == image_device
            or set(owners) != set(claim["filesystem_uuids"])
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
        with file.open("xb") as image:
            image.truncate(3 * 1024**3)
        run("mkfs.ext4", "-q", "-m", "0", "-O", "quota", "-E", "quotatype=usrquota:grpquota",
            "-L", label, "-U", fs_uuid, file)
        rows[role] = dict(identity, filesystem_uuid=fs_uuid, volume_label=label, file=str(file),
                          inode=file.stat().st_ino, device=device(image_device),
                          source=str(root / "published" / ("vol-" + role) / "workspace"))
    config = dict(format=1, claim=secrets.token_hex(32), deployment=claim["deployment"],
                  registry_sha256=claim["registry_sha256"], operator=os.getuid(),
                  socket=str(root / "rpc/guard.sock"), host_media=dict(filesystem_uuid=policy["filesystem_uuid"],
                  filesystem_type="ext4", device=device(image_device)), low_bytes=policy["low_bytes"],
                  name="nexpoly-direct-" + secrets.token_hex(6), workspaces=rows)
    (root / "admin/config.json").write_text(json.dumps(config, indent=2))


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
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("action", choices=["prepare", "start", "stop"])
    cli.add_argument("--root", type=Path, required=True)
    cli.add_argument("--registry", type=Path)
    args = cli.parse_args()
    if args.action == "prepare":
        if args.registry is None:
            cli.error("prepare requires --registry")
        prepare(args.root, args.registry)
    else:
        {"start": start, "stop": stop}[args.action](args.root)
