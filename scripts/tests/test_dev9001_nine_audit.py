"""Portal waves against a synthetic ledger only, including cross-owner and replay failures."""
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest


class Ledger:
    def __init__(self):
        self.tables = {name: [] for name in ("usage_entitlements.operations",
                       "usage_entitlements.request_observations", "usage.attempts", "usage.events")}
        self.usage = {}

    def execute(self, sql):
        assert sql.strip().startswith("SELECT ")
        table, = [name for name in self.tables if "FROM " + name in sql]
        return SimpleNamespace(fetchall=lambda: list(map(tuple, self.tables[table])))


@pytest.fixture
def run(monkeypatch, request):
    return _run(monkeypatch, getattr(request, "param", 9))


@pytest.fixture
def diagnostic(monkeypatch, request):
    return _run(monkeypatch, 7, joint_round=getattr(request, "param", 2))


def _run(monkeypatch, waves, *, joint_round=None, business=False):
    root = Path(__file__).resolve().parents[2]
    monkeypatch.syspath_prepend(str(root / "backend"))
    monkeypatch.syspath_prepend(str(root / "scripts/ci/dev9001_chain"))
    monkeypatch.setenv("DEV9001_DISPOSABLE_CI", "1")
    monkeypatch.setenv("DEV9001_CHAIN_NINE", "1")
    if joint_round:
        monkeypatch.setenv("DEV9001_CHAIN_JOINT", str(joint_round))
    if business:
        for flag in ("BUSINESS_NINE", "BUSINESS", "MIXED", "SOAK", "ASSISTANT"):
            monkeypatch.setenv("DEV9001_CHAIN_" + flag, "1")
    import nine_audit as audit
    import nine
    from app.services.entitlement_service import request_fingerprint

    conn = Ledger()
    calls = 3*waves if business else waves + int(joint_round is not None)
    tools = {}
    policy = json.loads((root / "config/examples/entitlements-example-v1.json").read_bytes())
    owners = [uuid4() for _ in range(21)]
    monkeypatch.setattr(audit, "check_fixture", lambda c, actors: c is conn and actors == owners)
    monkeypatch.setattr(audit, "policy", lambda: policy)
    monkeypatch.setattr(audit.entitlements, "summary",
                        lambda c, owner_user_id, policy_version: c.usage[owner_user_id])
    for index, owner in enumerate(owners):
        used = calls if index < 20 else 0
        pool = dict(pool_id="chemistry_small", limit=10, success_used=used, remaining=10-used,
                    reserved=0, unknown=0, active_across_periods=0, admission_blocked_by_period=False)
        conn.usage[owner] = dict(enabled=True, tier="member", pools=[pool])
    evidence = {"gates": [], "results": []}
    receipts = [[] for _ in range(waves)]
    specs = {n: audit.normalize_spec(policy, "predict", {"property_count": n})["spec_id"] for n in (1, 9)}
    for i in range(20 * calls):
        wave, index = divmod(i, 20)
        owner = owners[index]
        key, op, req = str(uuid4()), uuid4(), uuid4()
        if business:
            wave, part = divmod(wave, 3)
            lane = "assistant" if part == 2 else "portal"
        else:
            lane = "assistant" if wave == waves else "portal"
        if lane == "assistant":
            smiles, props = "*" + "C"*(index+2) + "*", [nine.TG]
        elif business:
            if part == 1:
                smiles, props = nine.SMILES[index % 2], [nine.TG]
            else:
                smiles, props = nine.SMILES[(index+wave+3) % 5], list(nine.PROPERTIES)
        elif joint_round:
            rotation = 3*(joint_round-1) + min(wave, 2)
            smiles, props = nine.SMILES[(index+rotation) % 5], list(nine.PROPERTIES)
        else:
            smiles = nine.SMILES[(index+wave) % 5]
            props = [nine.TG] if wave < waves//3 else list(nine.PROPERTIES)
        values = {k: nine._target(smiles)[k] for k in props}
        usage_key = "openscience-" + key if lane == "assistant" else key
        if lane == "assistant" or (business and part == 1):
            tools[key] = dict(owner=owner, operation=op, request=req, lane=lane, smiles=smiles, properties=props)
            if lane == "portal":
                usage_key = tools[key]["portal_key"] = "tg-" + str(uuid4())
                tools[key]["tg_sha256"] = sha256(f"{values[nine.TG]:.6f}".encode()).hexdigest()
        else:
            receipts[wave].append(dict(key=key, operation=str(op), request=str(req), smiles=smiles,
                                       properties=props, predictions=values, elapsed_ms=35.1))
        spec = dict(property_count=len(props))
        spec_id = specs[len(props)]
        record = dict(http_status=200, payload=dict(predictions=values.copy(), query_time_ms=23.4))
        conn.tables["usage_entitlements.operations"].append([
            owner, op, "predict", "chemistry_small", "member", policy["version"],
            sha256(usage_key.encode()).hexdigest(), request_fingerprint(dict(smiles=smiles, properties=props)),
            spec_id, spec, "succeeded", "service_completed", True, record, 4,
            ["reserve", "begin_dispatch", "claim_running", "settle"]])
        conn.tables["usage_entitlements.request_observations"].extend([
            [owner, req, "received", None, None, None], [owner, req, "finished", op, 200, "response_finished"]])
        start = 10**15 + (i//4)*40_000_000 + i
        evidence["gates"].append(dict(key=key, owner=str(owner), lane=lane, state="succeeded",
                                      status=200, controlled=False, submitted_ns=start, dispatched_ns=start+1_000_000,
                                      started_ns=start+2_000_000, feature_ns=start+3_000_000,
                                      computed_ns=start+25_000_000, ended_ns=start+30_000_000))
        if joint_round and wave < waves:
            gate = evidence["gates"][-1]
            gate["released_ns"] = gate["ended_ns"] + 1
            if wave >= 4:
                gate.update(previous_key=receipts[wave-1][index]["key"], release_wait_ns=5_000)
        root_task = "request:" + str(uuid4())
        for j, prop in enumerate([None, *props]):
            task = "execution:" + str(uuid4()) if j else root_task
            stamp = start + 4_000_000 + 2_000_000*j
            row = dict(key=key, task_id=task, root_task_id=root_task, lane=lane, controlled=False,
                       property=prop, worker=f"{i%8:024x}", start_ns=stamp, end_ns=stamp+1_000_000, cpu_ns=950000)
            if j:
                row.update(execution_ms=1, trees=500, total_trees=500, cancelled=False)
            else:
                row.update(smiles_sha256=sha256(smiles.encode()).hexdigest())
            evidence["results"].append(row)
            identity = [owner, task, "1", "execution" if j else "task", root_task, root_task if j else None, "runtime"]
            final = [*identity, "completed", row.get("execution_ms")]
            conn.tables["usage.attempts"].append([*final, 2])
            conn.tables["usage.events"].extend([[*identity, "running", None], final])
    def verify(**opts):
        if business:
            return audit.verify_business_rf(conn, owners, evidence, receipts, tools)
        if joint_round is None:
            return audit.verify_nine(conn, owners, evidence, receipts, **opts)
        return audit.verify_joint_rf(conn, owners, evidence, receipts, opts.pop("round_number", joint_round),
                                     opts.pop("extra", True), tools, **opts)

    return SimpleNamespace(verify=verify,
                           db=conn, owners=owners, evidence=evidence, receipts=receipts, tools=tools)


def test_business_nine_reconciles_both_tg_lanes_on_one_ledger(monkeypatch):
    run = _run(monkeypatch, 3, business=True)
    import mixed_audit
    report = run.verify()
    assert report["settlement"] == dict(operations=180, observations=360, reservations=180,
                                         settled=180, released=0)
    assert report["metering"] == dict(tasks=180, executions=660, usage_events=1680)
    assert report["pool"]["features"] == 180 and report["pool"]["forests"] == 660
    assert report["quota"]["charged"] == 180 and report["quota"]["per_owner_remaining"] == 1
    assert [w["properties"] for w in report["waves"]] == [9]*3
    dual = mixed_audit._dual_evidence(dict(run.evidence, steps={}), run.receipts)
    for gate in dual["gates"]:
        gate["owner_wait_ns"] = 0
    assert set(mixed_audit.verify_pool(run.owners, dual, True)) == set(run.tools)


@pytest.mark.parametrize("bad", ["key", "value", "order", "task", "owner", "missing", "smoke"])
def test_business_nine_rejects_mismatched_ledgers(monkeypatch, bad):
    run = _run(monkeypatch, 3, business=True)
    first = next(iter(run.tools.values()))
    if bad == "key":
        first["portal_key"] = "tg-" + run.receipts[0][0]["key"]
    elif bad == "value":
        first["tg_sha256"] = "0"*64
    elif bad == "order":
        gates = run.evidence["gates"]
        gates[0], gates[20] = gates[20], gates[0]
    elif bad == "task":
        run.db.tables["usage.attempts"].pop()
    elif bad == "owner":
        first["owner"] = run.owners[1]
    elif bad == "missing":
        run.tools.popitem()
    elif bad == "smoke":
        monkeypatch.setenv("DEV9001_CHAIN_SMOKE", "1")
    with pytest.raises(RuntimeError):
        run.verify()


@pytest.mark.parametrize("diagnostic", [2, 3], indirect=True)
def test_continuous_diagnostic_owners_advance_independently(diagnostic):
    gates = diagnostic.evidence["gates"]
    for wave in (4, 5, 6):
        # The last owner is still computing when owner A starts its next request.
        previous = gates[20*wave-1]
        previous["computed_ns"] = gates[20*wave]["submitted_ns"] + 1
        previous["released_ns"] = previous["ended_ns"] = gates[20*wave+19]["submitted_ns"]
    report = diagnostic.verify(continuous=True)
    assert report["metering"] == dict(tasks=160, executions=1280, usage_events=2880)
    assert report["quota"]["charged"] == report["settlement"]["settled"] == 160
    assert report["quota"]["per_owner_remaining"] == 2
    assert [r["properties"] for r in report["waves"]] == [9]*7
    assert [r["release_wait_ms"]["p95"] for r in report["waves"][4:]] == [.005]*3
    assert len(json.dumps(diagnostic.evidence).encode()) < 1024*1024
    assert len(json.dumps(diagnostic.receipts).encode()) < 256*1024


def test_continuous_plan_is_never_accepted_as_a_single_supplement(diagnostic):
    with pytest.raises(RuntimeError, match="wave count"):
        diagnostic.verify()
    for options in (dict(extra=False), dict(round_number=1), dict(continuous=1)):
        with pytest.raises(RuntimeError, match="Invalid continuous"):
            diagnostic.verify(**{"continuous": True, **options})
    diagnostic.receipts.pop()
    with pytest.raises(RuntimeError, match="wave count"):
        diagnostic.verify(continuous=True)


@pytest.mark.parametrize("wave", [4, 5, 6])
def test_continuous_rejects_next_request_before_owner_ticket_released(diagnostic, wave):
    gates = diagnostic.evidence["gates"]
    i = wave*20+7
    gates[i-20]["ended_ns"] = gates[i]["submitted_ns"]+1
    with pytest.raises(RuntimeError, match="continuous owner order"):
        diagnostic.verify(continuous=True)


@pytest.mark.parametrize("bad", ["owner", "missing", "early", "late", "clock"])
def test_continuous_checks_predecessor_and_actual_release(diagnostic, bad):
    gates = diagnostic.evidence["gates"]
    prior, following = gates[60], gates[80]
    if bad == "owner":
        following["previous_key"] = gates[61]["key"]
    elif bad == "missing":
        del prior["released_ns"]
    elif bad == "clock":
        following["release_wait_ns"] = -1
    elif bad == "early":
        prior["released_ns"] = prior["ended_ns"] - 1
    else:
        prior["released_ns"] = following["submitted_ns"] + 1
    with pytest.raises(RuntimeError, match="continuous release"):
        diagnostic.verify(continuous=True)


def test_continuous_rejects_swapping_identical_inputs_and_preserves_initial_barrier(diagnostic):
    batches = diagnostic.receipts
    batches[4][3], batches[5][3] = batches[5][3], batches[4][3]
    with pytest.raises(RuntimeError, match="continuous release"):
        diagnostic.verify(continuous=True)
    batches[4][3], batches[5][3] = batches[5][3], batches[4][3]
    gates = diagnostic.evidence["gates"]
    gates[59]["computed_ns"] = gates[59]["ended_ns"] = gates[60]["submitted_ns"] + 1
    with pytest.raises(RuntimeError, match="wave order"):
        diagnostic.verify(continuous=True)


def test_nine_waves_associate_every_task_and_only_publish_aggregates(run):
    report = run.verify()
    assert report["metering"] == dict(tasks=180, executions=1140, usage_events=2640)
    assert report["settlement"] == dict(operations=180, observations=360, reservations=180, settled=180, released=0)
    assert report["quota"]["charged"] == 180 and report["quota"]["per_owner_remaining"] == 1
    assert [wave["wave"] for wave in report["waves"]] == list(range(1, 10))
    assert [wave["properties"] for wave in report["waves"]] == [1]*3 + [9]*6
    assert len(json.dumps(run.evidence).encode()) < 1024*1024
    assert len(json.dumps(run.receipts).encode()) < 256*1024
    assert all(wave["queue_wait_ms"]["p95"] == 1.0 and wave["dispatch_peak"] == 4 for wave in report["waves"])
    assert report["pool"]["peak"] == 4 and report["pool"]["workers"] == 8
    output = json.dumps(report)
    assert all(str(owner) not in output for owner in run.owners)
    assert all(row[field] not in output for wave in run.receipts for row in wave
               for field in ("key", "operation", "request", "smiles"))
    assert "request:" not in output and "execution:" not in output


@pytest.mark.parametrize("run", [3], indirect=True)
def test_small_regression_never_passes_for_the_formal_plan(run):
    with pytest.raises(RuntimeError, match="wave count"):
        run.verify()
    report = run.verify(waves=3)
    assert [wave["properties"] for wave in report["waves"]] == [1, 9, 9]
    assert report["metering"] == dict(tasks=60, executions=380, usage_events=880)
    assert report["quota"]["charged"] == 60 and report["quota"]["per_owner_remaining"] == 7


def test_global_wave_rotation_and_quota_must_be_preserved(run):
    run.db.usage[run.owners[0]]["pools"][0]["remaining"] = 7
    with pytest.raises(RuntimeError, match="quota"):
        run.verify(waves=9)
    run.db.usage[run.owners[0]]["pools"][0]["remaining"] = 1
    run.receipts[8][0], run.receipts[3][0] = run.receipts[3][0], run.receipts[8][0]
    # Waves 4 and 9 use the same input. A swapped receipt must still be caught by time order.
    with pytest.raises(RuntimeError, match="wave order"):
        run.verify()


@pytest.mark.parametrize("table,column,value", [
    ("usage_entitlements.operations", 7, "wrong fingerprint"),
    ("usage_entitlements.operations", 9, {"property_count": 9}),
    ("usage_entitlements.operations", 15, ["reserve", "begin_dispatch", "settle", "settle"]),
    ("usage_entitlements.request_observations", 1, uuid4()),
    ("usage.attempts", 0, uuid4()),
    ("usage.events", 5, "other root"),
])
def test_ledger_drift_fails(run, table, column, value):
    run.db.tables[table][0][column] = value
    with pytest.raises(RuntimeError):
        run.verify()


def test_ledger_must_match_probe_elapsed_and_inactive_owner(run):
    run.db.tables["usage.attempts"][1][8] += 1
    with pytest.raises(RuntimeError, match="duration"):
        run.verify()
    run.db.tables["usage.attempts"][1][8] -= 1
    run.db.usage[run.owners[-1]]["pools"][0]["reserved"] = 1
    with pytest.raises(RuntimeError, match="quota"):
        run.verify()


def test_gate_and_browser_must_match(run):
    run.evidence["gates"][0]["owner"] = str(run.owners[-1])
    with pytest.raises(RuntimeError, match="identity"):
        run.verify()
    run.receipts[0][0], run.receipts[0][1] = run.receipts[0][1], run.receipts[0][0]
    with pytest.raises(RuntimeError, match="request"):
        run.verify()


def test_split_dispatch_allows_twenty_in_flight_with_eight_numeric_workers(run):
    gates = run.evidence["gates"]
    # Admit all 20 before execution. Allow eight distinct workers to start
    # immediately, while the other requests wait for a numeric permit.
    for i, gate in enumerate(gates[:20]):
        for field in ("submitted_ns", "dispatched_ns", "started_ns"):
            gate[field] = gates[0][field] + i
    for i in range(4, 8):
        gates[i]["feature_ns"] -= 40_000_000
        for row in run.evidence["results"][2*i:2*i+2]:
            row["start_ns"] -= 40_000_000
            row["end_ns"] -= 40_000_000
    wave = run.verify()["waves"][0]
    assert wave["dispatch_peak"] == 20 and wave["worker_peak"] == 8


def test_reject_twenty_one_dispatched_requests(run):
    gates = run.evidence["gates"]
    for gate in gates[:20]:
        gate["computed_ns"] = gates[20]["computed_ns"]
        gate["ended_ns"] = gates[20]["ended_ns"]
    with pytest.raises(RuntimeError, match="dispatch exceeded"):
        run.verify()


def test_reject_ninth_numeric_worker(run):
    run.evidence["results"][0]["worker"] = "f" * 24
    with pytest.raises(RuntimeError, match="unexpected RF workers"):
        run.verify()


def test_rf_admission_breakdown_is_per_wave_and_fails_on_out_of_order_wake(run):
    for g in run.evidence["gates"]:
        g.update(entry_ns=g["submitted_ns"]-750_000, awake_ns=g["dispatched_ns"]+250_000,
                 start_auth_ms=.4, slot_wait_ms=.1, renewals=0)
    run.evidence["gates"][0]["renewals"] = 1
    waves = run.verify()["waves"]
    assert [w["start_renewals"] for w in waves] == [1] + [0]*(len(waves)-1)
    for wave in waves:
        assert wave["entry_ms"]["p95"] == wave["dispatch_check_ms"]["p95"] == .75
        assert wave["wake_ms"]["p95"] == .25
        assert wave["start_auth_ms"]["p95"] == .4
        assert wave["first_permit_wait_ms"]["p95"] == .1
    run.evidence["gates"][0]["awake_ns"] += 5_000_000
    with pytest.raises(RuntimeError, match="admission timing"):
        run.verify()


def test_delivery_components_stay_with_their_actual_owner(run):
    for i, g in enumerate(run.evidence["gates"]):
        g.update(entry_ns=g["submitted_ns"]-500_000, awake_ns=g["dispatched_ns"]+50_000,
                 start_auth_ms=.2, slot_wait_ms=.05, renewals=0,
                 worker_ns=g["dispatched_ns"]+60_000, catalog_ns=g["dispatched_ns"]+80_000,
                 grant_ns=g["dispatched_ns"]+90_000, final_reserved=i%2 == 0, final_contended=i%5 == 0)
        stamps = ("settle_start", "settled", "response", "final_gate", "final_limiter", "final_token",
                  "final_worker", "final_app", "final_catalog", "final_auth", "final_binding",
                  "final_tier", "final_return", "checked", "delivered")
        for j, stamp in enumerate(stamps):
            g[stamp+"_ns"] = g["computed_ns"] + (j+1)*(i+1)*1000
    first = run.verify()["waves"][0]
    samples = first["delivery_samples"]
    assert first["final_routes"] == dict(reserved=10, shared=10, queued_reserved=2, queued_shared=2)
    assert samples[5]["queued"] and not samples[5]["reserved"]
    assert samples[18]["index"] == 18 and samples[18]["response_final_worker"] == .076
    assert samples[18]["response_checked"] == first["portal_ms"]["response_checked"]["p95"]
    assert not any(set(s) & {"owner", "key", "login"} for s in samples)


def test_prepare_timings_cover_full_interval_and_reject_missing_or_reordered_stamps(run):
    first = run.evidence["gates"][:20]
    for g in first:
        g["prepare"] = {name+"_ns": g["started_ns"] + i*100_000 for i,name in enumerate(
            ("observed", "tier", "metered", "request", "running", "native"), 1)}
    report = run.verify()["waves"]
    assert not any("prepare_ms" in w for w in report[1:])
    assert {k: v["p95"] for k,v in report[0]["prepare_ms"].items()} == dict(
        observed=.1, tier=.1, metered=.1, request=.1, reserve=.1, worker=.1, native=.4)
    first[9]["prepare"]["request_ns"] = first[9]["feature_ns"]
    with pytest.raises(RuntimeError, match="pre-compute timing"):
        run.verify()
    del first[9]["prepare"]
    with pytest.raises(RuntimeError, match="pre-compute timing"):
        run.verify()
