"""Reconcile the shared 9001 queue, worker intervals, signed grants and settlements."""
from collections import Counter, defaultdict
from contextlib import closing
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import sqlite3
from time import monotonic_ns
from uuid import UUID

SLOTS = "abcdefghijklmnopqrst"


def digest(text):
    return sha256(text.encode()).hexdigest()


def metrics(items):
    values = sorted(items)
    assert values
    return dict(n=len(values), p50=round(values[math.ceil(len(values)/2)-1], 3),
                p95=round(values[math.ceil(.95*len(values))-1], 3), max=round(values[-1], 3))


def portal_routes(rows):
    """The queued counts are subsets of the two actual worker routes."""
    stamps = ("final_gate_ns", "final_limiter_ns", "final_token_ns")
    flags = ("final_reserved", "final_contended")
    if not any(k in row for row in rows for k in stamps+flags):
        return {}
    counts = dict(reserved=0, shared=0, queued_reserved=0, queued_shared=0)
    for row in rows:
        assert all(type(row.get(k)) is bool for k in flags)
        assert all(type(row.get(k)) is int and row[k] > 0 for k in stamps)
        route = "reserved" if row["final_reserved"] else "shared"
        counts[route] += 1
        if row["final_contended"]:
            counts["queued_"+route] += 1
    return counts


def portal_timings(rows):
    """Retain both end-to-end intervals and their nonoverlapping components."""
    if not any("settled_ns" in row for row in rows):
        return {}
    parts = ("dispatched", "awake", "worker", "catalog", "grant", "started", "computed",
             "settle_start", "settled", "response", "checked", "delivered", "ended")
    edges = list(zip(parts, parts[1:]))
    # Ordinary checks share the remaining capacity. Retain their full
    # intervals so the cost of reserving delivery slots stays visible.
    ordinary = (("entry", "entry_gate", "entry_limiter", "entry_token", "entry_worker", "submitted"),
                ("awake", "wake_gate", "wake_limiter", "wake_token", "worker"))
    if any(key+"_ns" in row for row in rows for section in ordinary for key in section[1:-1]):
        for section in ordinary:
            edges.extend(zip(section, section[1:]))
    if any("final_worker_ns" in row for row in rows):
        # Preserve response_checked as the full interval for older reports.
        delivery = ("response", "final_worker", "final_app", "final_catalog", "final_auth",
                    "final_binding", "final_tier", "final_return", "checked")
        edges.extend(zip(delivery, delivery[1:]))
    if portal_routes(rows):
        dispatch = ("response", "final_gate", "final_limiter", "final_token", "final_worker")
        edges.extend(zip(dispatch, dispatch[1:]))
    for row in rows:
        assert row["lane"] == "portal" and row["state"] == "succeeded"
        assert all(0 < row.get(a+"_ns", 0) <= row.get(b+"_ns", 0) for a, b in edges)
    # The existing feature and compute metrics already cover started to computed.
    return {a+"_"+b: metrics((r[b+"_ns"]-r[a+"_ns"])/1e6 for r in rows)
            for a,b in edges if a != "started"}


