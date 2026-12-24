"""Attest holder-owned ext4 mounts for the isolated twenty-account development station."""

import json
import os
from pathlib import Path
import re
import stat
from uuid import UUID

from openscience_per_user_dev import pilot_module, validate_quota_binding


PIN_FIELDS = ("file", "source", "device", "inode", "filesystem_uuid", "workspace_device", "workspace_inode",
              "uid", "workspace", "user_id", "volume_label")
HARD_BYTES = 2_000_000_000

# Runs under the authenticated workspace UID in both a read-only preflight helper and the actual backend.
# The guard independently pins the loop device, backing inode, filesystem UUID and enforced kernel quotas.
CLIENT_CHECK = """
import os, stat, sys
from pathlib import Path
_mark = globals().get("_resident_phase", lambda name: None)
_mark("mount")
root, device, inode, workspace, owner = sys.argv[1:]
uid = int(owner)
rows = [line.split() for line in Path('/proc/self/mountinfo').read_text().splitlines()]
matches = [line for line in rows if line[4] == root]
if len(matches) != 1 or any(line[4].startswith(root + '/') for line in rows):
    raise SystemExit('Expected one private workspace mount without nested mounts')
line = matches[0]
fs_type, _, super_options = line[line.index('-') + 1:]
if (line[2:4] != [device, '/workspace'] or fs_type != 'ext4'
        or not {'rw', 'usrquota', 'grpquota'} <= set(super_options.split(','))
        or (root == '/openscience' and 'rw' not in line[5].split(','))):
    raise SystemExit('Unexpected direct workspace mount or filesystem')
info = os.stat(root)
if (info.st_ino, f'{os.major(info.st_dev)}:{os.minor(info.st_dev)}', os.getuid(), os.getgid(),
        info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (int(inode), device, uid, uid, uid, uid, 0o700):
    raise SystemExit('Direct mount differs from the registered workspace inode, UID or mode')
_mark("marker")
fd = os.open(Path(root) / '.m1-owner', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
with os.fdopen(fd, 'rb') as marker:
    meta = os.fstat(fd)
    if (not stat.S_ISREG(meta.st_mode) or meta.st_dev != info.st_dev or meta.st_nlink != 1
            or (meta.st_uid, meta.st_gid, stat.S_IMODE(meta.st_mode)) != (0, 0, 0o444)
            or marker.read(33) != workspace.encode('ascii')):
        raise SystemExit('Unexpected live direct workspace marker')
"""


def canonical_field(value):
    return (isinstance(value, str) and re.fullmatch(r"/[\w./-]+", value, re.ASCII)
            and os.path.normpath(value) == value)


def validate_endpoint(endpoint, binding):
    if (not isinstance(endpoint, dict)
            or any(endpoint.get(k) != binding[k] for k in ("uid", "workspace", "user_id", "filesystem_uuid"))
            or endpoint["source"] != str(Path(binding["mount"]) / "workspace")
            or not all(canonical_field(endpoint[k]) for k in ("source", "socket", "file"))
            or not re.fullmatch(r"[0-9a-f]{64}", endpoint["claim"])
            or not re.fullmatch(r"[0-9a-f]{64}", endpoint["registry_sha256"])
            or not re.fullmatch(r"[0-9a-f]{32}", endpoint["deployment"])
            or not re.fullmatch(r"[a-u]", endpoint["role"])
            or not re.fullmatch(r"7:[0-9]+", endpoint["workspace_device"])
            or not re.fullmatch(r"\d+:\d+", endpoint["device"])
            or not all(type(endpoint[k]) is int and endpoint[k] > 0 for k in ("workspace_inode", "inode"))
            or str(UUID(endpoint["filesystem_uuid"])) != endpoint["filesystem_uuid"]):
        raise ValueError("Invalid direct storage registration or workspace identity")


def checked_row(row, endpoint):
    if any(row.get(k) != endpoint[k] for k in PIN_FIELDS):
        raise ValueError("Live direct mount or backing medium differs from the registered workspace")
    if (type(row.get("quota_flags")) is not int or (row["quota_flags"] & 15) != 15
            or row.get("user_hard_bytes") != HARD_BYTES or type(row.get("user_used_bytes")) is not int
            or row["user_used_bytes"] < 0):
        raise ValueError("Both ext4 quota classes must be enforced with the registered user limit")
    return row


def observed(endpoint, binding):
    validate_endpoint(endpoint, binding)
    role = endpoint["role"]
    reply = pilot_module("candidate_direct_guard").request(endpoint["socket"], endpoint["claim"], "inspect", role)
    if binding.get("environment") == "dev-9001" and reply.get("watchdog_active") is not True:
        raise ValueError("The dev-9001 watchdog is unavailable")
    if (reply["errors"] or reply["deployment"] != endpoint["deployment"]
            or reply["registry_sha256"] != endpoint["registry_sha256"] or set(reply["workspaces"]) != {role}):
        raise ValueError("Direct guard did not attest this registry and workspace")
    return checked_row(reply["workspaces"][role], endpoint)


