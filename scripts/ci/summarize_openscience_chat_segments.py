"""Join authenticated browser action measurements to the same owner's native spans.

The action waterfall uses observable request/event boundaries. Span sums include
nested and parallel work; these are reported independently of the waterfall.
"""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
import math
import os
from pathlib import Path
import subprocess
import time


def read(path):
    return json.loads(path.read_text())


def quant(values, planned):
    samples = sorted(v for v in values if v is not None)
    def percentile(q):
        rank = math.ceil(planned * q)
        return round(samples[rank - 1], 2) if len(samples) >= rank else None
    return {"samples": len(samples), "p50_ms": percentile(.5), "p95_ms": percentile(.95),
            "max_ms": round(samples[-1], 2) if samples else None}


def difference(end, begin):
    return round(end - begin, 3) if end is not None and begin is not None else None


def docker(*args):
    return subprocess.check_output(["docker", *args], text=True, stderr=subprocess.STDOUT, timeout=60)


def collect_native(stack, report):
    registry = read(Path(stack["registry"]) / "registry.json")
    run = registry["deployment"]
    assert stack["environment"] == "deploy-m6" and stack["capacity_twenty"]
    host_boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    def collect(item):
        tag, row = item
        owner = registry["candidate_owners"][tag]
        assert owner["user_id"] == stack["members"][ord(tag)-97]["user_id"]
        binding = registry["workspaces"]["deploy-m6/" + owner["user_id"]]
        assert owner["environment"] == stack["environment"] and binding["id"] == owner["workspace"]
        name = f"nexpoly-m1-{run[:12]}-{owner['workspace']}-backend"
        before = time.time_ns()/1e6
        boot, observed = docker("exec", name, "python3", "-c",
            "import time;from pathlib import Path;print(Path('/proc/sys/kernel/random/boot_id').read_text().strip(),time.time_ns()/1e6)").split()
        after = time.time_ns()/1e6
        same_clock = boot == host_boot and before <= float(observed) <= after
        ids = {x.get("trace_id") for x in row.get("action_requests", [])}
        events = {}
        for line in docker("logs", "--since", report["started"], name).splitlines():
            _, marker, payload = line.partition("NP_CHAT_STAGE ")
            if not marker:
                continue
            event = json.loads(payload)
            if event["id"] not in ids:
                continue
            if event["id"] in events:
                raise ValueError("Duplicate native action trace ID for owner " + tag)
            events[event["id"]] = event
        return tag, {"same_kernel_realtime": same_clock, "clock_probe_roundtrip_ms": round(after-before, 2),
                     "clock_probe_host_before_ms": before, "clock_probe_native_ms": float(observed),
                     "clock_probe_host_after_ms": after, "traces": events}
    with ThreadPoolExecutor(3) as pool:
        return dict(pool.map(collect, report["accounts"].items()))


def select(requests, method, route, target, allow_pending=False):
    return sorted((r for r in requests if r["method"] == method and r["route"] == route and
                   r["target"] == target and (r.get("http") == 200 or allow_pending and r.get("http") is None)
                   and not r.get("failed")),
                  key=lambda r: r["start_epoch_ms"])


