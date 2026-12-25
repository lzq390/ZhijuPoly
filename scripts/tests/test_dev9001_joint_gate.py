"""Independent performance gate after successful browser and PostgreSQL checks."""
import json
from pathlib import Path

import pytest


def log(extra=True, *, slow=False, extra_hits=19, missing=False):
    phases = ["first", "return", "instant"] + (["extra"] if extra else [])
    count = len(phases)
    total = count*20
    lc = ["M4 provider interrupted before EOS 0", "RF shared API outstanding blocking calls 0",
          "PG shutdown runner=0 database=0 files=0"]

    def put(prefix, **values):
        lc.append(prefix + " " + json.dumps(values))

    time = dict(observed=20, p95=2000, max=3000)
    for _ in range(2):
        put("PG/API/RF cgroup", oom_kill=0)
    for name,size in [("app",24), ("auth",8), ("service",8)]:
        put("PASS PG pool "+name, pool_max=size, requests_errors=0, requests_waiting=0)
    put("Joint verified", round=2, contexts=total, read_ms=time, revoke_to_verified_ms=100)
    put("20 PASS joint logins and independent handoffs", logins=total+1, tickets=total, exchanges=total, shared=0)
    for name in ["history", *phases]:
        put("Joint model", phase=name, verified=20, foreign404=20, first_ms=time, complete_ms=time)
    for i, name in enumerate(phases):
        put("20 login ms", loginCommonOverlap=200, prepared=dict(n=20, p95=10000 if i else 30000))
        put("Joint entry", phase=name, ready_ms=time, old_body_ms=time, login_to_button_ms=time)
        put("Nine wave", wave=min(i+4,6), values=180, verified=20, peak_browser_inflight=20,
            http_ms=dict(p95=8001 if slow and name == "instant" else 8000))
        hits = {"instant":0, "extra":extra_hits}.get(name,20)
        samples = [dict(index=j, own_portal=j<hits, models=1) for j in range(20)]
        if missing and i == 0:
            samples.pop()
        put("Joint overlap", phase=name, samples=samples, joint_hits=hits, overlap_passed=hits >= 19,
            model_owners=20, portal_peak=20)
    put("PASS Nine", pool=dict(peak=8), quota=dict(charged=total+20), settlement=dict(settled=total+20),
        metering=dict(tasks=total+20, executions=20+180*count))
    put("PASS Assistant", handoffs=total, delegated_predictions=20, foreground_streams=total+20, model_turns=total+20)
    return [*lc, "PASS removed the test mounts, containers, private files and temporary databases"]


@pytest.mark.parametrize("settings,errors", [({}, []), ({"extra":False}, ["instant overlap"]),
                         ({"slow":True}, ["instant prediction"]), ({"missing":True}, ["first evidence"]),
                         ({"extra_hits":18}, ["extra overlap"])])
def test_joint_gate(monkeypatch, settings, errors):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]/"scripts/ci/dev9001_chain"))
    from joint_gate import evaluate

    result = evaluate(log(**settings),2)
    assert result["errors"] == errors and result["raw_instant_hits"] == 0


def nine_log(number=2, *, extra_hits=19, revoke=100):
    """All four portal waves, including a raw instant miss and fresh supplement."""
    lines = [
        "M4 provider interrupted before EOS 0", "RF shared API outstanding blocking calls 0",
        "PASS PG 81 member logins, 80 distinct exchanges, 76 live after revoking A",
        "PASS same workspace generations and credentials through all live assistant turns",
        "PASS PG connections sampled_peak 44 max_connections 160 reserved 3",
        "M4 provider prefill 320 public prefix hits 120 max batch 2",
    ]

    def put(name, **fields):
        lines.append(name+" "+json.dumps(fields))

    def dist(t):
        return dict(observed=20, p50=t, p95=t, p99=t, max=t)

    def metric(t):
        return dict(n=20, p50=t, p95=t, max=t)

    for _ in range(2):
        put("PG/API/RF cgroup", oom_kill=0)
    for name, size in (("app", 24), ("auth", 8), ("service", 8)):
        put("PASS PG pool "+name, pool_max=size, requests_errors=0, requests_waiting=0)
    put("Joint verified", round=number, contexts=80, read_ms=dist(500), revoke_to_verified_ms=revoke)
    put("20 PASS joint logins and independent handoffs", logins=81, tickets=80, exchanges=80, shared=0)
    phases = ["first", "return", "instant", "extra"]
    for name in ["history", *phases]:
        put("Joint model", phase=name, verified=20, foreign404=20, first_ms=dist(4000),
            complete_ms=dist(6000), headers_ms=dist(3000))
    waves = []
    for i, name in enumerate(phases):
        put("20 login ms", loginCommonOverlap=100, logins=metric(300), tickets=metric(200),
            exchanges=metric(500), prepared=metric(10000 if i else 30000))
        lines[-1] += " failures []"
        entry = dict(authorized_ms=50, shown_ms=100, snapshot_ms=90, list_ms=125, input_ms=250, ready_ms=250)
        if name == "return":
            entry["old_body_ms"] = 450
        if name in ("instant", "extra"):
            entry.update(login_to_button_ms=7000, button_to_click_ms=50, login_to_ready_ms=7300)
        put("Joint entry", phase=name, samples=[dict(index=j, **entry) for j in range(20)],
            **{k: dist(v) for k, v in entry.items()})
        ordinal = min(i+1, 3)
        samples = [dict(index=j, http_ms=8000, query_ms=700) for j in range(20)]
        put("Nine wave", round=number, wave_in_round=ordinal, wave=3*(number-1)+ordinal, properties=9, values=180,
            planned=20, verified=20, peak_browser_inflight=20, target_ms=8000, over_target_or_failed=0,
            http_ms=dist(8000), query_ms=dist(700), samples=samples)
        waves.append(dict(wave=i+1, properties=9, browser_ms=metric(8000), query_ms=metric(700), worker_peak=6,
                          pool=dict(requests=20, features=20, forests=180, workers=8, peak=6)))
        hits = {"instant": 0, "extra": extra_hits}.get(name, 20)
        samples = [dict(index=j, own_portal=j<hits, joint=j<hits, own_joint=False, own_models=0,
                        portals=20 if j<hits else 0, models=1, model_owners=1,
                        from_send_ms=200 if j<hits else 8200, until_end_ms=7700 if j<hits else -300)
                   for j in range(20)]
        put("Joint overlap", phase=name, clicks=20, model_requests=40 if i == 0 else 20,
            model_peak=2, model_owner_peak=2, model_owners=20, portal_peak=20, own_portal_hits=hits,
            min_models_at_click=1, max_models_at_click=1, leading=10 if name == "extra" else 0,
            model_hits=20, own_model_hits=0, own_joint_hits=0, joint_hits=hits,
            overlap_passed=hits>=19, samples=samples)
    units = {f"property{i}": "%" for i in range(8)}
    units["Glass transition temperature"] = "°C"
    per_property = {k: dict(n=100 if v == "°C" else 80) for k, v in units.items()}
    put("PASS Nine", units=units, waves=waves, metering=dict(tasks=100, executions=740, usage_events=1680),
        settlement=dict(settled=100, reservations=100, released=0, observations=200, operations=100),
        quota=dict(charged=100, held=0, unbound_charged=0, per_owner_limit=10, per_owner_remaining=5),
        pool=dict(requests=100, features=100, forests=740, peak=8, workers=8, per_property_ms=per_property))
    put("PASS Assistant", handoffs=80, delegated_predictions=20, foreground_streams=100,
        model_turns=100, provider_matched=320)
    put("RF final", states={"succeeded": 100}, statuses={"200": 100}, forests=840, checkpoints=[])
    return lines+["PG shutdown runner=0 database=0 files=0",
                  "PASS PG container exited cleanly with reconciled ticket counts",
                  "PASS initial residents released, guards stopped, mounts detached",
                  "PASS removed the test mounts, containers, private files and temporary databases"]


