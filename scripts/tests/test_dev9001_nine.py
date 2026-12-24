"""Pure RF evidence tests. No process pool, prediction, model deserialization or services."""
import asyncio
from hashlib import sha256
import json
from pathlib import Path
from uuid import uuid4

import pytest


@pytest.fixture
def nine(monkeypatch):
    root = Path(__file__).resolve().parents[2]
    monkeypatch.syspath_prepend(str(root / "backend"))
    monkeypatch.syspath_prepend(str(root / "scripts/ci/dev9001_chain"))
    monkeypatch.setenv("DEV9001_DISPOSABLE_CI", "1")
    monkeypatch.setenv("DEV9001_CHAIN_NINE", "1")
    import nine
    return nine


def test_reference_layout_and_values(nine):
    from app.services import predictor
    assert nine.UNITS == predictor.PROPERTY_UNITS and nine.MODELS == predictor.PROPERTY_MODELS
    reference = nine._reference()
    for smiles, values in reference["oligomer_nine"].items():
        assert nine.check_values(smiles, nine.PROPERTIES, values)
        assert nine.check_values(smiles, [nine.TG], {nine.TG: values[nine.TG]})
    for smiles, value in reference["original_single"].items():
        assert nine.check_values(smiles, [nine.TG], {nine.TG: value})
    values = reference["oligomer_nine"][nine.SMILES[0]]
    for wrong in (True, "10", 0, float("nan"), float("inf")):
        with pytest.raises(RuntimeError):
            nine.check_values(nine.SMILES[0], nine.PROPERTIES, {**values, nine.TG: wrong})
    with pytest.raises(RuntimeError):
        nine.check_values(nine.SMILES[0], [nine.TG], values)
    with pytest.raises(RuntimeError):
        nine.check_values(nine.SMILES[0], [nine.TG] * 9, values)


def test_private_install_checks_all_hashes_before_any_load(nine, monkeypatch, tmp_path):
    from app.services import predictor
    from sklearn.ensemble import RandomForestRegressor
    source = tmp_path / "fixture"
    source.mkdir()
    hashes, loads = {}, []
    for name in nine.MODELS.values():
        (source / name).write_bytes(name.encode())
        hashes[name] = sha256(name.encode()).hexdigest()
    monkeypatch.setattr(nine, "MODEL_SOURCE", source)
    monkeypatch.setattr(nine, "_reference", lambda: {"weights_sha256": hashes})

    def load(name, directory):
        path = directory / nine.MODELS[name]
        assert path.stat().st_mode & 0o777 == 0o400 and path.read_bytes() == path.name.encode()
        loads.append(name)
        model = RandomForestRegressor()
        model.n_features_in_, model.n_outputs_, model.estimators_ = 210, 1, [None, None]
        return model

    monkeypatch.setattr(predictor, "load_model", load)
    last = source / nine.MODELS[nine.PROPERTIES[-1]]
    last.write_bytes(b"changed")
    bad, good = tmp_path / "bad", tmp_path / "good"
    bad.mkdir(0o700)
    good.mkdir(0o700)
    with pytest.raises(RuntimeError, match="hash"):
        nine.install_models(bad)
    assert not loads
    last.write_bytes(last.name.encode())
    nine.install_models(good)
    assert tuple(loads) == nine.PROPERTIES
    with pytest.raises(RuntimeError, match="private empty"):
        nine.install_models(good)


