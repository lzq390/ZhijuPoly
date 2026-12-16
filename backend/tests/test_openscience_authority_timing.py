"""The ten-owner pilot may move schema readiness, while each handoff checks its login."""
import asyncio
from contextlib import contextmanager
import json
import threading
from unittest.mock import Mock
from uuid import uuid4

import anyio
import httpx
import pytest

from app.auth import openscience_authority_timing as timing
from app.auth.openscience_candidate import PROFILES
from app.auth.service import AuthService, csrf_token


@pytest.fixture
def ten_authority(monkeypatch, tmp_path):
    registry = [{"user_id": str(uuid4()), "username": f"owner-{i}", "workspace_user_id": f"workspace-{i}"}
                for i in range(11)]
    members = tmp_path / "members.json"
    members.write_text(json.dumps({"environment": "deploy-m6", "members": registry}))
    key = tmp_path / "router-token"
    key.write_text("test-service-key" * 3)
    for role, env in (("api", "APP_POSTGRES_DSN"), ("auth", "AUTH_POSTGRES_DSN"),
                      ("service", "APP_SERVICE_POSTGRES_DSN")):
        monkeypatch.setenv(env, f"host=/m2pg user=m2_{role} dbname=nexpoly_deploy_m6")
    for name in ("OPENSCIENCE_M2_PARENT_ORIGIN", "OPENSCIENCE_M2_AGENT_ORIGIN", "OPENSCIENCE_M4_ENABLED",
                 "OPENSCIENCE_M3_GATEWAY_TOKEN_FILE", "OPENSCIENCE_M6_CAPACITY_FIVE", timing.MODE_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OPENSCIENCE_M2_ENVIRONMENT", "deploy-m6")
    monkeypatch.setenv("OPENSCIENCE_M6_CAPACITY_TEN", "1")
    monkeypatch.setenv("OPENSCIENCE_CANDIDATE_MEMBERS_FILE", str(members))
    monkeypatch.setenv("OPENSCIENCE_M2_ROUTER_TOKEN_FILE", str(key))
    from app.auth.openscience_dev import create_app

    def create(mode):
        monkeypatch.setenv(timing.MODE_ENV, mode)
        return create_app()

    return create


@pytest.mark.parametrize("mode", ["off", "diagnostic", "startup", "batch"])
def test_ten_private_requests_keep_live_authorization(ten_authority, monkeypatch, capsys, mode):
    parent = PROFILES["deploy-m6"]["capacity_ten"]["parent"]
    owner, login = uuid4(), uuid4()
    cookie = "test-browser-secret"
    session = {"user_id": owner, "session_id": login, "must_change_password": False}
    live_session = Mock(return_value=session)
    monkeypatch.setattr(AuthService, "resolve", live_session)
    # The middleware shares a single lazy schema check. Login and rights remain per request.
    ready = Mock()
    monkeypatch.setattr(AuthService, "assert_application_ready", ready)
    revoked = Mock()
    revoked.execute.return_value.fetchone.return_value = None
    rollbacks = []

    @contextmanager
    def connection(_self):
        try:
            yield revoked
        except Exception as exc:
            rollbacks.append(type(exc).__name__)
            raise

    monkeypatch.setattr(AuthService, "connection", connection)
    app = ten_authority(mode)
    path = "/api/v1/openscience/workspace-ticket"
    incoming_id = "123456789abcdef0"
    headers = {"Origin": parent, "X-Session-Context": str(login), "X-CSRF-Token": csrf_token(cookie),
               "X-Nexpoly-Timing-Id": incoming_id, "Cookie": f"{app.state.auth.settings.cookie_name}={cookie}"}

    async def run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=parent) as client:
            if mode in ("startup", "batch"):
                assert (await client.post(path, headers=headers)).status_code == 503
            async with app.router.lifespan_context(app):
                assert ready.call_count == int(mode in ("startup", "batch"))
                return await asyncio.gather(*(client.post(path, headers=headers) for _ in range(10)))

    responses = asyncio.run(run())
    assert ready.call_count == 1
    assert live_session.call_count == revoked.execute.call_count == len(rollbacks) == 10
    assert not app.state.ten_authority_ready
    assert all(r.status_code == 401 and r.json()["detail"] == "Login is no longer active" for r in responses)
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    if mode == "off":
        assert not records and all("server-timing" not in r.headers for r in responses)
        return
    issues = [row for row in records if row["route"] == "issue"]
    assert len(issues) == 10
    assert len({row["timing_id"] for row in issues}) == 10
    for response in responses:
        durations = response.headers["server-timing"]
        assert all(name + ";dur=" in durations for name in
                   ("session_lookup", "auth_connect", "grant_login", "auth_commit", "authority_total"))
        assert response.headers["x-nexpoly-timing-id"] != incoming_id
    assert sum("schema_ready;dur=" in r.headers["server-timing"] for r in responses) == int(mode == "diagnostic")
    logged = json.dumps(records)
    assert all(secret not in logged for secret in (str(owner), str(login), cookie, incoming_id, csrf_token(cookie)))


