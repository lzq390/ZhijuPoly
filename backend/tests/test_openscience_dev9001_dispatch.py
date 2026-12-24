"""In-memory RF admission. No database, listeners, model weights or subprocesses."""
import asyncio
from contextlib import contextmanager
from copy import copy
import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID, uuid4

from fastapi import HTTPException, Request
import pytest
from starlette.responses import JSONResponse

from app import task_control
from app.auth.context import Identity, user_context
from app.routers import predict
from app.services import prediction_queue as rf, prediction_workers, predictor


def member():
    return Identity(str(uuid4()), str(uuid4()), str(uuid4()))


def request_for(actor, **state):
    settings = SimpleNamespace(model_dir_path=Path("/unused"), model_enabled=True)
    return Request(dict(type="http", method="POST", path="/api/v1/predict", state=state,
                        app=SimpleNamespace(state=SimpleNamespace(settings=settings)),
                        headers=[(b"x-prediction-request-id", actor.request_id.encode())]))


@pytest.mark.parametrize("case", [
    "forged", "other_owner", "queued", "cancelled", "timed_out", "released", "handed_off",
    "not_split", "no_queue", "no_recheck", "malformed", "wrong_length",
])
def test_only_a_live_unconsumed_split_ticket_can_enter_preparation(monkeypatch, case):
    async def exercise():
        actor = member()
        queue = rf.PredictionQueue(2, 1, workers=1, split=case != "not_split")
        monkeypatch.setattr(rf, "prediction_queue", None if case == "no_queue" else queue)
        if case in ("queued", "cancelled", "timed_out"):
            queue.register(member().user_id)
        ticket = queue.register(actor.user_id, UUID(actor.request_id))
        if case == "forged":
            ticket = copy(ticket)
        if case == "other_owner":
            actor = member()
        if case == "cancelled":
            assert queue.cancel(ticket.owner, ticket.request_id)
        if case == "timed_out":
            ticket.submitted -= 2
            with pytest.raises(HTTPException) as expired:
                await queue.wait_http(ticket, request_for(actor))
            assert expired.value.status_code == 429 and ticket.state == "timed_out"
        if case == "released":
            queue.release(ticket)
            # Reusing the same UUID cannot make a previously released object live.
            queue.register(ticket.owner, ticket.request_id)
        if case == "handed_off":
            queue.handoff(ticket)
        admission = (ticket, None if case == "no_recheck" else lambda: True)
        if case == "malformed":
            admission = object()
        if case == "wrong_length":
            admission = (ticket,)
        request = request_for(actor, prediction_admission=admission)
        before = dict(queue._owners)
        with user_context(actor), pytest.raises(HTTPException) as error:
            async with predict.prepare_prediction(request, {}):
                pytest.fail("An invalid upstream ticket reached entitlement reservation")
        assert error.value.status_code == 403
        assert queue._owners == before
        for current in before.values():
            queue.release(current)

    asyncio.run(exercise())


def test_stale_ticket_between_reservation_and_compute_never_reaches_predictor(monkeypatch):
    async def exercise():
        actor = member()
        queue = rf.PredictionQueue(1, 1, workers=1, split=True)
        monkeypatch.setattr(rf, "prediction_queue", queue)
        compute = Mock()
        monkeypatch.setattr(predict, "predict_properties", compute)
        ticket = queue.register(actor.user_id, UUID(actor.request_id))
        request = request_for(actor, prediction_admission=(ticket, lambda: True))
        with user_context(actor):
            async with predict.prepare_prediction(request, {}):
                queue.release(ticket)
                replacement = queue.register(ticket.owner, ticket.request_id)
                with pytest.raises(HTTPException) as error:
                    predict.predict_for_request(request, "C", ["Tg"])
                assert error.value.status_code == 403
        compute.assert_not_called()
        assert queue.owns_running(actor.user_id, replacement)
        queue.release(replacement)

    asyncio.run(exercise())


