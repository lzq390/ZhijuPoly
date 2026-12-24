from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import numpy as np
import pytest
from fastapi import HTTPException

from app.auth.context import Identity, user_context
from app.services import prediction_queue as rf
from app.services import prediction_workers


@pytest.fixture(autouse=True)
def private_identity(monkeypatch):
    monkeypatch.setattr("app.task_control._start_checker", lambda _: True)
    with user_context(Identity("11111111-1111-1111-1111-111111111111")):
        yield

from app.services import predictor
from app.utils.exceptions import (
    InvalidSmilesError,
    ModelArtifactError,
    UnsupportedPredictionPropertyError,
)


def test_smiles_to_features_returns_expected_shape() -> None:
    features = predictor.smiles_to_features("CCO")

    assert features.shape == (1, predictor.DESCRIPTOR_COUNT)
    assert predictor.DESCRIPTOR_COUNT == 210


def test_smiles_to_features_rejects_invalid_smiles() -> None:
    with pytest.raises(InvalidSmilesError):
        predictor.smiles_to_features("not-a-smiles")


def test_predict_returns_requested_property_subset() -> None:
    result = predictor.predict(
        "CCO",
        ["Glass transition temperature", "O2 Permeability Barrer"],
    )

    assert set(result) == {"Glass transition temperature", "O2 Permeability Barrer"}
    assert all(isinstance(value, float) for value in result.values())


def test_get_available_properties_excludes_temporarily_skipped_model() -> None:
    available = predictor.get_available_properties()

    assert "Glass transition temperature" in available
    assert "Tensile stress strength at break" in available


def test_load_model_uses_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    predictor._model_cache.clear()
    load_calls = 0
    real_joblib_load = predictor.joblib.load

    def counting_load(path: Path):
        nonlocal load_calls
        load_calls += 1
        return real_joblib_load(path)

    monkeypatch.setattr(predictor.joblib, "load", counting_load)

    first = predictor.load_model("Glass transition temperature")
    second = predictor.load_model("Glass transition temperature")

    assert first is second
    assert load_calls == 1


def test_predict_rejects_empty_property_list() -> None:
    with pytest.raises(UnsupportedPredictionPropertyError):
        predictor.predict("CCO", [])


def test_load_model_raises_for_missing_artifact(monkeypatch: pytest.MonkeyPatch) -> None:
    predictor._model_cache.clear()
    monkeypatch.setitem(
        predictor.PROPERTY_MODELS,
        "Fake property",
        "missing-model.pkl",
    )

    try:
        with pytest.raises(ModelArtifactError):
            predictor.load_model("Fake property")
    finally:
        predictor.PROPERTY_MODELS.pop("Fake property", None)


def test_predict_supports_tensile_stress_strength_model() -> None:
    result = predictor.predict("CCO", ["Tensile stress strength at break"])

    assert "Tensile stress strength at break" in result
    assert isinstance(result["Tensile stress strength at break"], float)


@pytest.mark.parametrize("count", [None, *range(9)])
def test_prediction_slots_match_worker_configuration(monkeypatch, count):
    if count is None:
        monkeypatch.delenv("RF_PREDICTION_NUMERIC_PROCESSES", raising=False)
    else:
        monkeypatch.setenv("RF_PREDICTION_NUMERIC_PROCESSES", str(count))
    slots = count or 2
    monkeypatch.setenv("RF_PREDICTION_QUEUE_CAPACITY", str(20 - slots))
    monkeypatch.setenv("RF_PREDICTION_QUEUE_TIMEOUT_SECONDS", "30")
    assert prediction_workers.numeric_processes() == (count or 0)
    assert prediction_workers.execution_slots() == slots
    queue = rf.configured_queue()
    assert queue.workers == slots and queue.capacity == 20 - slots
    tickets = [queue.register(str(i)) for i in range(20)]
    assert all(t.state == "running" for t in tickets[:slots])
    assert all(t.state == "queued" for t in tickets[slots:])
    with pytest.raises(HTTPException, match="channel_capacity"):
        queue.register("overflow")
    queue.release(tickets[0])
    assert tickets[slots].state == "running"
    for ticket in tickets[1:]:
        queue.release(ticket)
    monkeypatch.setenv("RF_PREDICTION_QUEUE_CAPACITY", "0")
    assert rf.configured_queue() is None
    assert prediction_workers.execution_slots() == slots


