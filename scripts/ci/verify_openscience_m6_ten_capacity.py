"""Prepare a private capacity station, check host resources, or run a ten-user cold browser round."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import math
import os
import re
import secrets
import shutil
from pathlib import Path
import subprocess
import sys
import time
from uuid import uuid4

from verify_openscience_m6_capacity import Samples, container_ids, read
from openscience_m3_ledger import pg_target, query
from start_openscience_m5_web_vm import candidate_backup_bytes, device, disk_layout
from openscience_m5_backup import available_bytes, separate_disks
from openscience_per_user_dev import (
    CANDIDATE_ROLES, DEFAULT_CAPACITY, TEN_CAPACITY, TWENTY_CAPACITY, VOLUME_RESERVE_MIB,
    host_available_mib, local_engine, ten_docker_reserve_mib,
)

GIB = 2**30
MIB = 2**20
ACTIVE = 10
ROLES = "abcdefghijk"
SOURCE = Path.home() / ".local/state/nexpoly-m6-deploy-01"
PROFILES = read(Path(__file__).resolve().parents[2] / "backend/app/auth/openscience_candidates.json")["deploy-m6"]
PROFILE = PROFILES["capacity_ten"]


def require(ok, message):
    if not ok:
        raise ValueError(message)


def profile_name(active):
    require(active in (10, 20), "Expected ten or twenty active users")
    return "ten" if active == 10 else "twenty"


def limits(source, active=10):
    profile_name(active)
    require(source["max_active"] == 2 and source["capacity"] == DEFAULT_CAPACITY
            and set(source["candidate_owners"]) == {"a", "b"}, "Expected the retained two-active source")
    return (TEN_CAPACITY if active == 10 else TWENTY_CAPACITY).copy()


def prepare(name, active=10):
    profile = profile_name(active)
    require(re.fullmatch(r"nexpoly-m6-" + profile + r"-[a-z0-9][a-z0-9-]{0,40}", name),
            "Use a new local station for the selected capacity")
    source = read(SOURCE / "ws/registry.json")
    required = limits(source, active)
    parent = SOURCE.parent.resolve(strict=True)
    reserved = {"workspace": set(), "user_id": set(), "uid": set()}
    for path in parent.glob("nexpoly-*/ws/registry.json"):
        for owner in read(path).get("candidate_owners", {}).values():
            for field, known in reserved.items():
                known.add(owner[field])
    dest = parent / name
    dest.mkdir(mode=0o700)
    try:
        members, owners = [], {}
        for role in CANDIDATE_ROLES[:active + 1]:
            uid = 210000 + secrets.randbelow(100000000)
            while uid in reserved["uid"]:
                uid = 210000 + secrets.randbelow(100000000)
            user, workspace = str(uuid4()), uuid4().hex
            require(user not in reserved["user_id"] and workspace not in reserved["workspace"], "Generated identity collision")
            owners[role] = {"environment": "deploy-m6", "user_id": user, "workspace": workspace, "uid": uid, "gid": uid}
            for field, known in reserved.items():
                known.add(owners[role][field])
            members.append({"user_id": user, "workspace_user_id": user, "username": f"capacity-{profile}-{role}"})
        for file, body in (("members.json", {"environment": "deploy-m6", "members": members}), ("owners.json", owners)):
            with (dest / file).open("x") as handle:
                json.dump(body, handle, indent=2)
        manager = Path(__file__).resolve().parents[1] / "openscience_per_user_dev.py"
        subprocess.run([sys.executable, "-B", str(manager), "--state-dir", str(dest / "ws"), "init",
                        "--image", source["image"], "--max-active", str(active), "--idle-seconds", "1800" if active == 20 else "90",
                        *(["--memory-profile", "interactive"] if active == 20 else []),
                        "--candidate-owners", str(dest / "owners.json"), "--candidate-members", str(dest / "members.json")],
                       check=True, stdout=subprocess.DEVNULL)
        reg = read(dest / "ws/registry.json")
        require(reg["capacity"] == required and reg["candidate_owners"] == owners and reg["workspaces"] == {}
                and reg["deployment"] != source["deployment"], "Unexpected offline registry after initialization")
        return {"station": str(dest), "registry": reg["deployment"], "members": len(owners), "max_active": reg["max_active"],
                "image": reg["image"], "capacity": reg["capacity"], "volumes_created": 0}
    except Exception:
        # This directory was exclusively allocated here and has never held a volume or a running site.
        shutil.rmtree(dest)
        raise


def space(path, minimum):
    free = available_bytes(path)
    return {"available_bytes": free, "required_bytes": minimum, "shortfall_bytes": max(0, minimum - free)}


def preflight(storage, archive, layout, *, provision, active=10):
    source = read(SOURCE / "ws/registry.json")
    budget = limits(source, active)
    roles = CANDIDATE_ROLES[:active + 1]
    local_engine()
    root = Path(subprocess.check_output(["docker", "info", "--format", "{{.DockerRootDir}}"], text=True).strip())
    require(root.is_absolute() and root.is_dir(), "Cannot identify the Docker data root")
    storage, archive = storage.resolve(strict=True), archive.resolve(strict=True)
    require(storage.is_dir() and archive.is_dir(), "Specify existing parent directories for the two media")
    separate_disks(device(storage), device(archive))
    docker_reserve = ten_docker_reserve_mib(root, [device(storage)]) if active == 10 else VOLUME_RESERVE_MIB
    docker_floor = (budget["volume_free_floor_mib"] + active * docker_reserve) * MIB
    disk_floor = (budget["volume_free_floor_mib"] + active * VOLUME_RESERVE_MIB) * MIB
    disks = {"docker": space(root, docker_floor), "target": space(storage, disk_floor)}
    if provision:
        volumes = disk_layout(storage, archive, restore_target=layout == "local-destinations", roles=roles)
        primary = sum(size for path, size in volumes.values() if path.parent == storage)
        secondary = sum(size for path, size in volumes.values() if path.parent == archive)
        disks["target_build"] = space(storage, max(34 * GIB, 20 * GIB + primary) + 32 * GIB)
        disks["backup_build"] = space(archive, secondary + 16 * GIB)
    memory = host_available_mib()
    required = budget["workspace_memory_mib"] + budget["host_memory_floor_mib"]
    blockers = [key for key, value in disks.items() if value["shortfall_bytes"]]
    if memory < required:
        blockers.append("host_memory")
    return {"at_utc": datetime.now(timezone.utc).isoformat(), "mode": "provision" if provision else "runtime",
            "layout": layout, "docker_root": str(root), "physical_media_distinct": True,
            "disk_policy": "split_cold" if docker_reserve < VOLUME_RESERVE_MIB else "standard",
            "standard_docker_required_bytes": disk_floor,
            "source_slots": source["max_active"], "candidate_slots": active, "roles": roles,
            "archive_image_bytes": candidate_backup_bytes(len(roles)), "candidate_capacity": budget,
            "host_memory_mib": {"available": memory, "required": required},
            "disks": disks, "blockers": blockers, "ready": not blockers}


def isolated(state, active=10):
    profile_key = "capacity_" + profile_name(active)
    profile = PROFILES[profile_key]
    roles = CANDIDATE_ROLES[:active + 1]
    stack = read(state / "running.json")
    reg = read(Path(stack["registry"]) / "registry.json")
    source = read(SOURCE / "ws/registry.json")
    # A stopped source retains its deployment identity. Its process liveness
    # must not be required to inspect or close this independently enrolled site.
    source_deployment = (SOURCE / "site/deployment").read_text().strip()
    try:
        source_live = read(SOURCE / "site/running.json")
    except FileNotFoundError:
        source_live = None
    require(stack.get(profile_key) is True and all(not stack.get(key) for key in
            {"capacity_five", "capacity_ten", "capacity_twenty"} - {profile_key})
            and stack["state_dir"] == str(state) and (state / "deployment").read_text().strip() == stack["deployment"]
            and stack["environment"] == "deploy-m6" and stack["parent"] == profile["parent"]
            and stack["agent"] == profile["agent"] and re.fullmatch("[a-f0-9]{32}", source_deployment)
            and (source_live is None or (source_live["deployment"] == source_deployment and stack["pg"] != source_live["pg"]))
            and stack["deployment"] != source_deployment and reg["deployment"] != source["deployment"],
            "Expected a separate capacity site, database and registry")
    direct = reg["format"] == 7 and active == 20
    watermark = source["disk_watermark"]
    if direct:
        filesystem_uuid = subprocess.check_output(
            ["findmnt", "-nro", "UUID", "--mountpoint", "/data"], text=True, timeout=5).strip()
        require(bool(filesystem_uuid), "Cannot identify the direct candidate data disk")
        watermark = {**watermark, "filesystem_uuid": filesystem_uuid}
        owners = reg["candidate_owners"]
        keys = {"deploy-m6/" + owner["user_id"] for owner in owners.values()}
        pins = reg["direct_storage"]
        require("nfs_endpoints" not in reg and set(pins) == keys
                and len({pin["source"] for pin in pins.values()}) == len(roles)
                and set(pins) == set(reg["quota_storage"]) == set(reg["host_media"]),
                "Incomplete or duplicated direct storage bindings")
        for role, owner in owners.items():
            key = "deploy-m6/" + owner["user_id"]
            pin, binding, media = pins[key], reg["quota_storage"][key], reg["host_media"][key]
            require(pin["role"] == role and pin["uid"] == owner["uid"]
                    and pin["filesystem_uuid"] == binding["filesystem_uuid"] and pin["file"] == media["file"],
                    "Direct storage identity differs from the enrolled owner or backing file")
    require(reg["max_active"] == active and (reg["format"] == 5 or direct) and reg["capacity"] == limits(source, active)
            and (active != 20 or reg.get("memory_profile") == "interactive")
            and set(reg["candidate_owners"]) == set(roles) and reg["disk_watermark"] == watermark,
            "Unexpected capacity roster, watermarks or capacity")
    tables = [("candidate_owners", ("user_id", "uid", "workspace")),
              ("quota_storage", ("filesystem_uuid",)), ("host_media", ("inode",))]
    if not direct:
        tables.append(("nfs_endpoints", ("volume",)))
    for table, fields in tables:
        for field in fields:
            def identities(rows):
                return {(row["device"], row[field]) if table == "host_media" else row[field] for row in rows}
            ids = identities(reg[table].values())
            require(len(ids) == len(roles) and ids.isdisjoint(identities(source[table].values())),
                    "Overlapping or duplicate " + field)
    return stack, reg


def capacity_admission(stack, reg, active, enabled=None, *, require_change=False):
    """Read or change this station's admission while holding its deployment lock."""
    profile_name(active)
    pg = pg_target(stack)
    roster = {m["user_id"]: m["workspace_user_id"] for m in stack["members"]}
    expected = {v["user_id"]: v["user_id"] for v in reg["candidate_owners"].values()}
    require(len(stack["members"]) == active + 1 and roster == expected, "Candidate bindings differ from its registry")
    if enabled is None:
        row, = query(pg, """
SELECT jsonb_build_object('changed', false, 'enabled', e.enabled,
    'roster_matches', (SELECT jsonb_object_agg(user_id::text, workspace_user_id) = :'spec'::jsonb
                       FROM openscience_m2.workspace_bindings WHERE environment=e.environment AND enabled))
FROM openscience_m2.environments e WHERE environment='deploy-m6';
""", roster, "nexpoly_deploy_m6")
        require(type(row["enabled"]) is bool and row["roster_matches"] is True,
                "Missing station policy or mismatched enrolled roster")
        return row
    sql = """
BEGIN;
SET LOCAL lock_timeout='5s';
SET LOCAL statement_timeout='12s';
LOCK TABLE openscience_m2.environments IN SHARE ROW EXCLUSIVE MODE;
LOCK TABLE openscience_m2.workspace_bindings IN SHARE MODE;
WITH roster AS (
    SELECT jsonb_object_agg(user_id::text, workspace_user_id) = :'roster'::jsonb AS matches
    FROM openscience_m2.workspace_bindings WHERE environment='deploy-m6' AND enabled
), changed AS (
    UPDATE openscience_m2.environments SET enabled=NULLIF(:'next','')::boolean
    WHERE environment='deploy-m6' AND enabled <> NULLIF(:'next','')::boolean
      AND (NULLIF(:'next','')::boolean IS FALSE OR (SELECT matches FROM roster))
    RETURNING enabled
)
SELECT jsonb_build_object('changed', EXISTS(SELECT 1 FROM changed),
    'enabled', COALESCE((SELECT enabled FROM changed),
                        (SELECT enabled FROM openscience_m2.environments WHERE environment='deploy-m6')),
    'roster_matches', (SELECT matches FROM roster));
COMMIT;
"""
    command = ('export PGHOST=/m2pg PGUSER=m2_admin PGPASSWORD="$(cat /admin-pw)"; '
               'exec psql -XqAt -v ON_ERROR_STOP=1 -d nexpoly_deploy_m6 -v "next=$1" -v "roster=$2"')
    requested = str(enabled).lower()
    result = subprocess.run(["docker", "exec", "-i", pg, "sh", "-ec", command, "capacity-gate", requested,
                             json.dumps(roster)], input=sql, capture_output=True, text=True, check=True, timeout=30)
    row = json.loads(result.stdout.splitlines()[-1])
    require(type(row["enabled"]) is bool, "Missing station admission policy")
    if enabled is not False:
        require(row["roster_matches"] is True, "The enrolled roster differs from the attested station")
    if enabled is not None:
        require(row["enabled"] is enabled and (row["changed"] or not require_change), "Admission did not change as requested")
    return row


