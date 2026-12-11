"""Run three synchronized assistant rounds with ordinary lightweight portal traffic on the isolated station."""

import argparse
from bisect import bisect_left, bisect_right
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time

CI = Path(__file__).resolve().parent
TAGS = "abcdefghijklmnopqrst"
PHASES = ("first", "return", "strict")
ENTRY_STAGES = ("authorization_receipt_ms", "animation_end_ms", "editor_focus_ms", "first_trusted_input_ms")
PROFILE = json.loads((CI.parents[1] / "backend/app/auth/openscience_candidates.json").read_text())[
    "deploy-m6"
]["capacity_twenty"]


def read(path):
    return json.loads(path.read_text())


def write(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    tmp.replace(path)


def observe_workspaces(registry, output, stop, warm_file=None):
    """Read counters from this station's resident backends only. Export A–T aliases."""
    while warm_file is not None and not warm_file.is_file():
        if stop.wait(0.25):
            return
    registry_data = read(Path(registry) / "registry.json")
    owners = {r["workspace"]: k for k, r in registry_data["candidate_owners"].items() if k in TAGS}
    ids = subprocess.check_output(
        [
            "docker",
            "ps",
            "-q",
            "--no-trunc",
            "--filter",
            "label=org.nexpoly.m1.deployment=" + registry_data["deployment"],
            "--filter",
            "label=org.nexpoly.m1.role=backend",
        ],
        text=True,
        timeout=10,
    ).split()
    files = {}
    if ids:
        lines = subprocess.check_output(
            [
                "docker",
                "inspect",
                "-f",
                '{{index .Config.Labels "org.nexpoly.m1.workspace"}} {{.State.Pid}}',
                *ids,
            ],
            text=True,
            timeout=10,
        ).splitlines()
        for line in lines:
            workspace, pid = line.split()
            if workspace not in owners:
                continue
            paths = (Path("/proc") / pid / "cgroup").read_text().splitlines()
            child = next(x[4:] for x in paths if x.startswith("0::/") and x != "0::/")
            files[owners[workspace]] = Path("/sys/fs/cgroup") / child
    with (output / "workspace-cgroup.ndjson").open("x", buffering=1) as stream:
        while not stop.is_set():
            values = {}
            for tag, path in files.items():
                try:
                    cpu = dict(line.split() for line in (path / "cpu.stat").read_text().splitlines())
                    mem = dict(line.split() for line in (path / "memory.events").read_text().splitlines())
                    pressure = (path / "cpu.pressure").read_text().splitlines()[0].split("total=")[1]
                    values[tag] = {
                        "cpu_usec": int(cpu["usage_usec"]),
                        "throttle_usec": int(cpu["throttled_usec"]),
                        "cpu_some_usec": int(pressure),
                        "oom_kill": int(mem["oom_kill"]),
                    }
                except (FileNotFoundError, KeyError, ValueError, IndexError):
                    values[tag] = {"available": False}
            stream.write(json.dumps({"epoch_ms": round(time.time() * 1000), "residents": values}) + "\n")
            stop.wait(1)


def phase_rows(path, phase):
    try:
        report = read(path)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}
    if phase == "strict":
        if report.get("planned") != len(TAGS):
            return {}
        return {r["tag"]: r for r in report["accounts"]}
    if (
        report.get("mode") != "isolated"
        or report.get("planned_users") != len(TAGS)
        or not report.get("login_preload")
    ):
        return {}
    return report.get("rounds", {}).get(phase, {}).get("accounts", {})


def metrics(samples, latency_field="latency_ms"):
    observed = (sample.get(latency_field) for sample in samples if sample.get("ok"))
    correct = sorted(
        latency for latency in observed if isinstance(latency, (int, float))
        and math.isfinite(latency) and latency >= 0
    )
    rank = math.ceil(len(samples) * 0.95)
    clicks = [x["click_epoch_ms"] for x in samples if isinstance(x.get("click_epoch_ms"), (int, float))]
    return {
        "planned": len(samples),
        "successful": len(correct),
        "within_2s": sum(ms <= 2000 for ms in correct),
        "p95_correct_all_ms": correct[rank - 1] if rank and len(correct) >= rank else None,
        "successful_max_ms": max(correct, default=None),
        "clicks_observed": len(clicks),
        "first_click_epoch_ms": min(clicks, default=None),
        "last_click_epoch_ms": max(clicks, default=None),
    }