class Monitor:
    """Only coordinate launches. Never count a reservation or barrier wait as computation."""

    def __init__(self, root, gate, probe, soak, transfer):
        self.root, self.gate, self.probe = root, gate, probe
        self.soak, self.transfer = soak, transfer
        entries = json.loads((root/"registry.json").read_bytes())["owners"]
        self.roles = {entries[r]["user_id"]: r for r in SLOTS}
        assert len(self.roles) == 20
        self.steps = {}

    def mark(self, step):
        self.steps[step] = monotonic_ns()
        self.transfer(step+".ok", "1")

    def sample(self):
        if self.soak or not (self.root/"controlled").exists():
            return
        rows = [r for r in self.gate.report() if r["controlled"]]
        running = {self.roles[r["owner"]] for r in rows if r["state"] == "running"}
        waiting = {self.roles[r["owner"]] for r in rows if r["state"] == "queued"}
        done = {self.roles[r["owner"]]: r["state"] for r in rows if r["ended_ns"]}
        assert len(rows) == len(running | waiting | done.keys())
        if "four" not in self.steps:
            if running == set("cdef") and self.probe.ready() == 4:
                self.mark("four")
            return
        if "eight" not in self.steps:
            if running == set("cdefghij") and self.probe.ready() == 8:
                self.mark("eight")
            return
        if "full" not in self.steps:
            if running == set("cdefghij") and waiting == set("abklmnopqrst"):
                assert self.probe.ready() == 8
                print("PASS RF live dispatch 8 queued 12 distinct owners 20", flush=True)
                self.mark("full")
            return
        if "release" not in self.steps:
            if (self.root/"revoke-a.ok").exists() and set(done) == set("abk"):
                assert done == {"a":"revoked", "b":"cancelled", "k":"cancelled"}
                assert running == set("cdefghij") and self.probe.ready() == 8
                self.steps["release"] = monotonic_ns()
                self.probe.release()
            return
        if "partial" not in self.steps:
            g, = (r for r in rows if self.roles[r["owner"]] == "g")
            if self.probe.partial(g["key"]):
                assert g["state"] == "running"
                self.mark("partial")

    def finish(self):
        gates, results = self.gate.report(), self.probe.report()
        print("RF final", json.dumps(dict(states=Counter(r["state"] for r in gates),
              statuses=Counter(str(r["status"]) for r in gates), forests=len(results),
              checkpoints=list(self.steps))), flush=True)
        assert all(r["started_ns"] <= r["feature_ns"] < r["computed_ns"] <= r["ended_ns"]
                   for r in gates if r["state"] == "succeeded")
        assert not self.gate.active and not self.gate._followers
        assert not self.gate.queue._owners and not self.gate.queue._pending
        assert self.gate.queue._running == 0
        self.transfer("rf-evidence.json", json.dumps(dict(gates=gates, results=results, steps=self.steps),
                                                     separators=(",", ":")))


def intervals(rows):
    events = sorted([(r["start_ns"], 1) for r in rows]+[(r["end_ns"], -1) for r in rows])
    peak = n = 0
    for _, change in events:
        n += change
        assert 0 <= n <= 8
        peak = max(peak, n)
    assert n == 0
    return peak


def burst_count():
    return 1 if os.getenv("DEV9001_CHAIN_SMOKE") == "1" else 3


