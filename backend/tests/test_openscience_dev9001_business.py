"""Pure checks for the isolated portal rehearsal. Never open a listener or database."""
import asyncio
import hashlib
import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

from fastapi import FastAPI
import httpx
import pytest
from starlette.middleware import Middleware

from app.auth.middleware import AuthenticationMiddleware


@pytest.fixture
def business(monkeypatch):
    base = Path(__file__).resolve().parents[2] / "scripts/ci/dev9001_chain"
    if not base.is_dir():
        pytest.skip("The external business harness is outside the backend image")
    for name in ("tg", "business"):
        spec = importlib.util.spec_from_file_location("private_" + name, base / (name + ".py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        if name == "tg":
            monkeypatch.setitem(sys.modules, name, module)
    return module


def test_disabled_business_fails_before_fixture_or_route_changes(business, monkeypatch):
    monkeypatch.delenv("DEV9001_CHAIN_BUSINESS", raising=False)
    conn, portal = Mock(), FastAPI()
    before = list(portal.routes)
    with pytest.raises(RuntimeError):
        business.prepare_business(conn, [])
    with pytest.raises(RuntimeError):
        business.install_business(portal)
    conn.execute.assert_not_called()
    assert portal.routes == before


def test_business_installs_only_member_routes_after_authentication(business, monkeypatch):
    import tg

    monkeypatch.setattr(business, "_guard", lambda: "dummy")
    monkeypatch.setattr(business, "os", SimpleNamespace(getuid=lambda: 1000))
    portal = FastAPI(docs_url=None, openapi_url=None)
    state = portal.state
    state.auth = SimpleNamespace(settings=SimpleNamespace(application_dsn="dummy"))
    state.entitlement_repository = SimpleNamespace(dsn="dummy")
    state.usage_collector = SimpleNamespace(enabled=True)
    state.entitlement_policy = {}
    original = state.settings = SimpleNamespace(model_enabled=True)
    state.mixed_gate = SimpleNamespace(wrap=lambda app, lane: app)
    portal.add_middleware(AuthenticationMiddleware, auth_service=state.auth)
    with pytest.raises(RuntimeError):
        business.install_business(portal)
    portal.user_middleware.append(Middleware(tg.TgCheck, state=state))
    business.install_business(portal)
    assert isinstance(portal.build_middleware_stack().app, AuthenticationMiddleware)
    assert state.settings is not original and not hasattr(original, "app_postgres_dsn")
    assert not state.billing.settings.available_providers and not state.settings.polymer_md_submit_enabled
    assert {(m, r.path.removeprefix("/api/v1/")) for r in portal.routes for m in r.methods} == {
        ("GET", "billing/subscription"), ("GET", "billing/orders"), ("GET", "usage/entitlements"),
        ("GET", "usage/operations"), ("GET", "usage/records"), ("GET", "knowledge/sources"),
        ("GET", "overview"), ("POST", "structure/standardize-smiles"),
        ("GET", "structure-library/status"), ("GET", "structure-library/records"),
        ("POST", "structure-library/records"), ("GET", "structure-library/records/{record_id}"),
        ("PATCH", "structure-library/records/{record_id}"),
    }


def test_standardization_observed_without_spending_a_prediction(business, monkeypatch):
    from app.auth.context import Identity, user_context
    from app.usage_context import UsageCollector

    monkeypatch.setenv("USAGE_ENTITLEMENTS_ENABLED", "true")
    actor = Identity(str(uuid4()), str(uuid4()))
    ledger, usage = Mock(), Mock()
    ledger.resolve_access_tier.return_value = "member"
    portal = FastAPI()
    routes = business._routes()
    portal.router.routes.extend(routes)
    portal.state.usage_collector = UsageCollector(repository=usage, enabled=True)
    portal.state.entitlement_policy = {"request_rate_per_minute": 10}
    portal.state.entitlement_repository = ledger
    portal.add_middleware(business._BusinessAccess, state=portal.state, routes=routes)

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=portal),
                                     base_url="https://test.invalid") as client:
            with user_context(actor):
                reply = await client.post("/api/v1/structure/standardize-smiles", json={"smiles": "OCC"})
                assert reply.status_code == 200 and reply.json()["standardized_smiles"] == "CCO"
                assert "x-usage-operation-id" not in reply.headers
                # The RF request path belongs to TgCheck, never to this stack.
                assert (await client.post("/api/v1/predict", json={})).status_code == 404
                return reply.headers["x-usage-request-id"]

    request = asyncio.run(exercise())
    ledger.resolve_access_tier.assert_called_once_with(owner_user_id=actor.user_id)
    ledger.reserve.assert_not_called()
    assert [(c.kwargs["request_id"], c.kwargs["phase"]) for c in ledger.record_request.call_args_list] == [
        (request, "received"), (request, "finished")]
    assert [(c.kwargs["module"], c.kwargs["kind"], c.kwargs["status"]) for c in usage.record_event.call_args_list] == [
        ("structure", "task", "running"), ("structure", "task", "completed")]


