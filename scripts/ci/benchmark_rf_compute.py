"""Compute-only RF sizing in an offline copy of the API image.

Run one candidate per fresh container to isolate memory. Use the pinned image
and bind backend/app, model, task_usage and scripts read-only below /app.
Configure PYTHONPATH=/app/backend:/app, BLAS, MKL and OMP thread limits of one
and no network or service credentials. No API, database, admission or settlement
is exercised here. The original numerical functions run with synthetic inputs.
Each JSON line reports a phase in order. Durations are in milliseconds.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import math
import os
from pathlib import Path
from threading import Barrier, BoundedSemaphore
from time import monotonic, time

CGROUP = Path("/sys/fs/cgroup")
TG = "Glass transition temperature"
SHORT = ["*" + "C" * n + "*" for n in range(2, 22)]
LONG = ["CC" * 84, "CCO" * 56, "CC(C)" * 56, "CO" * 84, "CC(C)C" * 42] * 4


def emit(**data):
    print(json.dumps({"at": time(), **data}, allow_nan=False), flush=True)


def resources():
    cpu = {k: int(v) for k, v in (row.split() for row in (CGROUP / "cpu.stat").read_text().splitlines())}
    return {"cpu_ms": cpu["usage_usec"] / 1000, "throttle_ms": cpu["throttled_usec"] / 1000,
            "memory_current_mib": round(int((CGROUP / "memory.current").read_text()) / 2**20, 2),
            "peak_mib": round(int((CGROUP / "memory.peak").read_text()) / 2**20, 2)}


def quantiles(rows, key):
    times = sorted(r[key] for r in rows if r["ok"])
    def rank(q):
        index = math.ceil(q * len(rows)) - 1
        return times[index] if index < len(times) else None
    return {"p50": rank(.5), "p95": rank(.95), "max": max(times, default=None)}


def wave(predictor, model_dir, pool, workers, label, inputs, references):
    gate = Barrier(len(inputs) + 1, timeout=30)
    slots = BoundedSemaphore(workers)

    def call(fn, *args):
        return pool.call(fn, *args) if pool is not None else fn(*args)

    def request(idx):
        smiles = inputs[idx]
        expected = references[smiles]
        gate.wait()
        sent = monotonic()
        try:
            with slots:
                active = monotonic()
                features = call(predictor.smiles_to_features, smiles)
                described = monotonic()
                result = {}
                measured = 0
                for prop in expected:
                    value, elapsed = call(predictor._predict_property, prop, features, model_dir)
                    measured += elapsed
                    result[prop] = value
                finish = monotonic()
            delta = max(abs(result[k] - expected[k]) for k in expected)
            valid = all(math.isfinite(result[k]) and math.isclose(result[k], expected[k],
                        rel_tol=1e-10, abs_tol=1e-10) for k in expected)
            return {"index": idx, "ok": valid, "values": len(result), "error_abs": delta if math.isfinite(delta) else None,
                    "offset": round((sent - started) * 1000, 3), "queue": round((active - sent) * 1000, 3),
                    "features": round((described - active) * 1000, 3), "forest": round((finish - described) * 1000, 3),
                    "forest_inner_floor": measured, "execute": round((finish - active) * 1000, 3),
                    "total": round((finish - sent) * 1000, 3)}
        except Exception as error:
            return {"index": idx, "ok": False, "error": type(error).__name__}

    with ThreadPoolExecutor(len(inputs)) as clients:
        work = [clients.submit(request, i) for i in range(len(inputs))]
        before = resources()
        started = monotonic()
        gate.wait()
        rows = [f.result() for f in work]
        elapsed = (monotonic() - started) * 1000
        after = resources()
    cpu = after["cpu_ms"] - before["cpu_ms"]
    emit(label=label, n=len(rows), ok=sum(r["ok"] for r in rows), rows=rows,
         stats={k: quantiles(rows, k) for k in ("queue", "features", "forest", "forest_inner_floor", "execute", "total")},
         wall_ms=round(elapsed, 3), cpu_ms=round(cpu, 3), cores=round(cpu / elapsed, 3),
         throttle_ms=round(after["throttle_ms"] - before["throttle_ms"], 3),
         memory_current_mib=after["memory_current_mib"], peak_mib=after["peak_mib"])
    if not all(r["ok"] for r in rows):
        raise RuntimeError("A numerical result did not match the serial reference")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--workers", type=int, choices=range(1, 21))
    mode.add_argument("--thread-jobs", type=int, choices=(-1, 1))
    parser.add_argument("--tg-only", action="store_true",
                        help="Validate only the assistant's mounted Tg weight with the five station inputs")
    parser.add_argument("--model-dir", help="Model mount, e.g. /m3model for the isolated assistant")
    parser.add_argument("--rounds", type=int, default=2)
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error("at least one round is required")

    import joblib
    from app.services import predictor, prediction_workers
    from threadpoolctl import threadpool_limits

    fixture = Path(__file__).resolve().parents[1] / "tests/fixtures/station-rf-reference.json"
    data = json.loads(fixture.read_text())
    model_dir = predictor._get_model_dir(Path(args.model_dir) if args.model_dir else None)
    artifacts = [predictor.PROPERTY_MODELS[TG]] if args.tg_only else predictor.PROPERTY_MODELS.values()
    for file in artifacts:
        if hashlib.sha256((model_dir / file).read_bytes()).hexdigest() != data["weights_sha256"][file]:
            raise RuntimeError("Unexpected RF artifact")
    if args.tg_only:
        references = {s: {TG: value} for s, value in data["original_single"].items()}
        if len(references) != 5 or predictor.PROPERTY_UNITS[TG] != "°C":
            raise RuntimeError("Unexpected Tg fixture or unit")
        short = list(references) * 4
    else:
        short = SHORT
        references = data["oligomer_nine"]
        if set(references) != set(LONG) or any(set(row) != set(predictor.PROPERTY_MODELS) for row in references.values()):
            raise RuntimeError("Incomplete nine-property fixture")
    threadpool_limits(limits=1)
    workers = args.workers or 2
    model = predictor.load_model(TG, model_dir)
    emit(label="config", args=vars(args), reference_image=data["runtime_image"], reference_asset=data["asset_release"],
         single_row=os.getenv("RF_PREDICTION_SINGLE_ROW") == "1",
         default_jobs=model.n_jobs, joblib_cpus=joblib.cpu_count(), cpuset=sorted(os.sched_getaffinity(0)),
         cpu_max=(CGROUP / "cpu.max").read_text().strip(), memory_max=(CGROUP / "memory.max").read_text().strip())
    model.n_jobs = 1
    if not args.tg_only:
        for smiles in short:
            features = predictor.smiles_to_features(smiles)
            references[smiles] = {TG: float(model.predict(features)[0])}

    pool = None
    try:
        before = monotonic()
        if args.workers:
            pool = prediction_workers.NumericWorkers(workers, model_dir)
            pool.start()
        else:
            model.n_jobs = args.thread_jobs
        emit(label="ready", startup_ms=round(1000 * (monotonic() - before), 3), **resources())
        wave(predictor, model_dir, pool, workers, "single_tg", short[:1], references)
        if pool and not args.tg_only:
            wave(predictor, model_dir, pool, workers, "single_nine", LONG[:1], references)
        for r in range(1, args.rounds + 1):
            wave(predictor, model_dir, pool, workers, f"tg_{r}", short, references)
            if pool and not args.tg_only:
                wave(predictor, model_dir, pool, workers, f"nine_{r}", LONG, references)
    finally:
        if pool:
            pool.stop()


if __name__ == "__main__":
    main()
