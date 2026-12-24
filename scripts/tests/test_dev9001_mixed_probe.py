"""No services or shipped weights. Opt into the synthetic eight-process test."""
import asyncio
import os
from pathlib import Path
from time import monotonic_ns
from uuid import uuid4

import pytest


PROP = "Glass transition temperature"


@pytest.fixture
def modules(monkeypatch):
    root = Path(__file__).resolve().parents[2]
    monkeypatch.syspath_prepend(str(root / "backend"))
    monkeypatch.syspath_prepend(str(root / "scripts/ci/dev9001_chain"))
    from app.services import prediction_workers, predictor
    import mixed_probe

    return mixed_probe, prediction_workers, predictor


@pytest.fixture
def probe(modules, monkeypatch):
    monkeypatch.setenv("DEV9001_DISPOSABLE_CI", "1")
    monkeypatch.setenv("RF_PREDICTION_SINGLE_ROW", "1")
    instance = modules[0].Probe()
    try:
        yield instance
    finally:
        instance.close()


def forest(count, width):
    import numpy as np
    from sklearn.ensemble import RandomForestRegressor

    data = np.random.default_rng(17).normal(size=(16, width))
    model = RandomForestRegressor(n_estimators=count, max_depth=2, n_jobs=1, random_state=17)
    return model.fit(data, data[:, 0]), data[:1]


def test_explicit_private_scope_and_no_early_release(modules, probe, monkeypatch):
    module, workers, _ = modules
    monkeypatch.delenv("DEV9001_DISPOSABLE_CI")
    with pytest.raises(RuntimeError):
        module.Probe()
    assert probe._root.stat().st_mode & 0o777 == 0o700
    key = str(uuid4())
    with pytest.raises(ValueError), probe.bind("../path", "portal", True):
        pass
    with pytest.raises(RuntimeError), probe.bind(key, "assistant", True):
        probe.release()
    assert workers._call_probe.get() is None
    probe.hold_for_cancel(key)
    with pytest.raises(RuntimeError):
        probe.cancel(key)
    with pytest.raises(RuntimeError):
        probe.hold_for_cancel(str(uuid4()))
    probe.close()
    assert not probe._root.exists()


def test_cancel_stops_real_trees_and_excludes_both_waits(modules, probe, monkeypatch, tmp_path):
    module, workers, predictor = modules
    model, row = forest(10, predictor.DESCRIPTOR_COUNT)
    expected = model.predict(row)[0]
    pool = workers.NumericWorkers(8, tmp_path)
    monkeypatch.setattr(workers, "workers", pool)
    monkeypatch.setattr(pool, "_submit", lambda fn, *args: fn(*args))
    monkeypatch.setattr(predictor, "load_model", lambda *args: model)
    key = str(uuid4())
    calls, stamps = [], {}
    for tree in model.estimators_:
        def counted(*args, predict=tree.predict, **kwargs):
            calls.append(monotonic_ns())
            return predict(*args, **kwargs)
        monkeypatch.setattr(tree, "predict", counted)

    def handshake(path):
        if path.name == "release":
            assert probe.ready() == 1 and not calls
            stamps["released"] = monotonic_ns()
            path.write_text(str(stamps["released"]))
        else:
            stamps["paused"] = monotonic_ns()
            assert path.name == "cancel" and probe.partial(key)
            assert len(calls) == 8
            with pytest.raises(RuntimeError):
                probe.cancel(str(uuid4()))
            probe.cancel(key)
            assert not probe.partial(key)

    monkeypatch.setattr(module, "_await_file", handshake)
    probe.hold_for_cancel(key)
    args = predictor._predict_property, PROP, row, tmp_path
    with pytest.raises(module.PredictionCancelled) as exc, probe.bind(key, "portal", True):
        assert pool.call(len, [0]) == 1  # Other calls do not consume the forest reservation.
        pool.call(*args)
    assert (exc.value.status_code, exc.value.detail) == (409, {"code": "prediction_cancelled"})
    result, = probe.report()
    assert result["cancelled"] and result["trees"] == len(calls) == 8 and result["total_trees"] == 10
    assert stamps["released"] <= result["start_ns"] <= calls[0] < calls[-1] <= result["end_ns"] <= stamps["paused"]
    assert pool.call(*args)[0] == expected and len(probe.report()) == 1
    with probe.bind(str(uuid4()), "assistant", False):
        assert pool.call(*args)[0] == expected
    assert not probe.report()[-1]["cancelled"] and len(calls) == 28


