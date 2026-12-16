"""Run one billed browser round and observe automatic recycling on the isolated five-active site."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import time

from verify_openscience_m6_capacity import container_ids, read


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--round", type=int, choices=(1, 2), required=True)
    args = parser.parse_args()
    os.umask(0o077)
    state = args.state.resolve(strict=True)
    stack = read(state / "running.json")
    source = Path.home() / ".local/state/nexpoly-m6-deploy-01"
    reg = read(Path(stack["registry"]) / "registry.json")
    original = read(source / "ws/registry.json")
    assert stack["capacity_five"] and stack["deployment"] != read(source / "site/running.json")["deployment"]
    assert reg["deployment"] != original["deployment"] and reg["candidate_owners"].keys() == set("abcdef")
    for field in ("user_id", "workspace", "uid"):
        roles = {v[field] for v in reg["candidate_owners"].values()}
        assert len(roles) == 6 and roles.isdisjoint(v[field] for v in original["candidate_owners"].values())
    for field in ("volume", "filesystem_uuid"):
        table = "nfs_endpoints" if field == "volume" else "quota_storage"
        vals = {row[field] for row in reg[table].values()}
        assert len(vals) == 6 and vals.isdisjoint(row[field] for row in original[table].values())
    assert reg["max_active"] == 5 and reg["capacity"] == {
        "workspace_memory_mib": 10720, "host_memory_floor_mib": 16384, "volume_free_floor_mib": 32768}
    assert reg["format"] == 5 and reg["disk_watermark"] == original["disk_watermark"]
    # Both sites use the same host. Preserve enough headroom for all seven
    # reservations even though their individual registries admit independently.
    shared_slots = reg["max_active"] + original["max_active"]
    disk_minimum = 32 * 2**30 + shared_slots * 2048 * 2**20
    disks = [Path("/var/lib/docker"), *(Path(media["file"]).parent for media in reg["host_media"].values())]
    for disk in set(disks):
        assert shutil.disk_usage(disk).free >= disk_minimum, "Insufficient shared disk headroom"
    assert not container_ids(reg["deployment"]), "Browser round requires every measured workspace to be fully cold"
    output = args.output_dir.resolve(strict=True)
    browser_path = output / f"round-{args.round}-browser.json"
    intent = output / f"round-{args.round}-intent.json"
    # Never replay a partly dispatched group after a lost supervising process.
    with intent.open("x") as f:
        json.dump({"at":datetime.now(timezone.utc).isoformat(), "deployment":stack["deployment"],
                   "registry":reg["deployment"], "round":args.round, "max_submissions":5}, f)
        f.flush()
        os.fsync(f.fileno())
    node = shutil.which("node")
    assert node
    result = subprocess.run([node, str(Path(__file__).with_name("verify_openscience_m4_tools.mjs")),
                             "--state", str(state), "--output", str(browser_path), "--cold", "--five-round", str(args.round)],
                            timeout=1500, check=False)
    closed = time.monotonic()
    # Cancellation and removal run in the supervisor for each resident. Observe
    # the last fixture's actual disappearance even when five drains queue.
    deadline = closed + reg["idle_seconds"] + reg["max_active"] * 90
    while container_ids(reg["deployment"]) and time.monotonic() < deadline:
        time.sleep(2)
    remaining = container_ids(reg["deployment"])
    browser = read(browser_path)
    times = [a["ticket_to_health_ms"] for a in browser["accounts"].values() if "ticket_to_health_ms" in a]
    summary = {"round":args.round, "browser_status":browser["status"], "browser_rc":result.returncode,
               "accounts_ready":len(times), "ticket_to_health_ms":times,
               "cold_slo_ms":30000, "members_over_slo":sum(ms > 30000 for ms in times),
               "first_ticket_to_last_healthy_ms":browser.get("first_ticket_to_all_healthy_ms"),
               "remaining_containers":remaining, "seconds_from_browser_close_to_recycle":round(time.monotonic()-closed, 3)}
    with (output / f"round-{args.round}-summary.json").open("x") as f:
        json.dump(summary, f, indent=2)
    print(json.dumps(summary), flush=True)
    if result.returncode or remaining or len(times) != 5 or summary["members_over_slo"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