@pytest.mark.parametrize("invalid", ["-1", "9", "1.5"])
def test_prediction_slots_reject_invalid_process_counts(monkeypatch, invalid):
    monkeypatch.setenv("RF_PREDICTION_NUMERIC_PROCESSES", invalid)
    monkeypatch.setenv("RF_PREDICTION_QUEUE_CAPACITY", "18")
    for configure in (prediction_workers.numeric_processes, prediction_workers.execution_slots, rf.configured_queue):
        with pytest.raises(ValueError):
            configure()


@pytest.mark.parametrize("capacity,timeout", [(-1, 30), (65, 30), (18, 0), (18, 301)])
def test_prediction_queue_rejects_invalid_bounds(monkeypatch, capacity, timeout):
    monkeypatch.setenv("RF_PREDICTION_QUEUE_CAPACITY", str(capacity))
    monkeypatch.setenv("RF_PREDICTION_QUEUE_TIMEOUT_SECONDS", str(timeout))
    with pytest.raises(ValueError, match="capacity or timeout"):
        rf.configured_queue()


@pytest.mark.parametrize("kernel", ["0", "1"])
def test_single_row_matches_all_nine_serial_forests_bit_for_bit(monkeypatch, kernel):
    monkeypatch.setenv("RF_PREDICTION_TREE_KERNEL", kernel)
    assert len(predictor.PROPERTY_MODELS) == 9
    rows = [predictor.smiles_to_features("*CC*"), predictor.smiles_to_features("CCOC"),
            predictor._normalize_feature_vector([np.nan, np.inf, -np.inf, 1e9, -1e9] * 42)]
    assert all(x.shape == (1, 210) and np.isfinite(x).all() for x in rows)
    for name in predictor.PROPERTY_MODELS:
        forest = predictor.load_model(name)
        monkeypatch.setattr(forest, "n_jobs", 1)
        references = [float(forest.predict(x)[0]) for x in rows]
        # A fallback for every input would trivially match the reference.
        monkeypatch.setattr(forest, "predict", lambda x: pytest.fail("single-row path not used"))
        if kernel == "1":
            import sklearn
            if sklearn.__version__ == "1.8.0":
                monkeypatch.setattr(forest.estimators_[0], "predict",
                                    lambda *a, **kw: pytest.fail("direct tree path not used"))
        for features, expected in zip(rows, references, strict=True):
            value = predictor._predict_single_row(forest, features)
            assert type(value) is float and value.hex() == expected.hex(), name


@pytest.mark.parametrize("forest,shape,fill", [
    (False, (1, 210), 0.0), (True, (2, 210), 0.0), (True, (1, 209), 0.0), (True, (210,), 0.0),
    (True, (1, 210), np.inf), (True, (1, 210), np.nan), (True, (1, 210), predictor.FEATURE_CLIP_ABS + 1),
])
def test_single_row_fallback_passes_original_input_once(monkeypatch, forest, shape, fill):
    model = predictor.load_model("Glass transition temperature") if forest else SimpleNamespace()
    if forest:
        monkeypatch.setattr(model, "n_jobs", 1)
    features = np.full(shape, fill)
    seen = []

    def ordinary_predict(x):
        seen.append(x)
        return np.array([12.5, -1.0])

    monkeypatch.setattr(model, "predict", ordinary_predict, raising=False)
    assert predictor._predict_single_row(model, features) == 12.5
    assert len(seen) == 1 and seen[0] is features


