"""Match the real chat turn, per-owner M3 receipt, and prediction settlement."""
import hashlib
import json
import sys
from pathlib import Path

from openscience_m3_ledger import CALLS_SQL, other_counts_sql, pg_target, query, require
from openscience_m4_ledger import MODEL, match_provider_receipts


def prediction_model_usage(state_dir, rows, call, model_id, workspace_user):
    owner, login, session, turn = (call[k] for k in ("owner", "login", "session", "turn"))
    require(rows and all((r["owner_id"], r["login_id"], r["workspace_session"], r["turn_id"],
                          r["workspace_user_id"], r["model"]) == (owner, login, session, turn, workspace_user, model_id)
                         for r in rows), "Model requests do not belong to the submitted prediction")
    recovered = call.get("recovered_model_request")
    if recovered:
        require(any(r["request_id"] == recovered for r in rows), "Missing model request for the recovered answer")
    actual, estimated = [], []
    for r in rows:
        if r["settlement"] == "actual":
            require(r["input_tokens"] > 0 and r["output_tokens"] > 0, "Missing actual model usage")
            actual.append(r)
        else:
            require(r["settlement"] == "estimated" and r["request_id"] == recovered and r["reason"] == "upstream_unavailable"
                    and r["input_tokens"] is None and r["output_tokens"] is None
                    and r["estimated_tokens"] == r["reserved_tokens"] > 0,
                    "Unexplained model settlement in prediction turn")
            estimated.append(r)
    require(actual, "A real prediction must have receipted model usage")
    upstream_ids = {}
    matched = match_provider_receipts(state_dir, actual, upstream_ids=upstream_ids, unconfirmed=estimated)
    return {
        "model": model_id, "model_receipts": matched,
        "model_input_tokens": sum(r["input_tokens"] for r in actual),
        "model_output_tokens": sum(r["output_tokens"] for r in actual),
        "model_estimates": len(estimated), "model_estimated_tokens": sum(r["estimated_tokens"] for r in estimated),
        **({"upstream_request_ids": upstream_ids} if upstream_ids else {}),
    }


