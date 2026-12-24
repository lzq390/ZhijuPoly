"""No database or model. Exercise the real split ticket and owner connection adapter."""
import asyncio
from contextlib import contextmanager
from copy import copy
from threading import Event
from time import monotonic_ns
from types import SimpleNamespace

import anyio
from fastapi import HTTPException, Request
import pytest

from app import postgres_pool
from app.auth.context import Identity, user_context
from app.routers.predict import prepare_prediction
from app.services import entitlement_sync, prediction_queue as rf
from app.services.entitlement_sync import entitled_sync
from test_entitlement_http import Body, OWNER, setup


@pytest.fixture
def admission(setup, monkeypatch):
    app, repo = setup
    repo.dsn = "mock-api-dsn"
    for flag in ("NEXPOLY_CAPACITY20_CATALOG", "NEXPOLY_CAPACITY20_RF_START"):
        monkeypatch.setenv(flag, "1")
    queue = rf.PredictionQueue(1, 1, workers=1, split=True)
    monkeypatch.setattr(rf, "prediction_queue", queue)
    ticket = queue.register(OWNER)
    request = Request(dict(type="http", app=app, headers=[(b"idempotency-key", b"rf-start-key")],
                           state={"prediction_admission": (ticket, lambda: True)}))
    log = []
    run = SimpleNamespace(request=request, repo=repo, log=log, stop=None, lose_ack=None, commits={})

    class Connection:
        actor = None
        def execute(self, sql, params):
            assert self.actor is None and sql == "SELECT set_config('app.user_id', %s, true)"
            assert params == (OWNER,)
            self.actor = OWNER
            log.append("owner")

        def commit(self):
            assert self.actor == OWNER
            self.actor = None
            log.append("commit")
            hook = run.commits.get(log.count("commit"))
            if hook:
                hook()
            if log.count("commit") == run.lose_ack:
                raise RuntimeError("lost commit acknowledgement")

    conn = Connection()

    @contextmanager
    def checkout(role, dsn):
        assert (role, dsn) == ("app", repo.dsn)
        log.append("borrow")
        try:
            yield conn
            conn.commit()
        finally:
            conn.actor = None
            log.append("return")
            run.returned_ns = monotonic_ns()

    monkeypatch.setattr(postgres_pool, "runtime_connection", checkout)

    def checked(name, method):
        def step(*, connection=None, **kw):
            if name == "get_policy":
                op, = repo.ops.values()
                assert kw == {"policy_version": op["policy_version"]}
            else:
                assert kw["owner_user_id"] == OWNER
            if name in ("get_policy", "settle"):
                assert (connection is conn) == hasattr(request.state, "rf_settle_start_ns")
            if connection is not None:
                assert connection is conn and conn.actor == OWNER
                if name in ("get_policy", "settle"):
                    assert request.state.rf_settle_start_ns <= monotonic_ns()
                    assert not hasattr(request.state, "rf_settled_ns")
            log.append(name)
            if name == "claim_running":
                last = repo.ops[kw["operation_id"]]
                assert last["generation"] == kw["generation"] == 2
                assert kw["executor_id"] == last["executor_id"]
            result = method(**kw)
            if name == run.stop:
                result["created" if name == "reserve" else "transitioned"] = False
            return result
        return step

    for name in ("reserve", "begin_dispatch", "claim_running", "get_policy", "settle"):
        monkeypatch.setattr(repo, name, checked(name, getattr(repo, name)))

    @entitled_sync("predict", prepare=prepare_prediction)
    async def predict(request_body: Body, request: Request):
        assert request.state.usage_operation_state == "running"
        log.append("compute")
        return {"predictions": {"Tg": 124.0}}

    with user_context(Identity(OWNER), SimpleNamespace(application_dsn=repo.dsn)):
        run.call = lambda: predict(Body(), request)
        run.invoke = lambda: asyncio.run(run.call())
        yield run
    queue.release(ticket)