def rf_coverage(samples, path):
    if not path.is_file():
        return {"records_available": False}
    rows = [
        r
        for r in read(path)["rows"]
        if isinstance(r.get("sent_epoch_ms"), int)
        and isinstance(r.get("completed_epoch_ms"), int)
        and r["completed_epoch_ms"] >= r["sent_epoch_ms"]
    ]
    counts, own, intersect = [], 0, 0
    for sample in samples:
        click = sample.get("click_epoch_ms")
        if click is None:
            continue
        active = [r["tag"] for r in rows if r["sent_epoch_ms"] <= click < r["completed_epoch_ms"]]
        counts.append(len(active))
        own += sample["role"] in active
        end = click + (sample.get("latency_ms") or 0)
        intersect += any(r["sent_epoch_ms"] < end and r["completed_epoch_ms"] > click for r in rows)
    return {
        "records_available": True,
        "rf_intervals": len(rows),
        "observed_clicks": len(counts),
        "click_during_any_rf": sum(n > 0 for n in counts),
        "click_during_all_20_rf": sum(n == 20 for n in counts),
        "click_during_own_rf": own,
        "interaction_overlapped_rf": intersect,
        "min_rf_in_flight_at_click": min(counts, default=None),
        "max_rf_in_flight_at_click": max(counts, default=None),
    }


def model_windows(data, history=None):
    recovered = {}
    if history is not None:
        if (
            not data.get("run")
            or history.get("source_run") != data["run"]
            or history.get("wave_start") != data.get("wave_start")
        ):
            raise ValueError("Recovered history must belong to the same measured model wave")
        recovered = {row["tag"]: row for row in history["accounts"]}
    native, http, physical, kinds = [], [], [], {}
    for row in data.get("accounts", []):
        tag, start = row["tag"], row.get("start_ms")
        if not isinstance(start, (int, float)):
            continue
        post = row.get("post_ms")
        post_end = start + post if isinstance(post, (int, float)) and post >= 0 else None
        if post_end is not None:
            http.append((tag, start, post_end))
        end = recovered.get(tag, {}).get("terminal_epoch_ms")
        kind = "recovered_persisted_terminal"
        if not isinstance(end, (int, float)):
            end, kind = row.get("terminal_epoch_ms"), "original_persisted_terminal"
        if not isinstance(end, (int, float)):
            # A synchronous POST response puts an upper bound on native turn duration.
            # A failed history poll supplies no evidence of work after the response.
            end, kind = post_end, "client_response_upper_bound"
        if isinstance(end, (int, float)) and end >= start:
            native.append((tag, start, end))
            kinds[kind] = kinds.get(kind, 0) + 1
    if len(native) != len(TAGS) or {x[0] for x in native} != set(TAGS):
        raise ValueError("An auditable twenty-owner model observation is required")
    for tag, ledger in data.get("ledger", {}).get("per_owner", {}).items():
        for row in ledger["rows"]:
            start = row.get("physical_prefill_epoch_ms")
            end = row.get("physical_finish_epoch_ms")
            if isinstance(start, int) and isinstance(end, int) and start <= end and type(row.get("background")) is bool:
                physical.append((tag, start, end, row["background"]))
    return native, http, physical, kinds


