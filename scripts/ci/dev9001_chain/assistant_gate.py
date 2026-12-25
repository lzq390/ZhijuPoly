"""Audit existing HTTP assistant evidence independently of the runner.

Pair and twenty require full offline provider records. Entry only supplements
a mixed, joint or sustained gate. No mode starts a provider or an assistant.
"""
import argparse
import json
import math
from pathlib import Path
import re

if __package__:
    from .dual_gate import Gate, stats, timing
else:
    from dual_gate import Gate, stats, timing


HTTP = "PASS HTTP dev 9001 original IP, private network"
END = "PASS removed the test mounts, containers, private files and temporary databases"
METRICS = ("model_headers_ms", "first_visible_ms", "visible_answer_ms")


def distribution(row, count, field="observed"):
    values = (row["p50"], row["p95"], row["max"])
    return row[field] == count and all(map(timing, values)) and values[0] <= values[1] <= values[2]


def login(gate, n, supplement):
    if n == 2:
        prefix = "AB portal + assistant UI ready ms "
        ready, = [json.loads(s[len(prefix):]) for s in gate.lines if s.startswith(prefix)]
        entry = gate.one("AB assistant entry ms")
        samples = (ready, entry["entry"], entry["editor"])
        gate.check(all(isinstance(v, list) and len(v) == n for v in samples), "pair samples")
        prepared, shown, editor = [stats(v, 0)["p95"] for v in samples]
        gate.check(all(a <= b for a, b in zip(*samples[1:], strict=True)), "pair editor order")
    else:
        logins = gate.rows("20 login ms")
        joint = gate.rows("20 PASS joint logins and independent handoffs")
        if joint:
            total = len(logins)*n
            gate.check(supplement and joint == [dict(logins=total+1, tickets=total, exchanges=total, shared=0)],
                       "joint login counts")
        gate.check(len(logins) in ((3, 4) if joint else (1,)) and
                   all(s.endswith(" failures []") for s in gate.lines if s.startswith("20 login ms ")),
                   "login waves")
        for i, row in enumerate(logins):
            gate.check(timing(row["loginCommonOverlap"]) and row["loginCommonOverlap"] > 0 and
                       all(distribution(row[k], n, "n") for k in ("logins", "tickets", "exchanges", "prepared")),
                       "overlapping login samples")
            if i:
                gate.check(row["prepared"]["p95"] <= 10000, "resident login P95")
        # Later joint waves use their own precise click and history checks.
        first = logins[0]
        gate.check(all(distribution(first[k], n, "n") for k in ("entry", "editor")), "entry samples")
        prepared, shown, editor = (first[k]["p95"] for k in ("prepared", "entry", "editor"))
    gate.check(prepared <= 30000, "cold login P95")
    gate.check(shown <= editor <= 2000, "entry and editor P95")
    gate.result.update(prepared_p95_ms=prepared, entry_p95_ms=shown, editor_p95_ms=editor)


