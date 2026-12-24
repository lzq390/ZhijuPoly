from __future__ import annotations

from app.usage_context import usage_span

import json
import logging
import os
import warnings
from pathlib import Path
from threading import Lock
from time import monotonic_ns

from app.services import prediction_queue as rf
from app.services import prediction_workers

import joblib
import numpy as np
from rdkit import Chem
from rdkit.Chem import Descriptors

from app.config import PROJECT_ROOT
from app.utils.exceptions import (
    InvalidSmilesError,
    ModelArtifactError,
    UnsupportedPredictionPropertyError,
)

try:
    from sklearn.exceptions import InconsistentVersionWarning
except Exception:  # pragma: no cover - sklearn is expected at runtime
    InconsistentVersionWarning = Warning


PROPERTY_MODELS: dict[str, str] = {
    "Glass transition temperature": "rf_Glass transition temperature_exp.pkl",
    "Melting temperature": "rf_Melting temperature_exp.pkl",
    "Thermal decomposition temperature": "rf_Thermal decomposition temperature_exp.pkl",
    "Thermal decomposition weight loss": "rf_Thermal decomposition weight loss_exp.pkl",
    "Elongation at break": "rf_Elongation at break_exp.pkl",
    "Tensile stress strength at break": "rf_Tensile stress strength at break_exp.pkl",
    "O2 Permeability Barrer": "rf_O2 Permeability Barrer_exp.pkl",
    "Co2 Permeability Barrer": "rf_Co2 Permeability Barrer_exp.pkl",
    "H2 Permeability Barrer": "rf_H2 Permeability Barrer_exp.pkl",
}

PROPERTY_LABELS_ZH: dict[str, str] = {
    "Glass transition temperature": "玻璃化转变温度",
    "Melting temperature": "熔融温度",
    "Thermal decomposition temperature": "热分解温度",
    "Thermal decomposition weight loss": "热分解失重率",
    "Elongation at break": "断裂伸长率",
    "Tensile stress strength at break": "断裂拉伸强度",
    "O2 Permeability Barrer": "O₂ 渗透性",
    "Co2 Permeability Barrer": "CO₂ 渗透性",
    "H2 Permeability Barrer": "H₂ 渗透性",
}