def test_scoped_calls_keep_usage_in_parent(nine, monkeypatch, tmp_path):
    from app.services import prediction_workers, predictor
    from app.usage_context import UsageContext, usage_scope
    pool = prediction_workers.NumericWorkers(8, tmp_path)
    monkeypatch.setattr(prediction_workers, "workers", pool)
    key, smiles = str(uuid4()), nine.SMILES[0]
    probe = nine.NineProbe()
    root = UsageContext(str(uuid4()), "predict", "request:" + str(uuid4()))
    child = UsageContext(root.owner_user_id, "predict", "execution:" + str(uuid4()),
                         kind="execution", root_task_id=root.task_id)
    value = nine._target(smiles)[nine.TG]

    def submit(fn, *args):
        if fn is nine._features:
            assert args == (smiles,)
            return "features", dict(worker="a"*24, start_ns=1, end_ns=2, cpu_ns=1,
                                    smiles_sha256=sha256(smiles.encode()).hexdigest())
        assert fn is nine._measure
        assert args == ((nine.TG, "features", tmp_path), None, False, False)
        return (value, 1), dict(worker="b"*24, start_ns=3, end_ns=4, cpu_ns=1, trees=5,
                               total_trees=5, cancelled=False), []

    monkeypatch.setattr(pool, "_submit", submit)

    async def request():
        with probe.bind(key, "portal", False, properties=[nine.TG]), usage_scope(root):
            features = await asyncio.to_thread(pool.call, predictor.smiles_to_features, smiles)
            with usage_scope(child):
                assert await asyncio.to_thread(pool.call, predictor._predict_property, nine.TG,
                                               features, tmp_path) == (value, 1)
        assert prediction_workers._call_probe.get() is None

    asyncio.run(request())
    rows = probe.report()
    assert [r["task_id"] for r in rows] == [root.task_id, child.task_id]
    assert nine.verify_pool(rows, {key: (smiles, [nine.TG])})["peak"] == 1
    with pytest.raises(RuntimeError), probe.bind(key, "portal", False):
        pass
    probe.close()
    with pytest.raises(RuntimeError), probe.bind(str(uuid4()), "portal", False):
        pass
    monkeypatch.delenv("DEV9001_CHAIN_NINE")
    with pytest.raises(RuntimeError):
        nine.NineProbe()


def test_complete_nine_waves_measure_unpaced_overlap_and_reject_drift(nine):
    rows, expected = [], {}
    for i in range(180):
        key, root = str(uuid4()), "request:" + str(uuid4())
        wave, owner = divmod(i, 20)
        smiles, props = nine.wave_input(owner, wave)
        assert smiles == nine.SMILES[(owner + wave) % 5]
        assert props == ((nine.TG,) if i < 60 else nine.PROPERTIES)
        expected[key] = smiles, props
        for j, name in enumerate((None, *props)):
            start = 10**15 + (i//4 * 10 + j) * 2_000_000
            row = dict(key=key, lane="portal", controlled=False, worker=f"{i % 8:024x}",
                       property=name, root_task_id=root, start_ns=start, end_ns=start+1_000_000, cpu_ns=950000)
            if name is None:
                row.update(task_id=root, smiles_sha256=sha256(smiles.encode()).hexdigest())
            else:
                row.update(task_id="execution:" + str(uuid4()), execution_ms=1,
                           trees=500, total_trees=500, cancelled=False)
            rows.append(row)
    assert len(json.dumps(rows).encode()) < 1024*1024
    summary = nine.verify_pool(rows, expected)
    assert summary["forests"] == 1140 and summary["features"] == 180 and summary["workers"] == 8
    assert summary["feature_peak"] == summary["forest_peak"] == summary["peak"] == 4
    assert summary["per_property_ms"][nine.TG]["n"] == 180
    assert summary["per_property_ms"][nine.PROPERTIES[-1]]["n"] == 120
    for drift in (dict(trees=499), dict(root_task_id=rows[-1]["root_task_id"]),
                  dict(task_id=rows[-1]["task_id"]), dict(property=nine.PROPERTIES[-1]),
                  dict(worker=rows[3]["worker"]), dict(execution_ms=0)):
        with pytest.raises(RuntimeError):
            nine.verify_pool([rows[0], {**rows[1], **drift}, *rows[2:]], expected)
    with pytest.raises(RuntimeError):
        nine.verify_pool(rows[:-1], expected)
    with pytest.raises(RuntimeError):
        nine.verify_pool([{**rows[0], "smiles_sha256": rows[2]["smiles_sha256"]}, *rows[1:]], expected)