def conversations(gate, n):
    waves = gate.rows("Assistant UI")
    chats = gate.rows("Soak conversation")
    gate.check([w["kind"] for w in waves] == ["snow", "rf"], "assistant waves")
    gate.check([w["round"] for w in chats] == [1, 2, 3], "recall rounds")
    for label, row in zip(("snow", "rf", "recall-1", "recall-2", "recall-3"), waves + chats, strict=True):
        headers, first, complete = (row[k] for k in METRICS)
        gate.check(row["verified"] == row["foreign404"] == n and
                   all(distribution(row[k], n) for k in METRICS), label + " coverage")
        if label in ("snow", "rf"):
            samples = row["samples"]
            gate.check(all(type(s["index"]) is int for s in samples) and
                       sorted(s["index"] for s in samples) == list(range(n)) and
                       all(s[METRICS[0]] <= s[METRICS[1]] <= s[METRICS[2]] for s in samples),
                       label + " owner samples")
            for k in METRICS:
                values = sorted(s[k] for s in samples)
                calculated = stats(values, 0)
                gate.check(row[k]["p50"] == values[(n-1)//2] and
                           all(row[k][p] == calculated[p] for p in ("p95", "max")), label + " " + k)
        gate.check(headers["p95"] <= first["p95"] <= (45000 if label == "rf" else 30000) and
                   first["p95"] <= complete["p95"] <= 60000 and complete["max"] <= 120000, label + " timing")
        gate.result["waves"].append(dict(wave=label, first_p95_ms=first["p95"],
                                         complete_p95_ms=complete["p95"], complete_max_ms=complete["max"]))


def interruptions(gate, n, batch):
    stops = gate.rows("Assistant stop")
    gate.check(len(stops) == 2 and all(
        s["abort_http"] == 200 and s["aborted"] is True and s["stopped"] is False and timing(s["drain_ms"])
        and s["answers"] == len(s["errors"]) == len(s["finish"]) and "stop" not in s["finish"]
        and any(e in ("MessageAbortedError", "AbortError") for e in s["errors"]) for s in stops),
        "running and queued cancellation")
    held = gate.one("Assistant held-stream checks")
    gate.check(held["held"] == held["held_completed"] == batch and held["measured_latency"] is False and
               held["queued_cancelled"] == held["queued_revoked"] == held["cancelled_after_dispatch"] == 1,
               "queue cancellation and revocation")
    revoke = gate.one("Assistant revoke")
    ms = revoke["revoke_to_verified_ms"]
    gate.check(revoke["verified"] == n and timing(ms) and ms <= 30000, "revoke")
    elapsed = gate.match(r"PASS non-EOS cancellation of running turn matched in PG and provider, elapsed ms (\d+)")
    gate.check(gate.match(r"M4 provider interrupted before EOS (\d+)") >= 1, "provider interruption")
    gate.result.update(stop_drain_ms=[s["drain_ms"] for s in stops], revoke_ms=ms, provider_cancel_ms=elapsed)


def reconcile(gate, n, batch):
    report = gate.one("PASS Assistant")
    prefill = gate.match(rf"M4 provider prefill (\d+) public prefix hits \d+ max batch [1-{batch}]")
    events = [json.loads(s) for s in gate.lines if s.lstrip().startswith("{")]
    rf = [r for r in events if r.get("event") == "rf_prediction"]
    gate.check(len(rf) == n and all(r["status"] == 200 and r["slots"] == min(n, 8) for r in rf),
               "delegated RF outcomes")
    gate.check(all(r.get("event") != "local_model_rejected" for r in events), "model queue rejection")
    # One plain answer, two foreground requests per delegated prediction,
    # three follow-ups, the interrupted request and the retained streams.
    # The number of additional title/summary calls can vary.
    dispatch = [r for r in events if r.get("event") == "local_model_dispatch"]
    gate.check(len(dispatch) == prefill and
               all(type(r["background"]) is bool and re.fullmatch("[a-f0-9]{16}", r["request"]) for r in dispatch) and
               len({r["request"] for r in dispatch}) == prefill and
               sum(not r["background"] for r in dispatch) == 6*n+1+batch,
               "foreground and background dispatch counts")
    gate.check(report["owners"] == report["predictions"] == n and report["recall_turns"] == 3*n and
               report["queued_cancelled"] == report["queued_revoked"] == 1 and
               report["model_requests"] == report["provider_matched"] == prefill and
               all(type(report[k]) is int and report[k] > 0 for k in ("input_tokens", "output_tokens")),
               "model and prediction accounting")
    tools = gate.rows("Assistant Tg")
    gate.check(sorted(t["index"] for t in tools) == list(range(n)) and all(
        t["tool"] == "predict_polymer_properties" and t["calls"] == t["properties"] == 1 and
        t["finish"] == "stop" and t["status"] == "completed" and t["args"] == 2 and
        t["smiles"] is t["tg"] is t["celsius"] is True and type(t["native_c"]) in (int, float) and
        math.isfinite(t["native_c"]) and
        t["rendered"]["location"] == t["saved"]["location"] == "ok" for t in tools), "assistant tools")
    gate.result.update(provider_matched=prefill, predictions=len(tools), recall_turns=report["recall_turns"])


def station(gate, n, batch):
    total = n + int(n == 20)
    for marker in (f"PASS local offline Qwen2.5-7B-Instruct BF16 verified on one GPU, batch {batch}",
                   "PASS pinned M3 gateway, private MCP socket, distinct service identities",
                   "PASS fixed assistant image, private workspace peers and local model overlay",
                   f"M3 verified {n} owner-bound delegated predictions and settlements",
                   f"PASS initial {total} direct ext4 mounts, real guard, watchdog, inbox, supervisor and water monitor",
                   f"PASS PG {total} member logins, {n} distinct exchanges, {n-1} live after revoking A",
                   "PASS same workspace generations and credentials through all live assistant turns"):
        gate.check(gate.lines.count(marker) == 1, marker)
    label = "AB" if n == 2 else "20"
    gate.check(gate.one(label+" PASS assistant signed in and isolated") ==
               dict(logins=total, tickets=n, exchanges=n, shared=0), "login counts")
    gate.check(gate.lines.count(f"PASS supervisor verified {n} distinct live owners, idle {total-n}") == 2,
               "live owners before and after")
    limit = 100 if n == 2 else 160
    peak = gate.match(rf"PASS PG connections sampled_peak (\d+) max_connections {limit} reserved 3")
    gate.check(0 < peak < limit-3 and gate.one("PG/API/RF cgroup")["oom_kill"] == 0, "PG capacity")
    if n == 20:
        rf = gate.one("Tg RF")
        gate.check(rf["workers"] == 8 and rf["waiting_capacity"] == "router", "assistant RF limits")
        for role, size in (("app", 24), ("auth", 8), ("service", 8)):
            pool = gate.one("PASS PG pool " + role)
            gate.check(pool["pool_max"] == size and pool["requests_waiting"] == pool["requests_errors"] == 0,
                       role + " pool")


def evaluate(lines, mode):
    gate = Gate(lines, mode)
    try:
        n = {"pair": 2, "twenty": 20, "entry": 20}[mode]
        gate.check(not any(line.startswith("FIXTURE ") for line in lines), "fixture evidence")
        for marker in (HTTP, "PG shutdown runner=0 database=0 files=0",
                       "PASS PG container exited cleanly with reconciled ticket counts",
                       "PASS initial residents released, guards stopped, mounts detached", END):
            gate.check(lines.count(marker) == 1, marker)
        gate.check(lines[-1] == END, "shutdown")
        login(gate, n, mode == "entry")
        if mode != "entry":
            batch = 1 if n == 2 else 2
            station(gate, n, batch)
            conversations(gate, n)
            interruptions(gate, n, batch)
            reconcile(gate, n, batch)
        json.dumps(gate.result, allow_nan=False)
    except (KeyError, ValueError, TypeError, IndexError, OverflowError, AttributeError):
        gate.errors.append("missing or malformed evidence")
        return dict(mode=mode, errors=gate.errors)
    return gate.result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", required=True, choices=("pair", "twenty", "entry"))
    parser.add_argument("log", type=Path)
    args = parser.parse_args()
    result = evaluate(args.log.read_text().splitlines(), args.mode)
    print(json.dumps(result, allow_nan=False))
    raise SystemExit(int(bool(result["errors"])))
