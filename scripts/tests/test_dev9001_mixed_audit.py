"""Offline regressions for the combined RF ledger. No Docker or model files."""
from pathlib import Path

import pytest


@pytest.fixture
def audit(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "ci/dev9001_chain"))
    import mixed_audit
    return mixed_audit


def evidence(soak=False):
    gates, results = [], []
    roles = "abcdefghijklmnopqrst"
    steps = {} if soak else dict(four=220, eight=245, full=265, revoking=280, release=300, partial=330)
    for wave in range(6 if soak else 2):
        control = not soak and wave == 1
        for i, role in enumerate("cdefghijabklmnopqrst" if control else roles):
            assistant = (wave % 2 == 0) if soak else role <= "f"
            lane = "assistant" if assistant else "portal"
            key = f"{wave}-{role}"
            blocked = control and role in "abk"
            partial = control and role == "g"
            submitted = 201 + i*3 if control else 200*wave + 8*i
            launched = submitted if not control or i < 8 else 340 + i*7
            start = 310+i if control and i < 8 else launched+1
            gate = dict(key=key, owner=role, lane=lane, controlled=control, owner_wait_ns=0,
                        submitted_ns=submitted, dispatched_ns=None if blocked else launched,
                        started_ns=None if blocked else launched, ended_ns=290 if blocked else start+20,
                        state="succeeded", status=200)
            gates.append(gate)
            if blocked and role == "a":
                gate.update(state="revoked",status=403)
            elif blocked or partial:
                gate.update(state="cancelled",status=409,cancel_source="router" if role == "b" else "portal")
            if not blocked:
                results.append(dict(key=key, worker=str(i%8), controlled=control, lane=lane, start_ns=start,
                                    end_ns=start+13 if control and i < 8 else start+4, cpu_ns=2,
                                    trees=400 if partial else 500, total_trees=500, cancelled=partial))
    if not soak:
        dual_gates, dual_results = [], []
        for i, role in enumerate(roles*2):
            lane = "portal" if i<20 else "assistant"
            start = 160 + i
            key = f"dual-{i}"
            dual_gates.append(dict(gates[i%20],key=key,owner=role,lane=lane,submitted_ns=start,
                                   dispatched_ns=start,started_ns=start,ended_ns=start+4))
            dual_results.append(dict(results[i%20],key=key,lane=lane,start_ns=start+1,end_ns=start+3))
        gates[20:20] = dual_gates
        results[20:20] = dual_results
    return dict(gates=gates,results=results,steps=steps)


@pytest.mark.parametrize("soak", [False, True])
def test_valid_ledgers(audit,soak):
    report = audit.verify_pool(audit.SLOTS,evidence(soak),soak)
    assert len(report) == (120 if soak else 80)


@pytest.mark.parametrize("table,key,change", [
    ("gates","dual-2",dict(lane="assistant")),
    ("gates","dual-3",dict(owner_wait_ns=3)),
    ("gates","1-a",dict(ended_ns=279)),             # failed before the revocation
    ("gates","1-b",dict(cancel_source="portal")),
    ("gates","1-k",dict(dispatched_ns=275)),       # metering must never begin
    ("gates","1-m",dict(dispatched_ns=310)),       # overtook L
    ("results","1-c",dict(end_ns=312)),            # eight admitted, only seven overlap
    ("results","1-d",dict(worker="0")),            # observed same worker twice
    ("results","1-f",dict(cpu_ns=0)),
    ("results","1-g",dict(trees=500)),            # finished then discarded
    ("results","0-c",dict(trees=499)),
    ("results","0-h",dict(lane="assistant")),
])
def test_inconsistent_pool_evidence_is_rejected(audit,table,key,change):
    records = evidence()
    next(row for row in records[table] if row["key"]==key).update(change)
    with pytest.raises(AssertionError):
        audit.verify_pool(audit.SLOTS,records,False)