def test_overlap_requires_real_trees_on_eight_distinct_workers(probe):
    for i in range(8):
        probe._wave.add(i)
        probe._rows[i] = dict(start_ns=i, end_ns=20+i, worker=i, cpu_ns=1)
        probe._ends[i] = [10, 15, 20+i]
    assert len(probe.report()) == 8
    probe._rows[0]["worker"] = 1
    with pytest.raises(AssertionError):
        probe.report()
    probe._rows[0]["worker"] = 0
    probe._ends[0] = [1, 2, 20]  # No complete tree inside the common interval.
    with pytest.raises(AssertionError):
        probe.report()


@pytest.mark.skipif(os.getenv("DEV9001_DISPOSABLE_CI") != "1", reason="Spawns eight local RF workers")
def test_eight_spawned_forests_and_reuse_after_cancel(modules, probe, monkeypatch, tmp_path):
    module, workers, predictor = modules
    for var in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
        monkeypatch.setenv(var, "1")
    # A short prediction can finish in a single scheduler time slice on a
    # shared runner. Give all eight workers more real trees to traverse.
    tree_count = 8_000
    model, row = forest(tree_count, predictor.DESCRIPTOR_COUNT)
    predictor.joblib.dump(model, tmp_path / predictor.PROPERTY_MODELS[PROP])
    expected = model.predict(row)[0]
    pool = workers.NumericWorkers(8, tmp_path)
    monkeypatch.setattr(workers, "workers", pool)
    keys = [str(uuid4()) for _ in range(9)]
    probe.hold_for_cancel(keys[6])

    async def run(index):
        with probe.bind(keys[index], "assistant" if index < 4 else "portal", True):
            return await asyncio.to_thread(pool.call, predictor._predict_property, PROP, row, tmp_path)

    async def exercise():
        jobs = [asyncio.create_task(run(i)) for i in range(8)]
        try:
            async with asyncio.timeout(30):
                while probe.ready() != 8:
                    await asyncio.sleep(.01)
                probe.release()
                while not probe.partial(keys[6]):
                    await asyncio.sleep(.01)
                for i, task in enumerate(jobs):
                    if i != 6:
                        assert (await task)[0] == expected
                assert not jobs[6].done()
                probe.cancel(keys[6])
                with pytest.raises(module.PredictionCancelled):
                    await jobs[6]
                assert (await run(8))[0] == expected
        finally:
            probe.close()
            await asyncio.gather(*jobs, return_exceptions=True)

    try:
        executor = pool.start()
        asyncio.run(exercise())
        assert executor is pool.start()
        rows = {r["key"]: r for r in probe.report()}
        assert set(rows) == set(keys)
        assert len({r["worker"] for r in rows.values()}) == 8
        for key, result in rows.items():
            assert result["total_trees"] == tree_count
            assert result["cancelled"] == (key == keys[6])
            assert result["trees"] == (tree_count * 4 // 5 if key == keys[6] else tree_count)
    finally:
        pool.stop()


@pytest.mark.parametrize("outcome", ["success", "cancel", "error"])
def test_controlled_workers_restore_cpu_mask(modules, tmp_path, monkeypatch, outcome):
    module, _, predictor = modules
    monkeypatch.setenv("DEV9001_CHAIN_COMPACT_API", "1")
    mask = set(range(8, 16))
    calls = []

    def apply(pid, cpus):
        assert pid == 0
        mask.clear()
        mask.update(cpus)
        calls.append(mask.copy())

    monkeypatch.setattr(os, "sched_getaffinity", lambda pid: mask.copy(), raising=False)
    monkeypatch.setattr(os, "sched_setaffinity", apply, raising=False)
    monkeypatch.setattr(module, "_WORKER", "w4")
    for n in (0, 1, 2, 3, 5, 6, 7):
        (tmp_path / f"w{n}.ready").touch()
    (tmp_path / "release").write_text(str(monotonic_ns()))

    def compute(*, progress):
        progress.ready()
        assert mask == {12}
        if outcome == "error":
            raise ValueError("model failure")
        progress.start(2)
        progress.after_tree()
        progress.after_tree()
        if outcome == "cancel":
            raise module._CancelledAtTree
        return 1.0

    monkeypatch.setattr(predictor, "_predict_property", compute)
    if outcome == "error":
        with pytest.raises(ValueError, match="model failure"):
            module._measure((), tmp_path, True, False)
    else:
        _, record, ends = module._measure((), tmp_path, True, False)
        assert record["cancelled"] == (outcome == "cancel") and len(ends) == 2
    assert calls == [{12}, set(range(8, 16))]