@contextmanager
def browser_gate(stack, reg, active=10):
    pg = pg_target(stack)
    enabled, = query(pg, "SELECT to_json(enabled) FROM openscience_m2.environments WHERE environment='deploy-m6';",
                     {}, "nexpoly_deploy_m6")
    require(enabled is False, "The capacity round requires a closed gate")
    try:
        capacity_admission(stack, reg, active, True, require_change=True)
        yield
    finally:
        capacity_admission(stack, reg, active, False)


def cold(args):
    state = args.state.resolve(strict=True)
    output = args.output_dir.resolve(strict=True)
    stack, reg = isolated(state)
    check = preflight(args.storage_parent, args.backup_parent, args.layout, provision=False)
    target = device(args.storage_parent.resolve(strict=True))
    require(all(media["device"] == target and device(Path(media["file"])) == target for media in reg["host_media"].values()),
            "Registered source volumes must use the checked target disk")
    require(check["ready"], "Runtime capacity refused: " + ", ".join(check["blockers"]))
    summary = output / ("round-" + str(args.round) + "-summary.json")
    browser_path = output / ("round-" + str(args.round) + "-browser.json")
    require(not browser_path.exists(), "Round already has browser evidence")
    # Detect a missing Node runtime, browser package or executable before changing the enrollment gate.
    frontend = Path(__file__).resolve().parents[2] / "frontend"
    subprocess.run(["node", "-e", """
        const [major, minor] = process.versions.node.split(".").map(Number);
        if (!(major === 20 && minor >= 19 || major === 22 && minor >= 12 || major > 22)) process.exit(1);
        const {chromium} = require("playwright");
        (async () => { const browser = await chromium.launch({args: ["--no-proxy-server"]}); await browser.close(); })()
          .catch(e => { console.error(e.message); process.exitCode = 1; });
    """], cwd=frontend, check=True, timeout=30)
    with (state / "deployment").open() as marker:
        fcntl.flock(marker.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        require(not container_ids(reg["deployment"]), "A cold round already has residents")
        return run_round(args, state, stack, reg, check, browser_path, summary)


def run_round(args, state, stack, reg, check, browser_path, summary):
    with summary.open("x") as result:
        report = {"round": args.round, "preflight": check, "resources": {}, "status": "failed"}
        try:
            disks = {"docker": Path(check["docker_root"]), "target": args.storage_parent, "backup_host": args.backup_parent}
            sample = Samples(reg["deployment"], set(), disks)
            with sample.measuring(report["resources"]):
                try:
                    with browser_gate(stack, reg):
                        verifier = Path(__file__).with_name("verify_openscience_m4_tools.mjs")
                        browser = subprocess.run(
                            ["node", str(verifier), "--state", str(state), "--output", str(browser_path),
                             "--cold", "--ten-cold-files"], timeout=1500, check=False,
                        )
                finally:
                    closed = time.monotonic()
                    deadline = closed + reg["idle_seconds"] + ACTIVE * 90
                    while container_ids(reg["deployment"]) and time.monotonic() < deadline:
                        time.sleep(2)
                    report["remaining_containers"] = container_ids(reg["deployment"])
                    report["seconds_to_reclaim_after_browser_exit"] = round(time.monotonic() - closed, 3)
            evidence = read(browser_path)
            times = sorted(a["ticket_to_health_ms"] for a in evidence["accounts"].values() if "ticket_to_health_ms" in a)
            report["accounts_ready"] = len(times)
            report["p95_ms"] = times[math.ceil(0.95 * len(times)) - 1] if times else None
            resources = report["resources"]
            require(all(resources["min_disk_available_bytes"][disk] >= check["disks"][disk]["required_bytes"]
                        for disk in ("docker", "target")), "Disk headroom fell below the selected trial threshold")
            require(not resources["workspace_docker_oom_events"] and not any(v["oom"] or v["oom_kill"] for v in resources["cgroups"].values()),
                    "Workspace memory pressure triggered an OOM")
            require(browser.returncode == 0 and evidence["status"] == "cold_files_passed" and len(times) == ACTIVE
                    and not report["remaining_containers"], "Cold browser round did not pass")
            report["status"] = "passed"
        finally:
            json.dump(report, result, indent=2)
            result.write("\n")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("prepare", "preflight", "cold"))
    parser.add_argument("--active", type=int, choices=(10, 20), default=10, help="Number of active users for prepare/preflight")
    parser.add_argument("--runtime-only", action="store_true", help="Check an existing station without budgeting new media")
    parser.add_argument("--station", help="New private station directory name under ~/.local/state")
    parser.add_argument("--storage-parent", type=Path, default=Path("/data/lzq"))
    parser.add_argument("--backup-parent", type=Path, default=Path.home() / ".local/state")
    parser.add_argument("--layout", choices=("local-destinations", "split"), default="local-destinations")
    parser.add_argument("--state", type=Path)
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--round", type=int, choices=(1, 2))
    args = parser.parse_args()
    os.umask(0o077)
    if args.runtime_only and args.mode != "preflight":
        parser.error("--runtime-only applies to preflight")
    if args.mode == "prepare":
        if not args.station:
            parser.error("prepare requires --station")
        print(json.dumps(prepare(args.station, args.active), indent=2))
        return
    if args.mode == "preflight":
        report = preflight(args.storage_parent, args.backup_parent, args.layout, provision=not args.runtime_only, active=args.active)
        print(json.dumps(report, indent=2))
        raise SystemExit(0 if report["ready"] else 2)
    if args.active != 10:
        parser.error("The cold-files browser drill only supports --active 10")
    if args.state is None or args.output_dir is None or args.round is None:
        parser.error("cold requires --state, --output-dir and --round")
    print(json.dumps(cold(args), indent=2))


if __name__ == "__main__":
    main()