@pytest.mark.parametrize("dsn", [
    "host=/m2pg dbname=nexpoly_dev9001_test user=m2_admin password=synthetic",
    "host=/m2pg dbname=nexpoly_m2_dev user=m2_api password=synthetic",
    "host=/tmp dbname=nexpoly_dev9001_test user=m2_api password=synthetic",
    "host=/m2pg dbname=nexpoly_dev9001_test user=m2_api password=synthetic options=-c",
])
def test_never_seed_an_alternate_database(business, monkeypatch, dsn):
    import tg

    for flag in ("DISPOSABLE_CI", "CHAIN_BUSINESS", "CHAIN_TWENTY", "CHAIN_POOLED", "CHAIN_TG",
                 "CHAIN_ASSISTANT", "CHAIN_MIXED"):
        monkeypatch.setenv("DEV9001_" + flag, "1")
    monkeypatch.setenv("OPENSCIENCE_M2_ENVIRONMENT", "dev-9001")
    monkeypatch.setenv("APP_POSTGRES_DSN", dsn)
    monkeypatch.setattr(business, "Path", lambda _: SimpleNamespace(iterdir=lambda: [Path("lo")]))
    monkeypatch.setattr(tg, "policy", lambda: {})
    conn = Mock()
    with pytest.raises(RuntimeError, match="Unexpected business database"):
        business.prepare_business(conn, [uuid4() for _ in range(21)])
    conn.execute.assert_not_called()


@pytest.mark.parametrize("smoke,slots,extra", [(True, 20, 1), (False, 600, 6)])
def test_browser_schedule_matches_exact_rename_and_standardization_counts(business, smoke, slots, extra):
    members = []
    for index in range(20):
        def count(route):
            return len(range((route - index) % 13, slots, 13))
        members.append(dict(id=str(uuid4()), revision=1 + extra + count(12),
                            standardized=count(11), requests_sha256="a" * 64))
    assert business._check_receipts({"members": members}, smoke) == members
    for change in ({"standardized": False}, {"revision": members[0]["revision"] + 1},
                   {"id": members[1]["id"]}, {"extra": True}):
        with pytest.raises(RuntimeError):
            business._check_receipts({"members": [{**members[0], **change}, *members[1:]]}, smoke)


def owner_results(billing, records, operations, attempts, observations):
    """Each API query sees only rows permitted by RLS. No SQL is executed."""
    api = Mock()
    api.execute.side_effect = [None, Mock(fetchall=lambda: billing), Mock(fetchone=lambda: None),
                               Mock(fetchall=lambda: records), Mock(fetchall=lambda: operations),
                               Mock(fetchall=lambda: attempts), Mock(fetchall=lambda: observations)]
    return api


@pytest.mark.parametrize("fault", [None, "foreign", "extra_order", "unsettled", "stale", "charge",
                                   "missing", "failed", "replayed", "wrong_digest"])