def decompose(row, native, verified):
    requests = row.get("action_requests", [])
    creates = select(requests, "POST", "create", "created")
    posts = select(requests, "POST", "message", "new", allow_pending=True)
    old = [r for r in select(requests, "GET", "message", "old") if r.get("matched_reply") and
           r["start_epoch_ms"] >= row.get("old_click_epoch_ms", math.inf)-1 and
           (r.get("end_epoch_ms") or math.inf) <= row.get("old_body_epoch_ms", 0)+1]
    tags = {"create": creates[0] if len(creates)==1 else {}, "send": posts[0] if len(posts)==1 else {},
            "body": old[0] if old else {}}
    events = {name: native["traces"].get(req.get("trace_id"), {}) for name, req in tags.items()}
    assert all(e.get("kind") == name for name, e in events.items() if e)
    create, post, body = (tags[k] for k in ("create", "send", "body"))
    clock = row.get("clock_samples", [])
    # True offset lies between the host timestamps bracketing each browser callback.
    # Keep numeric tolerances and raw calibration. Do not merge unrelated VM clocks.
    bound = max((max(abs(x["host_before_ms"]-x["browser_epoch_ms"]), abs(x["host_after_ms"]-x["browser_epoch_ms"]))
                 for x in clock), default=None)
    clock_ok = native["same_kernel_realtime"] and len(clock)==2 and bound < 1000
    accepted = events["send"]
    ack_start = accepted.get("start_epoch_ms") if clock_ok else None
    published = accepted.get("end_epoch_ms") if clock_ok and accepted.get("event")=="user_event_published" else None
    send = {
        "click_to_create_request": difference(create.get("start_epoch_ms"),row.get("send_click_epoch_ms")),
        "create_request_to_complete": difference(create.get("end_epoch_ms"),create.get("start_epoch_ms")),
        "create_complete_to_post": difference(post.get("start_epoch_ms"),create.get("end_epoch_ms")),
        "post_to_native_entry": difference(ack_start,post.get("start_epoch_ms")),
        "native_entry_to_user_published": accepted.get("elapsed_ms"),
        "published_to_browser_sse": difference(row.get("server_event_epoch_ms"),published),
    }
    old_steps = {
        "click_to_body_request": difference(body.get("start_epoch_ms"),row.get("old_click_epoch_ms")),
        "body_request_to_headers": difference(body.get("headers_epoch_ms"),body.get("start_epoch_ms")),
        "body_headers_to_complete": difference(body.get("end_epoch_ms"),body.get("headers_epoch_ms")),
        "body_complete_to_full_visible": difference(row.get("old_body_epoch_ms"),body.get("end_epoch_ms")),
    }
    overlaps = {
        "click_to_route_frame": difference(row.get("old_route_epoch_ms"),row.get("old_click_epoch_ms")),
        "route_frame_to_full_visible": difference(row.get("old_body_epoch_ms"),row.get("old_route_epoch_ms")),
    }
    for name, event in events.items():
        if event:
            overlaps[name + ".native_total"] = event["elapsed_ms"]
        for label, value in tags[name].get("router_ms",{}).items():
            overlaps[name + ".router." + label] = value
        for label, value in event.get("marks",{}).items():
            overlaps[name + ".mark." + label] = value
        for label, span in event.get("spans",{}).items():
            overlaps[name + ".span." + label] = span["ms"]
    create_admission = create.get("router_ms",{}).get("write_admission")
    post_admission = post.get("router_ms",{}).get("write_admission")
    if create_admission is not None and post_admission is not None:
        overlaps["send.two_sequential_write_admissions"] = create_admission + post_admission
    send_valid = bool(verified.get("matched_turn") and verified.get("matched_question") and verified.get("users")==1 and
                      row.get("submissions")==1 and row.get("correct_post") and row.get("confirmed_own_send"))
    old_valid = bool(verified.get("old_visible_full_match"))
    return {
        "verified_send": send_valid, "verified_old": old_valid, "matching_old_responses_before_paint":len(old),
        "old_preloaded":row.get("pre_open_body_reads"), "send_ms":row.get("send_to_server_event_ms") if send_valid else None,
        "old_ms":verified.get("old_body_elapsed_ms") if old_valid else None,
        "browser_clock_bound_ms":bound, "cross_clock_valid":clock_ok,
        "send_stages":send if send_valid else {}, "old_stages":old_steps if old_valid else {},
        "overlapping_observations":overlaps, "native":events,
        "old_concurrent_calls":[r["route"] for r in requests if r["target"]=="old" and
            r["start_epoch_ms"] >= row.get("old_click_epoch_ms", math.inf)-1 and
            r["start_epoch_ms"] <= row.get("old_body_epoch_ms",0)],
    }


def summarize(report, recorded, direct):
    accounts = {k:decompose(row, recorded[k], direct[k]) for k,row in report["accounts"].items()}
    n = report["planned"]
    out = {"run": report["run"], "planned": n, "windows":{}, "stages":{}, "slowest_counts":{},
           "cross_clock_verified":sum(v["cross_clock_valid"] for v in accounts.values()), "accounts":accounts}
    for key in ("send_ms","old_ms","browser_clock_bound_ms"):
        out["windows"][key] = quant([a[key] for a in accounts.values()], n)
    for column in ("send_stages","old_stages","overlapping_observations"):
        keys = sorted({key for a in accounts.values() for key in a[column]})
        out["stages"][column] = {k:quant([a[column].get(k) for a in accounts.values()], n) for k in keys}
        if column != "overlapping_observations":
            counts = Counter()
            for row in accounts.values():
                values = row[column]
                if values and all(v is not None for v in values.values()):
                    counts[max(values,key=values.get)] += 1
            out["slowest_counts"][column] = counts
    return out