def test_fifo_per_owner_cancel_and_overflow():
    queue = rf.PredictionQueue(capacity=2, timeout=1, workers=1)
    a, b, c = [queue.register(owner) for owner in "abc"]
    assert queue.status("b", b.request_id) == {"state":"queued", "position":1}
    for owner, code in (("b","user_capacity"), ("d","channel_capacity")):
        with pytest.raises(HTTPException) as error:
            queue.register(owner)
        assert error.value.detail["code"] == code
    assert queue.status("c", b.request_id) == {"state":"idle"}
    assert not queue.cancel("c", b.request_id) and not queue.cancel("a", a.request_id)
    assert queue.cancel("b", b.request_id)
    with pytest.raises(HTTPException, match="prediction_cancelled"):
        queue.wait(b)
    d = queue.register("b")
    queue.release(b)
    queue.release(a)
    assert queue.status("c", c.request_id)["state"] == "running"
    assert queue.status("b", d.request_id)["position"] == 1
    queue.release(c)
    queue.wait(d)
    queue.release(d)


def test_timeout_disconnect_and_start_recheck(monkeypatch):
    queue = rf.PredictionQueue(capacity=2, timeout=.03, workers=1)
    active = queue.register("active")
    waiting = queue.register("other")
    with pytest.raises(HTTPException, match="prediction_queue_timeout"):
        queue.wait(waiting)
    waiting = queue.register("other")
    class Disconnected:
        async def is_disconnected(self):
            return True
    with pytest.raises(HTTPException, match="prediction_cancelled"):
        asyncio.run(queue.wait_http(waiting, Disconnected()))
    assert queue.status("other", waiting.request_id) == {"state":"idle"}
    monkeypatch.setattr(rf, "prediction_queue", queue)
    owner = str(uuid4())
    called = Event()
    entered = Event()
    register = queue.register
    def register_signal(*args, **kwargs):
        ticket = register(*args, **kwargs)
        entered.set()
        return ticket
    monkeypatch.setattr(queue, "register", register_signal)
    monkeypatch.setattr("app.task_control.authorize_memory_start", lambda o: called.set() or False)
    monkeypatch.setattr(predictor, "_predict_unbounded", lambda *args: pytest.fail("revoked membership ran"))
    def execute():
        with user_context(Identity(owner)):
            predictor.predict("CCO", ["Glass transition temperature"])
    queue.timeout = 2
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(execute)
        assert entered.wait(1) and not called.is_set()
        queue.release(active)
        with pytest.raises(HTTPException) as failure:
            future.result(timeout=2)
        assert failure.value.status_code == 403 and called.is_set()
    next_slot = queue.register(owner)
    assert next_slot.state == "running"
    queue.release(next_slot)


def test_concurrent_cold_loads_share_one_model_instance(tmp_path, monkeypatch):
    from threading import Barrier
    path = tmp_path / predictor.PROPERTY_MODELS["Glass transition temperature"]
    path.touch()
    reached_path = Barrier(6)
    loads = []
    def path_for(_property, _directory):
        reached_path.wait(timeout=2)
        return path
    def load(_path):
        import time
        loads.append(None)
        time.sleep(.03)
        return SimpleNamespace(predict=lambda _features: [1.0])
    monkeypatch.setattr(predictor, "_get_model_path", path_for)
    monkeypatch.setattr(predictor.joblib, "load", load)
    with ThreadPoolExecutor(6) as pool:
        models = list(pool.map(lambda _: predictor.load_model("Glass transition temperature"), range(6)))
    assert len(loads) == 1 and all(model is models[0] for model in models)