def reconcile_workload(output, model_report, history_path=None, phase_models=None):
    files = {"r1-first": model_report}
    if phase_models is not None:
        for i in range(1, 4):
            for phase in PHASES:
                name = f"r{i}-{phase}"
                if name not in files:
                    files[name] = phase_models / name / "model-20-final.json"
    model, http, physical, confirmed = [], [], [], []
    kinds, runs, fingerprints = {}, set(), set()
    worker_pin = None
    for name, path in files.items():
        data = read(path)
        recovered = read(history_path) if history_path and name == "r1-first" else None
        native, requests, work, sources = model_windows(data, recovered)
        if phase_models is not None:
            run = data.get("run")
            if (not run or run in runs or data.get("status") != "measured" or not data.get("ended")
                    or data.get("planned") != len(TAGS) or len(data["accounts"]) != len(TAGS)):
                raise ValueError(f"Missing, incomplete or duplicated model wave for {name}")
            runs.add(run)
            worker = data.get("worker_before", {})
            pin = (worker.get("container"), worker.get("model"), worker.get("model_manifest_sha256"))
            after = data.get("worker_after", {})
            if (not all(pin) or pin != (after.get("container"), after.get("model"), after.get("model_manifest_sha256"))
                    or (worker_pin is not None and pin != worker_pin)):
                raise ValueError(f"Model waves must use the same measured worker and weight manifest: {name}")
            worker_pin = pin
            for ledger in data["ledger"]["per_owner"].values():
                for row in ledger["rows"]:
                    key = row["request_fingerprint"]
                    if key in fingerprints:
                        raise ValueError("The same physical request appears in multiple model records")
                    fingerprints.add(key)
        persisted = {r["tag"] for r in [*data["accounts"], *(recovered or {}).get("accounts", [])]
                     if isinstance(r.get("terminal_epoch_ms"), (int, float))}
        model.extend(native)
        confirmed.extend((tag, s, e) for tag, s, e in native if tag in persisted)
        http.extend(requests)
        physical.extend((tag, s, e, bg, name) for tag, s, e, bg in work)
        for kind, count in sources.items():
            kinds[kind] = kinds.get(kind, 0) + count
    snapshots = output / "workspace-cgroup.ndjson"
    supplemental = output / "after-warm/workspace-cgroup.ndjson"
    if supplemental.is_file():
        snapshots = supplemental
    counters = (
        [json.loads(line) for line in snapshots.read_text().splitlines()] if snapshots.is_file() else []
    )
    times = [x["epoch_ms"] for x in counters]
    report = {
        "definition": "Intervals include their start and exclude their end. Native turn starts at actual POST and ends at persisted terminal if observed. A completed HTTP exchange supplies only an upper bound when the terminal is missing. A timeout while reading history supplies no extension. Model POST and physical worker intervals are separately reported. RF covers the actual HTTP exchange. Container counters include other work in that container.",
        "model_end_sources": kinds,
        "model_http_intervals": len(http),
        "model_wave_count": len(files),
        "physical_foreground_intervals": sum(not bg for _, _, _, bg, _ in physical),
        "physical_background_intervals": sum(bg for _, _, _, bg, _ in physical),
        "phases": [],
    }
    for i in range(1, 4):
        for phase in PHASES:
            rf = read(output.parent / f"rf-r{i}-{phase}.json")
            requests = [
                (x["tag"], x["sent_epoch_ms"], x["completed_epoch_ms"])
                for x in rf["rows"]
                if isinstance(x.get("sent_epoch_ms"), int) and isinstance(x.get("completed_epoch_ms"), int)
            ]
            raw = phase_rows(output / f"r{i}-{'strict' if phase == 'strict' else 'ordinary'}.json", phase)
            if phase_models is not None:
                rf_owners = {tag for tag, _, _ in requests}
                if (len(rf_owners) != len(requests) or not rf_owners <= set(TAGS)
                        or any(end < start for _, start, end in requests)):
                    raise ValueError(f"Invalid or duplicated RF interval for r{i}-{phase}")
            points = []
            for tag in TAGS:
                click = raw.get(tag, {}).get("click_epoch_ms")
                if not isinstance(click, (int, float)):
                    continue
                pending = {t for t, s, e in model if s <= click < e}
                predicting = {t for t, s, e in requests if s <= click < e}
                point = {
                    "role": tag,
                    "click_epoch_ms": click,
                    "model_pending": len(pending),
                    "rf_in_flight": len(predicting),
                    "own_model": tag in pending,
                    "own_rf": tag in predicting,
                }
                live_foreground = [(t, wave) for t, s, e, bg, wave in physical if not bg and s <= click < e]
                point["model_worker_foreground"] = len({t for t, _ in live_foreground})
                point["model_worker_foreground_waves"] = sorted({wave for _, wave in live_foreground})
                point["model_worker_background"] = len({t for t, s, e, bg, _ in physical if bg and s <= click < e})
                point["model_post_in_flight"] = len({t for t, s, e in http if s <= click < e})
                point["model_pending_with_observed_terminal"] = len({t for t, s, e in confirmed if s <= click < e})
                latency = raw[tag].get("click_to_interactive_ms" if phase == "strict" else "interactive_ms")
                if isinstance(latency, (int, float)):
                    start, end = bisect_right(times, click) - 1, bisect_left(times, click + latency)
                    if (
                        0 <= start <= end < len(times)
                        and click - times[start] <= 2500
                        and times[end] - click - latency <= 2500
                    ):
                        pre = counters[start]["residents"].get(tag, {})
                        post = counters[end]["residents"].get(tag, {})
                        keys = ("cpu_usec", "throttle_usec", "cpu_some_usec", "oom_kill")
                        if all(k in pre and k in post and post[k] >= pre[k] for k in keys):
                            point["workspace_counter_delta"] = {k: post[k] - pre[k] for k in keys}
                            point["sampled_interval_ms"] = times[end] - times[start]
                points.append(point)
            report["phases"].append(
                {
                    "round": i,
                    "phase": phase,
                    "planned_clicks": 20,
                    "browser_owner_records": len(raw),
                    "observed_clicks": len(points),
                    "model_interval_count": len(model),
                    "rf_interval_count": len(requests),
                    "during_model": sum(x["model_pending"] > 0 for x in points),
                    "during_rf": sum(x["rf_in_flight"] > 0 for x in points),
                    "during_both": sum(x["model_pending"] > 0 and x["rf_in_flight"] > 0 for x in points),
                    "during_model_post": sum(x["model_post_in_flight"] > 0 for x in points),
                    "during_physical_foreground": sum(x["model_worker_foreground"] > 0 for x in points),
                    "during_physical_foreground_and_rf": sum(
                        x["model_worker_foreground"] > 0 and x["rf_in_flight"] > 0 for x in points
                    ),
                    "during_physical_foreground_and_own_rf": sum(x["model_worker_foreground"] > 0 and x["own_rf"] for x in points),
                    "during_confirmed_native_and_rf": sum(x["model_pending_with_observed_terminal"] > 0 and x["rf_in_flight"] > 0 for x in points),
                    "during_confirmed_native_and_rf_without_foreground": sum(
                        x["model_pending_with_observed_terminal"] > 0 and x["rf_in_flight"] > 0 and not x["model_worker_foreground"] for x in points
                    ),
                    "during_physical_background": sum(x["model_worker_background"] > 0 for x in points),
                    "during_all20_both": sum(
                        x["model_pending"] == 20 and x["rf_in_flight"] == 20 for x in points
                    ),
                    "own_model_and_rf": sum(x["own_model"] and x["own_rf"] for x in points),
                    "points": points,
                }
            )
    write(output / ("workload-overlap-phases.json" if phase_models is not None else "workload-overlap.json"), report)


