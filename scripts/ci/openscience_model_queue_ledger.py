"""Reconcile the bounded station model wave without storing account, login, prompt or provider credentials."""

from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys

from openscience_m3_ledger import pg_target, query, require
from openscience_m4_ledger import match_provider_receipts


def main():
    spec = json.load(sys.stdin)
    state = Path(spec["state"])
    stack = json.loads((state / "running.json").read_bytes())
    require(stack.get("capacity_twenty") and stack.get("model_id") in {"qwen2.5-7b","qwen2.5-7b-instruct"} and
            spec["pg"] == stack["pg"] and spec["deployment"] == stack["deployment"], "Wrong local station")
    pg = pg_target(stack)
    sessions = spec["sessions"]
    require(len({member["tag"] for member in sessions.values()}) == len(sessions) and
            len({member["owner"] for member in sessions.values()}) == len(sessions), "Duplicate session owner in wave")
    rows, tools = query(pg, """
        SELECT coalesce(jsonb_agg(to_jsonb(q) ORDER BY q.created_at),'[]') FROM (
            SELECT request_id,workspace_session,owner_id,workspace_user_id,login_id,workspace_generation_fingerprint,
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
    if spec.get("final") and rows:
        wave_start = datetime.fromisoformat(spec["start"].replace("Z","+00:00"))
        require(all(datetime.fromisoformat(r["created_at"]) >= wave_start for r in rows),
                "Measured session already has a model request from before this wave")
        requests = {hashlib.sha256(r["request_id"].encode()).hexdigest()[:16] for r in rows}
        require(len(requests) == len(rows), "Ambiguous worker request fingerprint")
        with (state / "logs/router.log").open() as router:
            for line in router:
                if line.endswith("\n") and line.startswith('{"event":"local_model_dispatch",'):
                    event = json.loads(line)
                    if event["request"] in requests:
                        require(event["request"] not in waits, "Duplicated foreground or background dispatch")
                        waits[event["request"]] = event
        cid = spec["worker"]
        require(re.fullmatch(r"[a-f0-9]{12,64}", cid), "Unexpected model worker identity")
        result = subprocess.run(["docker", "logs", "--timestamps", "--since", spec["start"], cid], text=True, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, check=True, timeout=15)
        for line in result.stdout.splitlines():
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
            key = hashlib.sha256(row["request_id"].encode()).hexdigest()[:16]
            item = {k:row[k] for k in ("state","reason","input_tokens","output_tokens","reserved_input","max_output","estimated_tokens",
                                       "protocol","created_at","settled_at")}
            item["request_fingerprint"] = key
            if key in waits:
                dispatch = waits[key]
                item.update(queue_wait_ms=dispatch["wait_ms"], background=dispatch["background"])
                if "queue_only_ms" in dispatch:
                    item.update(router_queue_only_ms=dispatch["queue_only_ms"], router_recheck_ms=dispatch["recheck_ms"],
                                router_dispatch_epoch_ms=dispatch["at_ms"])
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
        actual = [r for r in own if r["state"] == "actual"]
        output["per_owner"][member["tag"]] = {"actual_local_receipts":match_provider_receipts(state,actual), "rows":public}
    output["actual_local_receipts"] = sum(r["actual_local_receipts"] for r in output["per_owner"].values())
    output["sessions_with_rows"] = sum(bool(r["rows"]) for r in output["per_owner"].values())
    print(json.dumps(output))


if __name__ == "__main__":
    main()
