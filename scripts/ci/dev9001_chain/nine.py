"""Offline, unpaced portal RF verification. Never save descriptors, structures or results."""
from collections import defaultdict
from contextlib import contextmanager
from functools import lru_cache, partial
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import stat
from threading import Lock
from time import monotonic_ns, thread_time_ns

from mixed_audit import metrics
from mixed_probe import _WORKER, _key, _measure

UNITS = {
    "Glass transition temperature": "°C",
    "Melting temperature": "°C",
    "Thermal decomposition temperature": "°C",
    "Thermal decomposition weight loss": "%",
    "Elongation at break": "%",
    "Tensile stress strength at break": "MPa",
    "O2 Permeability Barrer": "Barrer",
    "Co2 Permeability Barrer": "Barrer",
    "H2 Permeability Barrer": "Barrer",
}
PROPERTIES = tuple(UNITS)
TG = PROPERTIES[0]
MODELS = {name: f"rf_{name}_exp.pkl" for name in PROPERTIES}
MODEL_SOURCE = Path("/tg-model")
SMILES = ("CC" * 84, "CCO" * 56, "CC(C)" * 56, "CO" * 84, "CC(C)C" * 42)
SHORT = ("CCC", "CCO", "CCCC", "CCOC", "CCCO")
PORTAL_OWNERS = 20
PORTAL_WAVES = 9
REFERENCE = Path(__file__).resolve().parents[2] / "tests/fixtures/station-rf-reference.json"
REFERENCE_SHA256 = "97f927f1aa4c59faa758c9080fde40c5c38da06f2f72667044c1af6f915291df"


def _require(condition, message):
    if not condition:
        raise RuntimeError(message)


def _offline():
    _require(os.getenv("DEV9001_DISPOSABLE_CI") == os.getenv("DEV9001_CHAIN_NINE") == "1",
             "Only the disposable nine-property harness may install the RF probe")


def wave_input(index, wave, *, waves=PORTAL_WAVES):
    """Rotate references by global wave index. The first third requests Tg only."""
    _require(type(waves) is int and waves in (3, PORTAL_WAVES)
             and 0 <= index < PORTAL_OWNERS and 0 <= wave < waves, "Invalid portal wave")
    return SMILES[(index + wave) % len(SMILES)], (TG,) if wave < waves // 3 else PROPERTIES


def _verified(path, digest):
    info = path.lstat()
    _require(stat.S_ISREG(info.st_mode) and info.st_size <= 16 * 1024**2, "Invalid RF asset")
    data = path.read_bytes()
    _require(sha256(data).hexdigest() == digest, "RF asset hash mismatch")
    return data


@lru_cache(maxsize=1)
def _reference():
    fixture = json.loads(_verified(REFERENCE, REFERENCE_SHA256))
    _require(set(fixture["weights_sha256"]) == set(MODELS.values())
             and set(fixture["original_single"]) == set(SHORT)
             and set(fixture["oligomer_nine"]) == set(SMILES)
             and all(set(row) == set(PROPERTIES) for row in fixture["oligomer_nine"].values()),
             "Incomplete station RF reference")
    return fixture


def install_models(directory: Path):
    """Only load the nine frozen files, after copying into a new private directory."""
    _offline()
    from app.services import predictor
    from sklearn.ensemble import RandomForestRegressor

    info = directory.lstat()
    _require(directory == directory.resolve(strict=True) and stat.S_ISDIR(info.st_mode)
             and stat.S_IMODE(info.st_mode) == 0o700 and info.st_uid == os.geteuid()
             and not any(directory.iterdir()), "Expected a private empty RF directory")
    _require(predictor.DESCRIPTOR_COUNT == 210 and predictor.PROPERTY_UNITS == UNITS
             and predictor.PROPERTY_MODELS == MODELS, "Unexpected station RF layout or units")
    for name, digest in _reference()["weights_sha256"].items():
        data = _verified(MODEL_SOURCE / name, digest)
        artifact = directory / name
        with artifact.open("xb") as stream:
            stream.write(data)
        artifact.chmod(0o400)
        _verified(artifact, digest)
    _require(set(predictor.get_available_properties(directory)) == set(PROPERTIES), "Missing RF model")
    for name in PROPERTIES:
        model = predictor.load_model(name, directory)
        _require(type(model) is RandomForestRegressor and model.n_features_in_ == 210
                 and model.n_outputs_ == 1 and len(model.estimators_) >= 2, "Unexpected RF model")
        model.n_jobs = 1