def summarize(output):
    result = {}
    for phase in PHASES:
        all_samples, runs = [], []
        for i in range(1, 4):
            name = "strict" if phase == "strict" else "ordinary"
            raw = phase_rows(output / f"r{i}-{name}.json", phase)
            samples = []
            for tag in TAGS:
                r = raw.get(tag, {})
                time_field = "click_to_interactive_ms" if phase == "strict" else "interactive_ms"
                latency = r.get(time_field)
                good = (
                    r.get("ok") is True
                    and isinstance(latency, (int, float))
                    and math.isfinite(latency)
                    and latency >= 0
                )
                sample = {
                    "role": tag,
                    "recorded": good or (r.get("ok") is False and bool(r.get("error"))),
                    "ok": good,
                    "latency_ms": latency if good else None,
                    "click_epoch_ms": r.get("click_epoch_ms"),
                }
                entry = r.get("entry_timing") or {}
                for field in ENTRY_STAGES:
                    sample[field] = entry.get(field)
                if phase == "strict" and good:
                    sample.update(
                        input_ms=r["click_to_input_ms"],
                        click_after_visible_ms=r["click_after_visible_ms"],
                        followup_read_ms=r["followup_list_ms"],
                    )
                elif good:
                    confirmed = r.get("verified_session_list_ms")
                    requested = r.get("verification_request_start_ms")
                    sample["click_to_latest_list_ms"] = confirmed
                    if isinstance(confirmed, (int, float)) and isinstance(requested, (int, float)):
                        sample["latest_list_request_ms"] = confirmed - requested
                samples.append(sample)
            all_samples.extend(samples)
            runs.append(
                {
                    "round": i,
                    **metrics(samples),
                    "accounts": samples,
                    "rf_http_overlap": rf_coverage(samples, output.parent / f"rf-r{i}-{phase}.json"),
                }
            )
        result[phase] = {"all": metrics(all_samples), "rounds": runs}
        fields = ENTRY_STAGES + (("input_ms", "click_after_visible_ms", "followup_read_ms") if phase == "strict"
                                 else ("click_to_latest_list_ms", "latest_list_request_ms"))
        for field in fields:
            result[phase][field] = metrics(all_samples, field)
            for run in runs:
                run[field] = metrics(run["accounts"], field)
    return result