def public_metrics(result, report, evidence):
    rows = list(result["accounts"].values())
    totals = {}
    for kind in ("create", "send", "body"):
        traces = [r["native"][kind] for r in rows if r["native"][kind]]
        names = sorted({n for t in traces for n in t["spans"]})
        totals[kind] = {"matched_router_ids":len(traces), "operation_counts_per_owner":{
            name:dict(sorted(Counter(t["spans"].get(name,{}).get("count",0) for t in traces).items())) for name in names}}
    post_ids = sum(any(req["route"] == "message" and req["method"] == "POST" and req["target"] == "new" and
                       req.get("trace_id") for req in r.get("action_requests",[])) for r in report["accounts"].values())
    totals["send"]["final_post_response_id_obtained"] = post_ids
    missing_post_ids = result["planned"]-post_ids
    totals["send"]["missing_final_post_response_id"] = missing_post_ids
    overlap = {}
    for stage, samples in evidence["stages"].items():
        overlap[stage] = {k:sum(bool(s[k]) for s in samples) for k in
                          ("own_rf_at_click","own_rf_during_action","own_model_reserved_at_click","physical_model_at_click")}
        for metric in ("rf_inflight_at_click","models_reserved_at_click"):
            values = [s[metric] for s in samples]
            overlap[stage][metric] = [min(values),max(values)] if values else None
    return {
        "measured_from_utc": report["started"], "planned":result["planned"], "units":"milliseconds",
        "percentile":"Nearest rank over all planned accounts, with unavailable measurements counted last.",
        "scope":"Trusted home send to persisted user message SSE; trusted old sidebar click to full matched visible assistant reply. Same 20 owners under dedicated mixed RF/model workload.",
        "timing_note":"Each row of the action waterfall describes a separate segment. Router timings, native totals, marks, and nested operation times overlap; their P95 values cannot be added.",
        "post_note":"The synchronous message POST may return after model generation. Its upstream_headers and router_total extend beyond the SSE acknowledgement.",
        "admission_note":"write_admission measures a distinct supervisor check-write RPC. The browser records its total duration, including lock wait and quota checks.",
        "windows":result["windows"], "waterfalls":{k:v for k,v in result["stages"].items() if k!="overlapping_observations"},
        "other_observations":result["stages"]["overlapping_observations"], "slowest_stage_per_account":result["slowest_counts"],
        "native_join":totals, "complete_by_returned_id":not missing_post_ids and all(r["native"][k] for r in rows for k in ("create","send","body")),
        "verified_full_old_body":sum(r["verified_old"] for r in rows), "verified_persisted_user":sum(r["verified_send"] for r in rows),
        "old_response_matches_per_owner":dict(Counter(r["matching_old_responses_before_paint"] for r in rows)),
        "old_body_preloads_per_owner":dict(Counter(r["old_preloaded"] for r in rows)),
        "browser_native_clock_verified":result["cross_clock_verified"], "physical_overlap":overlap,
        "model_request_states":evidence["states"], "model_dispatch_known":evidence["dispatch_known"],
        "model_requests_by_class":dict(Counter(
            "foreground" if row["background"] is False else "background" if row["background"] is True else "unknown"
            for row in evidence["rows"])),
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--site",type=Path,required=True)
    p.add_argument("--actions",type=Path,required=True)
    p.add_argument("--output",type=Path,required=True)
    p.add_argument("--native-traces",type=Path,help="Replay a previously recorded native trace file")
    p.add_argument("--public-summary",type=Path,help="Export aggregate measurements without owner or trace identifiers")
    p.add_argument("--reference-summary",type=Path,help="Previously verified same-action summary for comparison")
    args = p.parse_args()
    os.umask(0o077)
    report = read(args.actions)
    direct = read(args.actions.with_name("native.json"))["accounts"]
    if args.native_traces:
        recorded = read(args.native_traces)
    else:
        recorded = collect_native(read(args.site/"running.json"),report)
        args.output.with_suffix(".native.json").write_text(json.dumps(recorded,indent=2)+"\n")
    out = summarize(report, recorded, direct)
    args.output.write_text(json.dumps(out,indent=2)+"\n")
    if args.public_summary:
        public = public_metrics(out,report,read(args.actions.with_name("evidence.json")))
        if args.reference_summary:
            reference = read(args.reference_summary)
            if reference["planned"] != report["planned"]:
                raise ValueError("Reference and current runs must have the same planned enrollment")
            public["reference_action_windows"] = {k:reference[k] for k in
                ("first_send_to_verified_server_event","old_click_to_verified_assistant_body")}
        args.public_summary.write_text(json.dumps(public,indent=2)+"\n")
    print(json.dumps({k:out[k] for k in ("run","windows","slowest_counts","cross_clock_verified")}))


if __name__ == "__main__":
    main()