def test_split_start_commits_each_transition_and_returns_connection_before_execution(admission):
    assert admission.invoke().status_code == 200
    assert admission.log == ["borrow", "owner", "reserve", "commit", "owner", "begin_dispatch",
                             "commit", "owner", "claim_running", "commit", "return", "compute",
                             "borrow", "owner", "get_policy", "settle", "commit", "return"]
    state = admission.request.state
    assert state.usage_operation_state == "succeeded"
    assert 0 < state.rf_settle_start_ns <= admission.returned_ns <= state.rf_settled_ns <= monotonic_ns()
    del state.rf_settle_start_ns, state.rf_settled_ns
    assert admission.invoke().headers["X-Usage-Replayed"] == "true"
    assert admission.log.count("borrow") == 2
    assert admission.log.count("compute") == admission.log.count("settle") == 1
    assert not hasattr(state, "rf_settle_start_ns") and not hasattr(state, "rf_settled_ns")


@pytest.mark.parametrize("disabled", ["NEXPOLY_CAPACITY20_CATALOG", "NEXPOLY_CAPACITY20_RF_START", "no_gate"])
def test_unrelated_calls_keep_the_original_repository_path(admission, monkeypatch, disabled):
    if disabled == "no_gate":
        admission.request.state.prediction_admission = None
        monkeypatch.setattr(rf, "prediction_queue", None)
    else:
        monkeypatch.delenv(disabled)
    assert admission.invoke().status_code == 200
    assert admission.log == ["reserve", "begin_dispatch", "claim_running", "compute", "get_policy", "settle"]
    assert not hasattr(admission.request.state, "rf_settle_start_ns")
    assert not hasattr(admission.request.state, "rf_settled_ns")


def test_rejects_a_ticket_copy_before_borrowing(admission):
    ticket, check = admission.request.state.prediction_admission
    admission.request.state.prediction_admission = copy(ticket), check
    with pytest.raises(HTTPException) as failure:
        admission.invoke()
    assert failure.value.status_code == 403 and not admission.log


@pytest.mark.parametrize("step,commits", [("reserve", 1), ("begin_dispatch", 2), ("claim_running", 3)])
def test_duplicate_or_nontransition_never_grants_permission(admission, step, commits):
    admission.stop = step
    with pytest.raises(HTTPException) as failure:
        admission.invoke()
    assert failure.value.status_code == 409 and "compute" not in admission.log
    assert admission.log.count("commit") == commits and admission.log[-1] == "return"


@pytest.mark.parametrize("commit,state", [(1, "reserved"), (2, "unknown"), (3, "unknown")])
def test_lost_ack_never_executes_or_releases_possible_dispatch(admission, commit, state):
    admission.lose_ack = commit
    with pytest.raises(RuntimeError, match="lost commit"):
        admission.invoke()
    op, = admission.repo.ops.values()
    assert op["state"] == state and "compute" not in admission.log
    assert admission.log[-1] == "return"


def test_failure_after_reserved_releases_only_undispatched_work(admission, monkeypatch):
    def interrupt(**kwargs):
        raise RuntimeError("before dispatch")
    monkeypatch.setattr(admission.repo, "begin_dispatch", interrupt)
    with pytest.raises(RuntimeError, match="before dispatch"):
        admission.invoke()
    op, = admission.repo.ops.values()
    assert op["state"] == "released" and op["proof"] == {"kind": "not_dispatched"}
    assert admission.log[-1] == "return" and "compute" not in admission.log


def test_frozen_retention_limit_releases_and_replays_without_recomputing(admission):
    # The configured policy remains unchanged. Only the repository copy has this limit.
    admission.repo.policy = {**admission.repo.policy, "result_max_bytes": 1}
    result = admission.invoke()
    assert result.status_code == 502 and b"result_retention_limit" in result.body
    assert admission.request.state.usage_operation_state == "released"
    assert not hasattr(admission.request.state, "rf_settled_ns")
    assert admission.invoke().body == result.body
    assert admission.log.count("compute") == admission.log.count("settle") == 1