def test_numeric_processes_preserve_usage_order_and_isolate_requests(monkeypatch):
    from contextlib import contextmanager
    from multiprocessing import current_process
    from os import getpid

    from app.auth.context import current_identity

    pool = prediction_workers.NumericWorkers(2, predictor._get_model_dir(None))
    original_call = pool.call
    steps = []

    @contextmanager
    def observed_span(module):
        assert module == "predict"
        steps.append("durable start")
        class ChildSpan:
            def set_metrics(self, metrics):
                assert set(metrics) == {"execution_ms"} and metrics["execution_ms"] >= 0
                steps.append("measured numeric time")
        yield ChildSpan()
        steps.append("terminal")

    def observed_call(fn, *args):
        assert current_process().name == "MainProcess"
        steps.append(fn.__name__)
        return original_call(fn, *args)

    properties = ["Glass transition temperature", "O2 Permeability Barrer"]
    cases = [("CCO", "11111111-1111-1111-1111-111111111111"),
             ("CCN", "22222222-2222-2222-2222-222222222222")]
    expected = [predictor._predict_unbounded(smiles, properties) for smiles, _ in cases]
    try:
        assert original_call(getpid) != getpid()
        assert original_call(current_identity, False) is None
        monkeypatch.setattr(prediction_workers, "workers", pool)
        monkeypatch.setattr(pool, "call", observed_call)
        monkeypatch.setattr(predictor, "usage_span", observed_span)
        for (smiles, owner), reference in zip(cases, expected):
            steps.clear()
            with user_context(Identity(owner)):
                assert predictor._predict_unbounded(smiles, properties) == pytest.approx(reference, rel=1e-12)
            assert steps == ["smiles_to_features", "durable start", "_predict_property", "measured numeric time", "terminal",
                             "durable start", "_predict_property", "measured numeric time", "terminal"]
        assert original_call(current_identity, False) is None
    finally:
        pool.stop()


def test_split_requires_queue_and_pool(monkeypatch):
    monkeypatch.setenv("RF_PREDICTION_SPLIT", "1")
    for processes, capacity in [(0, 12), (8, 0)]:
        monkeypatch.setenv("RF_PREDICTION_NUMERIC_PROCESSES", str(processes))
        monkeypatch.setenv("RF_PREDICTION_QUEUE_CAPACITY", str(capacity))
        with pytest.raises(ValueError, match="Split RF execution"):
            rf.configured_queue()


def test_split_dispatch_configuration(monkeypatch):
    monkeypatch.setenv("RF_PREDICTION_NUMERIC_PROCESSES", "8")
    monkeypatch.setenv("RF_PREDICTION_QUEUE_CAPACITY", "12")
    monkeypatch.setenv("RF_PREDICTION_SPLIT", "1")
    monkeypatch.delenv("RF_PREDICTION_DISPATCH_LIMIT", raising=False)
    monkeypatch.delenv("RF_PREDICTION_EARLY_HANDOFF", raising=False)
    default = rf.configured_queue()
    assert default.dispatch_limit == 8 and not default.early_handoff
    for limit in ("8", "10", "12", "20"):
        monkeypatch.setenv("RF_PREDICTION_DISPATCH_LIMIT", limit)
        monkeypatch.setenv("RF_PREDICTION_EARLY_HANDOFF", "1")
        queue = rf.configured_queue()
        assert queue.dispatch_limit == int(limit) and queue.workers == 8 and queue.early_handoff
    for split, limit, early in [("1", "7", "0"), ("1", "21", "0"), ("1", "8.5", "0"),
                                ("1", "8", "yes"), ("0", "8", "0"), ("0", None, "1")]:
        monkeypatch.setenv("RF_PREDICTION_SPLIT", split)
        monkeypatch.setenv("RF_PREDICTION_EARLY_HANDOFF", early)
        if limit is None:
            monkeypatch.delenv("RF_PREDICTION_DISPATCH_LIMIT")
        else:
            monkeypatch.setenv("RF_PREDICTION_DISPATCH_LIMIT", limit)
        with pytest.raises(ValueError):
            rf.configured_queue()


