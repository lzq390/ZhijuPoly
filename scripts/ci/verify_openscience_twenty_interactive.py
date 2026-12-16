"""Measure a prepared local twenty-owner station with one and twenty real browsers."""

import argparse
import fcntl
import json
import math
import os
from pathlib import Path
import signal
import sqlite3
import sys

from openscience_m3_ledger import pg_target, query
from openscience_per_user_dev import CANDIDATE_ROLES
from verify_openscience_m6_ten_capacity import device, isolated, preflight, require
from verify_openscience_ten_assistant_click import CI, PHASES, TARGET_MS, record_command, recorded_gate, write_json

ACTIVE = 20
ORDER = ((1, ACTIVE), (ACTIVE, 1), (1, ACTIVE))


def activity(stack, state):
    row, = query(pg_target(stack), """
        SELECT jsonb_build_object(
            'model', (SELECT count(*) FROM openscience_m4.model_requests),
            'native', (SELECT count(*) FROM openscience_m3.operations),
            'usage', (SELECT count(*) FROM usage_entitlements.operations),
            'settlements', (SELECT count(*) FROM usage_entitlements.operation_events WHERE action='settle'));
    """, {}, "nexpoly_deploy_m6")
    db = state / "m4-model-receipts/receipts.sqlite"
    with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True) as conn:
        row["worker_receipts"], row["provider_receipts"] = conn.execute(
            "SELECT (SELECT count(*) FROM receipts), count(*) FROM deepseek_provider_receipts").fetchone()
    return row


def summarize(output, users):
    result = {}
    planned = len(ORDER) * users
    for phase in PHASES:
        times = []
        for index in range(len(ORDER)):
            path = output / f"round-{index + 1}-{users}.json"
            try:
                sample = json.loads(path.read_text())
            except (FileNotFoundError, json.JSONDecodeError):
                continue  # Browser failure still counts towards the planned attempts.
            if sample.get("planned_users") != users:
                continue
            rows = sample.get("rounds", {}).get(phase, {}).get("accounts", {})
            for tag in CANDIDATE_ROLES[:users]:
                row = rows.get(tag, {})
                if row.get("ok") is True:
                    times.append(row["interactive_ms"])
        rank = math.ceil(.95 * planned)
        result[phase] = {"planned": planned, "successful": len(times),
                         "within_2s": sum(t <= TARGET_MS for t in times),
                         "p95_all_ms": sorted(times)[rank - 1] if len(times) >= rank else None}
    return result


def run(state, output, storage):
    state, storage = state.resolve(strict=True), storage.resolve(strict=True)
    stack, registry = isolated(state, ACTIVE)
    output = output.resolve()
    output.mkdir(mode=0o700)
    (output / "browser-tmp").mkdir(mode=0o700)
    report = {"ok": False, "steps": {}, "gate_closed": False}
    try:
        check = preflight(storage, state.parent, "local-destinations", provision=False, active=ACTIVE)
        report["preflight"] = check
        require(check["ready"], "Twenty-owner preflight refused: " + ", ".join(check["blockers"]))
        require(all(row["device"] == device(storage) == device(Path(row["file"]))
                    for row in registry["host_media"].values()), "Source media differ from checked device")
        prepare = [sys.executable, "-B", str(CI.parent / "openscience_prewarm_ten.py"),
                   "--state", str(state), "--active", str(ACTIVE)]
        browser = ["node", str(CI / "benchmark_openscience_assistant_click.mjs"),
                   "--state", str(state), "--mode", "isolated"]
        with (state / "deployment").open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            report["activity_before"] = activity(stack, state)
            with recorded_gate(stack, registry, report, ACTIVE):
                try:
                    require(record_command(output, report, "prepare", prepare + ["--hold-seconds", "900"],
                                           json_stdout=True, timeout=1200), "Workspace preparation failed")
                    require(record_command(output, report, "seed", browser + ["--seed", "--output", str(output / "seed.json")],
                                           timeout=480), "Session seeding failed")
                    for index, groups in enumerate(ORDER, 1):
                        for users in groups:
                            name = f"round-{index}-{users}"
                            record_command(output, report, name, browser + ["--users", str(users), "--login-preload",
                                           "--output", str(output / (name + ".json"))], timeout=480)
                finally:
                    require(record_command(output, report, "release", prepare + ["--release"], json_stdout=True,
                                           timeout=480), "Unable to confirm release of workspace holds")
            report["activity_after"] = activity(stack, state)
            require(report["activity_before"] == report["activity_after"], "Unexpected usage during browser measurement")
        report["latency"] = {str(users): summarize(output, users) for users in (1, ACTIVE)}
        report["ok"] = all(step["ok"] for step in report["steps"].values()) and all(
            row["successful"] == row["planned"] and row["p95_all_ms"] <= TARGET_MS
            for row in report["latency"][str(ACTIVE)].values())
        return report["ok"]
    finally:
        write_json(output / "summary.json", report)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--storage-parent", type=Path, default=Path("/data/lzq"))
    args = parser.parse_args()
    os.umask(0o077)
    def terminate(*_):
        raise SystemExit(143)
    signal.signal(signal.SIGTERM, terminate)
    sys.exit(0 if run(args.state, args.output_dir, args.storage_parent) else 1)