def test_missing_evidence_commits_unknown_before_rejecting_delivery(admission, monkeypatch):
    monkeypatch.setattr(entitlement_sync, "_facts", lambda *_: None)
    with pytest.raises(HTTPException) as failure:
        admission.invoke()
    assert failure.value.status_code == 503 and admission.request.state.usage_operation_state == "unknown"
    assert admission.log[-3:] == ["get_policy", "commit", "return"] and "settle" not in admission.log
    assert not hasattr(admission.request.state, "rf_settled_ns")
    op, = admission.repo.ops.values()
    assert op["reason"] == "result_evidence_missing"


def test_missing_frozen_policy_never_falls_back_to_the_configured_one(admission, monkeypatch):
    def missing(**kw):
        assert kw["connection"].actor == OWNER
        raise entitlement_sync.core.EntitlementPolicyError("missing policy")

    monkeypatch.setattr(admission.repo, "get_policy", missing)
    with pytest.raises(HTTPException) as failure:
        admission.invoke()
    assert failure.value.status_code == 503 and admission.request.state.usage_operation_state == "unknown"
    assert "settle" not in admission.log and admission.log[-1] == "return"
    assert not hasattr(admission.request.state, "rf_settled_ns")


def test_failed_settlement_holds_reservation_and_blocks_retry(admission, monkeypatch):
    def fail(**kw):
        assert kw["connection"].actor == OWNER
        raise RuntimeError("settlement failed before commit")

    monkeypatch.setattr(admission.repo, "settle", fail)
    with pytest.raises(RuntimeError, match="before commit"):
        admission.invoke()
    assert admission.log[-2:] == ["get_policy", "return"]
    op, = admission.repo.ops.values()
    assert op["state"] == "unknown" and not op["qualified"]
    assert not hasattr(admission.request.state, "rf_settled_ns")
    with pytest.raises(HTTPException) as failure:
        admission.invoke()
    assert failure.value.status_code == 409 and admission.log.count("compute") == 1


def test_lost_settlement_ack_recovers_committed_receipt_only_on_replay(admission):
    admission.lose_ack = 4
    with pytest.raises(RuntimeError, match="lost commit"):
        admission.invoke()
    assert not hasattr(admission.request.state, "rf_settled_ns")
    receipt = admission.invoke()
    assert receipt.status_code == 200 and receipt.headers["X-Usage-Replayed"] == "true"
    assert admission.log.count("compute") == admission.log.count("settle") == 1


@pytest.mark.parametrize("commit,cancel", [
    (1, "direct"), (1, "twice"), (1, "scope"), (1, "replay"), (1, "lost_ack"),
    (4, "direct"), (4, "twice"), (4, "scope"), (4, "lost_ack"),
])
def test_cancel_during_commit_joins_worker_before_cleanup(admission, commit, cancel):
    async def exercise():
        entered, resume = asyncio.Event(), Event()
        loop = asyncio.get_running_loop()
        scope = anyio.CancelScope()

        def block():
            loop.call_soon_threadsafe(entered.set)
            assert resume.wait(5)

        async def scoped():
            with scope:
                await admission.call()
                pytest.fail("Cancelled RF request returned normally")

        admission.commits[commit] = block
        if cancel == "replay":
            admission.stop = "reserve"
        if cancel == "lost_ack":
            admission.lose_ack = 2 if commit == 1 else 4
        task = asyncio.create_task(scoped())
        try:
            await asyncio.wait_for(entered.wait(), 5)
            if cancel == "scope":
                scope.cancel()
            else:
                task.cancel()
            await asyncio.sleep(0)
            if cancel == "twice":
                task.cancel()
                await asyncio.sleep(0)
            assert not task.done() and admission.log[-1] == "commit"
        finally:
            resume.set()
        if cancel == "scope":
            await task
            assert scope.cancelled_caught
        else:
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(exercise())
    op, = admission.repo.ops.values()
    assert admission.log[-1] == "return"
    if commit == 1:
        assert op["state"] == ("reserved" if cancel == "replay" else "unknown")
        assert "compute" not in admission.log
    else:
        assert op["state"] == "succeeded" and op["qualified"]
        assert admission.invoke().headers["X-Usage-Replayed"] == "true"
        assert admission.log.count("compute") == admission.log.count("settle") == 1