def test_wire_headers_cannot_supply_internal_admission(monkeypatch):
    async def exercise():
        actor = member()
        request = request_for(actor)
        request.scope["headers"].append((b"prediction-admission", actor.request_id.encode()))
        queue = rf.PredictionQueue(2, 1)
        monkeypatch.setattr(rf, "prediction_queue", queue)
        identity = Mock()
        monkeypatch.setattr(predict, "confirm_http_identity", identity)
        monkeypatch.setattr(predict, "authorize_prediction_start", lambda owner: owner == actor.user_id)
        with user_context(actor):
            async with predict.prepare_prediction(request, {"x_prediction_request_id": UUID(actor.request_id)}):
                assert queue.owns_running(actor.user_id, request.state.prediction_slot)
                assert not hasattr(request.state, "prediction_admission")
        identity.assert_called_once_with(request)
        assert not queue._owners

    asyncio.run(exercise())


@pytest.fixture
def gate(monkeypatch, tmp_path):
    path = Path(__file__).resolve().parents[2] / "scripts/ci/dev9001_chain/mixed_gate.py"
    if not path.is_file():
        pytest.skip("The private gate is outside the backend image")
    monkeypatch.setitem(sys.modules, "tg", SimpleNamespace(
        TgCheck=None, live_grant=lambda request, *, native_start=False: request.state.revalidate_delegation(), require=None))
    spec = importlib.util.spec_from_file_location("private_dispatch", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.ROOT = tmp_path
    module.authorize_prediction_start = Mock(return_value=True)
    monkeypatch.setattr(task_control, "authorize_prediction_start", module.authorize_prediction_start)
    probe = Mock()

    @contextmanager
    def bind(*args):
        token = prediction_workers._call_probe.set(probe.compute)
        try:
            yield
        finally:
            prediction_workers._call_probe.reset(token)

    probe.bind.side_effect = bind
    gate = module.Gate(probe, member().user_id, dispatch_limit=10)
    monkeypatch.setattr(rf, "prediction_queue", gate.queue)
    pool = prediction_workers.NumericWorkers(8, Path("/unused"))
    pool._submit = Mock(side_effect=AssertionError("No worker submissions in a unit test"))
    monkeypatch.setattr(prediction_workers, "workers", pool)
    monkeypatch.setattr(predictor, "get_available_properties", lambda _: ["Tg"])
    yield gate
    pool._submit.assert_not_called()
    assert not gate.active and not gate.queue._owners and not gate.queue._pending
    assert gate.queue._running == 0 and gate.queue.compute_slots._value == 8
    assert prediction_workers._call_probe.get() is None


async def submit(gate, actor, lane, app, granted):
    scope = request_for(actor, revalidate_delegation=granted).scope
    messages = []
    pending = [b"one", b"two"]

    async def receive():
        if pending:
            return {"type": "http.request", "body": pending.pop(0), "more_body": bool(pending)}
        await asyncio.Future()

    async def send(message):
        messages.append(message)

    with user_context(actor):
        await gate.wrap(app, lane=lane)(scope, receive, send)
    return messages[0]["status"]


@pytest.mark.parametrize("lane", ["assistant", "portal"])
@pytest.mark.parametrize("failure", [None, "feature", "forest", "settlement"])
def test_gate_owns_single_admission_through_compute_and_settlement(gate, lane, failure):
    actor, granted = member(), Mock(return_value=True)
    queue = gate.queue
    queue.register = Mock(wraps=queue.register)
    queue.release = Mock(wraps=queue.release)

    def compute(pool, fn, args):
        ticket = queue._owners[actor.user_id]
        assert ticket.handed_off and queue._running == 0 and queue.compute_slots._value == 7
        feature = fn is predictor.smiles_to_features
        assert feature or fn is predictor._predict_property
        if failure == ("feature" if feature else "forest"):
            raise RuntimeError(failure)
        return object() if feature else (75.0, 1)

    async def app(scope, receive, send):
        request = Request(scope, receive)
        assert await request.body() == b"onetwo"
        ticket, _ = request.state.prediction_admission
        assert queue.owns_running(actor.user_id, ticket)
        async with predict.prepare_prediction(request, {}):
            assert await asyncio.to_thread(predict.predict_for_request, request, "C", ["Tg"]) == {"Tg": 75.0}
        assert queue._owners[actor.user_id] is ticket
        queue.release.assert_not_called()
        if failure == "settlement":
            raise RuntimeError(failure)
        await JSONResponse({})(scope, receive, send)

    gate.probe.compute.side_effect = compute
    if failure:
        with pytest.raises(RuntimeError, match=failure):
            asyncio.run(submit(gate, actor, lane, app, granted))
    else:
        assert asyncio.run(submit(gate, actor, lane, app, granted)) == 200
    queue.register.assert_called_once_with(actor.user_id, UUID(actor.request_id))
    queue.release.assert_called_once()
    row, = gate.report()
    assert row["state"] == ("failed" if failure else "succeeded")
    assert row["started_ns"] <= row["feature_ns"] <= row["ended_ns"]
    if failure not in ("feature", "forest"):
        assert row["feature_ns"] <= row["computed_ns"] <= row["ended_ns"]


def test_saturated_pool_keeps_twelve_queued_and_cancellable_before_metering(gate):
    async def exercise():
        queue = gate.queue
        holders = [queue.register(member().user_id) for _ in range(8)]
        for ticket in holders:
            assert queue.compute_slots.acquire(blocking=False)
            queue.handoff(ticket)
        assert queue._running == 0
        with pytest.raises(HTTPException) as duplicate:
            queue.register(holders[0].owner)
        assert duplicate.value.detail["code"] == "user_capacity"
        actor = member()
        app = Mock(side_effect=AssertionError("A queued abort must never enter metering"))
        task = asyncio.create_task(submit(gate, actor, "assistant", app, lambda: True))
        async with asyncio.timeout(2):
            while not queue._pending:
                await asyncio.sleep(0)
        waiting = [queue.register(member().user_id) for _ in range(11)]
        assert len(queue._pending) == 12 and queue._running == 0
        with pytest.raises(HTTPException) as full:
            queue.register(member().user_id)
        assert full.value.detail["code"] == "channel_capacity"
        assert gate.cancel_assistant(actor)
        assert await task == 409
        assert gate.report()[0]["started_ns"] is None
        app.assert_not_called()
        gate.probe.bind.assert_not_called()
        for ticket in holders:
            queue.compute_slots.release()
            queue.release(ticket)
        for ticket in waiting:
            assert queue.owns_running(ticket.owner, ticket)
            queue.release(ticket)

    asyncio.run(exercise())


@pytest.mark.parametrize("lane", ["portal", "assistant"])
@pytest.mark.parametrize("stage", ["dispatch", "first_compute", "after_wait"])
def test_grant_rechecked_before_dispatch_and_after_compute_wait(gate, lane, stage):
    actor = member()
    granted = Mock(return_value=stage != "dispatch")
    slots = gate.queue.compute_slots
    original = slots.acquire
    gate.queue.timeout = 2

    async def app(scope, receive, send):
        assert stage != "dispatch", "A revoked request reached metering"
        request = Request(scope, receive)
        async with predict.prepare_prediction(request, {}):
            held = 0
            if stage == "first_compute":
                granted.return_value = False
            else:
                # Revoke deterministically between the failed nonblocking
                # acquisition and the wake-up permit, without time-based sleeps.
                for _ in range(8):
                    assert original(blocking=False)
                    held += 1

                def acquire(*args, **kwargs):
                    nonlocal held
                    acquired = original(*args, **kwargs)
                    if not acquired and kwargs.get("blocking") is False:
                        granted.return_value = False
                        slots.release()
                        held -= 1
                    return acquired

                slots.acquire = acquire
            try:
                await asyncio.to_thread(predict.predict_for_request, request, "C", ["Tg"])
                pytest.fail("Revoked grant reached the numeric worker")
            finally:
                slots.acquire = original
                for _ in range(held):
                    slots.release()

    assert asyncio.run(submit(gate, actor, lane, app, granted)) == 403
    assert granted.call_count == {"dispatch": 1, "first_compute": 2, "after_wait": 3}[stage]
    gate.probe.compute.assert_not_called()
    row, = gate.report()
    assert row["state"] == "revoked" and "feature_ns" not in row
    assert (row["started_ns"] is None) == (stage == "dispatch")


def test_portal_session_recheck_never_replaces_the_native_tier_check(gate):
    actor = member()
    granted = Mock(return_value=True)
    task_control.authorize_prediction_start.return_value = False

    async def app(scope, receive, send):
        request = Request(scope, receive)
        async with predict.prepare_prediction(request, {}):
            await asyncio.to_thread(predict.predict_for_request, request, "C", ["Tg"])
            pytest.fail("A downgraded member reached the worker")

    assert asyncio.run(submit(gate, actor, "portal", app, granted)) == 403
    task_control.authorize_prediction_start.assert_called_once_with(actor.user_id)
    assert granted.call_count == 2
    gate.probe.compute.assert_not_called()