PROPERTY_UNITS: dict[str, str] = {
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

# The shipped models expect the historical 210-descriptor RDKit layout.
# In the current RDKit build, `SPS` appears twice: once near the front and once
# as the last appended descriptor. The trained models align with the first 210
# entries, so we drop only the trailing descriptor.
DESCRIPTOR_ITEMS: tuple[tuple[str, object], ...] = tuple(Descriptors.descList[:-1])
DESCRIPTOR_NAMES: tuple[str, ...] = tuple(name for name, _ in DESCRIPTOR_ITEMS)
DESCRIPTOR_FUNCS = tuple(func for _, func in DESCRIPTOR_ITEMS)
DESCRIPTOR_COUNT = len(DESCRIPTOR_FUNCS)
FEATURE_CLIP_ABS = 1e6

_model_cache: dict[str, object] = {}
_model_load_locks = {name: Lock() for name in PROPERTY_MODELS}
_fallback_load_lock = Lock()


def _get_model_dir(model_dir: Path | None = None) -> Path:
    return model_dir or (PROJECT_ROOT / "model")


def _get_model_path(property_name: str, model_dir: Path | None = None) -> Path:
    try:
        model_name = PROPERTY_MODELS[property_name]
    except KeyError as exc:
        raise UnsupportedPredictionPropertyError(
            f"unsupported prediction property: {property_name}"
        ) from exc
    return _get_model_dir(model_dir) / model_name


def _normalize_feature_vector(values: list[float]) -> np.ndarray:
    feature_array = np.asarray(values, dtype=float)
    feature_array = np.nan_to_num(feature_array, nan=0.0, posinf=0.0, neginf=0.0)
    feature_array = np.clip(feature_array, -FEATURE_CLIP_ABS, FEATURE_CLIP_ABS)
    return feature_array.reshape(1, -1)


def get_available_properties(model_dir: Path | None = None) -> list[str]:
    available = []
    for property_name in PROPERTY_MODELS:
        if _get_model_path(property_name, model_dir).exists():
            available.append(property_name)
    return available


def load_model(property_name: str, model_dir: Path | None = None):
    model_path = _get_model_path(property_name, model_dir).resolve()
    cache_key = str(model_path)
    if cache_key in _model_cache:
        return _model_cache[cache_key]

    with _model_load_locks.get(property_name, _fallback_load_lock):
        if cache_key in _model_cache:
            return _model_cache[cache_key]
        if not model_path.exists():
            raise ModelArtifactError(f"model file not found for '{property_name}': {model_path}")

        with warnings.catch_warnings():
            warnings.simplefilter("ignore", InconsistentVersionWarning)
            model = joblib.load(model_path)

        expected_features = getattr(model, "n_features_in_", None)
        if expected_features is not None and int(expected_features) != DESCRIPTOR_COUNT:
            raise ModelArtifactError(
                "model feature size mismatch for "
                f"'{property_name}': expected {DESCRIPTOR_COUNT}, got {expected_features}"
            )

        if not hasattr(model, "predict"):
            raise ModelArtifactError(f"model artifact does not expose predict(): {model_path}")

        if rf.prediction_queue is not None:
            from sklearn.ensemble import RandomForestRegressor
            # The shipped forests use n_jobs=-1. Bound parallelism across requests on shared portal CPUs.
            if isinstance(model, RandomForestRegressor):
                model.n_jobs = 1
        _model_cache[cache_key] = model
        return model


def _ipc_pair(mol) -> tuple[float, float]:
    """RDKit 2023.09.1 AvgIpc and Ipc share the unweighted graph polynomial."""
    from rdkit.Chem import GraphDescriptors as graph

    distances = getattr(mol, "_adjMat", None)
    if distances is None:
        distances = Chem.GetDistanceMatrix(mol, 0)
        mol._adjMat = distances
    coefficients = abs(graph.Graphs.CharacteristicPolynomial(mol, np.equal(distances, 1)))
    average = graph.entropy.InfoEntropy(coefficients)
    # Preserve RDKit's summation order, including rounding on long chains.
    return float(average), float(sum(coefficients) * average)


def _native_estate_prefix() -> bool:
    if not rf.isolated_nine_profile():
        return False
    from rdkit import rdBase
    from rdkit.Chem.EState import EState

    return (rdBase.rdkitVersion == "2023.09.1" and len(DESCRIPTOR_FUNCS) == 210
            and DESCRIPTOR_FUNCS[0] is EState.MaxAbsEStateIndex
            and DESCRIPTOR_FUNCS[1] is EState.MaxEStateIndex
            and DESCRIPTOR_FUNCS[2] is EState.MinAbsEStateIndex
            and DESCRIPTOR_FUNCS[3] is EState.MinEStateIndex)


def smiles_to_features(smiles: str) -> np.ndarray:
    value = smiles.strip()
    if not value:
        raise InvalidSmilesError("smiles must not be empty")

    mol = Chem.MolFromSmiles(value)
    if mol is None:
        raise InvalidSmilesError(f"invalid smiles: {smiles}")

    descriptor_values: list[float] = []
    pair = None
    reuse = os.getenv("RF_PREDICTION_REUSE_IPC_POLYNOMIAL") == "1"
    share_indices = reuse and _native_estate_prefix()
    for index, descriptor_func in enumerate(DESCRIPTOR_FUNCS):
        # The first native descriptor computes atom indices on this fresh
        # molecule. Its three immediate neighbours use the same indices.
        # Keep RDKit's reductions, descriptor order and independent fallback.
        if share_indices and 0 < index < 4:
            try:
                descriptor_values.append(float(descriptor_func(mol, force=False)))
                continue
            except Exception:
                share_indices = False
        if reuse and index == 26:
            from rdkit import rdBase
            from rdkit.Chem import GraphDescriptors as graph

            if (rdBase.rdkitVersion == "2023.09.1" and len(DESCRIPTOR_FUNCS) == 210
                    and descriptor_func is graph.AvgIpc and DESCRIPTOR_FUNCS[42] is graph.Ipc):
                try:
                    pair = _ipc_pair(mol)
                except Exception:
                    # Keep the original independent per-descriptor error handling.
                    pass
        if pair is not None and index in (26, 42):
            descriptor_values.append(pair[0 if index == 26 else 1])
            continue
        try:
            descriptor_values.append(float(descriptor_func(mol)))
        except Exception:
            share_indices = False
            descriptor_values.append(float("nan"))

    return _normalize_feature_vector(descriptor_values)


def _predict_single_row(model, features: np.ndarray, *, progress=None) -> float:
    """Avoid building a joblib batch per property on the resident numeric process."""
    from sklearn.ensemble import RandomForestRegressor
    from sklearn.tree import DecisionTreeRegressor

    if (type(model) is not RandomForestRegressor or model.n_outputs_ != 1 or model.n_jobs != 1
            or features.shape != (1, DESCRIPTOR_COUNT) or model.n_features_in_ != DESCRIPTOR_COUNT
            or not model.estimators_ or not np.isfinite(features).all()
            or np.max(np.abs(features)) > FEATURE_CLIP_ABS
            or not all(type(t) is DecisionTreeRegressor and t.n_features_in_ == DESCRIPTOR_COUNT
                       and t.n_outputs_ == 1 for t in model.estimators_)):
        if progress is not None:
            raise ValueError("Tree progress requires a supported single-row forest")
        return float(model.predict(features)[0])
    # The public forest predictor also validates once and passes float32 to
    # every tree. Preserve serial float64 accumulation order, including ties.
    row = np.ascontiguousarray(features, dtype=np.float32)
    total = 0.0
    if progress is not None:
        progress.start(len(model.estimators_))
    # For the pinned sklearn release a single-output DecisionTreeRegressor
    # delegates to Tree.predict and selects column zero. Avoid the repeated
    # Python estimator checks for this already validated dense one-row input.
    from sklearn import __version__ as sklearn_version
    direct = sklearn_version == "1.8.0" and os.getenv("RF_PREDICTION_TREE_KERNEL") == "1"
    for tree in model.estimators_:
        total += float(tree.tree_.predict(row)[0, 0] if direct else tree.predict(row, check_input=False)[0])
        if progress is not None:
            progress.after_tree()
    return total / len(model.estimators_)


def _predict_property(property_name: str, features: np.ndarray, model_dir: Path, *, progress=None) -> tuple[float, int]:
    model = load_model(property_name, model_dir)
    if progress is not None:
        if os.getenv("RF_PREDICTION_SINGLE_ROW") != "1":
            raise ValueError("Tree progress requires single-row execution")
        progress.ready()
    started = monotonic_ns()
    value = (_predict_single_row(model, features, progress=progress) if os.getenv("RF_PREDICTION_SINGLE_ROW") == "1"
             else float(model.predict(features)[0]))
    return value, (monotonic_ns() - started) // 1_000_000


def _compute(pool, ticket, fn, *args, renew=None):
    if ticket is None:
        return pool.call(fn, *args)
    from app.task_control import admission

    # Only the numerical call holds a CPU permit. The owner ticket is still
    # live across waits, independent metering transactions and all nine calls.
    queue = rf.prediction_queue
    permits = queue.compute_slots
    before = monotonic_ns()
    if renew is None:
        permits.acquire()
    else:
        # If first start had to wait, release the wake-up permit before
        # rechecking this login and membership. No DB work holds a CPU slot.
        from fastapi import HTTPException
        deadline = before + queue.timeout * 1e9
        while True:
            # A slow recheck can exhaust the deadline even if a permit is
            # now free. Check the time before every attempt to start.
            remaining = (deadline - monotonic_ns()) / 1e9
            if remaining > 0 and permits.acquire(blocking=False):
                break
            if remaining <= 0 or not permits.acquire(timeout=remaining):
                raise HTTPException(429, {"code": "prediction_compute_queue_timeout",
                                          "message": "性质预测等待计算资源超时，请重试。"})
            permits.release()
            ticket.timings.compute_queue_ms += (monotonic_ns() - before) / 1e6
            ticket.timings.renew_count += 1
            renew()
            before = monotonic_ns()
    started = monotonic_ns()
    try:
        ticket.timings.compute_queue_ms += (started - before) / 1e6
        if renew is not None:
            ticket.timings.first_compute_queue_ms = ticket.timings.compute_queue_ms
            ticket.timings.pre_compute_ms = (started / 1e9 - ticket.started) * 1000
        with admission("cpu"):
            # The next owner's own checks may overlap this feature call.
            # Never hand off on a wake-up permit or on a forest call.
            if renew is not None and queue.early_handoff:
                queue.handoff(ticket)
            result = pool.call(fn, *args)
    finally:
        elapsed = (monotonic_ns() - started) / 1e6
        ticket.timings.compute_slot_ms += elapsed
        if renew is not None:
            ticket.timings.feature_slot_ms = elapsed
        permits.release()
    # Only completed work reaches this point. A temporary permit returned
    # before reauthorization above must not advance the admission FIFO.
    queue.numeric_call_finished()
    return result


def _predict_unbounded(smiles: str, properties: list[str], model_dir: Path | None = None, *,
                       split_ticket: rf.Ticket | None = None, renew=None) -> dict[str, float]:
    if not properties:
        raise UnsupportedPredictionPropertyError("at least one property must be requested")

    directory = _get_model_dir(model_dir)
    pool = prediction_workers.workers
    if pool is not None and pool.model_dir != directory:
        pool = None
    if split_ticket is not None and (pool is None or pool.count != rf.prediction_queue.workers):
        raise RuntimeError("Split RF execution requires the configured numeric pool")
    timed = pool is not None and os.getenv("RF_PREDICTION_TIMING") == "1"
    if timed:
        started = monotonic_ns()
        model_ms = worker_ns = 0
    features = (_compute(pool, split_ticket, smiles_to_features, smiles, renew=renew)
                if pool is not None else smiles_to_features(smiles))
    if timed:
        feature_ns = monotonic_ns() - started
    if split_ticket is not None and not split_ticket.handed_off:
        rf.prediction_queue.handoff(split_ticket)
    available_properties = set(get_available_properties(model_dir))
    predictions: dict[str, float] = {}
    for property_name in properties:
        if property_name not in available_properties:
            raise UnsupportedPredictionPropertyError(
                f"unsupported prediction property: {property_name}"
            )
        if pool is None:
            model = load_model(property_name, model_dir)
            with usage_span("predict"):
                predictions[property_name] = float(model.predict(features)[0])
        else:
            # Commit this property's admission before its actual numerical call; finish in the same owner context.
            if split_ticket is not None:
                enter = monotonic_ns()
            with usage_span("predict") as span:
                if timed or split_ticket is not None:
                    before_call = monotonic_ns()
                value, elapsed_ms = _compute(pool, split_ticket, _predict_property, property_name, features, directory)
                if timed or split_ticket is not None:
                    after_call = monotonic_ns()
                if timed:
                    worker_ns += after_call - before_call
                    model_ms += elapsed_ms
                span.set_metrics({"execution_ms": elapsed_ms})
                predictions[property_name] = value
            if split_ticket is not None:
                split_ticket.timings.metering_ms += (before_call - enter + monotonic_ns() - after_call) / 1e6

    if timed:
        # Worker wall time includes IPC and process scheduling. Never log
        # structures, feature vectors, predictions or owner identifiers.
        total_ns = monotonic_ns() - started
        logging.getLogger("uvicorn.error").info(json.dumps(dict(
            event="rf_compute", slots=pool.count, properties=len(properties),
            feature_wall_ms=round(feature_ns / 1e6, 3), forest_wall_ms=round(worker_ns / 1e6, 3),
            forest_compute_ms=model_ms, parent_ms=round((total_ns - feature_ns - worker_ns) / 1e6, 3),
        ), separators=(",", ":")))
    return predictions


def predict(smiles: str, properties: list[str], model_dir: Path | None = None, *,
            slot: rf.Ticket | None = None, confirm_session=None) -> dict[str, float]:
    from app.task_control import admission, authorize_prediction_start
    from app.auth.context import current_owner_id
    from fastapi import HTTPException
    from app.services.private_quotas import PrivateQuotaSettings
    if len(smiles) > PrivateQuotaSettings.from_environment().prediction_smiles_characters:
        raise InvalidSmilesError("SMILES exceeds the prediction input limit")
    properties = list(dict.fromkeys(properties))
    owner = current_owner_id()
    queue = rf.prediction_queue
    # HTTP has already waited asynchronously. Synchronous skill/query callers use the same FIFO.
    local_slot = queue.register(owner) if queue is not None and slot is None else None
    try:
        if local_slot is not None:
            queue.wait(local_slot)
        ticket = local_slot or slot
        if ticket is not None and ticket.timings is not None:
            if ticket.owner != owner or ticket.state != "running":
                raise HTTPException(403, "Invalid prediction admission")
            def authorize():
                before = monotonic_ns()
                if confirm_session is not None:
                    confirm_session()
                if not authorize_prediction_start(owner):
                    raise HTTPException(403, "Account disabled before execution")
                elapsed = (monotonic_ns() - before) / 1e6
                ticket.timings.start_auth_ms += elapsed
                ticket.timings.authorization_ms += elapsed
            authorize()
            return _predict_unbounded(smiles, properties, model_dir, split_ticket=ticket, renew=authorize)
        with admission("cpu"):
            if not authorize_prediction_start(owner):
                raise HTTPException(403, "Account disabled before execution")
            return _predict_unbounded(smiles, properties, model_dir)
    finally:
        if local_slot is not None:
            queue.release(local_slot)