def test_second_cancel_during_receipt_read_waits_for_reconciliation(admission, monkeypatch):
    async def exercise():
        loop = asyncio.get_running_loop()
        paused, reading = asyncio.Event(), asyncio.Event()
        finish_commit, finish_read = Event(), Event()
        get = admission.repo.get

        def block_commit():
            loop.call_soon_threadsafe(paused.set)
            assert finish_commit.wait(5)

        def block_get(**kw):
            loop.call_soon_threadsafe(reading.set)
            assert finish_read.wait(5)
            return get(**kw)

        admission.commits[3] = block_commit
        monkeypatch.setattr(admission.repo, "get", block_get)
        task = asyncio.create_task(admission.call())
        try:
            await asyncio.wait_for(paused.wait(), 5)
            task.cancel()
            await asyncio.sleep(0)
            finish_commit.set()
            await asyncio.wait_for(reading.wait(), 5)
            task.cancel()
            await asyncio.sleep(0)
        finally:
            finish_commit.set()
            finish_read.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(exercise())
    op, = admission.repo.ops.values()
    assert "compute" not in admission.log
    assert op["state"] == "unknown"


@pytest.fixture
def isolated_start(admission, monkeypatch):
    for name in ("DEV9001_DISPOSABLE_CI", "DEV9001_CHAIN_MIXED", "NEXPOLY_CAPACITY20_PIPELINE"):
        monkeypatch.setenv(name, "1")
    admission.request.state.rf_prepare_stamps = {}
    return admission


@pytest.mark.parametrize("outcome", ["ok", "disabled", "revoked", "cancel_start", "cancel_compute", "busy"])
def test_native_dispatch_keeps_exactly_one_ordinary_worker_until_joined(isolated_start, monkeypatch, outcome):
    from app.routers import predict

    run = isolated_start
    request = run.request
    request.app.state.settings = SimpleNamespace(model_enabled=True, model_dir_path=None)
    monkeypatch.setattr(predict, "get_available_properties", lambda directory: ["Tg"])
    if outcome == "disabled":
        monkeypatch.delenv("DEV9001_CHAIN_MIXED")
    order = []

    async def exercise():
        limiter = anyio.to_thread.current_default_thread_limiter()
        limiter.total_tokens = 1
        entered, resume = asyncio.Event(), Event()
        loop = asyncio.get_running_loop()

        def pause():
            loop.call_soon_threadsafe(entered.set)
            assert resume.wait(5)

        def running():
            assert hasattr(request.state, "rf_start_worker") == (outcome != "disabled")
            if outcome in ("busy", "cancel_start"):
                pause()

        def compute(req, smiles, properties):
            assert req is request and run.log[-1] == "return"
            assert req.state.usage_operation_state == "running"
            assert hasattr(req.state, "rf_start_worker") == (outcome != "disabled")
            order.append("compute")
            if outcome == "cancel_compute":
                pause()
            if outcome == "revoked":
                raise HTTPException(403, "revoked")
            return {"Tg": 124.0}

        run.commits[3] = running
        monkeypatch.setattr(predict, "predict_for_request", compute)
        task = asyncio.create_task(predict.predict(Body(), request))
        if outcome in ("busy", "cancel_start", "cancel_compute"):
            try:
                await asyncio.wait_for(entered.wait(), 3)
                assert limiter.borrowed_tokens == 1
                if outcome == "busy":
                    other = asyncio.create_task(anyio.to_thread.run_sync(order.append, "other"))
                    async with asyncio.timeout(3):
                        while limiter.statistics().tasks_waiting != 1:
                            await asyncio.sleep(0)
                else:
                    for _ in range(2):
                        task.cancel()
                        await asyncio.sleep(0)
                        assert not task.done() and limiter.borrowed_tokens == 1
            finally:
                resume.set()
        if outcome.startswith("cancel"):
            with pytest.raises(asyncio.CancelledError):
                await task
            assert order == ([] if outcome == "cancel_start" else ["compute"])
            operation, = run.repo.ops.values()
            assert operation["state"] == "unknown"
        elif outcome == "revoked":
            with pytest.raises(HTTPException, match="revoked"):
                await task
            assert request.state.usage_operation_state == "released"
        else:
            assert (await task).status_code == 200
            if outcome == "busy":
                await other
                assert order == ["compute", "other"]
            elif outcome == "ok":
                assert (await predict.predict(Body(), request)).headers["X-Usage-Replayed"] == "true"
                assert order == ["compute"]
        assert not hasattr(request.state, "rf_start_worker")
        assert limiter.borrowed_tokens == limiter.statistics().tasks_waiting == 0

    asyncio.run(asyncio.wait_for(exercise(), 8))