def test_reserved_entry_worker_rechecks_while_default_workers_are_busy():
    async def run():
        default = anyio.to_thread.current_default_thread_limiter()
        previous = default.total_tokens
        default.total_tokens = 1
        entry = anyio.CapacityLimiter(1)
        check = Mock(side_effect=[True, False])
        stages = {}
        token = timing._stages.set(stages)
        try:
            async with default:
                for expected in (True, False):
                    stages.clear()
                    assert await asyncio.wait_for(timing.run_validation(check, "login", entry), 2) is expected
                    assert stages["worker_wait"] >= 0
            assert check.call_count == 2
        finally:
            default.total_tokens = previous
            timing._stages.reset(token)

    asyncio.run(run())


def test_startup_failure_keeps_authority_closed_and_preserves_existing_lifespan(ten_authority, monkeypatch):
    monkeypatch.setattr(AuthService, "assert_application_ready", Mock(side_effect=RuntimeError("preflight failed")))
    app = ten_authority("startup")
    lifecycle = []
    app.add_event_handler("startup", lambda: lifecycle.append("start"))
    app.add_event_handler("shutdown", lambda: lifecycle.append("stop"))

    async def run():
        with pytest.raises(RuntimeError, match="preflight failed"):
            async with app.router.lifespan_context(app):
                pytest.fail("Unready authority started serving")
        assert not app.state.ten_authority_ready
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="https://unit.test") as client:
            assert (await client.get("/api/v1/auth/session")).status_code == 503

    asyncio.run(run())
    assert lifecycle == ["start", "stop"]


@pytest.mark.parametrize(("route", "status", "ids", "accept"), [
    ("redeem", 200, [b"123456789abcdef0"], True),
    ("validate", 200, [b"123456789abcdef0"], True),
    ("redeem", 403, [b"123456789abcdef0"], False),
    ("redeem", 200, [b"not-a-timing-id"], False),
    ("redeem", 200, [b"123456789abcdef0"] * 2, False),
])
def test_only_authenticated_internal_success_can_link_a_router_timing(route, status, ids, accept):
    sent = []

    async def application(_scope, _receive, send):
        await send({"type": "http.response.start", "status": status, "headers": []})

    async def collect(event):
        sent.append(event)

    scope = {"headers": [(b"x-nexpoly-timing-id", value) for value in ids]}
    asyncio.run(timing.measured_request(application, "diagnostic", route, scope, None, collect))
    headers = dict(sent[0]["headers"])
    assert (headers[b"x-nexpoly-timing-id"] == ids[0]) == accept


def test_mode_is_explicitly_scoped_to_ten(monkeypatch):
    monkeypatch.delenv(timing.MODE_ENV, raising=False)
    assert timing.mode_for(False) == timing.mode_for(True) == "off"
    for mode in ("startup", "batch", "diagnostic", "invalid"):
        monkeypatch.setenv(timing.MODE_ENV, mode)
        with pytest.raises(ValueError):
            timing.mode_for(False)
    with pytest.raises(ValueError):
        timing.mode_for(True)


