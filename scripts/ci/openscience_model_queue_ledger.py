"""Reconcile the bounded station model wave without storing account, login, prompt or provider credentials."""

from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys

from openscience_m3_ledger import CALLS_SQL, pg_target, query, require
from openscience_m4_ledger import match_provider_receipts

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from openscience_m4_deepseek_egress import MODEL_ID as DEEPSEEK, ORIGIN


def route_digest():
    route = {"model": DEEPSEEK, "origin": ORIGIN, "provider": "deepseek-api"}
    return hashlib.sha256(json.dumps(route, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def fingerprint(value):
    return hashlib.sha256(value.encode()).hexdigest()[:16]


def prediction_verified(member, operations):
    if len(operations) != 1 or not member.get("prediction"):
        return False
    op = operations[0]
    if (op["tool"] != "predict_polymer_properties" or op["call_id"] != member["prediction"]["call"]
            or op["turn_id"] != member.get("turn") or op["owner_id"] != member["owner"]
            or op["workspace_user_id"] != member["owner"] or op["login_id"] != member["login"]
            or not op["login_owned"] or not op["workspace_bound"] or op["linked_quota_rows"] != 1
            or len(op["receipts"]) != 1):
        return False
    r = op["receipts"][0]
    return bool(r["status"] == r["native_status"] == 200 and r["native_received"] and r["qualified"]
                and r["has_result"] and r["browser_result_matches"] and r["module"] == "predict"
                and r["native_operation"] == r["usage_operation_id"] and r["native_outcome"] == "response_finished"
                and r["completed_sync_spans"] == 1 and r["settlements"] == 1 and r["state"] == "succeeded"
                and r["key_hash"] == hashlib.sha256(("openscience-" + op["operation_id"]).encode()).hexdigest())


def prediction_ledger(pg, sessions, since):
    # Use the same owner, result and single-settlement proof as the five-active test.
    operations, timings = query(pg, CALLS_SQL + """
        SELECT coalesce(jsonb_object_agg(o.operation_id, jsonb_build_object(
            'queue_wait_ms', q.result_json #> '{payload,queue_wait_ms}',
            'execution_ms', q.result_json #> '{payload,execution_ms}')), '{}')
        FROM openscience_m3.operations o JOIN openscience_m3.delegations d USING (operation_id)
        JOIN usage_entitlements.operations q ON q.owner_user_id=o.owner_id AND q.operation_id=d.usage_operation_id
        WHERE o.workspace_session IN (SELECT jsonb_array_elements_text(:'spec'::jsonb->'sessions'))
          AND d.audience='nexpoly-native' AND d.used_at IS NOT NULL;
    """, {
        "sessions": list(sessions), "since": since,
        "observed": {m["owner"]: {"tg_c": m["prediction"]["tg_c"]} for m in sessions.values() if m.get("prediction")},
    }, "nexpoly_deploy_m6")
    results = {}
    for session, member in sessions.items():
        own = [op for op in operations if op["workspace_session"] == session]
        valid = prediction_verified(member, own)
        results[member["tag"]] = {
            "prediction_verified": valid, "prediction_calls": len(own),
            "prediction_timings": timings.get(own[0]["operation_id"]) if valid else None,
            "prediction_http_429": sum(r["native_status"] == 429 for op in own for r in op["receipts"]),
        }
    return results


def wave_activity(router_events, upstream_events, actual_ids):
    """Count attempts, including retries of one request ID, only within this wave."""
    pending, upstream, titles = Counter(), Counter(), Counter()
    peak, foreground_peak, background_peak = 0, 0, 0
    attempts = foreground = foreground_active = background_active = 0
    background_422 = starts = 0
    receipted = set()
    for event, tag in router_events:
        name, key, background = event["event"], event["request"], event["background"]
        if name == "local_model_queue_enter":
            pending[key] += 1
            attempts += 1
            if background:
                titles[tag] += 1
            else:
                foreground += 1
        elif name == "local_model_queue_leave":
            require(pending[key] > 0, "Model queue exit without a matching entry")
            pending[key] -= 1
        elif name == "local_model_response" and background and event["status"] == 422:
            background_422 += 1
    for event, background in upstream_events:
        key = event["request"]
        if event["event"] == "deepseek_upstream_start":
            starts += 1
            change = 1
        else:
            require(upstream[key] > 0, "DeepSeek completion without a matching start")
            if event.get("receipt"):
                receipted.add(key)
            change = -1
        upstream[key] += change
        if background:
            background_active += change
        else:
            foreground_active += change
        peak = max(peak, foreground_active + background_active)
        foreground_peak = max(foreground_peak, foreground_active)
        background_peak = max(background_peak, background_active)
    return {
        "attempts": attempts, "foreground_attempts": foreground, "background_attempts": attempts - foreground,
        "extra_background_attempts": sum(titles.values()) - len(titles), "background_http_422": background_422,
        "router_active": sum(pending.values()), "upstream_attempts": starts, "upstream_active": sum(upstream.values()),
        "upstream_peak": peak, "foreground_upstream_peak": foreground_peak, "background_upstream_peak": background_peak,
        "worker_receipts": len(receipted), "receipts_match": receipted == actual_ids,
    }


def deepseek_trace(sessions, streams, router, worker_lines, *, actual_ids=None):
    # A rejected attempt might have no PG reservation. Scope those events to
    # this wave's new sessions, and retain retries under the same request ID.
    selected = {fingerprint(s): member for s, member in sessions.items()}
    require(len(selected) == len(sessions), "Ambiguous session fingerprint")
    by_owner = {member["tag"]: [] for member in sessions.values()}
    dispatched, finished, owners = {}, {}, {}
    router_events, upstream_events = [], []
    selected_events = {"local_model_dispatch", "local_model_rejected", "local_model_response"}
    if actual_ids is not None:
        selected_events.update(("local_model_queue_enter", "local_model_queue_leave"))
    for line in router:
        if not line.endswith("\n") or not line.startswith('{"event":"local_model_'):
            continue
        event = json.loads(line)
        member = selected.get(event.get("session"))
        if member is None or event["event"] not in selected_events:
            continue
        key, tag = event["request"], member["tag"]
        require(event["owner"] == fingerprint(member["owner"]) and owners.setdefault(key, tag) == tag,
                "Model router session or request belongs to another owner")
        if event["event"] != "local_model_queue_enter":
            require(event["streams"] == streams, "DeepSeek stream limit changed during measurement")
        router_events.append((event, tag))
        by_owner[tag].append({k: event[k] for k in (
            "event", "request", "at_ms", "background", "status", "wait_ms", "queue_only_ms", "recheck_ms"
        ) if k in event})
        if event["event"] == "local_model_dispatch":
            dispatched[key] = event
    for line in worker_lines:
        start = line.find("{")
        if start < 0 or ("deepseek_upstream_end" not in line and "deepseek_upstream_start" not in line):
            continue
        event = json.loads(line[start:])
        key = event["request"]
        if key not in owners or event["event"] not in ("deepseek_upstream_start", "deepseek_upstream_end"):
            continue
        if actual_ids is not None:
            require(key in dispatched, "DeepSeek worker attempt without model dispatch")
            upstream_events.append((event, dispatched[key]["background"]))
        if event["event"] == "deepseek_upstream_start":
            continue
        require(not finished.get(key, {}).get("receipt"), "DeepSeek retried an already receipted request")
        finished[key] = event
        by_owner[owners[key]].append({k: event.get(k) for k in (
            "event", "request", "at_ms", "status", "elapsed_ms", "first_text_ms", "finish", "done", "receipt", "error"
        )})
    activity = wave_activity(router_events, upstream_events, actual_ids) if actual_ids is not None else None
    return dispatched, finished, by_owner, activity


def main():
    spec = json.load(sys.stdin)
    state = Path(spec["state"])
    stack = json.loads((state / "running.json").read_bytes())
    remote = spec.get("deepseek", False)
    priority = remote and stack.get("deepseek_model_queue", {}).get("foreground_priority") is True
    models = {DEEPSEEK} if remote else {"qwen2.5-7b","qwen2.5-7b-instruct"}
    require(stack.get("capacity_twenty") and stack.get("model_id") in models and
            spec["pg"] == stack["pg"] and spec["deployment"] == stack["deployment"], "Wrong model station")
    if remote:
        require(stack.get("model_route_sha256") == route_digest(), "Wrong DeepSeek route")
    pg = pg_target(stack)
    sessions = spec["sessions"]
    require(len({member["tag"] for member in sessions.values()}) == len(sessions) and
            len({member["owner"] for member in sessions.values()}) == len(sessions), "Duplicate session owner in wave")
    rows, tools = query(pg, """
        SELECT coalesce(jsonb_agg(to_jsonb(q) ORDER BY q.created_at),'[]') FROM (
            SELECT request_id,workspace_session,owner_id,workspace_user_id,login_id,workspace_generation_fingerprint,turn_id,
                   state,reason,protocol,model,input_tokens,output_tokens,reserved_input,max_output,estimated_tokens,
                   created_at,settled_at
            FROM openscience_m4.model_requests
            WHERE workspace_session IN (SELECT jsonb_array_elements_text(:'spec'::jsonb->'sessions'))
        ) q;
        SELECT count(*) FROM openscience_m3.operations
        WHERE workspace_session IN (SELECT jsonb_array_elements_text(:'spec'::jsonb->'sessions'));
    """, {"sessions": list(sessions)}, "nexpoly_deploy_m6")
    waits = {}
    prefills = {}
    finishes = {}
    events, upstream, upstream_ids, predictions = {}, {}, {}, {}
    actual = [r for r in rows if r["state"] == "actual"]
    if remote:
        match_provider_receipts(state, actual, upstream_ids=upstream_ids,
                                unconfirmed=[r for r in rows if spec.get("final") and r["state"] == "estimated"])
        if spec.get("final") and spec.get("workload") == "rf":
            predictions = prediction_ledger(pg, sessions, spec["start"])
    activity = None
    if (spec.get("final") or (priority and spec.get("drain"))) and (rows or remote):
        wave_start = datetime.fromisoformat(spec["start"].replace("Z","+00:00"))
        require(all(datetime.fromisoformat(r["created_at"]) >= wave_start for r in rows),
                "Measured session already has a model request from before this wave")
        requests = {fingerprint(r["request_id"]) for r in rows}
        require(len(requests) == len(rows), "Ambiguous worker request fingerprint")
        cid = spec["worker"]
        require(re.fullmatch(r"[a-f0-9]{12,64}", cid), "Unexpected model worker identity")
        result = subprocess.run(["docker", "logs", "--timestamps", "--since", spec["start"], cid], text=True, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, check=True, timeout=15)
        with (state / "logs/router.log").open() as router:
            if remote:
                waits, upstream, events, activity = deepseek_trace(
                    sessions, spec["streams"], router, result.stdout.splitlines(),
                    actual_ids={fingerprint(row["request_id"]) for row in actual} if priority else None,
                )
            else:
                for line in router:
                    if line.endswith("\n") and line.startswith('{"event":"local_model_dispatch",'):
                        event = json.loads(line)
                        if event["request"] in requests:
                            require(event["request"] not in waits, "Duplicated foreground or background dispatch")
                            waits[event["request"]] = event
        for line in ([] if remote else result.stdout.splitlines()):
            prefill = re.search(r"local_model_prefill request=([0-9a-f]{16}) input=(\d+) public_prefix=(\d+)", line)
            finish = re.search(r"local_model_finished request=([0-9a-f]{16}) cancelled=(True|False) elapsed_ms=(\d+)", line)
            if prefill or finish:
                stamp = datetime.fromisoformat(line.split(" ", 1)[0].replace("Z", "+00:00"))
                epoch_ms = round(stamp.timestamp() * 1000)
                if prefill and prefill[1] in requests:
                    key, input_tokens, prefix = prefill.groups()
                    require(key not in prefills, "Duplicate worker prefill")
                    batch = re.search(r"\bbatch=([0-9a-f]{12,16}) size=([123])\b", line)
                    prefills[key] = (int(input_tokens), int(prefix), epoch_ms, batch)
                if finish and finish[1] in requests:
                    key, cancelled, elapsed = finish.groups()
                    require(key not in finishes, "Duplicate worker finish")
                    eos = re.search(r"\beos=(True|False)\b", line)
                    first_text = re.search(r"\bfirst_text_ms=(\d+)\b", line)
                    finishes[key] = (cancelled == "True", int(elapsed), epoch_ms, eos[1] if eos else None,
                                     int(first_text[1]) if first_text else None)
    output = {"per_owner": {}, "states": dict(Counter(r["state"] for r in rows)),
              "reasons": dict(Counter(r["reason"] for r in rows if r["reason"])),
              "query_at": datetime.now(timezone.utc).isoformat(), "session_tool_calls": tools}
    for session, member in sessions.items():
        own = [r for r in rows if r["workspace_session"] == session]
        public = []
        for row in own:
            require(row["model"] == stack["model_id"] and row["owner_id"] == row["workspace_user_id"] == member["owner"]
                    and row["login_id"] == member["login"] and row["workspace_generation_fingerprint"] == member["generation"],
                    "Unexpected actor or generation in model ledger")
            key = fingerprint(row["request_id"])
            item = {k:row[k] for k in ("state","reason","input_tokens","output_tokens","reserved_input","max_output","estimated_tokens",
                                       "protocol","created_at","settled_at")}
            item["request_fingerprint"] = key
            if key in waits:
                dispatch = waits[key]
                if remote:
                    require(dispatch["session"] == fingerprint(session), "Model request dispatched in another session")
                item.update(queue_wait_ms=dispatch["wait_ms"], background=dispatch["background"])
                if "queue_only_ms" in dispatch:
                    item.update(router_queue_only_ms=dispatch["queue_only_ms"], router_recheck_ms=dispatch["recheck_ms"],
                                router_dispatch_epoch_ms=dispatch["at_ms"])
            if remote:
                event = upstream.get(key, {})
                uid = upstream_ids.get(row["request_id"])
                if uid and event:
                    require(event.get("upstream_fingerprint") == fingerprint(uid), "Wrong DeepSeek worker receipt")
                item.update(turn_matched=bool(member.get("turn")) and member["turn"] == row["turn_id"],
                            provider_receipt=bool(uid), upstream_status=event.get("status"),
                            upstream_done=event.get("done"), upstream_finish=event.get("finish"),
                            upstream_receipt=event.get("receipt"), upstream_error=event.get("error"),
                            worker_first_text_ms=event.get("first_text_ms"), worker_elapsed_ms=event.get("elapsed_ms"))
            if key in prefills:
                total, reused, start_ms, batch = prefills[key]
                if batch:
                    item.update(physical_batch=batch[1], physical_batch_size=int(batch[2]))
                require(total == row["reserved_input"], "Worker prefill input and reserved prompt disagree")
                item.update(public_prefix_tokens=reused, physical_prefill_epoch_ms=start_ms)
            if key in finishes:
                cancelled, elapsed, epoch_ms, eos, first_text_ms = finishes[key]
                item.update(worker_cancelled=cancelled, worker_elapsed_ms=elapsed, physical_finish_epoch_ms=epoch_ms)
                if first_text_ms is not None:
                    require(0 <= first_text_ms <= elapsed, "First decoded text falls outside worker execution")
                    item["worker_first_text_ms"] = first_text_ms
                if eos in {"True", "False"}:
                    item["worker_eos"] = eos == "True"
            public.append(item)
        if remote:
            output["per_owner"][member["tag"]] = {"rows": public, "events": events.get(member["tag"], []),
                                                  **predictions.get(member["tag"], {})}
        else:
            output["per_owner"][member["tag"]] = {"actual_local_receipts":match_provider_receipts(
                state, [r for r in own if r["state"] == "actual"]), "rows":public}
    if remote:
        output["provider"] = "deepseek-api"
        if activity is not None:
            output["queue_activity"] = activity
        output["actual_provider_receipts"] = len(upstream_ids)
        output["token_usage"] = {k: sum(r[k] for r in actual) for k in ("input_tokens", "output_tokens")}
        output["estimated_tokens"] = sum(r["estimated_tokens"] for r in rows if r["state"] == "estimated")
    else:
        output["actual_local_receipts"] = sum(r["actual_local_receipts"] for r in output["per_owner"].values())
    output["sessions_with_rows"] = sum(bool(r["rows"]) for r in output["per_owner"].values())
    print(json.dumps(output))


if __name__ == "__main__":
    main()