def _properties(properties):
    names = tuple(properties)
    _require(names == (TG,) or (len(names) == len(PROPERTIES) and set(names) == set(PROPERTIES)),
             "Expected one Tg or all nine RF properties")
    return names


def _joint():
    return os.getenv("DEV9001_CHAIN_JOINT") in ("1", "2", "3")


def _business_nine():
    return (all(os.getenv("DEV9001_CHAIN_" + name) == "1" for name in
                ("BUSINESS_NINE", "BUSINESS", "NINE", "SOAK", "MIXED", "ASSISTANT"))
            and all(os.getenv("DEV9001_CHAIN_" + name, "0") == "0" for name in
                    ("SMOKE", "JOINT", "EXTRA", "CONTINUOUS")))


def _delegated():
    return _joint() or _business_nine()


def _target(smiles):
    if _delegated() and re.fullmatch(r"\*C{2,21}\*", smiles):
        from tg import ASSISTANT_TG_C
        return {TG: ASSISTANT_TG_C[len(smiles)-4]}
    reference = _reference()
    if smiles in SHORT:
        return {TG: reference["original_single"][smiles]}
    _require(smiles in SMILES, "Unrecognized RF station input")
    return reference["oligomer_nine"][smiles]


def _matches(value, expected):
    return (type(value) in (float, int) and math.isfinite(value)
            and math.isclose(value, expected, rel_tol=1e-10, abs_tol=1e-10))


def check_values(smiles, properties, predictions):
    """Check an independently observed response or PG result against the frozen serial values."""
    names, reference = _properties(properties), _target(smiles)
    _require(isinstance(predictions, dict) and set(predictions) == set(names)
             and all(k in reference and _matches(predictions[k], reference[k]) for k in names),
             "RF values do not match the station reference")
    return True


def _features(smiles):
    from app.services.predictor import smiles_to_features

    cpu = thread_time_ns()
    start = monotonic_ns()
    features = smiles_to_features(smiles)
    end = monotonic_ns()
    elapsed = thread_time_ns() - cpu
    return features, dict(worker=_WORKER, start_ns=start, end_ns=end, cpu_ns=elapsed,
                          smiles_sha256=sha256(smiles.encode("ascii")).hexdigest())


class NineProbe:
    """Observe each process call. Keep the parent usage context out of spawned workers."""
    def __init__(self):
        _offline()
        self._lock = Lock()
        self._keys, self._rows = set(), []
        self._pool = None
        self._closed = False

    @contextmanager
    def bind(self, key, lane, controlled, *, properties=None):
        from app.services.prediction_workers import _call_probe

        key = _key(key)
        names = None if properties is None else _properties(properties)
        with self._lock:
            _require((lane == "portal" or (_delegated() and lane == "assistant" and names == (TG,)))
                     and controlled is False and not self._closed
                     and key not in self._keys and _call_probe.get() is None, "Invalid RF scope")
            self._keys.add(key)
        token = _call_probe.set(partial(self._call, key, names, {}, [], lane))
        try:
            yield
        finally:
            _call_probe.reset(token)

    def _call(self, key, names, reference, calls, lane, pool, fn, args):
        from app.services import prediction_workers, predictor
        from app.usage_context import current_usage_context

        usage = current_usage_context()
        with self._lock:
            _require(not self._closed and pool is prediction_workers.workers and pool.count == 8
                     and (self._pool is None or self._pool is pool), "Expected a shared eight-process RF pool")
            self._pool = pool
        _require(usage is not None and usage.module == "predict", "Missing native prediction usage context")
        if fn is predictor.smiles_to_features:
            smiles, = args
            _require(not reference and usage.kind == "task", "Unexpected RF feature call")
            reference.update(_target(smiles))
            name = None
            result, row = pool._submit(_features, smiles)
        else:
            _require(fn is predictor._predict_property and reference and usage.kind == "execution"
                     and args[2] == pool.model_dir, "Unexpected RF numeric call")
            name = args[0]
            _require(name in reference and name not in calls
                     and (names is None or len(calls) < len(names) and name == names[len(calls)]),
                     "Unexpected RF property")
            calls.append(name)
            # Same tree-level timing as the mixed run, with no barrier, hold or artificial waits.
            result, row, _ = pool._submit(_measure, args, None, False, False)
            _require(_matches(result[0], reference[name]), "RF worker disagrees with the station reference")
            row["execution_ms"] = result[1]
        with self._lock:
            self._rows.append(dict(key=key, lane=lane, controlled=False, property=name,
                                   task_id=usage.task_id, root_task_id=usage.root_task_id, **row))
        return result

    def report(self):
        with self._lock:
            return [r.copy() for r in self._rows]

    def close(self):
        with self._lock:
            self._closed = True