@pytest.mark.parametrize(("tier", "valid_schema", "expected_status"), [
    ("member", True, 200), ("free", True, 403), ("member", False, 503),
])
def test_timed_admission_preserves_schema_check_and_owner_decision(monkeypatch, tier, valid_schema, expected_status):
    from unittest.mock import MagicMock

    from app.auth import isolation_ledger
    from app.auth.context import Identity, user_context
    from app.entitlement_middleware import EntitlementAccessMiddleware
    from app.services import entitlement_schema
    from task_usage import entitlements

    owner = str(uuid4())
    connection = MagicMock()
    query = connection.cursor.return_value.__enter__.return_value
    query.fetchone.return_value = {"relation": "present", "ledger": "present"}
    monkeypatch.setattr(timing, "postgres_connection", lambda _dsn: context_for(connection))
    ledger = Mock(return_value=[{"version": isolation_ledger.ENTITLEMENT_VERSION}])
    monkeypatch.setattr(isolation_ledger, "validate_application_migration_ledger", ledger)
    schema = Mock(side_effect=None if valid_schema else ValueError("invalid schema"))
    monkeypatch.setattr(entitlement_schema, "validate_entitlement_schema", schema)
    owner_tier = Mock(return_value=tier)
    monkeypatch.setattr(entitlements, "resolve_access_tier", owner_tier)

    @contextmanager
    def context_for(active):
        yield active

    async def business(_scope, _receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})

    middleware = EntitlementAccessMiddleware(business, repository=timing.MeasuredEntitlementRepository(),
                                             admission_timer=timing.stage)
    scope = {"type": "http", "path": "/api/v1/openscience/workspace-ticket", "method": "POST", "headers": []}
    events = []

    async def receive():
        return {"type": "http.request", "body": b""}

    async def send(event):
        events.append(event)

    async def run():
        with user_context(Identity(owner)):
            await timing.measured_request(middleware, "diagnostic", "issue", scope, receive, send)

    asyncio.run(run())
    started = events[0]
    assert started["status"] == expected_status
    durations = dict(started["headers"])[b"server-timing"].decode()
    spans = {k: float(v) for k, v in (s.split(";dur=") for s in durations.split(", "))}
    assert spans["authority_total"] >= spans["admission_total"] >= spans["admission_work"] >= spans["admission_schema"]
    assert {"admission_connect", "admission_commit"}.issubset(spans)
    ledger.assert_called_once_with(connection, require_usage=False, require_entitlements=False)
    schema.assert_called_once_with(connection)
    if valid_schema:
        assert "admission_tier" in spans
        owner_tier.assert_called_once_with(connection, owner_user_id=owner)
    else:
        owner_tier.assert_not_called()


def test_closed_cohorts_reject_late_join_and_propagate_failure():
    from concurrent.futures import ThreadPoolExecutor
    from app.auth.openscience_admission_batch import ClosedSchemaBatches

    started = threading.Event()
    release = threading.Event()
    groups = []

    def check(key):
        groups.append(key)
        if len(groups) == 1:
            started.set()
            assert release.wait(2)
            return 1.25
        raise ValueError("changed catalog")

    batch = ClosedSchemaBatches(check, collect_seconds=0.25)
    with ThreadPoolExecutor(12) as workers:
        first = [workers.submit(batch.verify, ("same DB",)) for _ in range(10)]
        assert started.wait(2)
        late = [workers.submit(batch.verify, ("same DB",)) for _ in range(2)]
        for outcome in late:
            with pytest.raises(RuntimeError, match="unavailable"):
                outcome.result(2)
        release.set()
        assert [outcome.result(2) for outcome in first] == [1.25] * 10
        # A finished group cannot admit a later arrival, even with the same key.
        with pytest.raises(RuntimeError, match="unavailable"):
            batch.verify(("same DB",))
    assert len(groups) == 3


def test_different_database_epochs_never_share_and_timed_out_groups_are_bounded():
    from concurrent.futures import ThreadPoolExecutor
    from app.auth.openscience_admission_batch import ClosedSchemaBatches

    release, started = threading.Event(), threading.Event()

    def check(_):
        started.set()
        release.wait(2)
        return 10

    batch = ClosedSchemaBatches(check, collect_seconds=0.02, timeout_seconds=0.15, max_groups=1)
    with ThreadPoolExecutor(1) as worker:
        first = worker.submit(batch.verify, ("epoch 1",))
        assert started.wait(1)
        with pytest.raises(RuntimeError, match="capacity"):
            batch.verify(("epoch 2",))
        with pytest.raises(RuntimeError, match="unavailable"):
            first.result(1)
        # The timed-out SQL worker still occupies its slot until it actually exits.
        with pytest.raises(RuntimeError, match="capacity"):
            batch.verify(("epoch 1",))
        release.set()