def verify_pool(owners, evidence, soak):
    roles = dict(zip(map(str, owners[:20]), SLOTS, strict=True))
    gates, results, steps = (evidence[k] for k in ("gates", "results", "steps"))
    dispatch = {row["key"]: row for row in gates}
    workers = {row["key"]: row for row in results}
    assert len(dispatch) == len(gates) == (40*burst_count() if soak else 80)
    assert len(workers) == len(results) == (40*burst_count() if soak else 77)
    assert set(workers) == {k for k,r in dispatch.items() if r["started_ns"] is not None}
    assert Counter((r["controlled"],roles[r["owner"]]) for r in gates) == Counter(
        (controlled, role) for role in SLOTS for controlled in ([False]*(2*burst_count()) if soak else [False,False,False,True]))
    for offset in (range(0,40*burst_count(),40) if soak else [20]):
        assert Counter((r["owner"],r["lane"]) for r in gates[offset:offset+40]) == Counter(
            (owner,lane) for owner in roles for lane in ("portal","assistant"))
    assert not any(r["controlled"] for r in gates[:60])
    first = []
    for key,r in dispatch.items():
        role = roles[r["owner"]]
        control = r["controlled"]
        assert r["lane"] in ("assistant","portal") and r["submitted_ns"] < r["ended_ns"]
        if control:
            assert r["lane"] == ("assistant" if role in "abcdef" else "portal")
        if control and role in "abk":
            assert r["started_ns"] is None and r["dispatched_ns"] is None
            assert r["submitted_ns"] <= steps["full"] < r["ended_ns"] <= steps["release"]
            if role == "a":
                assert steps["revoking"] < r["ended_ns"]
                assert r["state"] == "revoked" and r["status"] == 403 and "cancel_source" not in r
            else:
                assert r["state"] == "cancelled" and r["status"] == 409
                assert r["cancel_source"] == ("router" if role == "b" else "portal")
            continue
        job = workers[key]
        assert (job["controlled"],job["lane"]) == (control,r["lane"])
        assert r["submitted_ns"] <= r["dispatched_ns"] <= r["started_ns"]
        assert r["started_ns"] <= job["start_ns"] < job["end_ns"] <= r["ended_ns"]
        assert job["cpu_ns"] > 0 and job["worker"] and job["total_trees"] > 1
        if control and role in "cdefghij":
            assert r["started_ns"] <= steps["eight"] and job["start_ns"] > steps["release"]
            first.append(job)
        elif control:
            assert r["submitted_ns"] <= steps["full"] < steps["release"] <= r["dispatched_ns"]
        if control and role == "g":
            assert r["state"] == "cancelled" and r["status"] == 409 and r["cancel_source"] == "portal"
            assert job["cancelled"] and 0 < job["trees"] < job["total_trees"]
            assert job["end_ns"] <= steps["partial"] <= r["ended_ns"]
            print("PASS RF interrupted trees",job["trees"],"of",job["total_trees"])
        else:
            assert r["state"] == "succeeded" and r["status"] == 200 and "cancel_source" not in r
            assert not job["cancelled"] and job["trees"] == job["total_trees"]
    # Admission order belongs to PredictionQueue. A later auth recheck
    # can finish first, so compare dispatch stamps rather than ASGI starts.
    dispatched = [r for r in gates if r["dispatched_ns"] is not None]
    waits = []
    for i, row in enumerate(gates):
        ns = row["owner_wait_ns"]
        assert ns >= 0
        if ns:
            assert row["lane"] == "assistant" and not row["controlled"]
            prior = next(r for r in reversed(gates[:i]) if r["owner"] == row["owner"])
            assert prior["lane"] == "portal" and prior["ended_ns"] <= row["submitted_ns"]
            waits.append(ns/1e6)
    print("RF same owner wait", json.dumps(dict(count=len(waits), max_ms=round(max(waits,default=0),3))))
    assert all(a["submitted_ns"] <= b["submitted_ns"] and a["dispatched_ns"] <= b["dispatched_ns"]
               for a,b in zip(dispatched,dispatched[1:]))
    plain = [r for r in results if not r["controlled"]]
    peak = intervals(results)
    print("PASS RF unpaced",json.dumps(dict(peak=intervals(plain),count=len(plain),
          compute_ms=metrics((r["end_ns"]-r["start_ns"])/1e6 for r in plain),
          fifo_ms=metrics((dispatch[r["key"]]["dispatched_ns"]-dispatch[r["key"]]["submitted_ns"])/1e6 for r in plain),
          queue_ms=metrics((dispatch[r["key"]]["started_ns"]-dispatch[r["key"]]["submitted_ns"])/1e6 for r in plain))))
    for offset in (range(0,len(gates),40) if soak else (0,20)):
        for lane in ("portal","assistant"):
            subset = [r for r in gates[offset:offset+(20 if not soak and offset==0 else 40)] if r["lane"]==lane]
            stamps = ("submitted","dispatched","started","feature","computed","ended")
            if subset and "feature_ns" in subset[0]:
                times = {}
                for a,b in zip(stamps,stamps[1:]):
                    diff = [(r[b+"_ns"]-r[a+"_ns"])/1e6 for r in subset]
                    assert min(diff) >= 0
                    times[a+"_"+b] = metrics(diff)
                if lane == "portal":
                    times.update(portal_timings(subset))
                print("PASS RF phases", json.dumps(dict(lane=lane,offset=offset,count=len(subset),ms=times)))
    if not soak:
        for wave, rows in (("normal",gates[:20]), ("dual",gates[20:60])):
            traversals = [workers[r["key"]] for r in rows]
            print("PASS RF wave",json.dumps(dict(wave=wave,peak=intervals(traversals),count=len(rows),
                  compute_ms=metrics((r["end_ns"]-r["start_ns"])/1e6 for r in traversals),
                  fifo_ms=metrics((r["dispatched_ns"]-r["submitted_ns"])/1e6 for r in rows))))
        order = ("four","eight","full","revoking","release","partial")
        assert set(steps)==set(order)
        assert all(steps[a]<steps[b] for a,b in zip(order,order[1:]))
        assert len(first)==peak==len(set(r["worker"] for r in first))==8
        assert Counter(r["lane"] for r in first)=={"assistant":4,"portal":4}
        overlap = min(r["end_ns"] for r in first)-max(r["start_ns"] for r in first)
        assert overlap > 0
        print("PASS RF eight actual workers",json.dumps(dict(common_us=round(overlap/1000,3),
              min_cpu_us=round(min(r["cpu_ns"] for r in first)/1000,3),
              min_trees=min(r["trees"] for r in first),owners=20,workers=8,waiting=12)))
    else:
        assert not steps
    return dispatch


