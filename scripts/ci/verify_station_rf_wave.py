"""One real fixed-model RF request per enrolled user. Reconcile each result/charge on this station only."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import hashlib
import http.client
import json
import math
import os
from pathlib import Path
from threading import Barrier, Event
import time
from uuid import uuid4

from benchmark_platform_modules import actors_for, StationLogin
from openscience_m3_ledger import pg_target, query

PROPERTY = "Glass transition temperature"
SMILES = ("CCC", "CCO", "CCCC", "CCOC", "CCCO")
# Fixed, hydrogen-capped chains for sustained mixed load; independent Tg uses the original five inputs.
MIXED_SMILES = ("CC" * 84, "CCO" * 56, "CC(C)" * 56, "CO" * 84, "CC(C)C" * 42)
BASE_TIMINGS = ("query_time_ms", "queue_wait_ms", "execution_ms")
SPLIT_TIMINGS = ("compute_slot_ms", "compute_queue_ms", "authorization_ms", "metering_ms")
DISPATCH_TIMINGS = ("dispatch_auth_ms", "start_auth_ms", "feature_slot_ms", "first_compute_queue_ms",
                    "dispatch_hold_ms", "pre_compute_ms")
DISPATCH_FIELDS = (*DISPATCH_TIMINGS, "renew_count")
TIMING_FIELDS = (*BASE_TIMINGS, *SPLIT_TIMINGS, *DISPATCH_FIELDS)
TOLERANCE_MS = 0.01
RECEIPTS = """
SELECT coalesce(jsonb_agg(to_jsonb(r)), '[]') FROM (
  SELECT o.owner_user_id,o.operation_id,o.key_hash,o.state,o.qualified,
    o.result_json->'payload'->'predictions' AS predictions,
    o.result_json->'payload'->'query_time_ms' AS query_time_ms,
    o.result_json->'payload'->'queue_wait_ms' AS queue_wait_ms,
    o.result_json->'payload'->'execution_ms' AS execution_ms,
    o.result_json->'payload'->'compute_slot_ms' AS compute_slot_ms,
    o.result_json->'payload'->'compute_queue_ms' AS compute_queue_ms,
    o.result_json->'payload'->'authorization_ms' AS authorization_ms,
    o.result_json->'payload'->'metering_ms' AS metering_ms,
    o.result_json->'payload'->'dispatch_auth_ms' AS dispatch_auth_ms,
    o.result_json->'payload'->'start_auth_ms' AS start_auth_ms,
    o.result_json->'payload'->'feature_slot_ms' AS feature_slot_ms,
    o.result_json->'payload'->'first_compute_queue_ms' AS first_compute_queue_ms,
    o.result_json->'payload'->'dispatch_hold_ms' AS dispatch_hold_ms,
    o.result_json->'payload'->'pre_compute_ms' AS pre_compute_ms,
    o.result_json->'payload'->'renew_count' AS renew_count,
    (SELECT jsonb_object_agg(e.action, floor(1000*extract(epoch FROM e.recorded_at)))
     FROM usage_entitlements.operation_events e WHERE e.owner_user_id=o.owner_user_id AND e.operation_id=o.operation_id) AS events,
    (SELECT count(*) FROM usage_entitlements.operation_events e WHERE e.owner_user_id=o.owner_user_id
      AND e.operation_id=o.operation_id AND e.action='settle') AS settlements
  FROM usage_entitlements.operations o WHERE o.module='predict' AND o.key_hash IN
    (SELECT jsonb_array_elements_text(:'spec'::jsonb->'hashes'))
) r;
"""


def publish(path, document):
    temp = path.with_name(path.name + "." + uuid4().hex + ".tmp")
    try:
        temp.write_text(json.dumps(document, indent=2, ensure_ascii=False) + "\n")
        os.link(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def epoch_ms():
    return time.time_ns() // 1_000_000


def is_duration_ms(value):
    return type(value) in (int, float) and 0 <= value < math.inf


def valid_field(key, value):
    if key == "renew_count":
        return type(value) is int and value >= 0
    return is_duration_ms(value)


def match_fields(timings, receipt, keys, group):
    if not all(valid_field(key, timings.get(key)) for key in keys):
        return f"invalid_{group}_timing"
    if not all(valid_field(key, receipt.get(key)) and timings[key] == receipt[key] for key in keys):
        return f"{group}_timing_mismatch"
    return None


def reconcile_timings(row, receipt, require_split, require_dispatch=False):
    # Compare the raw response with its own settled result before rounding.
    timings = row.pop("_timings")
    error = match_fields(timings, receipt, BASE_TIMINGS, "prediction")
    if error:
        return error
    server, fifo, execution = (timings[k] for k in BASE_TIMINGS)
    row["server_query_time_ms"] = server
    for key in ("queue_wait_ms", "execution_ms"):
        row[key] = round(timings[key], 3)
    # Keep the original FIFO wait distinct from any wait for the arithmetic pool.
    occupied = server - fifo
    if occupied < 0:
        return "negative_occupied_ms"
    if execution > occupied + TOLERANCE_MS:
        return "execution_exceeds_occupied"
    row["occupied_ms"] = round(occupied, 3)
    dispatch = require_dispatch or any(k in timings or receipt.get(k) is not None for k in DISPATCH_FIELDS)
    if not any(key in timings for key in SPLIT_TIMINGS):
        if require_split or dispatch or any(receipt.get(key) is not None for key in SPLIT_TIMINGS):
            return "missing_split_timing"
        return None
    error = match_fields(timings, receipt, SPLIT_TIMINGS, "split")
    if error:
        return error
    # Authorization spans both sides of the execution boundary. Worker calls,
    # permit waits and per-property metering are disjoint parts of execution.
    numeric_and_metering = timings["compute_slot_ms"] + timings["compute_queue_ms"] + timings["metering_ms"]
    if (numeric_and_metering > execution + TOLERANCE_MS
            or numeric_and_metering + timings["authorization_ms"] > occupied + TOLERANCE_MS):
        return "inconsistent_split_timing"
    row.update({key: round(timings[key], 3) for key in SPLIT_TIMINGS})
    row["combined_wait_ms"] = round(fifo + timings["compute_queue_ms"], 3)
    if not dispatch:
        return None
    if not any(k in timings for k in DISPATCH_FIELDS):
        return "missing_dispatch_timing"
    error = match_fields(timings, receipt, DISPATCH_FIELDS, "dispatch")
    if error:
        return error
    auth = timings["dispatch_auth_ms"] + timings["start_auth_ms"]
    before = timings["pre_compute_ms"]
    first_wait = timings["first_compute_queue_ms"]
    # pre_compute already includes both grants and the first permit wait.
    # Early handoff follows the first permit, normal handoff the feature call.
    # Both lie within the query, but neither interval is additive.
    if (abs(auth - timings["authorization_ms"]) > TOLERANCE_MS + 1e-9
            or timings["feature_slot_ms"] > timings["compute_slot_ms"]
            or first_wait > timings["compute_queue_ms"]
            or before > timings["dispatch_hold_ms"] + TOLERANCE_MS
            or timings["dispatch_hold_ms"] > occupied + TOLERANCE_MS
            or timings["dispatch_auth_ms"] + execution > occupied + TOLERANCE_MS
            or timings["start_auth_ms"] + numeric_and_metering > execution + TOLERANCE_MS
            or auth + first_wait > before + TOLERANCE_MS
            or before + numeric_and_metering - first_wait > occupied + TOLERANCE_MS):
        return "inconsistent_dispatch_timing"
    row.update({key: round(timings[key], 3) for key in DISPATCH_TIMINGS})
    row["renew_count"] = timings["renew_count"]
    row["time_to_first_compute_ms"] = round(fifo + before, 3)
    return None


def timing_summary(rows, require_split, require_dispatch=False):
    valid = [row for row in rows if row["ok"]]
    summary = {
        "require_split": require_split or require_dispatch,
        "require_dispatch": require_dispatch,
        "split_rows": sum("compute_slot_ms" in row for row in valid),
        "dispatch_rows": sum("renew_count" in row for row in valid),
        "timing_errors": dict(Counter(row["timing_error"] for row in rows if row.get("timing_error"))),
    }
    for key in ("ms", "queue_wait_ms", "execution_ms", "server_query_time_ms", "occupied_ms",
                *SPLIT_TIMINGS, *DISPATCH_FIELDS, "combined_wait_ms", "time_to_first_compute_ms"):
        times = sorted(row[key] for row in valid if key in row)
        for p in (50, 95):
            # Use all planned attempts as the denominator, including failures.
            rank = math.ceil(p * len(rows) / 100)
            summary[f"{key}_p{p}"] = times[rank - 1] if 0 < rank <= len(times) else None
    return summary


def observe_drawer(actor, request_id, finished):
    polls=[]
    conn=StationLogin(actor.args.station,actor.args.station_origin)
    delay=.5
    try:
        while not finished.wait(delay):
            sent=epoch_ms()
            try:
                conn.request("GET", f"/api/v1/predict/queue/{request_id}", headers=actor.headers)
                answer=conn.getresponse()
                payload=json.loads(answer.read())
                state=payload.get("state")
                polls.append({"sent_epoch_ms":sent, "completed_epoch_ms":epoch_ms(), "status":answer.status,
                              "state":state, "position":payload.get("position")})
                if state in ("disabled","running"):
                    break
            except (OSError, ValueError, http.client.HTTPException) as exc:
                polls.append({"sent_epoch_ms":sent, "completed_epoch_ms":epoch_ms(), "error":type(exc).__name__})
                conn.close()
            delay=.75
    finally:
        conn.close()
    return polls


def run_wave(args, pool, actors, pg, label, references, mixed=False, heavy=False):
    name = "rf-" + label + ".json"
    if (args.output / name).exists():
        raise FileExistsError(name)
    gate = Barrier(len(actors) + 1, timeout=330)
    start = []
    keys = [uuid4().hex for _ in actors]

    def worker(actor):
        tag = chr(ord("a") + actor.index)
        samples = MIXED_SMILES if heavy else SMILES
        smiles = samples[actor.index % len(samples)]
        expected = references[smiles] if heavy else {PROPERTY:references[smiles]}
        row = {"tag":tag, "smiles":smiles, "ok":False}
        conn = StationLogin(args.station, args.station_origin)
        finished = Event()
        monitor = None
        try:
            conn.connect()
            gate.wait()
            time.sleep(max(0, (start[0] - epoch_ms()) / 1000))
            row["sent_epoch_ms"] = epoch_ms()
            begin = time.monotonic()
            key = keys[actor.index]
            request_id=uuid4()
            if heavy:
                monitor=pool.submit(observe_drawer,actor,request_id,finished)
            headers = {**actor.headers, "Content-Type":"application/json", "Idempotency-Key":key,
                       "X-Prediction-Request-Id":str(request_id)}
            conn.request("POST", "/api/v1/predict", json.dumps({"smiles":smiles, "properties":list(expected)}), headers)
            response = conn.getresponse()
            row["response_headers_epoch_ms"] = epoch_ms()
            payload = json.loads(response.read())
            row.update(status=response.status, completed_epoch_ms=epoch_ms(), ms=round((time.monotonic()-begin)*1000,2))
            if response.status == 200:
                values = payload["predictions"]
                row["predictions"] = values
                row["_timings"] = {key: payload[key] for key in TIMING_FIELDS if key in payload}
                row["result_matches_reference"] = (set(values)==set(expected) and all(
                    type(value) in (int, float) and math.isfinite(value)
                    and math.isclose(value, expected[name], rel_tol=1e-10, abs_tol=1e-10)
                    for name,value in values.items()))
                row["receipt_id"] = response.getheader("X-Usage-Operation-ID")
            else:
                detail=payload.get("detail")
                row["error"]=detail.get("code") if isinstance(detail,dict) else "http_error"
        except Exception as exc:
            row.update(error=type(exc).__name__, completed_epoch_ms=epoch_ms())
            gate.abort()
        finally:
            finished.set()
            conn.close()
            if monitor is not None:
                row["drawer_polls"]=monitor.result()
        return row

    if mixed:
        prefix=args.output/"mixed-browser"/label
        deadline=time.monotonic()+900
        while not prefix.with_suffix(".ready.json").exists():
            if time.monotonic()>deadline:
                raise TimeoutError(label)
            time.sleep(.1)
        ready=json.loads(prefix.with_suffix(".ready.json").read_text())
        model_gate=args.model_gate_prefix if label=="r1-first" else None
        if model_gate:
            model_first=model_gate.with_name(model_gate.name+"-first")
            while not model_first.with_suffix(".ready.json").exists():
                if time.monotonic()>deadline:
                    raise TimeoutError("model-first")
                time.sleep(.1)
            json.loads(model_first.with_suffix(".ready.json").read_text())
    pending = [pool.submit(worker, actor) for actor in actors]
    # All clients finish TLS negotiation before the scheduled single submission.
    while gate.n_waiting != len(actors) and not gate.broken:
        if any(f.done() for f in pending):
            gate.abort()
            break
        time.sleep(.01)
    if gate.broken:
        raise RuntimeError("RF clients could not reach their submission barrier")
    start.append(epoch_ms()+1000)
    if mixed:
        release={"start_epoch_ms":start[0], "browser_ready":ready}
        if model_gate:
            publish(model_first.with_suffix(".release.json"), release)
        publish(prefix.with_suffix(".release.json"), release)
    gate.wait()
    rows=[f.result() for f in pending]
    hashes=[hashlib.sha256(key.encode()).hexdigest() for key in keys]
    ledger=query(pg,RECEIPTS,{"hashes":hashes},"nexpoly_deploy_m6")[0]
    by_key={item["key_hash"]:item for item in ledger}
    receipt_counts = Counter(item["key_hash"] for item in ledger)
    require_split = getattr(args, "require_split", False)
    require_dispatch = getattr(args, "require_dispatch", False)
    for actor,row,key_hash in zip(actors,rows,hashes,strict=True):
        receipt=by_key.get(key_hash,{})
        operation=row.pop("receipt_id",None)
        row["settlement"]=receipt.get("state")
        if receipt.get("events"):
            row["events_epoch_ms"]=receipt["events"]
            row["server_query_time_ms"]=receipt.get("query_time_ms")
        if "_timings" in row:
            error = reconcile_timings(row, receipt, require_split, require_dispatch)
            if error:
                row["timing_error"] = error
        row["charged_once"]=bool(operation and receipt_counts[key_hash] == 1 and receipt.get("owner_user_id")==actor.owner and
            receipt.get("operation_id")==operation and receipt.get("state")=="succeeded" and
            receipt.get("qualified") and receipt.get("settlements")==1 and receipt.get("predictions")==row.get("predictions"))
        row["ok"]=bool(row.get("result_matches_reference") and row["charged_once"] and not row.get("timing_error"))
    valid=[r for r in rows if r["ok"]]
    summary={"planned":len(rows),"ok":len(valid),"http":dict(Counter(str(r.get("status")) for r in rows)),
             "matched_settlements":sum(r["charged_once"] for r in rows),
             "verified_predicted_values":sum(len(r["predictions"]) for r in valid),
             "complete_within_30_seconds":sum(r["ms"] <= 30000 for r in valid),
             "operations_for_queue_timeouts":sum(r.get("error") == "prediction_queue_timeout" and r["settlement"] is not None for r in rows)}
    summary.update(timing_summary(rows, require_split, require_dispatch))
    if heavy:
        polls=[item for row in rows for item in row["drawer_polls"]]
        summary["drawer_polls"]=len(polls)
        summary["drawer_poll_errors"]=sum(poll.get("status")!=200 or poll.get("state") not in ("queued","running","idle") for poll in polls)
        summary["drawer_states"]=dict(Counter(poll.get("state") for poll in polls))
    report={"stage":label,"workload":"oligomer_nine_properties" if heavy else "original_single_property","start_epoch_ms":start[0],"summary":summary,"rows":rows}
    publish(args.output/name,report)
    print(label,json.dumps(summary),flush=True)
    return len(valid)==len(actors) and not summary.get("drawer_poll_errors")


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--station",type=Path,required=True)
    parser.add_argument("--output",type=Path,required=True)
    parser.add_argument("--references",type=Path,
        default=Path(__file__).resolve().parents[1]/"tests/fixtures/station-rf-reference.json")
    modes=parser.add_mutually_exclusive_group()
    modes.add_argument("--mixed",action="store_true")
    modes.add_argument("--heavy",action="store_true",help="Standalone 20-owner nine-property wave with the live drawer polling cadence")
    parser.add_argument("--mixed-references",type=Path)
    parser.add_argument("--model-gate-prefix",type=Path)
    parser.add_argument("--require-split", action="store_true",
                        help="Require four split RF timings on every response and its settled operation")
    parser.add_argument("--require-dispatch", action="store_true",
                        help="Require split timings, dispatch stages and renewal count on every response and receipt")
    args=parser.parse_args()
    args.clients=20
    actors=actors_for(args)
    args.output.mkdir(parents=True,exist_ok=True)
    fixture=json.loads(args.references.read_text())
    references=fixture.get("original_single",fixture)
    assert set(references)==set(SMILES) and all(math.isfinite(v) for v in references.values())
    heavy_references={}
    if args.mixed or args.heavy:
        heavy_references=json.loads(args.mixed_references.read_text()) if args.mixed_references else fixture["oligomer_nine"]
        assert set(heavy_references)==set(MIXED_SMILES) and all(len(v)==9 and PROPERTY in v for v in heavy_references.values())
    pg=pg_target(json.loads((args.station/"running.json").read_text()))
    os.umask(0o077)
    with ThreadPoolExecutor(40) as pool:
        # Authenticate before the measured period. Each client checks its own immutable owner ID.
        for actor in actors:
            assert actor.call("login")== (200,"")
        try:
            stages=([f"r{n}-{stage}" for n in range(1,4) for stage in ("first","return","strict")]
                    if args.mixed else ["heavy" if args.heavy else "independent"])
            outcomes=[]
            for stage in stages:
                heavy=args.heavy or (args.mixed and not stage.startswith("r1-"))
                outcomes.append(run_wave(args,pool,actors,pg,stage,heavy_references if heavy else references,args.mixed,heavy))
        finally:
            for actor in actors:
                actor.call("logout")
    if not all(outcomes):
        raise SystemExit(1)


if __name__=="__main__":
    main()
