"""Evaluate complete joint run logs separately from station shutdown and PG audit."""
import argparse
import json
import math
from pathlib import Path
import re


def _timing(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _members(rows):
    return (len(rows) == 20 and all(type(r["index"]) is int for r in rows)
            and {r["index"] for r in rows} == set(range(20)))


def _distribution(row, key, tolerance):
    # Nearest rank for 20 members. Entry summaries round to 0.1 ms, while
    # individual entry values and both RF fields round to 0.01 ms.
    values = sorted(s[key] for s in row["samples"])
    summary = row[key]
    return (len(values) == summary["observed"] == 20 and all(map(_timing, values))
            and all(_timing(summary[k]) and abs(summary[k]-values[i]) <= tolerance
                    for k, i in (("p50", 9), ("p95", 18), ("p99", 19), ("max", 19))))


def _entry(row):
    fields = ["ready_ms", "authorized_ms", "shown_ms", "input_ms", "list_ms", "snapshot_ms"]
    instant = row["phase"] in ("instant", "extra")
    if instant:
        fields.extend(("login_to_button_ms", "button_to_click_ms", "login_to_ready_ms"))
    if row["phase"] == "return":
        fields.append("old_body_ms")
    samples = row["samples"]
    if not _members(samples) or not all(_distribution(row, k, .051) for k in fields):
        return False
    for s in samples:
        if (s["ready_ms"] != max(s["input_ms"], s["list_ms"], s["shown_ms"], s["authorized_ms"])
                or s["list_ms"]+1 < max(s["snapshot_ms"], s["authorized_ms"])
                or s["input_ms"]+1 < max(s["shown_ms"], s["authorized_ms"])):
            return False
        if instant and abs(s["login_to_ready_ms"]-s["login_to_button_ms"]-
                           s["button_to_click_ms"]-s["ready_ms"]) > 1.03:
            return False
    return (sum(s["ready_ms"] > 2000 for s in samples) <= 1 and
            (not instant or sum(s["login_to_button_ms"] > 10000 for s in samples) <= 1))


def _overlap(row, portal):
    samples = row["samples"]
    if (not _members(samples) or row["clicks"] != 20
            or not 1 <= row["model_owner_peak"] <= row["model_peak"] <= row["model_requests"]
            or not (1 <= row["leading"] <= 10 if row["phase"] == "extra" else row["leading"] == 0)
            or row["model_requests"] != (40 if row["phase"] == "first" else 20)):
        return False
    http = {s["index"]: s["http_ms"] for s in portal["samples"]}
    for s in samples:
        before, after = s["from_send_ms"], s["until_end_ms"]
        models, own = s["models"], s["own_models"]
        # Offsets are rounded to whole ms. At either rounded zero only
        # the browser's half-open interval decision is unambiguous.
        if not (all(type(v) is int for v in (before, after, models, own, s["model_owners"], s["portals"]))
                and 0 <= before+after <= http[s["index"]]+3
                and type(s["own_portal"]) is bool and 0 <= s["portals"] <= 20
                and (min(before, after) >= 0 and s["portals"] > 0 if s["own_portal"]
                     else min(before, after) <= 0 and s["portals"] < 20)
                and 0 <= own <= models <= row["model_peak"]
                and 0 <= s["model_owners"] <= min(models, row["model_owner_peak"])
                and bool(models) == bool(s["model_owners"])
                and s["joint"] is (s["own_portal"] and models > 0)
                and s["own_joint"] is (s["own_portal"] and own > 0)):
            return False
    return (row["own_portal_hits"] == sum(s["own_portal"] for s in samples)
            and row["min_models_at_click"] == min(s["models"] for s in samples)
            and row["max_models_at_click"] == max(s["models"] for s in samples)
            and row["model_hits"] == sum(s["models"] > 0 for s in samples)
            and row["own_model_hits"] == sum(s["own_models"] > 0 for s in samples)
            and row["own_joint_hits"] == sum(s["own_joint"] for s in samples)
            and row["joint_hits"] == sum(s["joint"] for s in samples)
            and row["overlap_passed"] is (row["joint_hits"] >= 19))


def _prediction(row, audit, number, index):
    samples, pool = row["samples"], audit["pool"]
    if not (_members(samples) and row["round"] == number and row["wave_in_round"] == min(index+1, 3)
            and row["planned"] == 20 and row["target_ms"] == 8000
            and row["properties"] == audit["properties"] == 9 and audit["wave"] == index+1
            and pool["features"] == pool["requests"] == 20 and pool["forests"] == 180
            and 1 <= pool["peak"] == audit["worker_peak"] <= pool["workers"] <= 8):
        return False
    for key, pg_key in (("http_ms", "browser_ms"), ("query_ms", "query_ms")):
        if not (_distribution(row, key, 0) and audit[pg_key]["n"] == 20
                and all(abs(row[key][k]-audit[pg_key][k]) <= .006 for k in ("p50", "p95", "max"))):
            return False
    # The exceedance counter uses the unrounded clock. A rounded 8000.00
    # can be on either side of the limit. Do not waive the raw P95 gate.
    return (all(0 < s["query_ms"] <= s["http_ms"]+1.01 for s in samples)
            and sum(s["http_ms"] > 8000 for s in samples) <= row["over_target_or_failed"]
            <= min(1, sum(s["http_ms"] >= 8000 for s in samples)))


def _station(lines, single, check, run, logins, models, audit, model):
    markers = ("PASS PG 81 member logins, 80 distinct exchanges, 76 live after revoking A",
               "PASS same workspace generations and credentials through all live assistant turns",
               "PASS PG container exited cleanly with reconciled ticket counts",
               "PASS initial residents released, guards stopped, mounts detached",
               "PASS removed the test mounts, containers, private files and temporary databases")
    check(all(lines.count(marker) == 1 for marker in markers) and lines[-1] == markers[-1], "full cleanup")
    peak, = [int(m[1]) for line in lines if (m := re.fullmatch(
        r"PASS PG connections sampled_peak (\d+) max_connections 160 reserved 3", line))]
    check(0 < peak < 157, "PG connections")
    prefill, = [int(m[1]) for line in lines if (m := re.fullmatch(
        r"M4 provider prefill (\d+) public prefix hits \d+ max batch \d+", line))]
    check(prefill == model["provider_matched"] >= model["foreground_streams"], "provider receipts")
    check(all(row[k]["n"] == 20 and _timing(row[k]["p95"]) and row[k]["p95"] <= row[k]["max"]
              for row in logins for k in ("prepared", "logins", "tickets", "exchanges")), "login samples")
    check(run["read_ms"]["observed"] % 20 == 0 and _timing(run["read_ms"]["p95"])
          and _timing(run["revoke_to_verified_ms"]), "reads and revoke")
    check(all(r[k]["observed"] == 20 and _timing(r[k]["p95"]) and _timing(r[k]["max"])
              and r[k]["p95"] <= r[k]["max"] for r in models for k in ("headers_ms", "first_ms", "complete_ms")),
          "model samples")
    pool, quota, settlement = audit["pool"], audit["quota"], audit["settlement"]
    units = audit["units"]
    check(len(units) == 9 and units["Glass transition temperature"] == "°C"
          and pool["requests"] == pool["features"] == 100 and pool["forests"] == 740
          and 1 <= pool["peak"] <= pool["workers"] == 8 and audit["metering"]["usage_events"] == 1680
          and set(pool["per_property_ms"]) == set(units)
          and all(stats["n"] == (100 if key == "Glass transition temperature" else 80)
                  for key, stats in pool["per_property_ms"].items())
          and quota["held"] == quota["unbound_charged"] == settlement["released"] == 0
          and 0 <= quota["per_owner_remaining"] == quota["per_owner_limit"]-5
          and settlement["observations"] == 200 and settlement["operations"] == settlement["reservations"] == 100,
          "nine-property reconciliation")
    # RF final includes one feature call per request in addition to the forests.
    check(single("RF final ") == dict(states={"succeeded": 100}, statuses={"200": 100},
                                      forests=840, checkpoints=[]), "RF final")


def evaluate(lines, number, *, all_nine=False):
    # The continuous diagnostic has more requests and a different clock.
    # Never substitute its coverage for an observed single-request overlap.
    if any(line.startswith("Continuous ") for line in lines):
        return dict(round=number, auth_pool=None, errors=["continuous diagnostic is not an acceptance round"])
    if not all_nine:
        return _evaluate(lines, number, False)
    try:
        return _evaluate(lines, number, True)
    except (ValueError, KeyError, IndexError, TypeError, OverflowError, AttributeError):
        return dict(round=number, auth_pool=None, errors=["missing or malformed all-nine evidence"])


def _evaluate(lines, number, all_nine):
    def groups(prefix):
        if all_nine:
            return [json.loads(line[len(prefix):].removesuffix(" failures []") if prefix == "20 login ms "
                               else line[len(prefix):]) for line in lines if line.startswith(prefix)]
        return [json.JSONDecoder().raw_decode(line[len(prefix):])[0] for line in lines
                if line.startswith(prefix)]

    def single(prefix):
        value, = groups(prefix)
        return value

    errors = []
    def check(ok, label):
        if not ok:
            errors.append(label)

    check(number in (1, 2, 3) and lines[-1].startswith("PASS removed the test mounts"), "shutdown")
    for message in ("M4 provider interrupted before EOS 0", "RF shared API outstanding blocking calls 0",
                    "PG shutdown runner=0 database=0 files=0"):
        check(lines.count(message) == 1, message)
    run = single("Joint verified ")
    check(run["round"] == number and run["revoke_to_verified_ms"] <= 30000, "round or revoke")
    check(run["read_ms"]["observed"] >= 20 and run["read_ms"]["p95"] <= 2000, "portal reads")
    logins, rf = groups("20 login ms "), groups("Nine wave ")
    entries, hits = groups("Joint entry "), groups("Joint overlap ")
    models = groups("Joint model ")
    phases = ["first", "return", "instant"] + (["extra"] if len(entries) == 4 else [])
    count = len(phases)
    check(len(logins) == len(rf) == count and run["contexts"] == 20*count, "cohorts")
    check(single("20 PASS joint logins and independent handoffs ") ==
          dict(logins=count*20+1, tickets=count*20, exchanges=count*20, shared=0), "login counts")
    for i, row in enumerate(logins):
        check(row["prepared"]["n"] == 20 and row["loginCommonOverlap"] > 0 and
              row["prepared"]["p95"] <= (10000 if i else 30000), f"login {i+1}")
    for name, rows, order in (("entry", entries, phases), ("overlap", hits, phases),
                              ("model", models, ["history", *phases])):
        check([row["phase"] for row in rows] == order, name+" order")
    for row in models:
        check(row["verified"] == row["foreign404"] == row["first_ms"]["observed"] ==
              row["complete_ms"]["observed"] == 20 and row["complete_ms"]["p95"] <= 60000
              and row["complete_ms"]["max"] <= 120000 and
              row["first_ms"]["p95"] <= (45000 if row["phase"] == "first" else 30000),
              row["phase"]+" model")
    for i, (phase, entry, overlap, prediction) in enumerate(zip(phases, entries, hits, rf, strict=True)):
        check(entry["ready_ms"]["observed"] == 20 and entry["ready_ms"]["p95"] <= 2000, phase+" entry")
        if phase == "return":
            check(entry["old_body_ms"]["observed"] == 20, "history")
        if phase in ("instant", "extra"):
            check(entry["login_to_button_ms"]["observed"] == 20 and
                  entry["login_to_button_ms"]["p95"] <= 10000, phase+" login to button")
        check(prediction["verified"] == prediction["peak_browser_inflight"] == 20 and
              prediction["wave"] == (number-1)*3 + min(i+1, 3) and
              prediction["values"] == (20 if number == 1 else 180) and
              prediction["http_ms"]["p95"] <= (5000 if number == 1 else 8000), phase+" prediction")
        samples = overlap["samples"]
        total = sum(r["own_portal"] and r["models"] > 0 for r in samples)
        check(len(samples) == overlap["model_owners"] == overlap["portal_peak"] == 20 and
              {r["index"] for r in samples} == set(range(20)) and total == overlap["joint_hits"]
              and overlap["overlap_passed"] == (total >= 19), phase+" evidence")
        # Preserve the raw simultaneous wave even if the RF work finished
        # before the UI became clickable. Only overlap may use a fresh test.
        if phase != "instant" or count == 3:
            check(total >= 19, phase+" overlap")
    audit, model = single("PASS Nine "), single("PASS Assistant ")
    calls = 20*(count+1)
    check(audit["pool"]["peak"] <= 8 and audit["quota"]["charged"] == calls ==
          audit["settlement"]["settled"] == audit["metering"]["tasks"] and
          audit["metering"]["executions"] == 20 + count*(20 if number == 1 else 180), "RF audit")
    check(model["handoffs"] == 20*count and model["delegated_predictions"] == 20 and
          model["foreground_streams"] == model["model_turns"] == calls, "assistant audit")
    snapshots = groups("PG/API/RF cgroup ")
    check(len(snapshots) >= 2 and all(r["oom_kill"] == 0 for r in snapshots), "oom or missing snapshots")
    pools = {k:single(f"PASS PG pool {k} ") for k in ("app","auth","service")}
    check(all(p["requests_errors"] == p["requests_waiting"] == 0 for p in pools.values()), "pool state")
    check(pools["app"]["pool_max"] == 24 and pools["service"]["pool_max"] == 8 and
          pools["auth"]["pool_max"] in (8,16), "pool limits")
    result = dict(round=number, auth_pool=pools["auth"]["pool_max"], raw_instant_hits=hits[2]["joint_hits"],
                  effective_instant_hits=hits[-1]["joint_hits"], errors=errors)
    if all_nine:
        check(number in (2, 3) and count == 4, "expected nine-property fixture with supplemental wave")
        _station(lines, single, check, run, logins, models, audit, model)
        for i, (name, entry, hit, wave, pg) in enumerate(zip(phases, entries, hits, rf, audit["waves"], strict=True)):
            check(_prediction(wave, pg, number, i), name+" RF samples")
            check(_entry(entry), name+" entry samples")
            check(_overlap(hit, wave), name+" overlap samples")
        result["over_8s"] = [wave["over_target_or_failed"] for wave in rf]
    return result


def evaluate_runs(logs, auth_pool=8, *, all_nine=False):
    fixtures = (2, 3, 2) if all_nine else (1, 2, 3)
    results = [evaluate(lines, n, all_nine=all_nine) for n, lines in zip(fixtures, logs, strict=True)]
    for row in results:
        if row["auth_pool"] != auth_pool:
            row["errors"].append("unexpected authorization pool size")
    if all_nine and logs[0] == logs[2]:
        results[2]["errors"].append("repeated first run log")
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("logs", nargs=3, type=Path, help="Three independent station logs in run order")
    parser.add_argument("--all-nine", action="store_true",
                        help="Require four waves in each nine-property fixture (2, 3, 2) and audit all samples")
    parser.add_argument("--auth-pool", type=int, choices=(8,16), default=8)
    args = parser.parse_args()
    results = evaluate_runs([path.read_text().splitlines() for path in args.logs],
                            args.auth_pool, all_nine=args.all_nine)
    print(json.dumps(results))
    raise SystemExit(int(any(row["errors"] for row in results)))