def verify_models(conn, expected, actors):
    rows = conn.execute("""
        SELECT request_id,owner_id,login_id,workspace_generation_fingerprint,workspace_session,
               turn_id,state,input_tokens,output_tokens,max_output FROM openscience_m4.model_requests
    """).fetchall()
    with closing(sqlite3.connect("file:/m4receipts/receipts.sqlite?mode=ro", uri=True)) as db:
        receipts = {UUID(key): (n, m) for key, n, m in db.execute(
            "SELECT request_id,input_tokens,output_tokens FROM receipts")}
    got, actual = set(), {}
    for key, owner, login, generation, session, turn, state, inp, out, cap in rows:
        assert actors[owner] == (login,generation) and expected[session,turn] == owner
        assert state == "actual" and inp > 0 and 0 <= out <= cap
        got.add((session,turn))
        actual[key] = (inp,out)
    assert got == set(expected) and actual == receipts and len(rows) == len(actual)
    return dict(model_turns=len(got),provider_matched=len(rows),input_tokens=sum(x for x,_ in actual.values()),
                output_tokens=sum(y for _,y in actual.values()))


def verify_settlements(conn, expected, policy):
    operations = conn.execute("""
        SELECT q.owner_user_id,q.operation_id,q.tier,q.policy_version,q.state,q.qualified,q.result_json,q.key_hash,q.outcome,
               (SELECT count(*) FROM usage_entitlements.operation_events e WHERE e.operation_id=q.operation_id
                  AND e.owner_user_id=q.owner_user_id AND e.action='settle')
        FROM usage_entitlements.operations q WHERE q.module='predict'
    """).fetchall()
    observations = conn.execute("""
        SELECT owner_user_id, request_id, phase, operation_id, http_status, outcome
        FROM usage_entitlements.request_observations WHERE module='predict'
    """).fetchall()
    attempts = conn.execute("""
        SELECT owner_user_id,kind,status,root_task_id FROM usage.attempts WHERE module='predict'
    """).fetchall()
    print("RF PG",json.dumps(dict(operations=Counter(r[4] for r in operations),
          attempts=Counter(a[1]+"/"+a[2] for a in attempts),observations=len(observations))))
    assert len(operations)==len(expected) and len(attempts)==len(observations)==2*len(expected)
    requests, tasks, seen = set(), defaultdict(list), set()
    for actor, op, tier, pv, state, qualified, result, key_hash, outcome, settled in operations:
        request, key, value = expected[actor,op]
        assert (actor,op) not in seen and (tier,pv,settled)==("member",policy["version"],1)
        seen.add((actor,op))
        assert key_hash==digest(key)
        status = 200 if value is not None else 409
        assert result["http_status"]==status
        if value is None:
            assert (state,qualified)==("released",False)
            assert outcome=="rejected" and result["payload"]=={"detail":{"code":"prediction_cancelled"}}
        else:
            assert (state,qualified)==("succeeded",True)
            results=result["payload"]["predictions"]
            from tg import PROPERTY
            assert set(results)=={PROPERTY} and math.isclose(results[PROPERTY],value,rel_tol=1e-10)
        requests.add((actor,request,"received",None,None,None))
        requests.add((actor,request,"finished",op,status,"response_finished"))
    assert len(requests)==len(observations) and requests==set(observations)
    for owner,kind,state,root in attempts:
        tasks[owner,root].append((kind,state))
    actual=Counter((owner,tuple(sorted(parts))) for (owner,_),parts in tasks.items())
    desired=Counter((owner, (("execution","completed"),("task","completed")) if value is not None
                        else (("execution","interrupted"),("task","rejected")))
                    for (owner,_),(_,_,value) in expected.items())
    assert actual==desired


