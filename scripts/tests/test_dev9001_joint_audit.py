"""Exercise the joint audit with synthetic PG rows and in-memory provider receipts."""
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest


def digest(value):
    return sha256(str(value).encode()).hexdigest()


class Ledger:
    def __init__(self):
        self.grants, self.requests, self.tools, self.provider = [], [], [], []
        self.rf = {table: [] for table in ("usage_entitlements.operations",
                   "usage_entitlements.request_observations", "usage.attempts", "usage.events")}

    def execute(self, sql):
        assert sql.strip().startswith("SELECT ")
        if "count(*) FROM openscience_m3.operations" in sql:
            return SimpleNamespace(fetchone=lambda: (len(self.tools), 2 * len(self.tools)))
        if "FROM openscience_m2.handoffs" in sql:
            rows = self.grants
        elif "FROM openscience_m4.model_requests" in sql:
            rows = self.requests
            if "input_tokens" not in sql:
                rows = [(key, owner, session, turn) for key, owner, _, _, session, turn, *_ in rows]
        elif "FROM openscience_m3.operations" in sql:
            rows = self.tools
        else:
            table, = [name for name in self.rf if "FROM " + name in sql]
            rows = self.rf[table]
        return SimpleNamespace(fetchall=lambda: list(map(tuple, reversed(rows))))

    def connect(self, path, *, uri):
        assert uri and path == "file:/m4receipts/receipts.sqlite?mode=ro"
        return SimpleNamespace(execute=lambda sql: self.provider, close=lambda: None)


@pytest.fixture
def run(monkeypatch, request):
    root = Path(__file__).resolve().parents[2]
    monkeypatch.syspath_prepend(str(root / "backend"))
    monkeypatch.syspath_prepend(str(root / "scripts/ci/dev9001_chain"))
    extra = getattr(request, "param", False)
    monkeypatch.setenv("DEV9001_DISPOSABLE_CI", "1")
    monkeypatch.setenv("DEV9001_CHAIN_EXTRA", str(int(extra)))
    import joint_audit as audit
    import mixed_audit

    db = Ledger()
    monkeypatch.setattr(mixed_audit, "sqlite3", db)
    monkeypatch.setattr(audit, "check_fixture", lambda conn, owners: None)
    owners = [uuid4() for _ in range(21)]
    chats, streams, generations = [], [], {}
    for i, owner in enumerate(owners[:20]):
        login, handoff = uuid4(), uuid4()
        db.grants.append((owner, login, handoff))
        chat = dict(login=str(login), handoff=str(handoff), turns=[])
        chats.append(chat)
        for entry in ["first", "instant"] + (["extra"] if extra else []):
            pair = uuid4(), uuid4()
            db.grants.append((owner, *pair))
            chat[entry] = list(map(str, pair))
        generation = digest(i)
        generations[str(owner)] = digest(generation)
        for wave in range(4 + extra):
            session, turn = f"ses_{i}_{min(2, wave)}", f"msg_{i}_{wave}"
            row = dict(session=session, turn=turn)
            chat["turns"].append(row)
            if wave == 1:
                row.update(call=f"call_{i}", tg_sha256=digest(f"{audit.ASSISTANT_TG_C[i]:.6f}"))
                args = dict(properties=[audit.PROPERTY], smiles="*" + "C" * (i+2) + "*")
                db.tools.append([uuid4(), owner, login, handoff, generation, session, turn, row["call"],
                                 digest(json.dumps(args, separators=(",", ":"))), uuid4(), uuid4()])
            # An additional title for the history must be billed but never
            # counted toward clicks that overlapped live foreground requests.
            for _ in range(2 if wave < 2 else 1):
                key = uuid4()
                db.requests.append([key, owner, login, digest(generation), session, turn, "actual", 123, 12, 60])
                db.provider.append([str(key), 123, 12])
                if wave:
                    streams.append(dict(index=i, request=digest(key)[:16], start=1000.25, end=1700))
    proof = dict(chats=chats, streams=streams[::-1])
    return SimpleNamespace(db=db, proof=proof, owners=owners, extra=extra,
                           verify=lambda: audit.verify_joint(db, owners, proof, generations))