def test_portal_timing_covers_wake_commit_delivery_and_drain(audit):
    seq = "dispatched awake worker catalog grant started computed settle_start settled response checked delivered ended"
    row = {stage+"_ns": (i+1)*1000000 for i, stage in enumerate(seq.split())}
    row.update(lane="portal", state="succeeded")
    assert audit.portal_timings([{"lane": "assistant"}]) == {}
    data = audit.portal_timings([row, {**row, "ended_ns": 15000000}])
    assert data["settle_start_settled"] == dict(n=2,p50=1,p95=1,max=1)
    assert data["response_checked"]["p95"] == 1
    assert data["delivered_ended"]["p95"] == 3
    assert len(data) == 11
    with pytest.raises(AssertionError):
        audit.portal_timings([row, {**row, "checked_ns": row["settled_ns"]}])


def test_delivery_timings_must_be_complete_and_inside_response_window(audit):
    seq = ("dispatched awake worker catalog grant started computed settle_start settled response "
           "final_worker final_app final_catalog final_auth final_binding final_tier final_return "
           "checked delivered ended")
    row = {stage+"_ns": (i+1)*1000000 for i, stage in enumerate(seq.split())}
    row.update(lane="portal", state="succeeded")
    data = audit.portal_timings([row])
    assert data["response_checked"]["p95"] == 8
    assert len(data) == 19
    assert all(d["p95"] == 1 for k, d in data.items() if "final" in k)
    for key in tuple(row):
        if key.startswith("final_"):
            with pytest.raises(AssertionError):
                audit.portal_timings([row, {k: v for k, v in row.items() if k != key}])
    with pytest.raises(AssertionError):
        audit.portal_timings([{**row, "final_worker_ns": row["settled_ns"]}])


def test_ordinary_portal_dispatch_spans_cover_distinct_grants(audit):
    seq = ("entry entry_gate entry_limiter entry_token entry_worker submitted dispatched awake "
           "wake_gate wake_limiter wake_token worker catalog grant started computed "
           "settle_start settled response checked delivered ended")
    row = {stage+"_ns": (i+1)*1000000 for i, stage in enumerate(seq.split())}
    row.update(lane="portal", state="succeeded")
    times = audit.portal_timings([row])
    assert times["awake_worker"]["p95"] == 4
    for name in ("entry_entry_gate", "entry_gate_entry_limiter", "entry_limiter_entry_token",
                 "entry_token_entry_worker", "entry_worker_submitted", "awake_wake_gate",
                 "wake_gate_wake_limiter", "wake_limiter_wake_token", "wake_token_worker"):
        assert times[name] == dict(n=1, p50=1, p95=1, max=1)
    for change in (dict(entry_token_ns=row["awake_ns"]), dict(wake_limiter_ns=row["entry_ns"])):
        with pytest.raises(AssertionError):
            audit.portal_timings([{**row, **change}])
    with pytest.raises(AssertionError):
        audit.portal_timings([row, {k: v for k, v in row.items() if k != "entry_worker_ns"}])


def test_dispatch_breakdown_preserves_totals_and_requires_complete_routes(audit):
    seq = ("dispatched awake worker catalog grant started computed settle_start settled response "
           "final_gate final_limiter final_token final_worker final_app final_catalog final_auth "
           "final_binding final_tier final_return checked delivered ended")
    row = {stage+"_ns": (i+1)*1000000 for i, stage in enumerate(seq.split())}
    row.update(lane="portal", state="succeeded", final_reserved=True, final_contended=False)
    rows = [row, dict(row, final_contended=True), dict(row, final_reserved=False, final_contended=True)]
    data = audit.portal_timings(rows)
    assert data["response_checked"]["p95"] == 11
    assert data["response_final_worker"]["p95"] == 4
    for key in ("response_final_gate", "final_gate_final_limiter", "final_limiter_final_token",
                "final_token_final_worker"):
        assert data[key] == dict(n=3, p50=1, p95=1, max=1)
    assert audit.portal_routes(rows) == dict(reserved=2, shared=1, queued_reserved=1, queued_shared=1)
    for key in ("final_gate_ns", "final_limiter_ns", "final_token_ns", "final_reserved", "final_contended"):
        with pytest.raises(AssertionError):
            audit.portal_timings([row, {k: v for k, v in row.items() if k != key}])
    for change in (dict(final_gate_ns=row["settled_ns"]), dict(final_reserved=1),
                   dict(final_token_ns=row["final_app_ns"])):
        with pytest.raises(AssertionError):
            audit.portal_timings([{**row, **change}])