def chat_turns(owners, proof):
    sessions = {}
    for owner,chat in zip(owners[:20],proof["chats"],strict=True):
        assert len(chat["turns"])==len(set(chat["turns"]))==3
        assert chat["session"] not in {session for session,_ in sessions}
        for turn in chat["turns"]:
            sessions[chat["session"],turn]=owner
    assert len(sessions) == 60
    return sessions


def audit_nine_chats(conn, owners, proof, generations):
    # No M3 tools should be requested by these sixty chat turns.
    assert set(proof) == {"chats","bursts"} and proof["bursts"] == []
    assert conn.execute("""
        SELECT (SELECT count(*) FROM openscience_m3.operations),
               (SELECT count(*) FROM openscience_m3.delegations)
    """).fetchone() == (0,0)
    logins = conn.execute("""
        SELECT owner_id,login_id FROM openscience_m2.handoffs
        WHERE environment='dev-9001' AND redeemed_at IS NOT NULL AND revoked_at IS NOT NULL
    """).fetchall()
    assert len(logins) == 20 and {owner for owner,_ in logins} == set(owners[:20])
    assert set(generations) == set(map(str,owners[:20])) and len(set(generations.values())) == 20
    actors = {owner:(login,generations[str(owner)]) for owner,login in logins}
    return verify_models(conn,chat_turns(owners,proof),actors)


def _dual_evidence(records, receipts):
    """Keep the original Tg phase and forest summaries for its three dual bursts."""
    from nine import TG
    nine_keys = {row["key"] for batch in receipts for row in batch}
    return dict(steps=records["steps"],
                gates=[r for r in records["gates"] if r["key"] not in nine_keys],
                results=[r for r in records["results"] if r["key"] not in nine_keys and r["property"] == TG])


