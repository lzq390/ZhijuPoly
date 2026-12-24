"""In-worker RF measurements for the disposable mixed portal/assistant run."""
from contextlib import contextmanager
from functools import partial
import os
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
from threading import Lock
from time import monotonic_ns, sleep, thread_time_ns
from uuid import UUID

from fastapi import HTTPException

from app.services import prediction_workers


# Each spawned numerical process imports this module independently.
_WORKER = secrets.token_hex(12)
_SLOTS = 8


class PredictionCancelled(HTTPException):
    """Let usage_span distinguish interruption from calculation failure."""


class _CancelledAtTree(Exception):
    pass


def _await_file(path):
    limit = monotonic_ns() + 120_000_000_000
    while not path.is_file():
        if not path.parent.is_dir() or monotonic_ns() >= limit:
            raise TimeoutError("RF rehearsal synchronization failed")
        sleep(.002)


class _Progress:
    def __init__(self, root, barrier, hold):
        self.root, self.barrier, self.hold = root, barrier, hold
        self.ends = []
        self.affinity = None

    def ready(self):
        if self.barrier:
            (self.root / (_WORKER + ".ready")).touch(mode=0o600, exist_ok=False)
            marker = self.root / "release"
            _await_file(marker)
            self.release_ns = int(marker.read_bytes())
            if os.getenv("DEV9001_CHAIN_COMPACT_API") == "1":
                # Controlled cohort only. Avoid waking two short-lived tree
                # traversals on the same CPU. Never widen the station cpuset.
                cpus = sorted(os.sched_getaffinity(0))
                names = sorted(p.stem for p in self.root.glob("*.ready"))
                if len(names) != _SLOTS or len(cpus) != _SLOTS:
                    raise RuntimeError("Expected eight workers on eight CPUs")
                self.affinity = cpus
                cpu = cpus[names.index(_WORKER)]
                os.sched_setaffinity(0, {cpu})
                if os.sched_getaffinity(0) != {cpu}:
                    raise RuntimeError("Unexpected controlled worker placement")

    def start(self, total):
        if total < 2:
            raise ValueError("Expected a multi-tree forest")
        self.total = total
        self.stop_at = total * 4 // 5 if self.hold else total
        self.trees = 0
        if self.barrier:
            # Finish input checks before the common start. Both the sleep
            # and the final 2 ms rendezvous precede all CPU and tree stamps.
            remaining = self.release_ns - monotonic_ns()
            lead = 2_000_000 if self.affinity is not None else 0
            if remaining > lead:
                sleep((remaining - lead) / 1e9)
            while monotonic_ns() < self.release_ns:
                pass
        self.before_cpu = thread_time_ns()
        self.start_ns = monotonic_ns()

    def after_tree(self):
        self.trees += 1
        if self.barrier:
            self.ends.append(monotonic_ns())
        if self.trees != self.stop_at:
            return
        self.end_ns = self.ends[-1] if self.barrier else monotonic_ns()
        self.cpu_ns = thread_time_ns() - self.before_cpu
        if self.hold:
            # No waiting or cancellation handshake counts as forest execution.
            (self.root / "partial").touch(mode=0o600, exist_ok=False)
            _await_file(self.root / "cancel")
            raise _CancelledAtTree


def _measure(args, root, barrier, hold):
    from app.services.predictor import _predict_property

    progress = _Progress(root, barrier, hold)
    try:
        result = _predict_property(*args, progress=progress)
    except _CancelledAtTree:
        result = None
    finally:
        if progress.affinity is not None:
            os.sched_setaffinity(0, progress.affinity)
            if os.sched_getaffinity(0) != set(progress.affinity):
                raise RuntimeError("Failed to restore RF worker placement")
    row = dict(worker=_WORKER, start_ns=progress.start_ns, end_ns=progress.end_ns,
               cpu_ns=progress.cpu_ns, trees=progress.trees, total_trees=progress.total,
               cancelled=result is None)
    return result, row, progress.ends