def inspect_volume(endpoint, binding, docker):
    row = observed(endpoint, binding)
    if row["group_gate"] != "open" or (row["group_hard_kib"], row["group_hard_inodes"]) != (0, 0):
        raise ValueError("Direct workspace allocation lease is closed")


def attest(endpoint, binding, docker, *, owner):
    role = endpoint["role"]
    if ((owner["deployment"], owner["registry_sha256"]) != (endpoint["deployment"], endpoint["registry_sha256"])
            or owner["filesystem_uuids"].get(role) != binding["filesystem_uuid"]):
        raise ValueError("Direct mount belongs to another registry")
    row = observed(endpoint, binding)
    return {"filesystem_type": "ext4", "filesystem_uuid": row["filesystem_uuid"], "volume_label": row["volume_label"],
            "uid": row["uid"], "accounting": True, "enforced": True, "hard_bytes": row["user_hard_bytes"],
            "hard_kib": row["user_hard_bytes"] // 1024, "used_bytes": row["user_used_bytes"]}


def client_args(endpoint, binding, mount):
    validate_endpoint(endpoint, binding)
    return (mount, endpoint["workspace_device"], str(endpoint["workspace_inode"]), binding["workspace"], str(binding["uid"]))



def has_consumers(endpoints, docker):
    """Exclude all container users of the selected filesystems except their two pinned kernel guards."""
    endpoints = list(endpoints)
    sources = [Path(ep[key]) for ep in endpoints for key in ("source", "file")]
    devices = {ep["workspace_device"] for ep in endpoints}
    guards = {ident for ep in endpoints for ident in ep["guard_containers"]}
    if len(guards) != 2 or any(not re.fullmatch(r"[a-f0-9]{64}", value) for value in guards):
        raise ValueError("Missing direct quota guard container pins")
    def uses_source(path):
        path = Path(path).resolve()
        if any(path.is_relative_to(source) or source.is_relative_to(path) for source in sources):
            return True
        # An alternate host bind or local named volume can address the same filesystem
        # under another path, or name the loop block device directly.
        try:
            info = path.stat()
        except (PermissionError, FileNotFoundError):
            return False
        device = info.st_rdev if stat.S_ISBLK(info.st_mode) else info.st_dev
        return f"{os.major(device)}:{os.minor(device)}" in devices

    fmt = '{{.Id}} {{.State.Pid}} {{json .Mounts}}'
    for _ in range(3):
        ids = set(docker("ps", "-aq", "--no-trunc").split())
        if not guards <= ids:
            raise ValueError("The registered direct quota guards are unavailable")
        others = sorted(ids - guards)
        raw_containers = docker("container", "inspect", "--format", fmt, *others, missing=True) if others else ""
        if raw_containers is not None:
            break
    else:
        raise ValueError("Could not obtain a stable direct workspace consumer census")
    named = set()
    for line in raw_containers.splitlines():
        ident, pid, raw = line.split(" ", 2)
        if ident not in ids - guards:
            raise ValueError("Unexpected container in direct cleanup census")
        # Kernel superblock identity catches bind aliases, named volumes and nested host mounts
        # visible to a live container. Also inspect declared mounts of stopped consumers.
        if int(pid):
            try:
                mounts = (Path("/proc") / pid / "mountinfo").read_text().splitlines()
            except FileNotFoundError:
                if docker("container", "inspect", "--format", "{{.State.Pid}}", ident, missing=True) not in (None, "0"):
                    raise ValueError("A container changed state during the direct mount census")
            else:
                if any(row.split()[2] in devices for row in mounts):
                    return True
        for mount in json.loads(raw) or []:
            if mount["Type"] == "bind" and uses_source(mount["Source"]):
                return True
            if mount["Type"] == "volume":
                named.add(mount["Name"])
    if named:
        for raw in docker("volume", "inspect", "--format", "{{json .Options}}", *sorted(named)).splitlines():
            options = json.loads(raw) or {}
            device = options.get("device", "")
            if device.startswith("/") and uses_source(device):
                return True
    return False


def verify_reattachment(previous, current, docker):
    # Container IDs and loop minors change across a cold remount. The source path,
    # owner, filesystem, payload inode, backing file identity and guard claim stay pinned.
    transient = {"workspace_device", "guard_containers", "guard_revision"}
    old_guards, new_guards = set(), set()
    for key, old in previous.items():
        new = current[key]
        if old.get("guard_revision", 1) not in (1, 2) or new["guard_revision"] != 2:
            raise ValueError("Unknown direct guard revision")
        if {k: v for k, v in old.items() if k not in transient} != {k: v for k, v in new.items() if k not in transient}:
            raise ValueError("Direct reattachment changed a durable workspace or backing identity")
        old_guards.update(old["guard_containers"])
        new_guards.update(new["guard_containers"])
    if (len(old_guards) != 2 or len(new_guards) != 2 or old_guards & new_guards
            or old_guards & set(docker("ps", "-aq", "--no-trunc").split())):
        raise ValueError("Direct reattachment requires the previous two guard containers to be released")
    endpoint = next(iter(current.values()))
    reply = pilot_module("candidate_direct_guard").request(endpoint["socket"], endpoint["claim"], "inspect")
    if (reply["errors"] or reply.get("watchdog_active") is not True or reply["deployment"] != endpoint["deployment"]
            or reply["registry_sha256"] != endpoint["registry_sha256"]
            or set(reply["workspaces"]) != {ep["role"] for ep in current.values()}):
        raise ValueError("The replacement direct guard pair is unavailable")
    for new in current.values():
        row = checked_row(reply["workspaces"][new["role"]], new)
        if row["group_gate"] != "block" or (row["group_hard_kib"], row["group_hard_inodes"]) != (1, 1):
            raise ValueError("Direct reattachment requires all kernel allocation gates to be closed")

def register(registry, manifest_file):
    nfs = pilot_module("quota_nfs")
    manifest = json.loads(nfs.private_content(manifest_file))
    deployment, registry_hash = nfs.ownership(registry)
    owners = registry.data["candidate_owners"]
    profile = registry.data.get("dev9001")
    if (manifest["format"] != 1 or set(manifest["workspaces"]) != set(owners)
            or manifest["deployment"] != deployment or manifest["registry_sha256"] != registry_hash):
        raise ValueError("Expected the direct guard manifest for this registry and all registered owners")
    if profile:
        dev = pilot_module("dev9001_registry")
        dev.check_media(registry.root, profile, {
            owner["environment"] + "/" + owner["user_id"]: dict(manifest["workspaces"][role], role=role,
                                                                 socket=manifest["socket"])
            for role, owner in owners.items()})
        if manifest["host_media"]["filesystem_uuid"] != profile["backing_uuid"]:
            raise ValueError("Direct manifest does not match the 9001 backing disk")
    reply = pilot_module("candidate_direct_guard").request(manifest["socket"], manifest["claim"], "inspect")
    if profile and (reply.get("watchdog_active") is not True or reply["space"]["filesystem_uuid"] != profile["backing_uuid"]
                    or reply["space"]["filesystem_type"] != "ext4" or manifest["host_media"]["filesystem_type"] != "ext4"
                    or any(row["device"] != manifest["host_media"]["device"] for row in reply["workspaces"].values())):
        raise ValueError("Incorrect 9001 backing disk or inactive watchdog")
    if (reply["errors"] or set(reply["workspaces"]) != set(owners) or reply["deployment"] != deployment
            or reply["registry_sha256"] != registry_hash):
        raise ValueError("Direct guard did not attest the complete registered roster")
    guards = [manifest["holder_id"], manifest["watchdog_id"]]
    if guards[0] == guards[1] or any(not re.fullmatch("[a-f0-9]{64}", value) for value in guards):
        raise ValueError("Expected the two registered direct-volume guard containers")
    pins, media, direct = {}, {}, {}
    for role in sorted(owners):
        owner = owners[role]
        key = owner["environment"] + "/" + owner["user_id"]
        source = manifest["workspaces"][role]
        row = registry.data["workspaces"].get(key, {})
        # The binding generation is the generation at enrollment. Future ensures advance the workspace row.
        generation = (registry.data["quota_storage"][key]["generation"] if registry.data["format"] == 7
                      else row.get("generation", 0))
        pin = dict(environment=owner["environment"], user_id=owner["user_id"], uid=owner["uid"],
                   workspace=owner["workspace"], filesystem_uuid=source["filesystem_uuid"],
                   mount=str(Path(source["source"]).parent), generation=generation)
        validate_quota_binding(pin, local=False, direct_9001=bool(profile))
        if source["volume_label"] != pilot_module("quota").volume_label(pin, "src"):
            raise ValueError("Direct ext4 owner label differs from its registered account")
        endpoint = {k: source[k] for k in PIN_FIELDS}
        endpoint.update(guard_containers=guards, guard_revision=2, role=role, socket=manifest["socket"], claim=manifest["claim"],
                        deployment=deployment, registry_sha256=registry_hash)
        validate_endpoint(endpoint, pin)
        checked_row(reply["workspaces"][role], endpoint)
        medium = {k: source[k] for k in ("device", "inode", "file")}
        nfs.host_space(medium)
        pins[key], media[key], direct[key] = pin, medium, endpoint
    for field in ("filesystem_uuid", "workspace_device", "source", "file", "inode"):
        if len({ep[field] for ep in direct.values()}) != len(owners):
            raise ValueError("Direct registration requires distinct owner mounts and backing media")
    if len({ep["device"] for ep in direct.values()}) != 1:
        raise ValueError("Direct images must share the measured host data filesystem")
    claim = nfs.claim_record("src", deployment, registry_hash, *(b["filesystem_uuid"] for b in pins.values()))
    return pins, media, direct, claim