def verdict(metrics_by_phase, business, steps, *, entry_timing=False):
    def full(phase):
        return all(
            len(run["accounts"]) == len(TAGS) and all(x["recorded"] for x in run["accounts"])
            for run in metrics_by_phase[phase]["rounds"]
        )

    def passes(row):
        return row["p95_correct_all_ms"] is not None and row["p95_correct_all_ms"] <= 2000

    pooled = {p: full(p) and passes(metrics_by_phase[p]["all"]) for p in PHASES}
    per_round = {p: full(p) and all(passes(row) for row in metrics_by_phase[p]["rounds"]) for p in PHASES}
    finished = (
        all(full(p) for p in PHASES)
        and bool(business.get("planned"))
        and not business.get("abort")
        and (
            business.get("all_steady", {}).get("n") == business["planned"]
            and business.get("browser_finished_observed")
        )
    )
    primary = bool(finished and pooled["first"] and pooled["return"])
    strict = bool(finished and pooled["strict"])
    success = len(steps) == 7 and not any(steps.values())
    complete_timings = all(
        len(metrics_by_phase[p]["rounds"]) == 3 and all(
            row.get(field, {}).get("successful") == len(TAGS)
            for row in metrics_by_phase[p]["rounds"] for field in ENTRY_STAGES
        ) for p in PHASES
    )
    all_entries = bool(finished and success and complete_timings and all(per_round.values()))
    ok = all_entries if entry_timing else primary
    return {
        "measurement_complete": bool(finished),
        "all_steps_succeeded": success,
        "pooled_phase_slo": pooled,
        "all_rounds_phase_slo": per_round,
        "slo_met": primary,
        "strict_slo_met": strict,
        "every_round_slo_met": per_round["first"] and per_round["return"],
        "strict_every_round_slo_met": per_round["strict"],
        "entry_timings_complete": complete_timings,
        "all_three_entries_every_round_passed": all_entries,
        "overall_ok": ok,
        "ok": ok,
        "ok_definition": (
            "Completed all scheduled browser and business steps, observed all four entry stages for every click, "
            "and all nine all-attempt P95 values <= 2000 ms (20 users per phase per round)."
            if entry_timing else
            "Complete measurement and pooled all-attempt P95 <= 2000 ms for each of first and return (60 per phase). "
            "Functional failures, individual round and strict P95 are reported separately."
        ),
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--station", type=Path)
    p.add_argument(
        "--output",
        type=Path,
        required=True,
        help="New private coordination directory shared with the RF driver",
    )
    p.add_argument("--node", default=shutil.which("node"))
    p.add_argument("--business-cap-seconds", type=int, default=900)
    p.add_argument("--entry-timing", action="store_true",
                   help="Require all four post-click timing stages and the two-second SLO in every phase of every round")
    p.add_argument(
        "--browser-ready-file",
        type=Path,
        help="Wait for the station's current warm-up completion marker before opening browsers",
    )
    p.add_argument(
        "--reconcile-model",
        type=Path,
        help="Offline reconciliation of trusted clicks with completed RF and model observations",
    )
    p.add_argument(
        "--model-history",
        type=Path,
        help="Recovered persisted terminal records from the exact original model run",
    )
    p.add_argument("--phase-models", type=Path, help="With --reconcile-model for r1-first, also load the other eight "
                   "rN-{first,return,strict}/model-20-final.json files here. Write workload-overlap-phases.json.")
    args = p.parse_args()
    os.umask(0o077)
    if args.reconcile_model:
        reconcile_workload(args.output.resolve(strict=True), args.reconcile_model, args.model_history, args.phase_models)
        if args.phase_models is not None:
            return 0
        summary_path = args.output / "mixed-summary.json"
        saved = read(summary_path)
        saved["metrics"] = summarize(args.output)
        saved.update(verdict(saved["metrics"], read(args.output / "business/summary.json"), saved["steps"],
                             entry_timing=saved.get("entry_timing", False)))
        write(summary_path, saved)
        return 0
    if args.phase_models is not None:
        p.error("--phase-models requires --reconcile-model")
    if args.station is None:
        p.error("--station is required to run a test")
    if args.business_cap_seconds < 60:
        p.error("The business load must span at least one minute")
    site = args.station.resolve(strict=True)
    stack = read(site / "running.json")
    if not (
        stack.get("capacity_twenty") is True
        and stack.get("platform_server_tls") is True
        and stack.get("environment") == "deploy-m6"
        and stack.get("state_dir") == str(site)
        and stack.get("parent") == PROFILE["parent"]
        and stack.get("agent") == PROFILE["agent"]
    ):
        raise ValueError("Expected the dedicated twenty-owner platform")
    if (
        not args.node
        or int(subprocess.check_output([args.node, "-p", "process.versions.node.split('.')[0]"], text=True))
        < 22
    ):
        raise ValueError("Use Node 22 or newer for the station browser harness")
    output = args.output.resolve()
    output.mkdir(mode=0o700, exist_ok=False)
    business = output / "business"

    def run_logged(command, log):
        with (output / log).open("x") as stream:
            return subprocess.run(command, stdout=stream, stderr=subprocess.STDOUT).returncode

    report = {"started": datetime.now(timezone.utc).isoformat(), "steps": {}, "entry_timing": args.entry_timing}
    browser_args = ["--state", str(site), "--users", "20"]
    if args.entry_timing:
        browser_args.append("--entry-timing")
    with ThreadPoolExecutor(max_workers=2) as pool:
        stop = threading.Event()
        observer = pool.submit(observe_workspaces, stack["registry"], output, stop, args.browser_ready_file)
        service = pool.submit(
            run_logged,
            [
                sys.executable,
                str(CI / "benchmark_station_soak.py"),
                "--station",
                str(site),
                "--output",
                str(business),
                "--duration",
                str(args.business_cap_seconds),
                "--skip-stress",
                "--until-browser-finished",
            ],
            "business.log",
        )
        try:
            while not (business / "progress.json").is_file() or (
                args.browser_ready_file and not args.browser_ready_file.is_file()
            ):
                if service.done():
                    raise RuntimeError("Lightweight business preflight did not pass")
                time.sleep(0.2)
            for i in range(1, 4):
                for kind, script, extra in (
                    (
                        "ordinary",
                        "benchmark_openscience_assistant_click.mjs",
                        ["--mode", "isolated", "--login-preload"],
                    ),
                    ("strict", "verify_openscience_login_completion.mjs", []),
                ):
                    if service.done():
                        raise RuntimeError("Business load ended before all browser rounds")
                    label = f"r{i}-{kind}"
                    command = [
                        args.node,
                        str(CI / script),
                        *browser_args,
                        *extra,
                        "--gate-prefix",
                        str(output / f"r{i}"),
                        "--output",
                        str(output / (label + ".json")),
                    ]
                    report["steps"][label] = run_logged(command, label + ".log")
        except RuntimeError as exc:
            report["error"] = str(exc)
        finally:
            stop.set()
            try:
                observer.result()
            except Exception as exc:
                report["workspace_probe_error"] = type(exc).__name__
            if business.is_dir():
                (business / "browser-finished").touch(exist_ok=False)
            report["steps"]["business"] = service.result()
    report["finished"] = datetime.now(timezone.utc).isoformat()
    report["metrics"] = summarize(output)
    business_report = business / "summary.json"
    report.update(
        verdict(
            report["metrics"], read(business_report) if business_report.is_file() else {}, report["steps"],
            entry_timing=args.entry_timing
        )
    )
    write(output / "mixed-summary.json", report)
    return not (report["ok"] and report["all_steps_succeeded"])


if __name__ == "__main__":
    raise SystemExit(main())