def _key(key):
    if not isinstance(key, str) or str(UUID(key)) != key:
        raise ValueError("Expected a canonical RF request UUID")
    return key


class Probe:
    def __init__(self):
        if os.getenv("DEV9001_DISPOSABLE_CI") != "1":
            raise RuntimeError("Only the disposable offline harness can install this probe")
        self._temp = TemporaryDirectory(prefix="rf-probe-")
        self._root = Path(self._temp.name)
        self._lock = Lock()
        self._held = self._pool = None
        self._reserved = set()
        self._wave = set()
        self._rows = {}
        self._ends = {}

    @contextmanager
    def bind(self, key, lane, controlled):
        if lane not in ("assistant", "portal") or type(controlled) is not bool:
            raise ValueError("Invalid RF request scope")
        context = prediction_workers._call_probe
        if context.get() is not None or not self._root.is_dir():
            raise RuntimeError("Nested or closed RF rehearsal scope")
        token = context.set(partial(self._call, _key(key), lane, controlled))
        try:
            yield
        finally:
            context.reset(token)

    def _call(self, key, lane, controlled, pool, fn, args):
        from app.services import predictor

        if fn is not predictor._predict_property:
            return pool._submit(fn, *args)
        with self._lock:
            if (key in self._reserved or pool is not prediction_workers.workers or pool.count != _SLOTS
                    or (self._pool is not None and self._pool is not pool)):
                raise RuntimeError("Expected one property per request on the same eight-worker pool")
            self._pool = pool
            self._reserved.add(key)
            barrier = controlled and len(self._wave) < _SLOTS
            if barrier:
                self._wave.add(key)
            hold = self._held == key
            if hold and not barrier:
                raise RuntimeError("Cancellation requires a controlled first-wave request")
        value, row, ends = pool._submit(_measure, args, self._root, barrier, hold)
        with self._lock:
            self._rows[key] = dict(key=key, lane=lane, controlled=controlled, **row)
            if barrier:
                self._ends[key] = ends
        if row["cancelled"]:
            raise PredictionCancelled(409, {"code": "prediction_cancelled"})
        return value

    def hold_for_cancel(self, key):
        with self._lock:
            if self._held is not None or key in self._reserved:
                raise RuntimeError("Only one request can be selected before dispatch")
            self._held = _key(key)

    def partial(self, key):
        return (key == self._held and (self._root / "partial").is_file()
                and not (self._root / "cancel").exists())

    def cancel(self, key):
        with self._lock:
            if not self.partial(key):
                raise RuntimeError("No matching partially computed forest")
            (self._root / "cancel").touch(mode=0o600, exist_ok=False)

    def ready(self):
        return 0 if (self._root / "release").exists() else sum(1 for _ in self._root.glob("*.ready"))

    def release(self):
        with self._lock:
            if self.ready() != _SLOTS or len(self._wave) != _SLOTS:
                raise RuntimeError("Eight distinct forest workers must be waiting")
            # Give all workers time to notice the release before the shared start.
            tmp = self._root / "release.tmp"
            tmp.write_text(str(monotonic_ns() + 40_000_000))
            tmp.replace(self._root / "release")

    def report(self):
        with self._lock:
            if len(self._ends) == _SLOTS:
                wave = [self._rows[k] for k in self._wave]
                start = max(r["start_ns"] for r in wave)
                end = min(r["end_ns"] for r in wave)
                # Each worker must finish a complete real tree in the common
                # interval. Merely having eight outstanding futures is insufficient.
                if (len({r["worker"] for r in wave}) != _SLOTS or any(r["cpu_ns"] <= 0 for r in wave)
                        or any(not any(start <= a < b <= end for a, b in zip(times, times[1:]))
                               for times in self._ends.values())):
                    print("RF incomplete tree overlap", dict(common_ns=end-start,
                          complete=[any(start <= a < b <= end for a, b in zip(t, t[1:]))
                                    for t in self._ends.values()]), flush=True)
                    raise AssertionError("No shared eight-worker forest computation window")
            return [row.copy() for row in self._rows.values()]

    def close(self):
        self._temp.cleanup()