def test_all_nine_order_and_independent_runs(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]/"scripts/ci/dev9001_chain"))
    from joint_gate import evaluate_runs

    logs = [nine_log(), nine_log(3), nine_log(revoke=30000)]
    results = evaluate_runs(logs, all_nine=True)
    assert [r["round"] for r in results] == [2, 3, 2]
    assert all(not r["errors"] and r["raw_instant_hits"] == 0 and r["effective_instant_hits"] == 19
               and r["over_8s"] == [0]*4 for r in results)
    assert evaluate_runs([logs[0], logs[1], logs[0]], all_nine=True)[2]["errors"]
    assert evaluate_runs([logs[1], logs[0], logs[2]], all_nine=True)[0]["errors"]


@pytest.mark.parametrize("prefix,old,new", [
    ("Nine wave", '"properties": 9', '"properties": 1'),
    ("Nine wave", '"values": 180', '"values": 179'),
    ("Nine wave", '"index": 19', '"index": 18'),
    ("Nine wave", '"http_ms": 8000', '"http_ms": 8001'),
    ("Nine wave", '"over_target_or_failed": 0', '"over_target_or_failed": 2'),
    ("Joint entry", '"input_ms": 250', '"input_ms": 2300'),
    ("Joint overlap", '"own_joint": false', '"own_joint": true'),
    ("Joint overlap", '"until_end_ms": 7700', '"until_end_ms": -20'),
    ("Joint overlap", '"joint_hits": 19', '"joint_hits": 20'),
    ("PASS Nine", '"held": 0', '"held": 1'),
    ("PASS Nine", '"usage_events": 1680', '"usage_events": 1681'),
    ("PASS Assistant", '"provider_matched": 320', '"provider_matched": 319'),
    ("PASS Assistant", '"foreground_streams": 100', '"foreground_streams": 99'),
    ("M4 provider prefill", "prefill 320", "prefill 319"),
    ("PASS initial residents", "released", "missing"),
    ("PASS removed", "temporary databases", "temporary"),
    ("20 login ms", "failures []", "failures [1]"),
])
def test_all_nine_inconsistent_evidence(monkeypatch, prefix, old, new):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]/"scripts/ci/dev9001_chain"))
    from joint_gate import evaluate

    lines = [s.replace(old, new, 1) if s.startswith(prefix) else s for s in nine_log()]
    assert evaluate(lines, 2, all_nine=True)["errors"]


def test_all_nine_requires_successful_extra_and_raw_evidence(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]/"scripts/ci/dev9001_chain"))
    from joint_gate import evaluate

    assert "extra overlap" in evaluate(nine_log(extra_hits=18), 2, all_nine=True)["errors"]
    lines = [s for s in nine_log() if not s.startswith('Joint overlap {"phase": "instant"')]
    assert evaluate(lines, 2, all_nine=True)["errors"]
    assert evaluate([], 3, all_nine=True)["errors"]


def test_continuous_diagnostic_cannot_qualify_even_with_perfect_single_request_data(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]/"scripts/ci/dev9001_chain"))
    from joint_gate import evaluate

    lines = ['Continuous diagnostic {"owners":20,"per_owner":4}', *nine_log(extra_hits=20)]
    for strict in (False, True):
        assert evaluate(lines, 2, all_nine=strict)['errors'] == ['continuous diagnostic is not an acceptance round']
