"""No listeners, databases, model files or workers. Exercise real FIFO admission."""
import asyncio
from contextlib import nullcontext
from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
from pathlib import Path
import sys
from threading import BoundedSemaphore, Event
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID, uuid4

from fastapi import HTTPException, Request
import pytest
from starlette.responses import JSONResponse

from app.auth.context import Identity, current_identity, user_context
from app.auth.openscience_delegation_dev import CancelPrediction, Delegations
from app.services import prediction_queue, predictor


@pytest.fixture
def gate(monkeypatch, tmp_path):
    path = Path(__file__).resolve().parents[2] / "scripts/ci/dev9001_chain/mixed_gate.py"
    if not path.is_file():
        pytest.skip("The disposable chain is outside the backend-only image")
    monkeypatch.setitem(sys.modules, "tg", SimpleNamespace(TgCheck=None, live_grant=lambda _: True, require=None))
    spec = importlib.util.spec_from_file_location("isolated_mixed_gate", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.ROOT = tmp_path
    module.authorize_prediction_start = lambda owner: True
    (tmp_path / "controlled").touch()
    probe = Mock()
    probe.partial.return_value = False
    probe.bind.side_effect = lambda *_: nullcontext()
    return module.Gate(probe, str(uuid4()))


def actor(owner=None):
    return Identity(owner or str(uuid4()), str(uuid4()), str(uuid4()))


_NUMERIC_PROFILE = ("DEV9001_DISPOSABLE_CI", "DEV9001_CHAIN_MIXED", "DEV9001_CHAIN_NINE",
                    "DEV9001_CHAIN_PARALLEL_METERING", "NEXPOLY_CAPACITY20_CATALOG",
                    "NEXPOLY_CAPACITY20_RF_START", "NEXPOLY_CAPACITY20_PIPELINE")


@pytest.mark.parametrize("missing", [None, *_NUMERIC_PROFILE])
def test_numeric_fifo_is_exclusive_to_the_disposable_nine_profile(monkeypatch, missing):
    for flag in _NUMERIC_PROFILE:
        monkeypatch.setenv(flag, "1")
    if missing:
        monkeypatch.delenv(missing)
    slots = prediction_queue.PredictionQueue(12, 1, workers=8, split=True).compute_slots
    assert isinstance(slots, BoundedSemaphore if missing else prediction_queue._FifoComputeSlots)
    assert all(slots.acquire(False) for _ in range(8))
    assert not slots.acquire(False)
    for _ in range(8):
        slots.release()
    with pytest.raises(ValueError):
        slots.release()


def test_numeric_handoff_prevents_reacquisition_ahead_of_waiters(monkeypatch):
    slots = prediction_queue._FifoComputeSlots(1)
    assert slots.acquire(False)
    waiting, resume = [Event(), Event()], [Event(), Event()]
    positions = iter(range(2))

    class PausedWake(Event):
        def wait(self, timeout=None):
            i = next(positions)
            waiting[i].set()
            assert super().wait(3)
            assert resume[i].wait(3)
            return True

    monkeypatch.setattr(prediction_queue, "Event", PausedWake)
    with ThreadPoolExecutor(2) as executor:
        calls = []
        for signal in waiting:
            calls.append(executor.submit(slots.acquire))
            assert signal.wait(3)
        for i, call in enumerate(calls):
            slots.release()
            # The released permit belongs to the oldest waiter even if its
            # thread has not resumed. New forest calls cannot steal it.
            assert not slots.acquire(False)
            assert slots.available_count() == 0
            resume[i].set()
            assert call.result(3)
        slots.release()
    assert not slots._waiters and slots._value == 1


@pytest.mark.parametrize("race", ["timeout", "released", "interrupted"])
def test_early_exit_from_numeric_wait_never_leaks_a_permit(monkeypatch, race):
    slots = prediction_queue._FifoComputeSlots(1)
    assert slots.acquire(False)

    class RacingWake(Event):
        def wait(self, timeout=None):
            if race != "timeout":
                slots.release()
            if race == "interrupted":
                raise RuntimeError("interrupted")
            return False

    monkeypatch.setattr(prediction_queue, "Event", RacingWake)
    if race == "interrupted":
        with pytest.raises(RuntimeError, match="interrupted"):
            slots.acquire(timeout=1)
    else:
        assert not slots.acquire(timeout=1)
    if race == "timeout":
        slots.release()
    assert not slots._waiters and slots._value == 1


def test_nine_cold_burst_fills_workers_but_cannot_oversubscribe_the_first_wave(gate, monkeypatch):
    for flag in _NUMERIC_PROFILE:
        monkeypatch.setenv(flag, "1")
    queue = type(gate.queue)(capacity=12, timeout=120, workers=8, split=True,
                             dispatch_limit=10, early_handoff=True)
    tickets = [queue.register(str(uuid4())) for _ in range(20)]
    assert queue._running == 8 and list(queue._pending) == tickets[8:]
    for i in range(8):
        assert queue.compute_slots.acquire(False)
        queue.handoff(tickets[i])
        # Fill each open preparation place, except when the last numeric
        # permit has been taken. Keep those remaining tickets cancellable.
        assert list(queue._pending) == tickets[min(9+i,15):]
    assert queue._running == 7
    assert queue.cancel(tickets[15].owner, tickets[15].request_id)
    for _ in range(8):
        queue.compute_slots.release()
        queue.numeric_call_finished()
        assert queue._running == 8 and list(queue._pending) == tickets[17:]
    assert tickets[15].state == "cancelled" and tickets[16].state == "running"
    for ticket in tickets:
        queue.release(ticket)
    assert not queue._owners and not queue._pending and not queue._running


@pytest.mark.parametrize(("free", "budget"), [(0, 0), (1, 8), (4, 8), (6, 8), (8, 8)])
def test_nine_preparation_tracks_free_workers_without_borrowing(gate, monkeypatch, free, budget):
    for flag in _NUMERIC_PROFILE:
        monkeypatch.setenv(flag, "1")
    queue = type(gate.queue)(capacity=12, timeout=120, workers=8, split=True,
                             dispatch_limit=10, early_handoff=True)
    slots = queue.compute_slots
    for _ in range(8 - free):
        assert slots.acquire(False)
    tickets = [queue.register(str(uuid4())) for _ in range(20)]
    assert slots.available_count() == free and queue._running == budget
    assert list(queue._pending) == tickets[budget:]
    assert queue.cancel(tickets[budget].owner, tickets[budget].request_id)
    expired = tickets[budget+1]
    expired.submitted -= 121
    for _ in range(free):
        assert slots.acquire(False)
    queue.numeric_call_finished()
    assert queue._running == budget
    slots.release()
    queue.numeric_call_finished()
    assert queue._running == 8
    # A full pool does not revoke tickets that are already running.
    assert all(t.state == "running" for t in tickets[:budget])
    for _ in range(7):
        slots.release()
    for ticket in tickets:
        queue.release(ticket)
    assert expired.state == "timed_out" and tickets[budget].state == "cancelled"
    assert not queue._owners and not queue._running and slots.available_count() == 8


@pytest.mark.parametrize("feature", [True, False])
def test_completed_numeric_call_wakes_fifo_before_owner_settlement(gate, monkeypatch, feature):
    # Use the actual rehearsal limits. Seven permits are already in use.
    queue = type(gate.queue)(capacity=12, timeout=120, workers=8, split=True,
                             dispatch_limit=10, early_handoff=True)
    monkeypatch.setattr(prediction_queue, "prediction_queue", queue)
    active = [queue.register(str(uuid4())) for _ in range(8)]
    for ticket in active[:-1]:
        assert queue.compute_slots.acquire(blocking=False)
        queue.handoff(ticket)
    last = active[-1]
    if not feature:
        queue.handoff(last)
    waiting = []

    def compute(*_):
        assert not queue.compute_slots.acquire(blocking=False)
        waiting.extend(queue.register(str(uuid4())) for _ in range(12))
        assert all(t.state == "queued" and not t.notification.done() for t in waiting)
        with pytest.raises(HTTPException, match="channel_capacity"):
            queue.register(str(uuid4()))
        assert queue.cancel(waiting[0].owner, waiting[0].request_id)
        return 42

    fn = predictor.smiles_to_features if feature else predictor._predict_property
    with user_context(Identity(last.owner)):
        assert predictor._compute(SimpleNamespace(call=compute), last, fn, renew=Mock() if feature else None) == 42
    assert waiting[0].state == "cancelled"
    assert all(t.state == "running" and t.notification.done() for t in waiting[1:11])
    assert queue._running == 10 and waiting[-1].state == "queued"
    assert queue.status(last.owner, last.request_id)["state"] == "running"
    with pytest.raises(HTTPException, match="user_capacity"):
        queue.register(last.owner)
    for ticket in active[:-1]:
        queue.compute_slots.release()
    for ticket in active + waiting:
        queue.release(ticket)
    assert not queue._owners and not queue._running


def test_first_permit_recheck_does_not_wake_fifo(gate, monkeypatch):
    queue = gate.queue
    monkeypatch.setattr(prediction_queue, "prediction_queue", queue)
    current = queue.register(str(uuid4()))
    for _ in range(8):
        assert queue.compute_slots.acquire(blocking=False)
    waiting = queue.register(str(uuid4()))
    acquire = queue.compute_slots.acquire

    def wake(*args, **kwargs):
        if "timeout" in kwargs:
            queue.compute_slots.release()
        return acquire(*args, **kwargs)

    def revoke():
        assert waiting.state == "queued" and not waiting.notification.done()
        raise HTTPException(403, "revoked")

    monkeypatch.setattr(queue.compute_slots, "acquire", wake)
    pool = SimpleNamespace(call=lambda *_: pytest.fail("revoked request reached a worker"))
    with pytest.raises(HTTPException, match="revoked"):
        predictor._compute(pool, current, predictor.smiles_to_features, renew=revoke)
    assert waiting.state == "queued" and current.timings.renew_count == 1
    queue.release(current)
    assert waiting.state == "running"
    queue.release(waiting)
    for _ in range(7):
        queue.compute_slots.release()


def cancellation_case():
    service = Delegations(SimpleNamespace(connection=lambda: nullcontext(None)), "test", b"gateway", None,
                          environment="dev-9001", workspaces=set())
    body = CancelPrediction(action="cancel", agent_session="a"*43, agent_origin="test", operation_id=uuid4(),
                            operation_token="b"*43)
    grant = dict(handoff_id=uuid4(), owner_id=uuid4(), login_id=uuid4(), operation_id=body.operation_id,
                 tool="predict_polymer_properties")
    service.lookup = Mock(return_value=(grant, None))
    service.live_handoff = Mock(return_value={"handoff_id": str(grant["handoff_id"])})
    return service, body, grant


def test_assistant_cancellation_is_bound_to_handoff_and_operation():
    service, body, grant = cancellation_case()
    assert service.cancellation_identity(body).request_id == str(grant["operation_id"])
    for changed in (dict(operation_id=uuid4()), dict(agent_origin="another")):
        with pytest.raises(HTTPException):
            service.cancellation_identity(body.model_copy(update=changed))
    service.live_handoff.return_value = {"handoff_id": str(uuid4())}
    with pytest.raises(HTTPException):
        service.cancellation_identity(body)


async def post(gate, who, lane, app, granted=lambda: True, *, headers=()):
    scope = dict(type="http", method="POST", path="/api/v1/predict",
                 state={"revalidate_delegation": granted},
                 headers=[(b"x-prediction-request-id", who.request_id.encode()), *headers])
    body = [b"one", b"two"]
    messages = []

    async def receive():
        if body:
            return {"type": "http.request", "body": body.pop(0), "more_body": bool(body)}
        await asyncio.Future()

    async def send(message):
        messages.append(message)

    with user_context(who):
        await gate.wrap(app, lane=lane)(scope, receive, send)
    return messages[0]["status"], json.loads(messages[1]["body"])


async def command(gate, who, method, key):
    with user_context(who):
        response = await gate.command(Request({"type": "http", "method": method}), UUID(key))
        return json.loads(response.body)


async def until(check):
    async with asyncio.timeout(3):
        while not check():
            await asyncio.sleep(.005)


@pytest.mark.parametrize("outcome", ["ok", "cleanup_error", "denied", "cancelled"])
def test_continuous_post_waits_for_actual_release_before_registration(gate, tmp_path, outcome):
    async def exercise():
        (tmp_path / "controlled").unlink()
        gate._continuous = True
        first = actor()
        second = Identity(first.user_id, first.session_id, str(uuid4()))
        handoff = (b"x-dev9001-tg-handoff", str(uuid4()).encode())
        previous = (b"x-dev9001-previous-prediction", first.request_id.encode())
        delivered, finish = asyncio.Event(), asyncio.Event()
        calls = []

        async def metered(scope, receive, send):
            calls.append(current_identity())
            scope["state"].update(rf_settle_start_ns=1, rf_settled_ns=2, rf_checked_ns=3)
            status = 403 if outcome == "denied" else 200
            await JSONResponse({}, status_code=status)(scope, receive, send)
            if len(calls) == 1:
                delivered.set()
                await finish.wait()
                if outcome == "cleanup_error":
                    raise RuntimeError("after body")

        first_post = asyncio.create_task(post(gate, first, "portal", metered, headers=[handoff]))
        await delivered.wait()
        for who, headers in ((actor(), [handoff, previous]), (actor(first.user_id), [handoff, previous]),
                             (second, [previous]), (second, [handoff, previous, previous])):
            assert (await post(gate, who, "portal", metered, headers=headers))[0] == 409
        follow = asyncio.create_task(post(gate, second, "portal", metered, headers=[handoff, previous]))
        await asyncio.sleep(0)
        assert not follow.done() and calls == [first] and len(gate.records) == 1
        if outcome == "cancelled":
            follow.cancel()
            with pytest.raises(asyncio.CancelledError):
                await follow
        finish.set()
        if outcome == "cleanup_error":
            with pytest.raises(RuntimeError, match="after body"):
                await first_post
        else:
            await first_post
        if outcome == "ok":
            assert (await follow)[0] == 200 and calls == [first, second]
            prior, current = gate.report()
            assert current["previous_key"] == prior["key"]
            assert prior["ended_ns"] <= prior["released_ns"] <= current["submitted_ns"]
            assert current["release_wait_ns"] > 0
            stale = Identity(first.user_id, first.session_id, str(uuid4()))
            assert (await post(gate, stale, "portal", metered, headers=[handoff, previous]))[0] == 409
        elif outcome != "cancelled":
            assert (await follow)[0] == 409 and calls == [first]
        assert handoff[1].decode() not in json.dumps(gate.report())
        assert not gate.active and not gate.queue._owners

    asyncio.run(asyncio.wait_for(exercise(), timeout=5))


def test_authenticated_abort_before_gateway_post_never_registers_or_meters(gate):
    async def exercise():
        service, body, grant = cancellation_case()
        who = Identity(str(grant["owner_id"]), str(grant["login_id"]), str(body.operation_id))
        gate.queue.register = Mock(wraps=gate.queue.register)

        async def metered(*args):
            pytest.fail("An already cancelled prediction reached metering")

        assert gate.cancel_assistant(service.cancellation_identity(body))
        assert not gate.cancel_assistant(service.cancellation_identity(body))
        assert await post(gate, who, "assistant", metered) == (409, {"detail": {"code": "prediction_cancelled"}})
        assert not gate.cancel_assistant(who)
        assert await post(gate, who, "assistant", metered) == (409, {"detail": {"code": "duplicate_prediction_id"}})
        gate.queue.register.assert_not_called()
        gate.probe.bind.assert_not_called()
        row, = gate.report()
        assert (row["owner"], row["key"], row["cancel_source"]) == (who.user_id, who.request_id, "router")
        assert row["state"] == "cancelled" and row["status"] == 409 and row["ended_ns"]
        assert row["dispatched_ns"] is row["started_ns"] is None
        assert not gate.active and not gate._early_cancels

    asyncio.run(exercise())


@pytest.mark.parametrize("different", ["owner", "session", "operation", "lane"])
def test_early_abort_only_matches_its_own_assistant_operation(gate, different):
    async def exercise():
        who = actor()
        other = Identity(str(uuid4()) if different == "owner" else who.user_id,
                         str(uuid4()) if different == "session" else who.session_id,
                         str(uuid4()) if different == "operation" else who.request_id)

        async def metered(scope, receive, send):
            await JSONResponse({})(scope, receive, send)

        assert gate.cancel_assistant(who)
        lane = "portal" if different == "lane" else "assistant"
        assert await post(gate, other, lane, metered) == (200, {})
        if different in ("owner", "operation"):
            assert await post(gate, who, "assistant", metered) == (409, {"detail": {"code": "prediction_cancelled"}})
        gate.probe.bind.assert_called_once()

    asyncio.run(exercise())


def test_same_uuid_across_owners_never_cancels_running_or_finished_assistant(gate):
    async def exercise():
        who = actor()
        g = Identity(gate.interrupt_owner, str(uuid4()), who.request_id)
        release = asyncio.Event()

        async def assistant(scope, receive, send):
            await release.wait()
            await JSONResponse({})(scope, receive, send)

        async def portal(scope, receive, send):
            await release.wait()
            await JSONResponse({"detail": {"code": "prediction_cancelled"}}, status_code=409)(scope, receive, send)

        first = asyncio.create_task(post(gate, who, "assistant", assistant))
        await until(lambda: gate.probe.bind.called)
        second = asyncio.create_task(post(gate, g, "portal", portal))
        await until(lambda: gate.probe.hold_for_cancel.called)
        first_id, second_id = (call.args[0] for call in gate.probe.bind.call_args_list)
        assert first_id == who.request_id and first_id != second_id
        gate.probe.hold_for_cancel.assert_called_once_with(second_id)
        assert not gate.cancel_assistant(who)
        assert not gate.cancel_assistant(g)
        gate.probe.partial.return_value = True
        assert await command(gate, g, "DELETE", g.request_id) == {"state": "cancelled"}
        gate.probe.cancel.assert_called_once_with(second_id)
        release.set()
        assert await first == (200, {})
        assert (await second)[0] == 409
        assert not gate.cancel_assistant(who)
        assert not gate._early_cancels and not gate.active
        assert [(r["owner"], r["key"], r["state"]) for r in gate.report()] == [
            (who.user_id, who.request_id, "succeeded"), (g.user_id, g.request_id, "cancelled")]

    asyncio.run(exercise())


def test_shared_fifo_queued_revocation_and_both_cancellations_precede_metering(gate):
    async def exercise():
        release = asyncio.Event()
        entered = []

        async def metered(scope, receive, send):
            entered.append((await receive())["body"])
            await release.wait()
            await JSONResponse({})(scope, receive, send)

        users = [actor() for _ in range(20)]
        a, b, k = users[8:11]
        valid = True
        tasks = [asyncio.create_task(post(gate, user, "portal" if i % 2 == 0 and user != a else "assistant",
                                         metered, (lambda: valid) if user == a else (lambda: True)))
                 for i, user in enumerate(users)]
        await until(lambda: len(entered) == 8 and len(gate.report()) == 20)
        assert len(gate.queue._pending) == 12 and gate.queue._running == 8
        assert (await command(gate, k, "GET", k.request_id))["state"] == "queued"
        assert (await command(gate, k, "GET", b.request_id)) == {"state": "idle"}
        with pytest.raises(HTTPException):
            await command(gate, k, "DELETE", b.request_id)
        assert not gate.cancel_assistant(Identity(b.user_id, str(uuid4()), b.request_id))
        assert not gate.cancel_assistant(k)
        assert gate.cancel_assistant(b)
        assert await command(gate, k, "DELETE", k.request_id) == {"state": "cancelled"}
        valid = False
        assert await tasks[8] == (403, {"detail": {"code": "workspace_denied"}})
        for task in tasks[9:11]:
            status, body = await task
            assert status == 409 and body["detail"]["code"] == "prediction_cancelled"
        assert len(entered) == 8
        release.set()
        await asyncio.gather(*tasks)
        assert entered == [b"onetwo"] * 17
        rows = gate.report()
        assert [r["state"] for r in rows[8:11]] == ["revoked", "cancelled", "cancelled"]
        assert all(not r["started_ns"] and not r["dispatched_ns"] for r in rows[8:11])
        dispatched = [r["dispatched_ns"] for r in rows if r["state"] == "succeeded"]
        assert dispatched == sorted(dispatched)
        assert not gate.active and not gate.queue._owners and gate.queue._running == 0

    asyncio.run(exercise())


@pytest.mark.parametrize("portal_state", ["running", "queued"])
@pytest.mark.parametrize("outcome", ["released", "cancelled", "revoked", "task_cancelled"])
def test_same_login_assistant_waits_outside_fifo_for_portal(gate, tmp_path, portal_state, outcome):
    (tmp_path / "controlled").unlink()  # The dual wave precedes the controlled cancellation wave.

    async def exercise():
        portal = actor()
        owner, login = portal.user_id, portal.session_id
        assistant = Identity(owner, login, str(uuid4()))
        blockers = [gate.queue.register(str(uuid4())) for _ in range(8 if portal_state == "queued" else 0)]
        admitted, metered = [], []
        register = gate.queue.register
        release = asyncio.Event()
        granted = True

        def record_admission(*args, **kwargs):
            ticket = register(*args, **kwargs)
            admitted.append(str(ticket.request_id))
            return ticket

        gate.queue.register = record_admission

        async def execute(scope, receive, send):
            who = current_identity()
            metered.append((who, (await receive())["body"]))
            if who == portal:
                await release.wait()
            await JSONResponse({})(scope, receive, send)

        first = asyncio.create_task(post(gate, portal, "portal", execute))
        await until(lambda: bool(metered) if not blockers else bool(gate.queue._pending))
        assert gate.queue.status(owner, UUID(portal.request_id))["state"] == portal_state

        # Neither a second portal request nor a fresh login can take the vacant follower position.
        for who, lane in ((Identity(owner, login, str(uuid4())), "portal"), (actor(owner), "assistant")):
            status, body = await post(gate, who, lane, execute)
            assert status == 429 and body["detail"]["code"] == "user_capacity"
            assert not gate._followers

        second = asyncio.create_task(post(gate, assistant, "assistant", execute, lambda: granted))
        await until(lambda: owner in gate._followers)
        status, body = await post(gate, Identity(owner, login, str(uuid4())), "assistant", execute)
        assert status == 429 and body["detail"]["code"] == "user_capacity"
        assert not second.done() and admitted == [portal.request_id]
        assert gate.queue.status(owner, UUID(assistant.request_id)) == {"state": "idle"}
        assert len(gate.queue._pending) == (1 if blockers else 0)

        if outcome == "cancelled":
            assert gate.cancel_assistant(assistant)
            assert await second == (409, {"detail": {"code": "prediction_cancelled"}})
        elif outcome == "revoked":
            granted = False
            assert await second == (403, {"detail": {"code": "workspace_denied"}})
        elif outcome == "task_cancelled":
            second.cancel()
            with pytest.raises(asyncio.CancelledError):
                await second

        assert not first.done() and admitted == [portal.request_id]
        assert gate.queue.status(owner, UUID(portal.request_id))["state"] == portal_state
        if outcome != "released":
            assert not gate._followers
        for ticket in blockers:
            gate.queue.release(ticket)
        await until(lambda: bool(metered))
        assert metered == [(portal, b"onetwo")]
        assert admitted == [portal.request_id]
        release.set()
        assert await first == (200, {})
        if outcome == "released":
            assert await second == (200, {})
            assert admitted == [portal.request_id, assistant.request_id]
            assert metered == [(portal, b"onetwo"), (assistant, b"onetwo")]
            row, = (r for r in gate.report() if r["key"] == assistant.request_id)
            assert row["owner_wait_ns"] > 0 and row["state"] == "succeeded"
        else:
            assert admitted == [portal.request_id] and metered == [(portal, b"onetwo")]
        assert gate.probe.bind.call_count == len(metered)
        assert not gate._followers and not gate.active and not gate.queue._owners
        assert not gate.queue._pending and gate.queue._running == 0

    asyncio.run(asyncio.wait_for(exercise(), timeout=5))


def test_uncontrolled_running_portal_status_does_not_require_partial_probe(gate, tmp_path):
    (tmp_path / "controlled").unlink()
    gate.probe = SimpleNamespace(bind=gate.probe.bind)

    async def exercise():
        who = actor(gate.interrupt_owner)
        started, release = asyncio.Event(), asyncio.Event()

        async def portal(scope, receive, send):
            started.set()
            await release.wait()
            await JSONResponse({})(scope, receive, send)

        task = asyncio.create_task(post(gate, who, "portal", portal))
        try:
            await asyncio.wait_for(started.wait(), 2)
            # An unrelated controlled round must not affect this active record.
            (tmp_path / "controlled").touch()
            status = await command(gate, who, "GET", who.request_id)
            assert status["state"] == "running" and "partial" not in status
            with pytest.raises(HTTPException, match="prediction_not_queued"):
                await command(gate, who, "DELETE", who.request_id)
        finally:
            release.set()
            assert await task == (200, {})
        assert await command(gate, who, "GET", who.request_id) == {"state": "idle"}

    asyncio.run(exercise())


def test_running_portal_abort_requires_matching_owner_and_partial_execution(gate):
    async def exercise():
        g = actor(gate.interrupt_owner)
        ready = asyncio.Event()
        gate.probe.cancel.side_effect = lambda key: ready.set()

        async def execute(scope, receive, send):
            await ready.wait()
            await JSONResponse({"detail": {"code": "prediction_cancelled"}}, status_code=409)(scope, receive, send)

        task = asyncio.create_task(post(gate, g, "portal", execute))
        await until(lambda: gate.probe.hold_for_cancel.called)
        with pytest.raises(HTTPException):
            await command(gate, g, "DELETE", g.request_id)
        gate.probe.partial.return_value = True
        with pytest.raises(HTTPException):
            await command(gate, actor(g.user_id), "DELETE", g.request_id)
        assert (await command(gate, g, "GET", g.request_id))["partial"]
        assert await command(gate, g, "DELETE", g.request_id) == {"state": "cancelled"}
        assert (await task)[0] == 409
        assert gate.report()[0]["state"] == "cancelled"
        assert await command(gate, g, "GET", g.request_id) == {"state": "idle"}

    asyncio.run(exercise())


def test_authority_failure_before_delivery_keeps_response_closed(gate, monkeypatch, capsys):
    async def exercise():
        original = gate.wrap

        def guarded(app, *, lane):
            async def run(scope, receive, send):
                async def check(message):
                    if message.get("status") == 200:
                        raise HTTPException(503, {"code": "authority_unavailable"}) from ValueError("private reason")
                    await send(message)
                await original(app, lane=lane)(scope, receive, check)
            return run

        monkeypatch.setattr(gate, "wrap", guarded)
        result = await post(gate, actor(), "portal", JSONResponse({"must_not_pass": True}))
        assert result == (503, {"detail": {"code": "authority_unavailable"}})
        log = capsys.readouterr().out
        assert "RF failure" in log and "ValueError" in log and "private reason" not in log
        assert not gate.active and gate.report()[0]["state"] == "failed"

    asyncio.run(exercise())


@pytest.fixture
def portal_check():
    script = Path(__file__).resolve().parents[2] / "scripts/ci/dev9001_chain/tg.py"
    if not script.is_file():
        pytest.skip("The disposable chain is outside the backend-only image")
    spec = importlib.util.spec_from_file_location("portal_check", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("locked,live", [(False, True), (True, False), (True, True)])
def test_portal_requires_both_lock_and_fresh_login_after_wait(portal_check, locked, live):
    owner, login, handoff = (uuid4() for _ in range(3))
    conn = Mock()
    conn.pipeline.return_value = nullcontext()
    conn.execute.side_effect = [
        Mock(**{"fetchone.return_value": row}) for row in (
            {"allowed": True}, {"binding": str(owner)} if locked else None, {"ok": 1} if live else None)]
    auth = SimpleNamespace(connection=lambda: nullcontext(conn))
    tier = Mock(return_value="member")
    assert portal_check._bound_member(auth, owner, login, handoff, ("portal", "agent"), tier) == (locked and live)
    assert tier.call_count == int(locked and live)
    first, second = conn.execute.call_args_list[1:]
    assert "FOR SHARE OF u,s" in first.args[0] and "lock_workspace" in first.args[0]
    assert "s.expires_at>clock_timestamp()" in second.args[0] and second.args[1][2] == login


def test_withdrawn_at_final_send_records_the_denial(gate, portal_check, monkeypatch):
    async def metered(scope, receive, send):
        await JSONResponse({"result": "withheld"})(scope, receive, send)

    check = portal_check.TgCheck.__new__(portal_check.TgCheck)
    check.predict = gate.wrap(metered, lane="portal")
    monkeypatch.setattr(portal_check, "live_grant", Mock(side_effect=[True, False]))
    outer = SimpleNamespace(wrap=lambda app, lane: check)
    assert asyncio.run(post(outer, actor(), "portal", metered)) == (403, {"detail": {"code": "workspace_denied"}})
    row, = gate.report()
    assert row["status"] == 403 and row["state"] == "revoked"
    assert not gate.active


def test_portal_limiter_waits_outside_threads_and_releases_on_error(gate, monkeypatch):
    async def exercise():
        entered, leave = asyncio.Event(), asyncio.Event()
        calls = []

        async def occupied(check, *args):
            calls.append(check)
            if len(calls) == 12:
                entered.set()
            await leave.wait()
            return check(*args)

        monkeypatch.setitem(gate.portal_check.__func__.__globals__, "run_sync", occupied)
        tasks = [asyncio.create_task(gate.portal_check(lambda: True)) for _ in range(10)]
        waiting = asyncio.create_task(gate.portal_check(lambda: False))
        await asyncio.sleep(0)
        assert len(calls) == 10 and not waiting.done()
        tasks.extend(asyncio.create_task(gate.portal_check(lambda: True, priority=True)) for _ in range(2))
        await asyncio.wait_for(entered.wait(), 2)
        urgent = asyncio.create_task(gate.portal_check(lambda: False, priority=True))
        await asyncio.sleep(0)
        assert len(calls) == 12 and not urgent.done()
        urgent.cancel()
        with pytest.raises(asyncio.CancelledError):
            await urgent
        await asyncio.sleep(0)
        assert len(calls) == 12 and not waiting.done()
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        leave.set()
        assert all(await asyncio.gather(*tasks))
        with pytest.raises(RuntimeError):
            await gate.portal_check(Mock(side_effect=RuntimeError))
        assert await gate.portal_check(lambda: True)
        assert len(calls) == 14

    asyncio.run(exercise())


def test_entry_and_dispatch_record_distinct_ordinary_waits(gate, portal_check, monkeypatch):
    from time import monotonic_ns

    checks = []

    def grant(request, *, delivery=False):
        checks.append(monotonic_ns())
        if not delivery:
            request.state.rf_grant_stamps = checks[-1], monotonic_ns(), monotonic_ns()
        return True

    monkeypatch.setitem(gate.admit.__globals__, "live_grant", grant)
    monkeypatch.setattr(portal_check, "live_grant", grant)
    check = portal_check.TgCheck.__new__(portal_check.TgCheck)
    check.gate = gate
    check.predict = gate.wrap(JSONResponse({}), lane="portal")
    outer = SimpleNamespace(wrap=lambda app, lane: check)
    assert asyncio.run(post(outer, actor(), "portal", None)) == (200, {})
    row, = gate.report()
    assert len(checks) == 3 and (row["entry_worker_ns"], row["worker_ns"]) == tuple(checks[:2])
    stamps = ("entry entry_gate entry_limiter entry_token entry_worker submitted dispatched "
              "awake wake_gate wake_limiter wake_token worker catalog grant started ended")
    values = [row[key+"_ns"] for key in stamps.split()]
    assert values == sorted(values)


@pytest.mark.parametrize("reserved_slots", [2, 4, 6])
def test_delivery_and_cancel_have_reserved_thread_tokens_and_can_spill_over(gate, reserved_slots):
    from threading import Event
    from anyio import CapacityLimiter
    from anyio.to_thread import current_default_thread_limiter

    async def exercise():
        loop = asyncio.get_running_loop()
        shared = current_default_thread_limiter()
        original = shared.total_tokens
        reserved = CapacityLimiter(reserved_slots)
        isolated = type(gate)(gate.probe, gate.interrupt_owner, priority_limiter=reserved)
        blocked = Event()
        started = [asyncio.Event() for _ in range(reserved_slots)]
        holders = [object() for _ in range(24 - reserved_slots)]
        tasks = []

        def pause(i):
            loop.call_soon_threadsafe(started[i].set)
            assert blocked.wait(5)
            return True

        try:
            shared.total_tokens = len(holders)
            for holder in holders:
                shared.acquire_on_behalf_of_nowait(holder)
            # A queued ordinary check cannot take a reserved thread.
            trace = {}
            ordinary = asyncio.create_task(isolated.portal_check(lambda: True, schedule=trace))
            tasks.append(ordinary)
            for i in range(reserved_slots):
                tasks.append(asyncio.create_task(isolated.portal_check(pause, i, priority=True)))
            await asyncio.wait_for(asyncio.gather(*(s.wait() for s in started)), 2)
            assert not ordinary.done() and shared.borrowed_tokens + reserved.borrowed_tokens == 24
            assert trace.keys() == {"gate_ns", "limiter_ns"}
            ordinary.cancel()
            with pytest.raises(asyncio.CancelledError):
                await ordinary
            shared.release_on_behalf_of(holders.pop())
            # Exhausting the reserve must not stall another urgent check.
            assert await asyncio.wait_for(isolated.portal_check(lambda: True, priority=True), 2)
            assert reserved.borrowed_tokens == reserved_slots
            blocked.set()
            assert all(await asyncio.gather(*tasks[1:]))
            with pytest.raises(RuntimeError):
                await isolated.portal_check(Mock(side_effect=RuntimeError), priority=True)
            assert reserved.borrowed_tokens == 0
            assert await isolated.portal_check(lambda: True, priority=True)
        finally:
            blocked.set()
            for holder in holders:
                shared.release_on_behalf_of(holder)
            shared.total_tokens = original
            await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(exercise())


def test_dispatch_can_use_overflow_without_taking_final_delivery_slots(gate):
    from anyio import CapacityLimiter
    from anyio.to_thread import current_default_thread_limiter

    async def exercise():
        shared = current_default_thread_limiter()
        original = shared.total_tokens
        overflow, priority = CapacityLimiter(2), CapacityLimiter(4)
        isolated = type(gate)(gate.probe, gate.interrupt_owner, priority_limiter=priority,
                              dispatch_limiter=overflow)
        holders = []
        tasks = []

        def capacity():
            return tuple(pool.borrowed_tokens for pool in (shared, overflow, priority))

        def fill(pool):
            for _ in range(pool.total_tokens):
                owner = object()
                pool.acquire_on_behalf_of_nowait(owner)
                holders.append((pool, owner))

        shared.total_tokens = 18
        try:
            assert await isolated.portal_check(capacity, dispatched=True, schedule={}) == (1, 0, 0)
            fill(shared)
            tasks.append(asyncio.create_task(isolated.portal_check(capacity, schedule={})))
            async with asyncio.timeout(2):
                while not shared.statistics().tasks_waiting:
                    await asyncio.sleep(0)
            trace = {}
            assert await isolated.portal_check(capacity, dispatched=True, schedule=trace) == (18, 1, 0)
            assert trace["gate_ns"] <= trace["limiter_ns"] <= trace["token_ns"]
            assert await isolated.portal_check(capacity, priority=True) == (18, 0, 1)
            fill(overflow)
            tasks.append(asyncio.create_task(isolated.portal_check(capacity, dispatched=True, schedule={})))
            async with asyncio.timeout(2):
                while not overflow.statistics().tasks_waiting:
                    await asyncio.sleep(0)
            assert not any(t.done() for t in tasks)
            assert priority.statistics().tasks_waiting == 0
            assert await isolated.portal_check(capacity, priority=True) == (18, 2, 1)
            pool, owner = holders.pop()
            pool.release_on_behalf_of(owner)
            assert await asyncio.wait_for(tasks[1], 2) == (18, 2, 0)
            fill(priority)
            trace = {}
            assert await isolated.portal_check(capacity, priority=True, schedule=trace) == (18, 2, 4)
            assert trace["final_reserved"] and not trace["final_contended"]
            assert not tasks[0].done()
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for pool, owner in holders:
                pool.release_on_behalf_of(owner)
            shared.total_tokens = original
        assert capacity() == (0, 0, 0)
        assert not any(pool.statistics().tasks_waiting for pool in (shared, overflow, priority))

    asyncio.run(asyncio.wait_for(exercise(), 5))


@pytest.mark.parametrize("priority,wake", [
    (priority, wake) for priority in (True, False)
    for wake in ("reserved", "shared", "overflow", "all", "cancel", "cancel_at_wake", "error")
    if priority or wake != "reserved"
])
def test_portal_worker_follows_first_available_pool_without_leaking_tokens(gate, priority, wake):
    from time import monotonic_ns
    from anyio import CapacityLimiter
    from anyio.to_thread import current_default_thread_limiter

    async def exercise():
        shared = current_default_thread_limiter()
        original = shared.total_tokens
        reserved = CapacityLimiter(1)
        overflow = CapacityLimiter(1)
        isolated = type(gate)(gate.probe, gate.interrupt_owner, priority_limiter=reserved,
                              dispatch_limiter=overflow)
        trace = {}
        work = Mock(side_effect=RuntimeError if wake == "error" else monotonic_ns)
        shared.total_tokens = 1
        held = {"shared": shared, "overflow": overflow}
        if priority:
            held["reserved"] = reserved
        for pool in held.values():
            pool.acquire_nowait()
        task = asyncio.create_task(isolated.portal_check(work, priority=priority, dispatched=not priority,
                                                         schedule=trace))
        try:
            async with asyncio.timeout(2):
                while any(pool.statistics().tasks_waiting != 1 for pool in held.values()):
                    await asyncio.sleep(0)
                if wake != "cancel":
                    for name in [wake] if wake in held else list(held):
                        held.pop(name).release()
                if wake.startswith("cancel"):
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
                    work.assert_not_called()
                elif wake == "error":
                    with pytest.raises(RuntimeError):
                        await task
                    work.assert_called_once()
                else:
                    started = await task
                    work.assert_called_once()
                    if priority:
                        assert trace["final_contended"]
                        if wake != "all":
                            assert trace["final_reserved"] == (wake != "shared")
                        assert 0 < trace["final_gate_ns"] <= trace["final_limiter_ns"] <= trace["final_token_ns"] <= started
                    else:
                        assert 0 < trace["gate_ns"] <= trace["limiter_ns"] <= trace["token_ns"] <= started
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            for pool in held.values():
                pool.release()
            shared.total_tokens = original
        assert all(pool.borrowed_tokens == pool.statistics().tasks_waiting == 0 for pool in (reserved, shared, overflow))

    asyncio.run(exercise())


def test_delivery_denied_after_settlement_records_actual_http_result(gate, portal_check, monkeypatch):
    from app.entitlement_middleware import EntitlementAccessMiddleware
    from app.usage_middleware import UsageMeteringMiddleware
    from test_usage_context import collector

    usage, events = collector()
    repo = Mock()
    repo.resolve_access_tier.return_value = "member"
    op = str(uuid4())
    monkeypatch.setenv("USAGE_ENTITLEMENTS_ENABLED", "true")

    async def settled(scope, receive, send):
        scope["state"].update(usage_operation_id=op, usage_operation_state="succeeded")
        await JSONResponse({"private": True})(scope, receive, send)
        assert scope["state"]["usage_operation_state"] == "succeeded"

    check = portal_check.TgCheck.__new__(portal_check.TgCheck)
    check.gate = gate
    app = EntitlementAccessMiddleware(UsageMeteringMiddleware(settled, collector=usage), repository=repo)
    check.predict = gate.wrap(app, lane="portal")
    monkeypatch.setattr(portal_check, "live_grant", Mock(side_effect=[True, False]))
    outer = SimpleNamespace(wrap=lambda app, lane: check)
    assert asyncio.run(post(outer, actor(), "portal", settled)) == (403, {"detail": {"code": "workspace_denied"}})
    received, finished = [call.kwargs for call in repo.record_request.call_args_list]
    assert received["request_id"] == finished["request_id"] and finished["phase"] == "finished"
    assert finished["http_status"] == 403 and finished["operation_id"] == op
    assert [e["status"] for e in events.events] == ["running", "rejected"]
    assert not repo.settle.called and not repo.release.called


@pytest.mark.parametrize("membership", ["member", "free", None])
def test_final_grant_rereads_membership_after_binding(portal_check, monkeypatch, membership):
    from app import postgres_database
    from app.auth import openscience_dev9001
    from app.services import entitlement_catalog
    from task_usage import entitlement_access

    owner, login, handoff = (uuid4() for _ in range(3))
    monkeypatch.setenv("DEV9001_CHAIN_MIXED", "1")
    monkeypatch.setenv("DEV9001_CHAIN_CATALOG", "1")
    app = object()
    conn = Mock()
    conn.pipeline.return_value = nullcontext()
    conn.execute.side_effect = [Mock(**{"fetchone.return_value": row}) for row in
                                ({"allowed": True}, {"binding": str(owner)}, {"ok": 1})]
    auth = SimpleNamespace(settings=None, connection=lambda: nullcontext(conn))
    state = SimpleNamespace(auth=auth, entitlement_repository=SimpleNamespace(dsn="app"))
    request = SimpleNamespace(app=SimpleNamespace(state=state), headers=Mock(),
                              state=SimpleNamespace(auth_session={"user_id": owner, "session_id": login},
                                                    rf_grant_stamps=(1, 2, 3)))
    request.headers.getlist.return_value = [str(handoff)]
    monkeypatch.setattr(openscience_dev9001, "dev9001_origins", lambda *_: ("portal", "agent"))
    monkeypatch.setattr(postgres_database, "runtime_postgres_connection", lambda _: nullcontext(app))
    catalog = Mock()
    monkeypatch.setattr(entitlement_catalog, "check_catalog", catalog)

    def lookup(connection, *, owner_user_id):
        assert connection is app and owner_user_id == str(owner)
        assert conn.execute.call_count == 3
        catalog.assert_called_once_with(app, owner=str(owner), delivery=True)
        return {"tier": membership} if membership else None

    monkeypatch.setattr(entitlement_access, "resolve_billing_membership", lookup)
    assert portal_check.live_grant(request, delivery=True) == (membership == "member")
    assert request.state.rf_grant_stamps == (1, 2, 3)
    if membership == "member":
        stamps = request.state.rf_delivery_stamps
        assert len(stamps) == 7 and list(stamps.values()) == sorted(stamps.values())
    else:
        assert not hasattr(request.state, "rf_delivery_stamps")


def test_login_verification_restores_worker_affinity_even_on_error(monkeypatch):
    from app.auth import service

    auth = service.AuthService(None)
    calls = []
    def affinity(tid, cpus):
        assert tid == 0
        calls.append(set(cpus))

    step = Mock(side_effect=[True, False, RuntimeError("interrupted")])
    monkeypatch.setattr(service, "verify_password", step)
    monkeypatch.setattr(service.os, "sched_getaffinity", lambda tid: {2}, raising=False)
    monkeypatch.setattr(service.os, "sched_setaffinity", affinity, raising=False)
    assert auth._verify_login_password("encoded", "valid")
    assert not calls
    auth.login_verify_cpus = frozenset({3, 4})
    assert not auth._verify_login_password("encoded", "invalid")
    assert calls == [{3, 4}, {2}]
    with pytest.raises(RuntimeError, match="interrupted"):
        auth._verify_login_password("encoded", "broken")
    assert calls == [{3, 4}, {2}] * 2
    assert [c.args for c in step.call_args_list] == [
        ("encoded", "valid"), ("encoded", "invalid"), ("encoded", "broken")]


def test_urgent_dispatch_can_start_while_other_waiter_is_unwinding(gate):
    from anyio import WouldBlock
    from anyio.to_thread import current_default_thread_limiter

    async def exercise():
        waiting, cleanup, started = asyncio.Event(), asyncio.Event(), asyncio.Event()
        loop = asyncio.get_running_loop()

        class DelayedCancel:
            def acquire_nowait(self):
                raise WouldBlock

            async def acquire(self):
                waiting.set()
                try:
                    await asyncio.Future()
                finally:
                    await cleanup.wait()

        isolated = type(gate)(gate.probe, gate.interrupt_owner, priority_limiter=DelayedCancel())
        shared = current_default_thread_limiter()
        original = shared.total_tokens
        shared.total_tokens = 1
        shared.acquire_nowait()
        task = asyncio.create_task(isolated.portal_check(loop.call_soon_threadsafe, started.set, priority=True))
        try:
            await asyncio.wait_for(waiting.wait(), 2)
            shared.release()
            await asyncio.wait_for(started.wait(), 2)
        finally:
            cleanup.set()
            await task
            shared.total_tokens = original
        assert shared.borrowed_tokens == shared.statistics().tasks_waiting == 0

    asyncio.run(exercise())
