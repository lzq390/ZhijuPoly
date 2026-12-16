#!/usr/bin/env python3
"""Exercise the capacity20 station through its TLS portal. Only aggregate identities are exported."""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import shutil
import subprocess
import threading
import time
from uuid import uuid4

from benchmark_platform_modules import BASE, PATHS, READS, StationLogin, actors_for
from openscience_m3_ledger import pg_target, query


PG_STATS = """
SELECT json_build_object('sessions',numbackends,'deadlocks',deadlocks,'temp_bytes',temp_bytes,
    'client_sessions',(SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() AND backend_type='client backend'),
    'parallel_workers',(SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() AND backend_type='parallel worker'),
    'idle_in_transaction',(SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() AND state LIKE 'idle in transaction%'),
    'oldest_idle_transaction_s',(SELECT coalesce(max(extract(epoch FROM clock_timestamp()-xact_start)),0)::int
             FROM pg_stat_activity WHERE datname=current_database() AND state LIKE 'idle in transaction%'),
    'lock_waiters',(SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() AND wait_event_type='Lock'),
    'by_role',(SELECT json_object_agg(role_name,n) FROM
                 (SELECT coalesce(usename,'background') AS role_name,count(*) n FROM pg_stat_activity
                  WHERE datname=current_database() GROUP BY usename) c),
    'max_connections',current_setting('max_connections')::int,'commits',xact_commit,'rollbacks',xact_rollback)
FROM pg_stat_database WHERE datname=current_database();
"""