def _peak(rows):
    # Half-open intervals: release an occupied worker before a same-timestamp start.
    active, peak = set(), 0
    for _, start, worker in sorted((r[field], start, r["worker"]) for r in rows
                                   for field, start in (("start_ns", True), ("end_ns", False))):
        if start:
            _require(worker not in active, "Overlapping work on a single RF process")
            active.add(worker)
            peak = max(peak, len(active))
        else:
            active.remove(worker)
    return peak


def verify_pool(rows, expected):
    """Reconcile the worker log with request UUID -> (SMILES, ordered properties)."""
    by_key, by_property = defaultdict(list), defaultdict(list)
    workers, tasks = set(), set()
    for row in rows:
        key, name = row["key"], row["property"]
        assistant = key in expected and _delegated() and expected[key][0].startswith("*")
        _require(key in expected and row["lane"] == ("assistant" if assistant else "portal")
                 and row["controlled"] is False
                 and re.fullmatch("[0-9a-f]{24}", row["worker"])
                 and all(type(row[n]) is int and row[n] > 0 for n in ("start_ns", "end_ns", "cpu_ns"))
                 and row["start_ns"] < row["end_ns"] and row["task_id"] not in tasks, "Invalid RF evidence")
        workers.add(row["worker"])
        tasks.add(row["task_id"])
        by_key[key].append(row)
        if name is not None:
            _require(name in UNITS and row["cancelled"] is False and type(row["trees"]) is int
                     and row["trees"] == row["total_trees"] >= 2 and type(row["execution_ms"]) is int
                     and row["execution_ms"] >= (row["end_ns"] - row["start_ns"]) // 1_000_000,
                     "Incomplete RF forest")
            by_property[name].append(row)
    # Individual waves can use fewer processes. The full run must exercise all eight.
    _require(expected and set(by_key) == set(expected) and len(workers) <= 8
             and (len(expected) <= PORTAL_OWNERS or len(workers) == 8), "Missing requests or unexpected RF workers")
    for key, (smiles, properties) in expected.items():
        calls = by_key[key]
        names = _properties(properties)
        _require(tuple(r["property"] for r in calls) == (None, *names)
                 and set(names) <= _target(smiles).keys()
                 and calls[0]["smiles_sha256"] == sha256(smiles.encode("ascii")).hexdigest()
                 and all(r["root_task_id"] == calls[0]["task_id"] for r in calls)
                 and all(a["end_ns"] <= b["start_ns"] for a, b in zip(calls, calls[1:])),
                 "RF feature, property order or usage root mismatch")

    def timings(items):
        return metrics((r["end_ns"] - r["start_ns"]) / 1e6 for r in items)

    features = [r for r in rows if r["property"] is None]
    forests = [r for r in rows if r["property"] is not None]
    return dict(requests=len(expected), features=len(features), forests=len(forests), workers=len(workers),
                peak=_peak(rows), feature_peak=_peak(features), forest_peak=_peak(forests),
                feature_ms=timings(features), forest_ms=timings(forests),
                per_property_ms={name: timings(items) for name, items in by_property.items()},
                cpu_ms=round(sum(r["cpu_ns"] for r in rows) / 1e6, 3))