def main():
    spec = json.load(sys.stdin)
    pg = pg_target(spec)
    env = spec["environment"]
    require(env in {"dev-m1", "deploy-m6"}, "Unknown prediction candidate")
    state = Path(spec["state"])
    stack = json.loads((state / "running.json").read_bytes())
    require(stack["pg"] == pg and stack["deployment"] == spec["deployment"]
            and stack.get("environment", "dev-m1") == env, "Wrong model receipt store or authority")
    model_id = stack.get("model_id", "qwen2.5-7b")
    require(model_id in {"qwen2.5-7b", "qwen2.5-7b-instruct", "deepseek-v4-flash-agent"}, "Unknown prediction model")
    database = "nexpoly_deploy_m6" if env == "deploy-m6" else "nexpoly_m2_dev"
    members = spec["members"]
    profiles = json.loads((Path(__file__).resolve().parents[2] / "backend/app/auth/openscience_candidates.json").read_bytes())
    capacity = [key for key in ("capacity_five", "capacity_ten", "capacity_twenty") if stack.get(key) is True]
    require(len(capacity) <= 1, "Conflicting capacity profiles")
    count = 2
    if capacity:
        profile = profiles["deploy-m6"][capacity[0]]
        count = profile["member_count"]
        require(env == "deploy-m6" and stack["parent"] == profile["parent"] and members == stack["members"],
                "Wrong capacity site or roster")
        require(count <= 6 or spec.get("cold_file_probe") is True, "This capacity profile only supports a cold file probe")
    require(len(members) == count, "Unexpected number of enrolled test users")
    owners = {m["username"]: m["user_id"] for m in members}
    bindings, counts = query(pg, """
        SELECT jsonb_object_agg(user_id::text, workspace_user_id)
        FROM openscience_m2.workspace_bindings WHERE environment=:'spec'::jsonb->>'env' AND enabled;
    """ + other_counts_sql(owners), {"env": env}, database)
    require(bindings == {m["user_id"]: m["workspace_user_id"] for m in members}, "Unexpected active bindings")
    if spec.get("cold_file_probe"):
        require(capacity, "A cold file probe requires the dedicated capacity site")
        (activity,) = query(pg, """
            SELECT jsonb_build_object(
                'model', (SELECT count(*) FROM openscience_m4.model_requests),
                'native', (SELECT count(*) FROM openscience_m3.operations),
                'quota', (SELECT count(*) FROM usage_entitlements.operations),
                'settles', (SELECT count(*) FROM usage_entitlements.operation_events WHERE action='settle'));
        """, {}, database)
        print(json.dumps(activity))
        return
    if "empty_sessions" in spec:
        sessions = spec["empty_sessions"]
        require(len(sessions) == len(set(sessions)) == 2, "Expected two tested chat composers")
        (observed,) = query(pg, """
            WITH sessions AS (SELECT jsonb_array_elements_text(:'spec'::jsonb->'sessions') AS id)
            SELECT jsonb_build_object(
                'model_requests', (SELECT count(*) FROM openscience_m4.model_requests WHERE workspace_session IN (SELECT id FROM sessions)),
                'tool_operations', (SELECT count(*) FROM openscience_m3.operations WHERE workspace_session IN (SELECT id FROM sessions)));
        """, {"sessions": sessions}, database)
        require(not any(observed.values()), "The intercepted chat reached an upstream service")
        print(json.dumps(observed))
        return
    if "calls" not in spec:
        print(json.dumps(dict(deployment=spec["deployment"], **counts)))
        return

    baseline, calls = spec["baseline"], spec["calls"]
    require(baseline["deployment"] == spec["deployment"] and counts["other_owners"] == baseline["other_owners"],
            "Unrelated account activity since the initial sample")
    actors = {c["owner"] for c in calls}
    if capacity == ["capacity_five"]:
        require(len(actors) == len(calls) and actors.issubset({m["user_id"] for m in members[:5]}),
                "Unexpected or duplicate five-active participant")
    else:
        require(len(calls) == 2 and actors == set(bindings), "Missing an enrolled account")
    (operations,) = query(pg, CALLS_SQL, {
        "since": baseline["at"], "sessions": [c["session"] for c in calls],
        "observed": {c["owner"]: {"tg_c": c["tg_c"]} for c in calls},
    }, database)
    require(len(operations) == len(calls), "Unexpected workspace tool operation count in the submitted chats")
    report = {}
    for c in calls:
        owner, login, session, turn = (c[k] for k in ("owner", "login", "session", "turn"))
        matching = [op for op in operations if op["workspace_session"] == session]
        require(len(matching) == 1, "The chat did not produce exactly one tool operation")
        (op,) = matching
        require(op["tool"] == "predict_polymer_properties" and op["call_id"] == c["call"]
                and op["turn_id"] == turn and op["owner_id"] == owner and op["workspace_user_id"] == bindings[owner]
                and op["login_id"] == login and op["login_owned"] and op["workspace_bound"], "M3 actor or turn mismatch")
        require(op["linked_quota_rows"] == 1 and len(op["receipts"]) == 1, "Expected exactly one quota operation and receipt")
        (r,) = op["receipts"]
        require(r["status"] == r["native_status"] == 200 and r["native_received"] and r["qualified"]
                and r["has_result"] and r["browser_result_matches"] and r["module"] == "predict"
                and r["native_operation"] == r["usage_operation_id"] and r["native_outcome"] == "response_finished"
                and r["completed_sync_spans"] == 1 and r["settlements"] == 1 and r["state"] == "succeeded"
                and r["key_hash"] == hashlib.sha256(("openscience-" + op["operation_id"]).encode()).hexdigest(),
                "Prediction result, native task, idempotency key or settlement mismatch")
        (model,) = query(pg, MODEL, {"workspace_session": session}, database)
        report[owner] = {
            "operation": op["operation_id"], "usage_operation": r["usage_operation_id"], "workspace_user": bindings[owner],
            "owner_and_login_verified": True, "native_http": r["native_status"], "browser_result_matches": r["browser_result_matches"],
            "quota_operations": op["linked_quota_rows"], "settlements": r["settlements"],
            **prediction_model_usage(state, model, c, model_id, bindings[owner]),
        }
    require(len({r["usage_operation"] for r in report.values()}) == len(calls), "Duplicate native operation across accounts")
    if capacity == ["capacity_five"]:
        seen_upstream = [uid for row in report.values() for uid in row["upstream_request_ids"].values()]
        require(len(seen_upstream) == len(set(seen_upstream)), "Duplicate model provider receipt across accounts")
        # Include the whole dedicated site so orphaned tasks and estimated requests
        # remain visible, including when an individual browser did not finish.
        (activity,) = query(pg, """
            SELECT jsonb_build_object(
                'model_requests',(SELECT coalesce(jsonb_agg(to_jsonb(q)),'[]') FROM
                  (SELECT owner_id, state, count(*) AS requests, sum(input_tokens) AS input_tokens,
                    sum(output_tokens) AS output_tokens FROM openscience_m4.model_requests
                    WHERE created_at >= (:'spec'::jsonb->>'since')::timestamptz GROUP BY owner_id,state) q),
                'native_operations',(SELECT count(*) FROM openscience_m3.operations
                    WHERE created_at >= (:'spec'::jsonb->>'since')::timestamptz),
                'quota_operations',(SELECT count(*) FROM usage_entitlements.operations
                    WHERE created_at >= (:'spec'::jsonb->>'since')::timestamptz));
        """, {"since": baseline["at"]}, database)
        if len(calls) == 5:
            require(activity["native_operations"] == activity["quota_operations"] == 5,
                    "Additional native/usage operation outside the five submitted calls")
            expected = {(owner, status): row[key] for owner, row in report.items()
                        for status, key in (("actual", "model_receipts"), ("estimated", "model_estimates")) if row[key]}
            require({(r["owner_id"], r["state"]): r["requests"] for r in activity["model_requests"]} == expected,
                    "Misattributed, duplicate or unsettled model request")
        report = {"accounts":report, "site_activity":activity}
    print(json.dumps(report))


if __name__ == "__main__":
    main()