def test_isolated_rf_uses_reserve_lookup_and_keeps_replay_and_conflict(isolated_start):
    run = isolated_start
    first = run.invoke()
    assert first.status_code == 200
    # The fake reserve runs its own lookup, just like the durable protocol.
    assert run.repo.calls.count("lookup") == 1
    stamps = run.request.state.rf_prepare_stamps
    assert 0 < stamps["request_ns"] < stamps["running_ns"] <= run.request.state.rf_settle_start_ns
    assert run.invoke().headers["X-Usage-Replayed"] == "true"
    operation, = run.repo.ops.values()
    operation["request_fingerprint"] = "different"
    with pytest.raises(HTTPException) as mismatch:
        run.invoke()
    assert mismatch.value.status_code == 409
    assert run.log.count("compute") == run.log.count("settle") == 1


@pytest.mark.parametrize("missing", ["DEV9001_DISPOSABLE_CI", "DEV9001_CHAIN_MIXED",
                                    "NEXPOLY_CAPACITY20_PIPELINE", "NEXPOLY_CAPACITY20_RF_START"])
def test_independent_lookup_preserved_outside_disposable_profile(isolated_start, monkeypatch, missing):
    monkeypatch.delenv(missing)
    assert isolated_start.invoke().status_code == 200
    assert isolated_start.repo.calls.count("lookup") == 2


@pytest.mark.parametrize("missing", [False, True])
def test_isolated_replay_precedes_changed_or_missing_policy(isolated_start, monkeypatch, missing):
    run = isolated_start
    assert run.invoke().status_code == 200
    if missing:
        run.request.app.state.entitlement_policy = None
    else:
        def reject(*args, **kwargs):
            raise ValueError("narrower specification")
        monkeypatch.setattr(entitlement_sync, "normalize_spec", reject)
    previous = list(run.log)
    assert run.invoke().headers["X-Usage-Replayed"] == "true"
    assert run.log == previous
    if not missing:
        run.repo.ops.clear()
        with pytest.raises(HTTPException) as denied:
            run.invoke()
        assert denied.value.status_code == 422
        assert run.log == previous