@pytest.mark.parametrize("run", [False, True], indirect=True)
def test_model_ledger_includes_history_and_titles(run):
    report, tools = run.verify()
    total = len(run.db.requests)
    assert report == dict(model_turns=total-40, provider_matched=total, input_tokens=123*total,
                          output_tokens=12*total, foreground_streams=total-40,
                          handoffs=len(run.db.grants), delegated_predictions=20)
    for i, row in enumerate(run.db.tools):
        assert tools[str(row[0])].items() >= dict(owner=row[1], request=row[-2], operation=row[-1],
                                                smiles="*" + "C"*(i+2) + "*", lane="assistant").items()


def _prediction(db, policy, evidence, owner, key, op, req, lane, smiles, props):
    """Create native usage and worker rows independently of the M3 audit's return value."""
    from app.services.entitlement_service import request_fingerprint
    from task_usage.entitlement_policy import normalize_spec
    import nine

    body = dict(smiles=smiles, properties=list(props))
    values = {name: nine._target(smiles)[name] for name in props}
    spec = dict(property_count=len(props))
    spec_id = normalize_spec(policy, "predict", spec)["spec_id"]
    result = dict(http_status=200, payload=dict(predictions=values, query_time_ms=25.0))
    native_key = "openscience-" + key if lane == "assistant" else key
    db.rf["usage_entitlements.operations"].append([
        owner, op, "predict", "chemistry_small", "member", policy["version"],
        digest(native_key), request_fingerprint(body), spec_id, spec, "succeeded", "service_completed",
        True, result, 4, ["reserve", "begin_dispatch", "claim_running", "settle"]])
    db.rf["usage_entitlements.request_observations"].extend([
        [owner, req, "received", None, None, None], [owner, req, "finished", op, 200, "response_finished"]])
    i = len(evidence["gates"])
    start = 10**15 + (i // 4) * 40_000_000 + i
    evidence["gates"].append(dict(key=key, owner=str(owner), lane=lane, state="succeeded", status=200,
                                  controlled=False, submitted_ns=start, dispatched_ns=start+1_000_000,
                                  started_ns=start+2_000_000, feature_ns=start+3_000_000,
                                  computed_ns=start+25_000_000, ended_ns=start+30_000_000))
    root = "request:" + str(uuid4())
    for j, prop in enumerate((None, *props)):
        task = "execution:" + str(uuid4()) if j else root
        stamp = start + 4_000_000 + 2_000_000*j
        row = dict(key=key, task_id=task, root_task_id=root, lane=lane, controlled=False, property=prop,
                   worker=f"{i%8:024x}", start_ns=stamp, end_ns=stamp+1_000_000, cpu_ns=950000)
        if j:
            row.update(execution_ms=1, trees=500, total_trees=500, cancelled=False)
        else:
            row.update(smiles_sha256=digest(smiles))
        evidence["results"].append(row)
        identity = [owner, task, "1", "execution" if j else "task", root, root if j else None, "runtime"]
        final = [*identity, "completed", row.get("execution_ms")]
        db.rf["usage.attempts"].append([*final, 2])
        db.rf["usage.events"].extend([[*identity, "running", None], final])
    return dict(key=key, operation=str(op), request=str(req), **body, predictions=values, elapsed_ms=31.0)


@pytest.mark.parametrize("run", [False, True], indirect=True)
@pytest.mark.parametrize("round_number", [1, 2, 3])
def test_joint_tool_receipts_reconcile_with_portal_and_native_usage(run, round_number, monkeypatch):
    monkeypatch.setenv("DEV9001_CHAIN_NINE", "1")
    monkeypatch.setenv("DEV9001_CHAIN_JOINT", str(round_number))
    import nine
    import nine_audit as audit

    root = Path(__file__).resolve().parents[2]
    policy = json.loads((root / "config/examples/entitlements-example-v1.json").read_bytes())
    monkeypatch.setattr(audit, "check_fixture", lambda conn, owners: None)
    monkeypatch.setattr(audit, "policy", lambda: policy)
    waves = 3 + int(run.extra)

    def summary(conn, *, owner_user_id, policy_version):
        assert conn is run.db and policy_version == policy["version"]
        used = waves + 1 if owner_user_id in run.owners[:20] else 0
        pool = dict(pool_id="chemistry_small", limit=10, success_used=used, remaining=10-used,
                    reserved=0, unknown=0, active_across_periods=0, admission_blocked_by_period=False)
        return dict(enabled=True, tier="member", pools=[pool])

    monkeypatch.setattr(audit.entitlements, "summary", summary)
    evidence = dict(gates=[], results=[])
    receipts = [[] for _ in range(waves)]
    for wave, batch in enumerate(receipts):
        for i, owner in enumerate(run.owners[:20]):
            smiles = nine.SMILES[(i + 3*(round_number-1) + min(wave, 2)) % len(nine.SMILES)]
            props = (nine.TG,) if round_number == 1 else nine.PROPERTIES
            batch.append(_prediction(run.db, policy, evidence, owner, str(uuid4()), uuid4(), uuid4(),
                                     "portal", smiles, props))
        if wave == 0:
            for i, (oid, owner, *_, req, op) in enumerate(run.db.tools):
                _prediction(run.db, policy, evidence, owner, str(oid), op, req,
                            "assistant", "*" + "C"*(i+2) + "*", (nine.TG,))

    models, tools = run.verify()
    assert models["delegated_predictions"] == 20
    args = run.db, run.owners, evidence, receipts, round_number, run.extra, tools
    report = audit.verify_joint_rf(*args)
    tasks = 20 * (waves + 1)
    executions = 20 + 20 * waves * (1 if round_number == 1 else 9)
    assert report["metering"] == dict(tasks=tasks, executions=executions, usage_events=2*(tasks+executions))
    assert report["quota"]["charged"] == report["settlement"]["settled"] == tasks
    assert len(report["waves"]) == waves

    # A native request accidentally using the portal idempotency convention must fail.
    oid, *_, operation = run.db.tools[0]
    native, = [r for r in run.db.rf["usage_entitlements.operations"] if r[1] == operation]
    native[6] = digest(oid)
    with pytest.raises(RuntimeError, match="idempotency"):
        audit.verify_joint_rf(*args)


@pytest.mark.parametrize("problem", [
    "entry", "reused_ticket", "stale_login", "generation", "receipt", "estimate",
    "stream_owner", "stream_history", "repeated_stream", "stream_time", "missing_stream",
    "tool_handoff", "tool_generation", "tool_arguments", "tool_turn", "tool_value", "tool_duplicate",
])
def test_rejects_broken_links(run, problem):
    db, chats, streams = run.db, run.proof["chats"], run.proof["streams"]
    if problem == "entry":
        chats[0]["instant"] = chats[1]["instant"]
    elif problem == "reused_ticket":
        chats[0]["first"] = chats[0]["instant"]
    elif problem == "stale_login":
        db.requests[0][2] = uuid4()
    elif problem == "generation":
        db.requests[0][3] = digest("replaced")
    elif problem == "receipt":
        db.provider[0][2] += 1
    elif problem == "estimate":
        db.requests[1][6] = "estimated"
    elif problem == "stream_owner":
        streams[-1]["index"] = 1
    elif problem == "stream_history":
        streams[-1]["request"] = digest(db.requests[0][0])[:16]
    elif problem == "repeated_stream":
        streams[-1] = streams[-2]
    elif problem == "stream_time":
        streams[-1]["end"] = float("inf")
    elif problem == "missing_stream":
        streams.pop()
    elif problem == "tool_handoff":
        db.tools[0][3] = db.grants[1][2]
    elif problem == "tool_generation":
        db.tools[0][4] = db.tools[1][4]
    elif problem == "tool_arguments":
        db.tools[0][8] = db.tools[1][8]
    elif problem == "tool_turn":
        db.tools[0][6] = chats[0]["turns"][3]["turn"]
    elif problem == "tool_value":
        chats[0]["turns"][1]["tg_sha256"] = chats[1]["turns"][1]["tg_sha256"]
    elif problem == "tool_duplicate":
        db.tools[1][-1] = db.tools[0][-1]
    with pytest.raises(AssertionError):
        run.verify()


def test_numeric_overlap_distinguishes_foreground_and_delegated_work(monkeypatch):
    import time
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts/ci/dev9001_chain"))
    from joint_audit import numeric_overlap

    monkeypatch.setattr(time, "monotonic_ns", lambda: 0)
    monkeypatch.setattr(time, "time_ns", lambda: 200_000_000)

    def interval(key, start, end):
        return dict(key=key, start_ns=start*1_000_000, end_ns=end*1_000_000,
                    lane="assistant" if key == "a" else "portal")

    rows = [interval("p", 10, 20), interval("p", 20, 25), interval("q", 25, 30),
            interval("r", 35, 42), interval("a", 28, 35)]
    assert numeric_overlap(rows, [dict(start=211, end=225.2)]) == dict(
        portal_requests=3, with_foreground_stream=1, with_delegated_worker=1)