def stamp():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def write_json(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    tmp.replace(path)


def http(actor, method, path, body=None, headers=None):
    conn = StationLogin(actor.args.station, actor.args.station_origin)
    try:
        conn.request(method, BASE + path, json.dumps(body) if body is not None else None,
                     {**(actor.headers if headers is None else headers), "Content-Type": "application/json"})
        r = conn.getresponse()
        raw = r.read()
        return r.status, json.loads(raw) if raw and r.status < 400 else {}
    finally:
        conn.close()


def library_ok(actor, data):
    return isinstance(data, dict) and isinstance(data.get("items"), list) and (
        any(x.get("id") == actor.record and x.get("name") == actor.marker for x in data["items"])
        and all(not x["name"].startswith(actor.run_marker) or x["name"] == actor.marker for x in data["items"])
    )


def overview_error(actor, obj):
    fields = {"knowledge": "sources", "summary": "daily", "recent": "items"}
    missing = [name for name, key in fields.items() if not isinstance((obj.get(name) or {}).get(key), list)]
    tasks = obj.get("tasks") or {}
    missing.extend(name for name in ("monomerMd", "monomerDft", "polymerMd", "polymerizationBatch")
                   if not isinstance((tasks.get(name) or {}).get("items"), list))
    if not library_ok(actor, obj.get("structures")):
        missing.append("structures")
    return "incomplete_overview:" + ",".join(missing) if missing else ""


def action(actor, label):
    if label in ("login", "logout"):
        return actor.call(label)
    if label == "status":
        status, obj = http(actor, "GET", "structure-library/status")
        return status, "" if status == 200 and obj.get("available") and obj.get("schema_ready") else "unavailable"
    if label == "create":
        body = {"name": actor.marker, "smiles": "C", "ket": {"root": {"nodes": [{"$ref": "m"}]},
                "m": {"type": "molecule", "atoms": [{"label": "C"}], "bonds": []}},
                "editor_version": "capacity-test", "client_request_id": str(uuid4())}
        status, obj = http(actor, "POST", PATHS["library_list"], body)
        if status == 201 and obj.get("name") == actor.marker and obj.get("id"):
            actor.record = obj["id"]
            actor.revision = obj.get("metadata_revision")
            return status, "" if actor.revision else "missing_revision"
        return status, "create_failed"
    if label == "rename":
        name = actor.run_marker + chr(65 + actor.index) + "-" + uuid4().hex[:8]
        status, obj = http(actor, "PATCH", PATHS["library_detail"] + actor.record,
                           {"name": name, "metadata_revision": actor.revision})
        if status == 200 and obj.get("id") == actor.record and obj.get("name") == name and obj.get("metadata_revision") == actor.revision + 1:
            actor.marker, actor.revision = name, obj["metadata_revision"]
            return status, ""
        return status, "rename_failed"
    if label == "csrf":
        headers = {k: v for k, v in actor.headers.items() if k != "X-CSRF-Token"}
        status, _ = http(actor, "PATCH", PATHS["library_detail"] + actor.record,
                         {"name": actor.marker, "metadata_revision": actor.revision}, headers=headers)
        return status, "" if status == 403 else "missing_csrf_was_not_rejected"
    if label in ("detail", "foreign", "delete", "deleted", "anonymous"):
        if label == "anonymous":
            status, _ = http(actor, "GET", PATHS["library_list"], headers={})
            return status, "" if status == 401 else "anonymous_allowed_or_unavailable"
        rid = actor.foreign_record if label == "foreign" else actor.record
        if not rid:
            return 0, "missing_record"
        status, obj = http(actor, "DELETE" if label == "delete" else "GET", PATHS["library_detail"] + rid)
        if label == "detail":
            ok = status == 200 and actor.valid("library_detail", obj)
        else:
            ok = status == (204 if label == "delete" else 404)
        return status, "" if ok else "record_check"
    if label == "overview":
        status, obj = http(actor, "GET", actor.overview)
        return status, overview_error(actor, obj) if status == 200 else "business_or_http"
    elif label == "standardize":
        status, obj = http(actor, "POST", "structure/standardize-smiles", {"smiles": "OCC"})
        ok = status == 200 and obj.get("standardized_smiles") == "CCO" and obj.get("changed") is True
    else:
        status, obj = http(actor, "GET", PATHS[label])
        ok = status == 200 and (library_ok(actor, obj) if label == "library_list" else actor.valid(label, obj))
    return status, "" if ok else "business_or_http"


def measured(actor, label, phase, due=None):
    start = time.monotonic()
    try:
        code, error = action(actor, label)
    except Exception as exc:
        code, error = 0, type(exc).__name__
    end = time.monotonic()
    return {"at": stamp(), "owner": chr(65 + actor.index), "route": label, "phase": phase,
            "status": code, "error": error, "ms": round((end - start) * 1000, 2),
            "queue_ms": round((start - due) * 1000, 2) if due is not None else 0,
            "scheduled_ms": round((end - (due if due is not None else start)) * 1000, 2)}


def summary(rows, planned=None):
    vals = sorted(r["scheduled_ms"] for r in rows)
    ok = [r["scheduled_ms"] for r in rows if not r["error"]]
    rank = math.ceil(.95 * max(len(rows), planned or 0))
    def metric(frac, samples):
        return round(sorted(samples)[math.ceil(len(samples)*frac)-1], 2) if samples else None
    return {"n": len(rows), "ok": len(ok), "errors": dict(Counter(
        (str(r["status"]) + "/" + r["error"]) for r in rows if r["error"])),
        "p50_ms": metric(.50, vals), "p95_ms": metric(.95, vals), "max_ms": max(vals, default=None),
        "p95_correct_all_ms": sorted(ok)[rank-1] if rank and len(ok) >= rank else None,
        "ok_p95_ms": metric(.95, ok),
        "wire_ok_p95_ms": metric(.95, [r["ms"] for r in rows if not r["error"]]),
        "ok_within_2s": sum(v <= 2000 for v in ok),
        "queue_p95_ms": metric(.95, [r["queue_ms"] for r in rows])}


def breakdown(rows, key):
    groups = defaultdict(list)
    for row in rows:
        groups[row[key]].append(row)
    return {k: summary(v) for k, v in sorted(groups.items())}


def scheduled_slots(start, cadence, cap, finish_file=None):
    if finish_file is None:
        return cap
    try:
        finished = finish_file.stat().st_mtime
    except FileNotFoundError:
        return cap
    return max(1, min(cap, math.ceil((finished - start) / cadence)))


def container_metrics(cid):
    pid = subprocess.check_output(["docker", "inspect", "-f", "{{.State.Pid}}", cid], text=True, timeout=5).strip()
    cpath = Path("/proc", pid, "cgroup").read_text().split("0::")[1].strip().lstrip("/")
    cg = Path("/sys/fs/cgroup") / cpath
    memory = dict(line.split() for line in (cg / "memory.events").read_text().splitlines())
    cpu = dict(line.split() for line in (cg / "cpu.stat").read_text().splitlines())
    return {"mem_mib": round(int((cg / "memory.current").read_text()) / 2**20, 1),
            "oom_kills": int(memory["oom_kill"]), "cpu_usec": int(cpu["usage_usec"]),
            "throttled_usec": int(cpu["throttled_usec"])}


def resource(pg, state, out_dir):
    record = {"at": stamp(), "load_1m": float(Path("/proc/loadavg").read_text().split()[0])}
    mem = dict((key.rstrip(":"), int(val)) for key, val, *_ in
               (line.split() for line in Path("/proc/meminfo").read_text().splitlines()))
    record["host_available_mib"] = round(mem["MemAvailable"] / 1024)
    record["swap_used_mib"] = round((mem["SwapTotal"] - mem["SwapFree"]) / 1024)
    for fs, path in (("system", Path("/")), ("data", out_dir)):
        record[fs + "_free_gib"] = round(shutil.disk_usage(path).free / 2**30, 2)
    guest = state.parent / "current-live/guest-start.json"
    if guest.is_file():
        try:
            pid = str(json.loads(guest.read_text())["qemu_pid"])
            status = (Path("/proc") / pid / "status").read_text().splitlines()
            record["guest_rss_mib"] = round(int(next(x.split()[1] for x in status if x.startswith("VmRSS:"))) / 1024, 1)
            record["guest_swap_mib"] = round(int(next(x.split()[1] for x in status if x.startswith("VmSwap:"))) / 1024, 1)
        except (KeyError, FileNotFoundError, StopIteration, ValueError):
            record["guest_probe_error"] = True
    try:
        record["pg"] = query(pg, PG_STATS, {}, "nexpoly_deploy_m6")[0]
        record["pg_container"] = container_metrics(pg)
        deployment = (state / "deployment").read_text().strip()
        full_api = subprocess.check_output(["docker", "ps", "-q", "--filter", "label=org.nexpoly.twenty.platform=" + deployment,
                                            "--filter", "name=^/nexpoly-capacity20-platform-api$"], text=True, timeout=5).split()
        if len(full_api) == 1:
            record["api_container"] = container_metrics(full_api[0])
    except Exception as exc:
        record["probe_error"] = type(exc).__name__
    return record


def stress_stage(actors, routes, workers):
    rows = []
    waves = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for wave, uniform in enumerate((None, "overview", "library_list", None, "overview")):
            barrier = threading.Barrier(workers + 1)
            def one(i):
                barrier.wait(timeout=30)
                start = time.monotonic()
                row = measured(actors[i % len(actors)], uniform or routes[(i + wave) % len(routes)], f"stress_{workers}")
                return row, start, time.monotonic()
            pending = [pool.submit(one, i) for i in range(workers)]
            barrier.wait(timeout=30)
            output = [f.result() for f in pending]
            group = [row for row, _, _ in output]
            rows.extend(group)
            edges = sorted((t, delta) for _, start, stop in output for t, delta in ((start, 1), (stop, -1)))
            current = peak = 0
            for _, delta in edges:
                current += delta
                peak = max(peak, current)
            waves.append({"route": uniform or "mixed", "peak_requests": peak,
                          "release_spread_ms": round((max(x[1] for x in output)-min(x[1] for x in output))*1000, 2),
                          **summary(group)})
    return rows, waves


def recover(args, actor):
    """End the dedicated API process inside its container and observe Docker's configured restart."""
    ready = args.output / "recovery-ready.json"
    if not ready.is_file() or not 0 <= time.time() - ready.stat().st_mtime < 280 or (args.output / "recovery-complete.json").exists():
        raise RuntimeError("No live recovery gate")
    container = "nexpoly-capacity20-platform-api"
    def inspect():
        data = json.loads(subprocess.check_output(["docker", "inspect", container], text=True, timeout=5))[0]
        if (data["Config"]["Labels"].get("org.nexpoly.twenty.platform") != (args.station / "deployment").read_text().strip()
                or data["HostConfig"]["RestartPolicy"]["Name"] != "unless-stopped"
                or "uvicorn" not in " ".join(data["Args"])):
            raise RuntimeError("Unexpected API deployment or restart policy")
        return data["State"]["Status"], data["RestartCount"]
    state, before = inspect()
    if state != "running" or action(actor, "login") != (200, ""):
        raise RuntimeError("API or recovery observer login unavailable")
    evidence = {"started_utc": stamp(), "restart_before": before, "probes": []}
    try:
        if action(actor, "status") != (200, ""):
            raise RuntimeError("API not ready before recovery")
        start = time.monotonic()
        subprocess.run(["docker", "exec", container, "python", "-c", "import os,signal; os.kill(1,signal.SIGTERM)"],
                       timeout=8, check=True, capture_output=True)
        while time.monotonic()-start < 120:
            row = measured(actor, "status", "recovery_probe")
            state, after = inspect()
            elapsed = round(time.monotonic()-start, 3)
            evidence["probes"].append({"s": elapsed, "status": row["status"], "error": row["error"],
                                       "container": state, "count": after})
            if state == "running" and after == before+1 and not row["error"]:
                evidence.update({"restart_after": after, "authenticated_ready_s": elapsed, "finished_utc": stamp()})
                write_json(args.output / "recovery-complete.json", evidence)
                return 0
            time.sleep(.25)
        return 1
    finally:
        evidence["observer_logout"] = action(actor, "logout")[0]
        write_json(args.output / "recovery-probes.json", evidence)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--station", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--duration", type=int, default=1800)
    p.add_argument("--cadence", type=float, default=3)
    p.add_argument("--skip-stress", action="store_true", help="Finish after the twenty-owner steady load")
    p.add_argument("--until-browser-finished", action="store_true",
                   help="Run through the next complete per-owner slot after OUTPUT/browser-finished is created; duration caps the window")
    p.add_argument("--recovery-gate", action="store_true",
                   help="After the soak and stress, keep private sessions/records live up to 5 min for a coordinated dedicated-API restart")
    p.add_argument("--recover-open-gate", action="store_true", help="Trigger a coordinated recovery on the verified dedicated API")
    args = p.parse_args()
    if not math.isfinite(args.cadence) or args.cadence < 1 or args.duration < args.cadence:
        p.error("duration must include at least one slot; cadence >= 1s")
    args.clients = 20
    actors = actors_for(args)
    if args.recover_open_gate:
        return recover(args, actors[0])
    stack = json.loads((args.station / "running.json").read_text())
    pg = pg_target(stack)
    args.output.mkdir(mode=0o700, parents=True, exist_ok=False)
    run = "soak-" + uuid4().hex + "-"
    now = datetime.now(timezone.utc)
    dates = "overview?start=" + (now - timedelta(days=6)).strftime("%Y-%m-%dT00:00:00Z") + "&end=" + now.strftime("%Y-%m-%dT%H:%M:%SZ")
    for a in actors:
        a.run_marker, a.marker, a.overview = run, run + chr(65 + a.index), dates
    rows = []
    resources = []
    lock = threading.Lock()
    def wave(pool, name, phase, members):
        result = list(pool.map(lambda a: measured(a, name, phase), members))
        rows.extend(result)
        return all(not row["error"] for row in result)
    err = ""
    start_utc = end_utc = ""
    elapsed = 0
    slots = math.floor(args.duration / args.cadence)
    planned_slots = slots
    stress = {}
    routes = READS + ["overview", "detail", "foreign", "standardize"]
    with ThreadPoolExecutor(max_workers=20) as pool:
        try:
            if not wave(pool, "login", "precheck", actors):
                raise RuntimeError("login")
            # Logins create independent sessions; confirm A's original cookie survives a second login and logout.
            second = actors_for(args)[0]
            if not all(wave(pool, k, "session_independence", [a]) for k, a in
                       (("login", second), ("session", actors[0]), ("logout", second), ("session", actors[0]))):
                raise RuntimeError("session_independence")
            if not wave(pool, "status", "precheck", actors) or not wave(pool, "anonymous", "precheck", actors[:1]):
                raise RuntimeError("full_api_precheck")
            if not wave(pool, "create", "precheck", actors):
                raise RuntimeError("create")
            for a, nxt in zip(actors, actors[1:] + actors[:1]):
                a.foreign_record = nxt.record
            if not wave(pool, "csrf", "precheck", actors) or not wave(pool, "rename", "precheck", actors):
                raise RuntimeError("mutation_authorization")
            for route in routes:
                if not wave(pool, route, "precheck", actors):
                    raise RuntimeError("content_" + route)
            for actor in actors:
                for route in routes:
                    rows.append(measured(actor, route, "single"))
            schedule = time.monotonic() + 1
            schedule_epoch = time.time() + schedule - time.monotonic()
            finish_file = args.output / "browser-finished" if args.until_browser_finished else None
            stride = max(2, round(300 / args.cadence))
            start_utc = stamp()
            def load(a):
                for slot in range(slots):
                    burst = slot % stride in (0, 1)
                    due = schedule + args.cadence * (slot + (0 if burst else a.index / len(actors)))
                    time.sleep(max(0, due - time.monotonic()))
                    if slot >= scheduled_slots(schedule_epoch, args.cadence, slots, finish_file):
                        break
                    route = ("overview" if slot % stride == 0 else "library_list") if burst else routes[(slot + a.index) % len(routes)]
                    if not burst and slot % stride == 2:
                        route = "rename"
                    phase = "burst" if burst else "mixed"
                    lag = time.monotonic() - due
                    if lag >= args.cadence:
                        # The previous operation occupied this owner's entire next slot.
                        # Preserve the missed slot as a failure without replaying an artificial backlog.
                        row = {"at": stamp(), "owner": chr(65+a.index), "route": route, "phase": phase,
                               "status": 0, "error": "missed_slot", "ms": 0, "queue_ms": round(lag*1000, 2),
                               "scheduled_ms": round(lag*1000, 2)}
                    else:
                        row = measured(a, route, phase, due)
                    row["slot"] = slot
                    with lock:
                        rows.append(row)
            pending = [pool.submit(load, a) for a in actors]
            while True:
                resources.append(resource(pg, args.station, args.output))
                with lock:
                    actual = [r for r in rows if "slot" in r]
                write_json(args.output / "progress.json", {"started": start_utc, "at": stamp(),
                           "elapsed_s": round(time.monotonic()-schedule, 1), **summary(actual),
                           "last_resource": resources[-1]})
                planned_slots = scheduled_slots(schedule_epoch, args.cadence, slots, finish_file)
                duration = args.duration if planned_slots == slots else planned_slots * args.cadence
                remaining = schedule + duration - time.monotonic()
                if remaining <= 0:
                    break
                if finish_file is None:
                    time.sleep(min(30, remaining))
                else:
                    wait(pending, timeout=min(30, remaining))
            for f in pending:
                f.result()
            elapsed, end_utc = round(time.monotonic() - schedule, 2), stamp()
            for workers in (() if args.skip_stress else (40, 80)):
                stop = threading.Event()
                def sample_stress():
                    while not stop.is_set():
                        sample = resource(pg, args.station, args.output)
                        resources.append({**sample, "phase": f"stress_{workers}"})
                        stop.wait(.25)
                thread = threading.Thread(target=sample_stress)
                thread.start()
                try:
                    stress_rows, stress[str(workers)] = stress_stage(actors, routes, workers)
                    rows.extend(stress_rows)
                finally:
                    stop.set()
                    thread.join()
            if args.recovery_gate:
                write_json(args.output / "recovery-ready.json", {"at": stamp()})
                limit = time.monotonic() + 300
                while not (args.output / "recovery-complete.json").is_file():
                    if time.monotonic() >= limit:
                        raise RuntimeError("recovery_gate_timed_out")
                    time.sleep(.5)
                for label in ("session", "detail", "foreign", "overview"):
                    wave(pool, label, "after_recovery", actors)
        except Exception as exc:
            err = str(exc) if type(exc) is RuntimeError else type(exc).__name__
        finally:
            created = [a for a in actors if a.record]
            for name in ("delete", "deleted"):
                wave(pool, name, "cleanup", created)
            wave(pool, "logout", "cleanup", [a for a in actors if "Cookie" in a.headers])
            resources.append(resource(pg, args.station, args.output))
    actual = [r for r in rows if "slot" in r]
    report = {"origin": args.station_origin, "started_utc": start_utc, "finished_utc": end_utc,
              "metrics": {"p95_ms":"elapsed time for every observed outcome, including errors",
                          "p95_correct_all_ms":"nearest rank over all scheduled attempts, failed attempts exceed all correct outcomes; null if unachievable"},
              "elapsed_s": elapsed, "requested_duration_s": args.duration, "cadence_s": args.cadence,
              "planned": 20 * planned_slots, "browser_finished_observed": args.until_browser_finished and (args.output / "browser-finished").is_file(),
              "abort": err,
              "all_steady": summary(actual, 20 * planned_slots), "by_owner_steady": breakdown(actual, "owner"),
              "by_route_steady": breakdown(actual, "route"), "by_phase": breakdown(rows, "phase"),
              "by_route_single": breakdown([r for r in rows if r["phase"] == "single"], "route"),
              "stress_waves": stress,
              "first_5min": summary([r for r in actual if r["slot"]*args.cadence < 300]),
              "last_5min": summary([r for r in actual if r["slot"]*args.cadence >= max(0, planned_slots*args.cadence-300)]),
              "all_failures": [{k:r[k] for k in ("phase","route","status","error")} for r in rows if r["error"]][:60]}
    write_json(args.output / "summary.json", report)
    write_json(args.output / "resources.json", resources)
    with (args.output / "requests.ndjson").open("w") as stream:
        for r in rows:
            stream.write(json.dumps(r) + "\n")
    print(json.dumps({k:report[k] for k in ("elapsed_s","planned","abort","all_steady","all_failures")}), flush=True)
    return bool(err or report["planned"] != len(actual) or any(r["error"] for r in rows))


if __name__ == "__main__":
    raise SystemExit(main())