@pytest.mark.parametrize("outcome", ["member", "free", "failed", "cancel"])
def test_joined_received_and_tier_checks_preserve_durable_boundaries(isolated_start, outcome):
    from app.entitlement_middleware import EntitlementAccessMiddleware
    from starlette.responses import JSONResponse

    run = isolated_start
    async def exercise():
        entered, resume = asyncio.Event(), Event()
        loop = asyncio.get_running_loop()
        stamps = run.request.state.rf_prepare_stamps

        def tier(*, owner_user_id):
            assert owner_user_id == OWNER and run.repo.calls[0]["phase"] == "received"
            assert "observed_ns" in stamps
            if outcome == "failed":
                raise RuntimeError("synthetic tier error")
            if outcome == "cancel":
                loop.call_soon_threadsafe(entered.set)
                assert resume.wait(5)
            return outcome

        async def run_app(scope, receive, send):
            assert outcome == "member"
            await JSONResponse({})(scope, receive, send)

        async def send(message):
            pass

        run.repo.resolve_access_tier = tier
        middleware = EntitlementAccessMiddleware(run_app, repository=run.repo)
        scope = dict(run.request.scope, method="POST", path="/api/v1/predict")
        task = asyncio.create_task(middleware(scope, None, send))
        if outcome == "cancel":
            try:
                await asyncio.wait_for(entered.wait(), 2)
                task.cancel()
                await asyncio.sleep(0)
                assert not task.done() and len(run.repo.calls) == 1
            finally:
                resume.set()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            await task
        first, final = run.repo.calls
        assert first["phase"] == "received" and final["phase"] == "finished"
        assert first["request_id"] == final["request_id"]
        assert final["http_status"] == {"member": 200, "free": 403, "failed": 503, "cancel": 500}[outcome]
        if outcome in ("member", "free"):
            assert 0 < stamps["observed_ns"] <= stamps["tier_ns"]

    asyncio.run(exercise())


@pytest.mark.parametrize("outcome", ["success", "disabled", "denied", "broken", "cancel",
                                     "observation_error", "meter_error"])
def test_terminal_rf_observation_stays_ordered_and_exactly_once(isolated_start, monkeypatch, outcome):
    from app.entitlement_middleware import EntitlementAccessMiddleware
    from app.usage_context import UsageCollector, UsageSpan
    from app.usage_middleware import UsageMeteringMiddleware
    from starlette.responses import JSONResponse

    run = isolated_start
    if outcome == "disabled":
        monkeypatch.delenv("DEV9001_DISPOSABLE_CI")
    scope = dict(run.request.scope, method="POST", path="/api/v1/predict")
    events = []
    original = run.repo.record_request
    worker = entitlement_sync._run_rf_worker
    joined = False

    async def track_worker(fn, *args):
        nonlocal joined
        joined = True
        try:
            return await worker(fn, *args)
        finally:
            joined = False

    def observe(**values):
        original(**values)
        if values["phase"] == "finished":
            events.append(("finish", joined))
            if outcome == "observation_error":
                raise RuntimeError("terminal observation unavailable")

    async def app(scope, receive, send):
        assert ("rf_finish_observation" in scope["state"]) == (outcome != "disabled")
        scope["state"]["usage_operation_id"] = "result-1"
        await JSONResponse({})(scope, receive, send)

    async def send(message):
        if outcome == "denied":
            scope["state"]["rf_delivery_denied"] = True
        if outcome == "broken" and message["type"] == "http.response.body":
            raise OSError("response interrupted")

    async def exercise():
        loop, entered, resume = asyncio.get_running_loop(), asyncio.Event(), Event()

        def finish(self, status):
            events.append((status, joined))
            if outcome == "cancel":
                loop.call_soon_threadsafe(entered.set)
                assert resume.wait(5)
            if outcome == "meter_error":
                raise RuntimeError("meter finish failed")

        monkeypatch.setattr(UsageSpan, "start", lambda self: None)
        monkeypatch.setattr(UsageSpan, "finish", finish)
        monkeypatch.setattr(entitlement_sync, "_run_rf_worker", track_worker)
        monkeypatch.setattr(run.repo, "record_request", observe)
        metered = UsageMeteringMiddleware(app, collector=UsageCollector(enabled=True))
        middleware = EntitlementAccessMiddleware(metered, repository=run.repo)
        task = asyncio.create_task(middleware(scope, None, send))
        if outcome == "cancel":
            try:
                await asyncio.wait_for(entered.wait(), 2)
                task.cancel()
                await asyncio.sleep(0)
                assert not task.done() and not any(e[0] == "finish" for e in events)
            finally:
                resume.set()
        error = {"cancel": asyncio.CancelledError, "broken": OSError, "meter_error": RuntimeError}.get(outcome)
        if error:
            with pytest.raises(error):
                await task
        else:
            await task

    asyncio.run(exercise())
    combined = outcome not in ("denied", "broken", "disabled")
    terminal = {"denied": "rejected", "broken": "interrupted"}.get(outcome, "completed")
    assert events == [(terminal, combined), ("finish", combined and outcome != "meter_error")]
    first, last = run.repo.calls
    assert first["request_id"] == last["request_id"]
    assert last["operation_id"] == "result-1" and last["owner_user_id"] == OWNER
    assert last["http_status"] == (403 if outcome == "denied" else 200)
    assert last["outcome"] == ("delivery_interrupted" if outcome == "broken" else "response_finished")
    assert run.request.app.state.entitlement_observation_degraded == (outcome == "observation_error")
    assert "rf_finish_observation" not in scope["state"]