def test_wider_dispatch_keeps_numeric_limit_capacity_and_fifo_after_cancel():
    queue = rf.PredictionQueue(3, 3, workers=1, split=True, dispatch_limit=2)
    a, b, c, d = [queue.register(owner) for owner in "abcd"]
    assert a.state == b.state == "running" and c.state == d.state == "queued"
    with queue.compute_slots:
        assert not queue.compute_slots.acquire(blocking=False)
    with pytest.raises(HTTPException, match="channel_capacity"):
        queue.register("overflow")
    assert not queue.cancel("b", b.request_id)
    assert queue.cancel("c", c.request_id)
    e = queue.register("e")
    queue.handoff(a)
    assert c.state == "cancelled" and d.state == "running" and e.state == "queued"
    queue.release(a)
    assert e.state == "queued"
    queue.release(b)
    assert e.state == "running"
    queue.release(d)
    queue.release(e)
    assert not queue._owners and not queue._running


def test_finished_compute_frees_the_dispatch_place_but_keeps_the_owner():
    queue = rf.PredictionQueue(1, 2, workers=1)
    a, b = queue.register("a"), queue.register("b")
    assert a.state == "running" and b.state == "queued"
    queue.finish_compute(a)
    queue.finish_compute(a)
    assert b.state == "running" and queue._running == 1
    assert queue.status("a", a.request_id)["state"] == "running"
    with pytest.raises(HTTPException, match="user_capacity"):
        queue.register("a")
    with pytest.raises(HTTPException, match="channel_capacity"):
        queue.register("c")
    queue.release(a)
    assert queue._running == 1
    c = queue.register("c")
    assert c.state == "queued"
    queue.release(b)
    assert c.state == "running"
    queue.release(c)
    assert not queue._owners and queue._running == 0


def test_finished_compute_leaves_split_and_queued_tickets_alone():
    split = rf.PredictionQueue(1, 2, workers=1, split=True)
    a, b = split.register("a"), split.register("b")
    split.finish_compute(a)
    assert not a.handed_off and b.state == "queued"
    split.release(a)
    split.release(b)
    queue = rf.PredictionQueue(1, 2, workers=1)
    a, b = queue.register("a"), queue.register("b")
    queue.finish_compute(b)
    assert not b.handed_off and b.state == "queued" and queue._running == 1
    queue.release(a)
    queue.release(b)
    assert not queue._owners and queue._running == 0


def test_split_handoff_keeps_owner_and_overall_bounds():
    queue = rf.PredictionQueue(1, 2, workers=1, split=True)
    a, b = queue.register("a"), queue.register("b")
    assert a.state == "running" and b.state == "queued"
    queue.handoff(a)
    assert b.state == "running" and queue.status("a", a.request_id)["state"] == "running"
    with pytest.raises(HTTPException, match="user_capacity"):
        queue.register("a")
    with pytest.raises(HTTPException, match="channel_capacity"):
        queue.register("c")
    with pytest.raises(RuntimeError, match="handoff"):
        queue.handoff(a)
    queue.release(a)
    queue.release(a)
    c = queue.register("c")
    assert c.state == "queued"
    queue.release(b)
    assert c.state == "running"
    queue.release(c)
    assert not queue._owners and queue._running == 0


def test_split_metering_does_not_hold_compute_permit_or_release_owner(monkeypatch):
    from contextlib import contextmanager
    from app.auth.context import current_owner_id

    queue = rf.PredictionQueue(2, 3, workers=1, split=True)
    first, second = str(uuid4()), str(uuid4())
    paused, resume = Event(), Event()
    properties = ["Glass transition temperature"]
    issued, computed = [], []

    def call(fn, *args):
        assert not queue.compute_slots.acquire(blocking=False)
        if fn is predictor.smiles_to_features:
            return object()
        computed.append(current_owner_id())
        return 42.0, 1

    @contextmanager
    def meter(module):
        if current_owner_id() == first:
            paused.set()
            assert resume.wait(5)
        yield SimpleNamespace(set_metrics=lambda metrics: None)

    def check(owner):
        issued.append(owner)
        return True

    def request(owner):
        with user_context(Identity(owner)):
            return predictor.predict("CCO", properties)

    pool = SimpleNamespace(count=1, model_dir=predictor._get_model_dir(None), call=call)
    monkeypatch.setattr(prediction_workers, "workers", pool)
    monkeypatch.setattr(rf, "prediction_queue", queue)
    monkeypatch.setattr(predictor, "usage_span", meter)
    monkeypatch.setattr("app.task_control.authorize_prediction_start", check)
    with ThreadPoolExecutor(2) as clients:
        pending = clients.submit(request, first)
        try:
            assert paused.wait(3)
            with pytest.raises(HTTPException, match="user_capacity"):
                queue.register(first)
            assert clients.submit(request, second).result(timeout=3) == {properties[0]: 42.0}
            assert computed == [second]
        finally:
            resume.set()
        assert pending.result(timeout=3) == {properties[0]: 42.0}
    assert issued == [first, second] and computed == [second, first]
    assert not queue._owners and queue._running == 0


