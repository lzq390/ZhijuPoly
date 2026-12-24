"""Bounded, preloaded RF processes. Each API owns its local CPU budget."""
from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from contextvars import ContextVar
from multiprocessing import get_context
from os import environ, getpid
from pathlib import Path
from threading import Lock


# Process-local and unset outside the explicitly scoped offline rehearsal.
_call_probe = ContextVar("rf_call_probe", default=None)


def numeric_processes() -> int:
    count = int(environ.get("RF_PREDICTION_NUMERIC_PROCESSES", "0"))
    if not 0 <= count <= 8:
        raise ValueError("RF_PREDICTION_NUMERIC_PROCESSES must be between 0 and 8")
    return count


def execution_slots() -> int:
    # With no process pool, keep the legacy in-process admission limit.
    return numeric_processes() or 2


def _initialize(model_dir: Path, barrier) -> None:
    from app.services.predictor import get_available_properties, load_model
    from threadpoolctl import threadpool_limits

    for property_name in get_available_properties(model_dir):
        model = load_model(property_name, model_dir)
        if hasattr(model, "n_jobs"):
            model.n_jobs = 1
    threadpool_limits(limits=1)
    # Startup is ready only after all workers can read their immutable public weights.
    barrier.wait(timeout=60)


class NumericWorkers:
    def __init__(self, count: int, model_dir: Path):
        self.count = count
        self.model_dir = model_dir
        self._pool: ProcessPoolExecutor | None = None
        self._lock = Lock()

    def start(self) -> ProcessPoolExecutor:
        with self._lock:
            if self._pool is None:
                # Spawn ensures no parent DB connection or request context is inherited.
                context = get_context("spawn")
                pool = ProcessPoolExecutor(self.count, mp_context=context, initializer=_initialize,
                                           initargs=(self.model_dir, context.Barrier(self.count)))
                try:
                    probes = [pool.submit(getpid) for _ in range(self.count)]
                    for probe in probes:
                        probe.result(timeout=90)
                except BaseException:
                    pool.shutdown(wait=True, cancel_futures=True)
                    raise
                self._pool = pool
            return self._pool

    def call(self, fn, *args):
        probe = _call_probe.get()
        if probe is not None:
            return probe(self, fn, args)
        return self._submit(fn, *args)

    def _submit(self, fn, *args):
        pool = self.start()
        try:
            return pool.submit(fn, *args).result()
        except BrokenProcessPool:
            # A failed calculation is never replayed. A subsequent request can create a fresh pool.
            with self._lock:
                if self._pool is pool:
                    self._pool = None
            pool.shutdown(wait=False, cancel_futures=True)
            raise

    def stop(self) -> None:
        with self._lock:
            pool, self._pool = self._pool, None
        if pool is not None:
            pool.shutdown(wait=True, cancel_futures=True)


workers: NumericWorkers | None = None


def start(model_dir: Path) -> None:
    global workers
    count = numeric_processes()
    if count:
        pool = NumericWorkers(count, model_dir)
        pool.start()
        workers = pool


def stop() -> None:
    global workers
    pool, workers = workers, None
    if pool is not None:
        pool.stop()