def test_receipts_match_owner_and_request_pairs_without_extra_charges(business, fault):
    owner, other, uid = uuid4(), uuid4(), uuid4()
    requests = [uuid4(), uuid4()]
    digest = hashlib.sha256("/".join(sorted(map(str, requests))).encode("ascii")).hexdigest()
    receipt = dict(id=str(uid), revision=4, standardized=2, requests_sha256=digest)
    ket = {"root": {"nodes": [{"$ref": "m"}]}, "m": {"type": "molecule", "atoms": [{"label": "C"}], "bonds": []}}
    records = [(owner, uid, "biz-A-4", 4, "C", "C", "capacity-test", ket)]
    charges = [(owner, "predict", "member", "succeeded", True)] * 2
    attempts = [(owner, module, kind, "completed") for module, kind in (
        ("predict", "task"), ("predict", "execution"), ("structure", "task"))] * 2
    observations = [(owner, req, *values) for req in requests for values in (
        ("finished", None, 200, "response_finished"), ("received", None, None, None))]
    if fault == "foreign":
        records[0] = (other, *records[0][1:])
    elif fault == "stale":
        receipt["revision"] -= 1
    elif fault == "unsettled":
        attempts[0] = (owner, "predict", "task", "running")
    elif fault == "charge":
        charges.append((owner, "structure", "member", "succeeded", True))
    elif fault == "missing":
        observations.pop()
    elif fault == "failed":
        observations[0] = (owner, requests[0], "finished", None, 503, "response_finished")
    elif fault == "replayed":
        observations[0] = observations[2]
    elif fault == "wrong_digest":
        receipt["requests_sha256"] = "0" * 64
    api = owner_results([(owner, "member")], records, charges, attempts, observations)
    if fault == "extra_order":
        api.execute.side_effect = [None, Mock(fetchall=lambda: [(owner, "member")]), Mock(fetchone=lambda: (1,))]
    if fault is None:
        business._check_owner(api, 0, owner, receipt, 2)
        assert all("WHERE owner_user_id" not in c.args[0] for c in api.execute.call_args_list)
    else:
        with pytest.raises(RuntimeError):
            business._check_owner(api, 0, owner, receipt, 2)


@pytest.mark.parametrize("executions", [9, 32, 33, 34])
def test_business_nine_counts_operations_and_child_executions_separately(business, executions):
    owner, uid, request = uuid4(), uuid4(), uuid4()
    receipt = dict(id=str(uid), revision=1, standardized=1, requests_sha256=hashlib.sha256(str(request).encode()).hexdigest())
    ket = {"root": {"nodes": [{"$ref": "m"}]}, "m": {"type": "molecule", "atoms": [{"label": "C"}], "bonds": []}}
    records = [(owner, uid, "biz-A-1", 1, "C", "C", "capacity-test", ket)]
    charges = [(owner, "predict", "member", "succeeded", True)] * 9
    tasks = [(owner, "predict", "task", "completed")] * 9
    children = [(owner, "predict", "execution", "completed")] * executions
    tasks.append((owner, "structure", "task", "completed"))
    observations = [(owner, request, "received", None, None, None),
                    (owner, request, "finished", None, 200, "response_finished")]
    api = owner_results([(owner, "member")], records, charges, tasks + children, observations)
    if executions == 33:
        business._check_owner(api, 0, owner, receipt, 9, nine_waves=3)
    else:
        with pytest.raises(RuntimeError, match="Unexpected business task"):
            business._check_owner(api, 0, owner, receipt, 9, nine_waves=3)


def test_disabled_control_cannot_see_a_drawing(business):
    owner = uuid4()
    billing = [(owner, "member")]
    business._check_owner(owner_results(billing, [], [], [], []), 20, owner, None, 2)
    with pytest.raises(RuntimeError, match="Control acquired"):
        business._check_owner(owner_results(billing, [(uuid4(),)], [], [], []), 20, owner, None, 2)