@pytest.mark.parametrize("early", [False, True])
def test_split_failed_permission_or_worker_never_leaks_a_permit(monkeypatch, early):
    queue = rf.PredictionQueue(1, 1, workers=1, split=True, early_handoff=early)
    monkeypatch.setattr(rf, "prediction_queue", queue)
    calls = []

    def fail(fn, *args):
        assert queue._running == int(not early)
        assert not queue.compute_slots.acquire(blocking=False)
        calls.append(fn)
        raise RuntimeError("broken numeric call")

    pool = SimpleNamespace(count=1, model_dir=predictor._get_model_dir(None), call=fail)
    monkeypatch.setattr(prediction_workers, "workers", pool)
    monkeypatch.setattr("app.task_control.authorize_prediction_start", lambda owner: False)
    with pytest.raises(HTTPException, match="Account disabled"):
        predictor.predict("CCO", ["Glass transition temperature"])
    assert not calls and not queue._owners
    monkeypatch.setattr("app.task_control.authorize_prediction_start", lambda owner: True)
    with pytest.raises(RuntimeError, match="broken numeric"):
        predictor.predict("CCO", ["Glass transition temperature"])
    assert calls == [predictor.smiles_to_features]
    assert not queue._owners and queue._running == 0
    assert queue.compute_slots.acquire(blocking=False)
    queue.compute_slots.release()


def test_split_first_permit_timeout_is_distinct_from_fifo_timeout(monkeypatch):
    queue = rf.PredictionQueue(1, .02, workers=1, split=True)
    pool = SimpleNamespace(count=1, model_dir=predictor._get_model_dir(None),
                           call=lambda *args: pytest.fail("timed-out request reached a worker"))
    monkeypatch.setattr(prediction_workers, "workers", pool)
    monkeypatch.setattr(rf, "prediction_queue", queue)
    monkeypatch.setattr("app.task_control.authorize_prediction_start", lambda owner: True)
    with queue.compute_slots, pytest.raises(HTTPException) as failure:
        predictor.predict("CCO", ["Glass transition temperature"])
    assert failure.value.status_code == 429
    assert failure.value.detail["code"] == "prediction_compute_queue_timeout"
    assert not queue._owners and queue._running == 0
    assert queue.compute_slots.acquire(blocking=False)
    queue.compute_slots.release()


def test_split_expired_wait_does_not_start_after_slow_recheck(monkeypatch):
    queue = rf.PredictionQueue(1, 1, workers=1, split=True, early_handoff=True)
    monkeypatch.setattr(rf, "prediction_queue", queue)
    acquire = queue.compute_slots.acquire
    now = 0
    ticket = queue.register("owner")
    pool = SimpleNamespace(call=lambda *args: pytest.fail("expired request reached a worker"))

    def contend(*args, **kwargs):
        if "timeout" in kwargs:
            queue.compute_slots.release()
        return acquire(*args, **kwargs)

    def slow_recheck():
        nonlocal now
        now += 1_100_000_000

    assert acquire(blocking=False)
    monkeypatch.setattr(queue.compute_slots, "acquire", contend)
    monkeypatch.setattr(predictor, "monotonic_ns", lambda: now)
    with pytest.raises(HTTPException) as failure:
        predictor._compute(pool, ticket, predictor.smiles_to_features, "CC", renew=slow_recheck)
    assert failure.value.status_code == 429
    assert failure.value.detail["code"] == "prediction_compute_queue_timeout"
    assert ticket.timings.renew_count == 1 and not ticket.handed_off
    assert acquire(blocking=False)
    queue.compute_slots.release()
    queue.release(ticket)


