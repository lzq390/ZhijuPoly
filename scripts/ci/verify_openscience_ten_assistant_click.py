"""Seed, prewarm and benchmark the shared and private ten-user comparison sites."""

import argparse
from contextlib import contextmanager
import fcntl
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

from verify_openscience_m6_ten_capacity import ACTIVE, browser_gate, device, isolated, preflight, require

CI = Path(__file__).resolve().parent
PHASES = ("first", "return")
TARGET_MS = 2000
ORDER = (("shared", "isolated"), ("isolated", "shared"), ("shared", "isolated"))


def write_json(path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, indent=2, allow_nan=False) + "\n")
    temporary.replace(path)


def record_command(output, report, name, command, *, json_stdout=False, timeout):
    start = time.monotonic()
    stdout = output / (name + (".json" if json_stdout else ".log"))
    result = report["steps"][name] = {"ok": False}
    try:
        with stdout.open("x") as stream, (output / (name + ".err")).open("x") as errors:
            done = subprocess.run(command, cwd=CI.parents[1], stdout=stream, stderr=errors, timeout=timeout,
                                  env={**os.environ, "TMPDIR": str(output / "browser-tmp")})
            result.update(exit_code=done.returncode, ok=done.returncode == 0)
    except (OSError, subprocess.TimeoutExpired) as error:
        result["error"] = str(error)
    finally:
        result["wall_seconds"] = round(time.monotonic() - start, 3)
        write_json(output / "summary.json", report)
    return result["ok"]


def pooled(output):
    groups = {}
    for mode in ("isolated", "shared"):
        phases = {phase: [] for phase in PHASES}
        for label in "ABC":
            try:
                rounds = json.loads((output / f"{mode}-final{label}.json").read_text())["rounds"]
            except (FileNotFoundError, ValueError, KeyError):
                rounds = {}  # A process failure still consumes ten planned samples.
            for phase in PHASES:
                accounts = rounds.get(phase, {}).get("accounts", {})
                for tag in "abcdefghij":
                    row = accounts.get(tag, {})
                    if row.get("ok") is True:
                        phases[phase].append(row["interactive_ms"])
        groups[mode] = {}
        total = ACTIVE * len(ORDER)
        rank = math.ceil(total * .95)
        for phase, times in phases.items():
            p95 = sorted(times)[rank-1] if len(times) >= rank else None
            groups[mode][phase] = {
                "successful": len(times), "planned": total, "p95_all_ms": p95,
                "within_2000ms": sum(t <= TARGET_MS for t in times),
                "meets_2000ms": p95 is not None and p95 <= TARGET_MS,
            }
    return groups


@contextmanager
def recorded_gate(stack, registry, report, active=ACTIVE):
    # Preserve verification that the gate closed, including after a failed seed,
    # partial preparation or signal. A failure to close must still propagate.
    failure = None
    gate = browser_gate(stack, registry) if active == ACTIVE else browser_gate(stack, registry, active)
    with gate:
        try:
            yield
        except BaseException as error:
            failure = error
    report["gate_closed"] = True
    if failure is not None:
        raise failure


def run(args):
    state = args.state.resolve(strict=True)
    output = args.output_dir.resolve()
    output.mkdir(mode=0o700)
    (output / "browser-tmp").mkdir(mode=0o700)
    report = {"ok": False, "measurement_complete": False, "steps": {}}
    try:
        stack, registry = isolated(state)
        shared = json.loads((args.shared_output / "images.json").read_text())
        require(all(shared.get(k) for k in ("ui_image", "backend_image")), "Missing ready shared comparison images")
        report["shared_images"] = shared
        check = preflight(args.storage_parent, args.backup_parent or state.parent, "local-destinations", provision=False)
        report["preflight"] = check
        require(check["ready"], "Ten-user preflight refused: " + ", ".join(check["blockers"]))
        target = device(args.storage_parent.resolve(strict=True))
        require(all(row["device"] == target and device(Path(row["file"])) == target
                    for row in registry["host_media"].values()), "Registry volumes are not on the checked disk")

        def browser(mode, name, *extra):
            script = CI / "benchmark_openscience_assistant_click.mjs"
            command = ["node", str(script), "--state", str(state), "--mode", mode,
                       "--output", str(output / (name + ".json")), *extra]
            return record_command(output, report, name, command, timeout=600)

        warm = [sys.executable, "-B", str(CI.parent / "openscience_prewarm_ten.py"), "--state", str(state)]
        with (state / "deployment").open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with recorded_gate(stack, registry, report):
                for mode in ("shared", "isolated"):
                    require(browser(mode, "seed-" + mode, "--seed"), f"{mode} session seeding failed")
                try:
                    require(record_command(output, report, "prepare", warm + ["--parallel", "2", "--hold-seconds", "900"],
                                           json_stdout=True, timeout=1200), "Ten-user preparation failed")
                    for label, pair in zip("ABC", ORDER):
                        for mode in pair:
                            browser(mode, f"{mode}-final{label}")
                finally:
                    require(record_command(output, report, "release", warm + ["--release"], json_stdout=True,
                                           timeout=1200), "Preparation release failed")
        report["pooled"] = pooled(output)
        report["measurement_complete"] = all(
            phase["successful"] == phase["planned"] for arm in report["pooled"].values() for phase in arm.values())
        report["ok"] = (report["measurement_complete"] and all(step["ok"] for step in report["steps"].values())
                        and all(phase["meets_2000ms"] for phase in report["pooled"]["isolated"].values()))
    except BaseException as error:
        report["error"] = f"{type(error).__name__}: {error}"
        raise
    finally:
        write_json(output / "summary.json", report)
    return report["ok"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True, help="Running isolated capacity-ten site")
    parser.add_argument("--shared-output", type=Path, required=True, help="Running shared launcher's output directory")
    parser.add_argument("--output-dir", type=Path, required=True, help="New directory for browser reports and logs")
    parser.add_argument("--storage-parent", type=Path, default=Path("/data/lzq"))
    parser.add_argument("--backup-parent", type=Path, help="Archive medium (defaults to the site state's parent)")
    args = parser.parse_args()
    os.umask(0o077)
    def terminate(*_):
        raise SystemExit(143)
    signal.signal(signal.SIGTERM, terminate)
    sys.exit(0 if run(args) else 1)
