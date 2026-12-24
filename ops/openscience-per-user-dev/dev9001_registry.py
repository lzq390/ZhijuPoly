"""A private, immutable deployment manifest shared by the 9001 router and supervisor.

Generating a plan does not create accounts, start containers, mount media or
grant access. The separate platform export contains UUIDs only. The caller must
supply the filesystem UUID from the intended development storage inventory.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
from uuid import UUID, uuid4

ENV = "dev-9001"
ROLES = "abcdefghijklmnopqrstu"
MAX_MIB = (2**53 - 1) // (1024**2)


def _uuid(value):
    if not isinstance(value, str):
        return False
    uid = UUID(value)
    return str(uid) == value and uid.int > 1


def _object(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("Duplicate manifest key")
    return data


def read(path, *, expected_sha256=None):
    path = Path(path)
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError("Expected canonical absolute 9001 file")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        info = os.fstat(f.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > 65536):
            raise ValueError("Expected an owner-only 0600 operator file")
        raw = f.read(65537)
        if expected_sha256 is not None and hashlib.sha256(raw).hexdigest() != expected_sha256:
            raise ValueError("Unexpected development registry digest")
        return json.loads(raw, object_pairs_hook=_object)


def accounts(export):
    if (not isinstance(export, dict) or set(export) != {"environment", "members"} or export["environment"] != ENV
            or not isinstance(export["members"], list) or len(export["members"]) not in (2, 21)):
        raise ValueError("Expected two or twenty-one platform workspace bindings")
    users = []
    for m in export["members"]:
        if (not isinstance(m, dict) or set(m) != {"user_id", "workspace_user_id"}
                or not _uuid(m["user_id"]) or m["user_id"] != m["workspace_user_id"] or m["user_id"] in users):
            raise ValueError("Expected distinct platform UUIDs and exact per-user bindings")
        users.append(m["user_id"])
    return users


def validate(profile):
    if (not isinstance(profile, dict) or set(profile) != {
            "environment", "deployment", "backing_uuid", "low_mib", "recover_mib", "max_active", "owners"}
            or profile["environment"] != ENV or not isinstance(profile["deployment"], str)
            or not re.fullmatch("[a-f0-9]{32}", profile["deployment"])
            or not _uuid(profile["backing_uuid"])
            or any(type(profile[k]) is not int for k in ("low_mib", "recover_mib", "max_active"))
            or not 0 < profile["low_mib"] < profile["recover_mib"] <= MAX_MIB
            or not isinstance(profile["owners"], dict)):
        raise ValueError("Invalid dev-9001 storage plan or backing filesystem")
    rows = profile["owners"]
    if (len(rows), profile["max_active"]) not in ((2, 2), (21, 20)) or set(rows) != set(ROLES[:len(rows)]):
        raise ValueError("Expected a two-owner rehearsal or twenty slots and a control owner")
    owners = {}
    for role, row in sorted(rows.items()):
        if (not isinstance(row, dict) or set(row) != {
                "environment", "user_id", "workspace", "uid", "gid", "filesystem_uuid"}
                or row["environment"] != ENV or not _uuid(row["user_id"]) or not _uuid(row["filesystem_uuid"])
                or row["filesystem_uuid"] == profile["backing_uuid"]
                or not isinstance(row["workspace"], str) or not re.fullmatch("[a-f0-9]{32}", row["workspace"])
                or type(row["uid"]) is not int or type(row["gid"]) is not int
                or not 210000 <= row["uid"] < 100210000 or row["uid"] != row["gid"]):
            raise ValueError("Invalid dev-9001 workspace identity")
        owners[role] = {k: v for k, v in row.items() if k != "filesystem_uuid"}
    if any(len({row[k] for row in rows.values()}) != len(rows)
           for k in ("uid", "user_id", "workspace", "filesystem_uuid")):
        raise ValueError("Account, workspace, UID and filesystem must each be unique")
    return owners


def plan(export, backing_uuid, low_mib, recover_mib):
    users = accounts(export)
    result = dict(environment=ENV, deployment=uuid4().hex, backing_uuid=backing_uuid,
                  low_mib=low_mib, recover_mib=recover_mib, max_active=min(len(users), 20), owners={})
    uids = secrets.SystemRandom().sample(range(210000, 100210000), len(users))
    for role, user, uid in zip(ROLES[:len(users)], users, uids, strict=True):
        result["owners"][role] = dict(environment=ENV, user_id=user, uid=uid, gid=uid,
                                      workspace=uuid4().hex, filesystem_uuid=str(uuid4()))
    validate(result)
    return result


def enrollment(profile, export):
    owners = validate(profile)
    if [v["user_id"] for v in owners.values()] != accounts(export):
        raise ValueError("Storage plan differs from the platform bindings")
    return owners


def check_registry(data, root):
    profile = data["dev9001"]
    owners = validate(profile)
    if (data["format"] not in (6, 7) or data["candidate_owners"] != owners
            or data["max_active"] != profile["max_active"] or data["deployment"] != profile["deployment"]
            or any(k in data for k in ("nfs_endpoints", "nfs_client_mode"))
            or (len(owners) == 2 and "memory_profile" in data)
            or (len(owners) == 21 and data.get("memory_profile") != "interactive")):
        raise ValueError("9001 registry differs from its explicit direct-storage profile")
    if data["format"] == 6:
        if data["workspaces"] or any(k in data for k in ("quota_storage", "host_media", "native_claim",
                                                        "disk_watermark", "direct_storage")):
            raise ValueError("A fresh 9001 registry cannot carry previous storage state")
        return
    if "disk_watermark" in data and data["disk_watermark"] != watermark(profile):
        raise ValueError("Registered disk policy differs from the 9001 plan")
    for role, owner in owners.items():
        key = ENV + "/" + owner["user_id"]
        row = data["workspaces"][key]
        pin = data["quota_storage"][key]
        endpoint = data["direct_storage"][key]
        if (data["host_media"][key] != {k: endpoint[k] for k in ("device", "inode", "file")}
                or endpoint["user_id"] != owner["user_id"] or endpoint["uid"] != owner["uid"]
                or endpoint["workspace"] != owner["workspace"] or endpoint["deployment"] != profile["deployment"]
                or type(row["generation"]) is not int or row["generation"] < 0 or row["initialized"] is not True
                or pin["generation"] != 0 or pin["filesystem_uuid"] != profile["owners"][role]["filesystem_uuid"]
                or data["direct_storage"][key]["role"] != role):
            raise ValueError("Registered 9001 filesystem, slot or generation changed")
    check_media(root, profile, data["direct_storage"])


def watermark(profile):
    return dict(filesystem_uuid=profile["backing_uuid"], low_bytes=profile["low_mib"] * 1024**2,
                recover_bytes=profile["recover_mib"] * 1024**2)


def source_record(root, profile):
    return dict(root=str(root), profile_sha256=hashlib.sha256(
        json.dumps(profile, sort_keys=True, separators=(",", ":")).encode()).hexdigest())


def check_media(registry, profile, endpoints):
    source = read(registry / "dev9001-source.json")
    root = Path(source["root"])
    if (not root.is_absolute() or source != source_record(root, profile)
            or len(endpoints) != len(profile["owners"])):
        raise ValueError("Direct media differ from first registration")
    for role, row in profile["owners"].items():
        ep = endpoints[ENV + "/" + row["user_id"]]
        if (ep["file"] != str(root / "images" / (role + ".ext4")) or ep["role"] != role
                or ep["socket"] != str(root / "rpc/guard.sock")
                or ep["source"] != str(root / "published" / ("vol-" + role) / "workspace")
                or ep["filesystem_uuid"] != row["filesystem_uuid"]):
            raise ValueError("Expected the original per-owner 9001 direct volume")


def create_exclusive(path, value):
    if not path.is_absolute() or path.resolve() != path:
        raise ValueError("Expected new absolute file without aliases")
    with os.fdopen(os.open(path, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600), "w") as f:
        json.dump(value, f, indent=2, sort_keys=True)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--members", type=Path, required=True)
    parser.add_argument("--backing-uuid", required=True)
    parser.add_argument("--low-mib", required=True, type=int)
    parser.add_argument("--recover-mib", required=True, type=int)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    roster = read(args.members)
    create_exclusive(args.output, plan(roster, args.backing_uuid, args.low_mib, args.recover_mib))
    print("Created private dev-9001 plan for", len(roster["members"]), "owners")