@pytest.mark.parametrize("early", [False, True])
@pytest.mark.parametrize("revoked", ["session", "membership", None])
def test_split_rechecks_after_waiting_for_first_permit(monkeypatch, revoked, early):
    queue = rf.PredictionQueue(1, 3, workers=1, split=True, early_handoff=early)
    owner, prop = str(uuid4()), "Glass transition temperature"
    waiting = Event()
    acquire = queue.compute_slots.acquire
    checks, sessions = [], []

    def observe(*args, **kwargs):
        if "timeout" in kwargs:
            waiting.set()
        return acquire(*args, **kwargs)

    def confirm():
        sessions.append(True)
        if len(sessions) == 2:
            # The wake-up permit was returned before the new authorization.
            assert not ticket.handed_off and follower.state == "queued"
            assert acquire(blocking=False)
            queue.compute_slots.release()
            if revoked == "session":
                raise HTTPException(401, "revoked")

    def authorize(owner):
        checks.append(owner)
        return len(checks) == 1 or revoked != "membership"

    def submit():
        with user_context(Identity(owner)):
            return predictor.predict("CCO", [prop], confirm_session=confirm)

    def call(fn, *args):
        assert revoked is None and checks == [owner, owner]
        assert not acquire(blocking=False)
        if fn is predictor.smiles_to_features:
            assert ticket.handed_off == early
            assert follower.state == ("running" if early else "queued")
            return object()
        assert ticket.handed_off and follower.state == "running"
        return 42.0, 1

    pool = SimpleNamespace(count=1, model_dir=predictor._get_model_dir(None), call=call)
    monkeypatch.setattr(predictor, "get_available_properties", lambda _: [prop])
    monkeypatch.setattr(prediction_workers, "workers", pool)
    monkeypatch.setattr(rf, "prediction_queue", queue)
    monkeypatch.setattr("app.task_control.authorize_prediction_start", authorize)
    monkeypatch.setattr(queue.compute_slots, "acquire", observe)
    with ThreadPoolExecutor(1) as clients:
        assert acquire(blocking=False)
        pending = clients.submit(submit)
        try:
            assert waiting.wait(2)
            ticket = queue._owners[owner]
            follower = queue.register("next")
            assert follower.state == "queued"
        finally:
            queue.compute_slots.release()
        if revoked:
            with pytest.raises(HTTPException) as denied:
                pending.result(timeout=3)
            assert denied.value.status_code == (401 if revoked == "session" else 403)
            assert not ticket.handed_off
        else:
            assert pending.result(timeout=3) == {prop: 42.0}
            t = ticket.timings
            assert t.renew_count == 1 and t.authorization_ms == t.start_auth_ms > 0
            assert 0 < t.first_compute_queue_ms <= t.compute_queue_ms
            assert 0 < t.feature_slot_ms <= t.compute_slot_ms
            assert t.dispatch_hold_ms >= t.pre_compute_ms >= t.first_compute_queue_ms
            assert (t.dispatch_hold_ms < t.pre_compute_ms + t.feature_slot_ms) == early
    assert len(sessions) == 2 and len(checks) == (1 if revoked == "session" else 2)
    assert follower.state == "running" and queue._running == 1
    queue.release(follower)
    assert not queue._owners and not queue._running


def test_numeric_process_failure_fails_current_call_and_recovers_next_request():
    from concurrent.futures.process import BrokenProcessPool
    from os import _exit, getpid
    from app.services.prediction_workers import NumericWorkers

    pool = NumericWorkers(1, predictor._get_model_dir(None))
    try:
        with pytest.raises(BrokenProcessPool):
            pool.call(_exit, 95)
        assert pool.call(getpid) != getpid()
    finally:
        pool.stop()