def audit(conn, owners, proof, records, soak, *, nine_receipts=None, generations=None):
    from tg import (ASSISTANT_TG_C, MODEL, MODEL_HASH, PROPERTY, REFERENCE_HASH, SMILES, check_fixture,
                    policy, verified)
    check_fixture(conn, owners)
    reference=json.loads(verified(Path("/repo/scripts/tests/fixtures/station-rf-reference.json"),REFERENCE_HASH))
    assert reference["weights_sha256"][MODEL]==MODEL_HASH
    combined = nine_receipts is not None
    assert combined == (os.getenv("DEV9001_CHAIN_BUSINESS_NINE") == "1")
    if combined:
        from nine import _business_nine
        from nine_audit import verify_business_rf
        assert soak and _business_nine() and len(generations) == len(set(generations.values())) == 20
    gates=verify_pool(owners, _dual_evidence(records, nine_receipts) if combined else records, soak)
    dual = {}
    sessions, actors, expected, matched = {}, {}, {}, set()
    if soak:
        assert set(proof)=={"chats","bursts"} and len(proof["bursts"])==burst_count()
        names = ("dualAssistant","dualPortal") * burst_count()
        assert all(set(burst)==set(names) for burst in proof["bursts"])
        waves = [proof["bursts"][i//2][name] for i,name in enumerate(names)]
        sessions = chat_turns(owners,proof)
    else:
        names = ("normal", "dualAssistant", "dualPortal", "controlled")
        assert set(proof) == set(names)
        waves = [proof[name] for name in names]
    delegates=conn.execute("""
        SELECT o.operation_id,o.owner_id,o.login_id,o.workspace_generation,o.workspace_session,
               o.turn_id,o.call_id,o.arguments_sha256,d.response_status,d.usage_request_id,d.usage_operation_id,
               d.used_at < h.revoked_at AND h.revoked_at < d.expires_at
        FROM openscience_m3.operations o
        JOIN openscience_m2.handoffs h USING(handoff_id,environment,login_id,workspace_user_id)
        JOIN openscience_m3.delegations d USING(operation_id)
        WHERE h.owner_id=o.owner_id AND h.redeemed_at IS NOT NULL AND h.revoked_at IS NOT NULL
          AND o.environment='dev-9001' AND o.tool='predict_polymer_properties'
          AND d.audience='nexpoly-native' AND d.used_at IS NOT NULL
          AND EXISTS(SELECT FROM openscience_m3.delegations g WHERE g.operation_id=o.operation_id
                     AND g.audience='capability-gateway')
    """).fetchall()
    n=20*burst_count() if soak else 32
    assert len(delegates)==n and conn.execute("""
        SELECT (SELECT count(*) FROM openscience_m3.operations),
               (SELECT count(*) FROM openscience_m3.delegations)
    """).fetchone()==(n,n*2)
    by_turn={(r[1],r[4],r[5]):r for r in delegates}
    assert len(by_turn)==n
    arrival = list(gates)
    for wave,rows in enumerate(waves):
        control = not soak and names[wave]=="controlled"
        for index,(owner,row) in enumerate(zip(owners[:20],rows,strict=True)):
            assistant = names[wave]=="dualAssistant" or (names[wave]!="dualPortal" and index<6)
            blocked = control and index in (0,1,10)
            partial = control and index==6
            if assistant:
                session,turn=row["session"],row["turn"]
                assert session not in {s for s,_ in sessions}
                sessions[session,turn]=owner
                oid,_,login,gen,_,_,call,arguments,status,request,operation,revoked_before_expiry=by_turn[owner,session,turn]
                assert actors.setdefault(owner,(login,digest(gen)))==(login,digest(gen))
                key,identity=str(oid),"openscience-"+str(oid)
                args={"properties":[PROPERTY],"smiles":"*"+"C"*(index+2)+"*"}
                assert digest(json.dumps(args,separators=(",",":")))==arguments
                if blocked:
                    assert set(row)=={"session","turn","call"} and row["call"]==call
                    assert status==(403 if index==0 else 409)
                    if index==0:
                        assert revoked_before_expiry
                    assert operation is None and request is None
                else:
                    assert status==200 and row["call"]==call
                value=ASSISTANT_TG_C[index]
            else:
                key,identity=row["rf_id"],row["key"]
                operation,request=row["operation"],row["request"]
                if blocked:
                    assert operation is None and request is None
                value=reference["oligomer_nine"][SMILES[index%2]][PROPERTY]
            gate=gates[key]
            assert key not in matched and (gate["owner"],gate["lane"],gate["controlled"])==(
                str(owner),"assistant" if assistant else "portal",control)
            if soak:
                start = (wave//2)*40
                assert key in arrival[start:start+40]
            else:
                assert key in (arrival[:20] if wave==0 else arrival[60:] if control else arrival[20:60])
            matched.add(key)
            if blocked:
                assert not gate["started_ns"] and "tg_sha256" not in row
                continue
            if not partial:
                assert row["tg_sha256"]==digest(f"{value:.6f}")
            else:
                assert "tg_sha256" not in row
            expected[owner,UUID(str(operation))]=(UUID(str(request)),identity,None if partial else value)
            if combined:
                dual[key] = dict(owner=owner, operation=UUID(str(operation)), request=UUID(str(request)),
                                 properties=(PROPERTY,), lane=gate["lane"],
                                 smiles=args["smiles"] if assistant else SMILES[index % 2])
                if not assistant:
                    dual[key].update(portal_key=identity, tg_sha256=row["tg_sha256"])
    assert matched==set(gates) and len(expected)==(40*burst_count() if soak else 77)
    if combined:
        # Check the complete PG ledger. The Tg-only checks above split
        # timings by lane, never the observed tasks or allowance charges.
        assert {str(owner): generation for owner, (_, generation) in actors.items()} == generations
        combined_rf = verify_business_rf(conn, owners, records, nine_receipts, dual)
        settlement, metering = combined_rf["settlement"], combined_rf["metering"]
        print("RF PG", json.dumps(dict(operations={"succeeded": settlement["settled"]},
              attempts={"task/completed": metering["tasks"], "execution/completed": metering["executions"]},
              observations=settlement["observations"])))
    else:
        verify_settlements(conn,expected,policy())
    models=verify_models(conn,sessions,actors)
    report = dict(owners=20, predictions=40*burst_count() if soak else 76, released=int(not soak),
                  never_started=0 if soak else 3, **models)
    return (report, combined_rf) if combined else report