def test_batch_keeps_each_owner_transaction_and_rereads_revocation(monkeypatch):
    from app.auth.context import Identity, current_owner_id, user_context
    from app.entitlement_middleware import EntitlementAccessMiddleware
    from task_usage import entitlements

    holder, revoked = str(uuid4()), str(uuid4())
    lookup = []
    db_checks = []
    active_transactions = set()
    state_lock = threading.Lock()
    tiers = {holder: "member", revoked: "member"}
    schema_started, release_schema = threading.Event(), threading.Event()

    @contextmanager
    def connection(_dsn):
        owner, tx = current_owner_id(), object()
        with state_lock:
            active_transactions.add((owner, tx))
        try:
            yield (owner, tx)
        finally:
            with state_lock:
                active_transactions.remove((owner, tx))

    def check(_key):
        db_checks.append(True)
        schema_started.set()
        assert release_schema.wait(2)
        return 0.1

    def identity(connection, owner):
        assert (owner, connection[1]) in active_transactions and current_owner_id() == connection[0] == owner
        return ("scoped db",)

    def read(connection, *, owner_user_id):
        assert (owner_user_id, connection[1]) in active_transactions
        assert current_owner_id() == owner_user_id == connection[0]
        lookup.append((owner_user_id, connection[1]))
        return tiers[owner_user_id]

    monkeypatch.setattr(timing, "postgres_connection", connection)
    monkeypatch.setattr(timing, "connection_identity", identity)
    monkeypatch.setattr(entitlements, "resolve_access_tier", read)
    repo = timing.BatchedEntitlementRepository("trial")
    repo.batches = timing.ClosedSchemaBatches(check, collect_seconds=0.1)

    async def business(_scope, _receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})

    middleware = EntitlementAccessMiddleware(business, repository=repo, admission_timer=timing.stage)

    async def request(owner):
        scope = {"type": "http", "method": "POST", "path": "/api/v1/openscience/workspace-ticket", "headers": []}
        events = []

        async def send(message):
            events.append(message)
        with user_context(Identity(owner)):
            await timing.measured_request(middleware, "batch", "issue", scope, None, send)
        return events[0]["status"]

    async def run():
        first = [asyncio.create_task(request(o)) for o in (holder, revoked)]
        assert await asyncio.to_thread(schema_started.wait, 1)
        assert len(active_transactions) == 2
        tiers[revoked] = "free"  # After both admissions, before either owner read.
        release_schema.set()
        assert await asyncio.gather(*first) == [200, 403]
        tiers[holder] = "free"
        assert await request(holder) == 403

    asyncio.run(run())
    assert len(db_checks) == 2 and len(lookup) == len(set(lookup)) == 3
    assert not active_transactions


@pytest.mark.parametrize(("error", "full_checks"), [
    (timing.CatalogBatchBusy("not admitted"), 1), (RuntimeError("group rejected"), 0),
])
def test_batch_only_rechecks_in_owner_transaction_when_capacity_prevented_join(monkeypatch, error, full_checks):
    from task_usage import entitlements

    owner = str(uuid4())
    tx = Mock()
    repo = timing.BatchedEntitlementRepository("trial")
    repo.batches.verify = Mock(side_effect=error)
    changed_schema = Mock(side_effect=ValueError("current schema invalid"))
    monkeypatch.setattr(timing, "read_access_tier", changed_schema)
    monkeypatch.setattr(timing, "connection_identity", lambda connection, who: ("same DB",))
    worker_tier = Mock()
    monkeypatch.setattr(entitlements, "resolve_access_tier", worker_tier)

    @contextmanager
    def connection(_dsn):
        yield tx
    monkeypatch.setattr(timing, "postgres_connection", connection)

    async def route(_scope, _receive, _send):
        repo.resolve_access_tier(owner_user_id=owner)
    with pytest.raises((ValueError, RuntimeError)):
        asyncio.run(timing.measured_request(route, "batch", "issue", {"headers": []}, None, None))
    assert changed_schema.call_count == full_checks
    if full_checks:
        changed_schema.assert_called_once_with(tx, owner_user_id=owner, measure=timing.stage)
    worker_tier.assert_not_called()


@pytest.mark.parametrize("ledger", [None, {"common": False}, {"common": True}])
def test_catalog_check_only_shares_an_owner_independent_locked_ledger(monkeypatch, ledger):
    from unittest.mock import MagicMock
    from app.auth import openscience_admission_batch as batch

    connection = MagicMock()
    monkeypatch.setattr(batch.psycopg, "connect", lambda *args, **kwargs: connection)
    active = connection.__enter__.return_value
    active.execute.return_value.fetchone.return_value = ledger
    monkeypatch.setattr(batch, "connection_identity", lambda _conn: ("same DB",))
    validate = Mock(return_value=True)
    monkeypatch.setattr(batch, "validate_access_tier_schema", validate)
    if ledger and ledger["common"]:
        assert batch.catalog_check("test", ("same DB",)) >= 0
        validate.assert_called_once_with(active)
    else:
        with pytest.raises(ValueError, match="not shared"):
            batch.catalog_check("test", ("same DB",))
        validate.assert_not_called()
    statements = [call.args[0] for call in active.execute.call_args_list]
    assert statements[0] == "SET TRANSACTION READ ONLY"
    assert statements[1] == "LOCK TABLE governance.schema_migrations IN ACCESS SHARE MODE"
    assert "relkind = 'r' AND NOT relrowsecurity" in statements[2]