@pytest.mark.parametrize("outcome", ["member", "revoked", "tier_failure", "ack_failure", "rebind_failure"])
def test_rf_received_and_tier_share_checkout_but_rebind_in_fresh_transaction(isolated_start, monkeypatch, outcome):
    from app.entitlement_middleware import EntitlementAccessMiddleware
    from app.services import entitlement_catalog
    from app.services.entitlement_repository import EntitlementRepository
    from starlette.responses import JSONResponse
    from task_usage import entitlement_access, entitlements

    run = isolated_start
    scope = dict(run.request.scope, method="POST", path="/api/v1/predict")
    repo = EntitlementRepository(run.repo.dsn)
    seen, sent = [], []
    if outcome == "ack_failure":
        run.lose_ack = 1

    def record(conn, **values):
        assert conn.actor == values["owner_user_id"] == OWNER
        run.log.append(values["phase"])
        seen.append((conn, values))

    def catalog(conn, *, owner):
        assert conn is seen[0][0] and conn.actor == owner == OWNER
        assert run.log == ["borrow", "owner", "received", "commit", "owner"]
        run.log.append("catalog")

    def membership(conn, *, owner_user_id):
        assert conn is seen[0][0] and conn.actor == owner_user_id == OWNER
        assert run.log[-1] == "catalog"
        run.log.append("membership")
        if outcome == "tier_failure":
            raise RuntimeError("live tier unavailable")
        return {"tier": "member"} if outcome == "member" else None

    if outcome == "rebind_failure":
        def fail_rebind():
            conn = seen[0][0]
            original = conn.execute

            def once(*args):
                # A separate terminal checkout can bind its owner normally.
                monkeypatch.setattr(conn, "execute", original)
                raise RuntimeError("cannot restore RLS")

            monkeypatch.setattr(conn, "execute", once)
        run.commits[1] = fail_rebind

    monkeypatch.setattr(entitlements, "record_request", record)
    monkeypatch.setattr(entitlement_catalog, "check_catalog", catalog)
    monkeypatch.setattr(entitlement_access, "resolve_billing_membership", membership)

    async def app(scope, receive, send):
        assert outcome == "member" and run.log[-1] == "return"
        await JSONResponse({})(scope, receive, send)

    async def send(message):
        if message["type"] == "http.response.start":
            sent.append(message["status"])

    asyncio.run(EntitlementAccessMiddleware(app, repository=repo)(scope, None, send))
    assert sent == [{"member": 200, "revoked": 403}.get(outcome, 503)]
    if outcome == "ack_failure":
        assert run.log == ["borrow", "owner", "received", "commit", "return"]
    else:
        assert run.log.count("borrow") == run.log.count("return") == 2
        assert run.log[-5:] == ["borrow", "owner", "finished", "commit", "return"]
        assert seen[0][1]["request_id"] == seen[1][1]["request_id"]
        assert seen[1][1]["http_status"] == sent[0]
