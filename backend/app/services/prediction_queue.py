"""Bounded FIFO for synchronous RF predictions on the single-process scientific API."""
from __future__ import annotations

import asyncio
from collections import deque
from concurrent.futures import Future, TimeoutError
from dataclasses import dataclass, field
from os import getenv
from threading import BoundedSemaphore, Event, Lock
from time import monotonic
from uuid import UUID, uuid4

from fastapi import HTTPException, Request

from app.services.prediction_workers import execution_slots, numeric_processes


@dataclass
class SplitTimings:
    compute_slot_ms: float = 0
    compute_queue_ms: float = 0
    authorization_ms: float = 0
    metering_ms: float = 0
    dispatch_auth_ms: float = 0
    start_auth_ms: float = 0
    feature_slot_ms: float = 0
    first_compute_queue_ms: float = 0
    dispatch_hold_ms: float = 0
    pre_compute_ms: float = 0
    renew_count: int = 0


@dataclass(eq=False)
class Ticket:
    owner: str
    request_id: UUID
    submitted: float = field(default_factory=monotonic)
    started: float | None = None
    state: str = "queued"
    notification: Future = field(default_factory=Future)
    timings: SplitTimings | None = None
    handed_off: bool = False


class _FifoComputeSlots:
    """Pass each returned numeric permit directly to the oldest blocked call.

    A semaphore wake alone lets the releasing worker (or another forest)
    reacquire the permit before the woken thread gets scheduled. The initial
    feature wait is especially sensitive to this across nine properties.
    """

    def __init__(self, count: int):
        self._limit = self._value = count
        self._lock = Lock()
        self._waiters: deque[Event] = deque()

    def available_count(self) -> int:
        """Advisory only. A direct handoff is never counted as free."""
        with self._lock:
            return self._value

    def acquire(self, blocking=True, timeout=None):
        if not blocking and timeout is not None:
            raise ValueError("Timeout requires a blocking acquire")
        with self._lock:
            if self._value:
                self._value -= 1
                return True
            if not blocking:
                return False
            ready = Event()
            self._waiters.append(ready)
        acquired = False
        try:
            acquired = ready.wait(timeout)
            return acquired
        finally:
            if not acquired:
                with self._lock:
                    # The release can race a timeout or interrupted wait.
                    if ready.is_set():
                        self._return_locked()
                    else:
                        self._waiters.remove(ready)

    def _return_locked(self):
        if self._waiters:
            self._waiters.popleft().set()
        elif self._value < self._limit:
            self._value += 1
        else:
            raise ValueError("Numeric permit returned twice")

    def release(self):
        with self._lock:
            self._return_locked()

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *args):
        self.release()


def isolated_nine_profile() -> bool:
    if getenv("DEV9001_CHAIN_NINE") == "1" and getenv("DEV9001_CHAIN_PARALLEL_METERING") == "1":
        from app.services.entitlement_repository import _isolated_billing
        return _isolated_billing()
    return False


def _numeric_permits(workers):
    return _FifoComputeSlots(workers) if isolated_nine_profile() else BoundedSemaphore(workers)


class PredictionQueue:
    def __init__(self, capacity: int, timeout: float, workers: int = 2, *, split: bool = False,
                 dispatch_limit: int | None = None, early_handoff: bool = False):
        if not split and (dispatch_limit is not None or early_handoff):
            raise ValueError("RF dispatch tuning requires split execution")
        if dispatch_limit is not None and not workers <= dispatch_limit <= workers + capacity:
            raise ValueError("Invalid RF initial dispatch limit")
        self.capacity = capacity
        self.timeout = timeout
        self.workers = workers
        self.dispatch_limit = workers if dispatch_limit is None else dispatch_limit
        self.early_handoff = early_handoff
        # The FIFO bounds the first-start pipeline. Numeric work has a
        # separate limit, shared by feature extraction and all properties.
        self.compute_slots = _numeric_permits(workers) if split else None
        self._pending: deque[Ticket] = deque()
        self._owners: dict[str, Ticket] = {}
        self._running = 0
        self._lock = Lock()
        self._shared_fifo = False

    def enable_dev9001_fifo(self) -> None:
        """Configure the imported singleton once, before either listener starts."""
        with self._lock:
            if (self._shared_fifo or self._owners or self.compute_slots is None
                    or not self.early_handoff or (self.workers, self.capacity, self.timeout,
                                                 self.dispatch_limit) != (8, 12, 120, 8)):
                raise RuntimeError("Expected an unused split 8+12 RF queue with early handoff and 120s timeout")
            self.compute_slots = _FifoComputeSlots(self.workers)
            self._shared_fifo = True

    def register(self, owner: str, request_id: UUID | None = None) -> Ticket:
        with self._lock:
            if owner in self._owners:
                raise HTTPException(429, {"code":"user_capacity", "message":"本账号已有等待或运行中的性质预测。"})
            if len(self._owners) >= self.workers + self.capacity:
                raise HTTPException(429, {"code":"channel_capacity", "message":"性质预测队列已满，请稍后重试。"})
            ticket = Ticket(owner, request_id or uuid4())
            if self.compute_slots is not None:
                ticket.timings = SplitTimings()
            self._owners[owner] = ticket
            self._pending.append(ticket)
            self._dispatch_locked()
            return ticket

    def _dispatch_locked(self) -> None:
        # Early handoff releases preparation, not the occupied numeric slot.
        # Keep the next owner cancellable and unmetered until a slot is free.
        if self._shared_fifo and not self.compute_slots.available_count():
            return
        self._dispatch_up_to_locked(self.dispatch_limit)

    def _dispatch_up_to_locked(self, limit: int) -> None:
        while self._pending and self._running < limit:
            ticket = self._pending.popleft()
            now = monotonic()
            if now - ticket.submitted >= self.timeout:
                ticket.state = "timed_out"
                del self._owners[ticket.owner]
            else:
                self._running += 1
                ticket.state = "running"
                ticket.started = now
            ticket.notification.set_result(None)

    def owns_running(self, owner: str, ticket: Ticket) -> bool:
        """Only the original, live ticket may be passed in from an upstream gate."""
        with self._lock:
            return (isinstance(ticket, Ticket) and ticket.owner == owner
                    and self._owners.get(owner) is ticket and ticket.state == "running" and not ticket.handed_off)

    def status(self, owner: str, request_id: UUID) -> dict:
        with self._lock:
            ticket = self._owners.get(owner)
            if ticket is None or ticket.request_id != request_id:
                return {"state":"idle"}
            return {"state":ticket.state, "position":self._pending.index(ticket) + 1 if ticket.state == "queued" else 0}

    def cancel(self, owner: str, request_id: UUID, state: str = "cancelled") -> bool:
        with self._lock:
            ticket = self._owners.get(owner)
            if ticket is None or ticket.request_id != request_id or ticket.state != "queued":
                return False
            self._pending.remove(ticket)
            del self._owners[owner]
            ticket.state = state
            ticket.notification.set_result(None)
            return True

    def _check_start(self, ticket: Ticket) -> None:
        if not ticket.notification.done():
            self.cancel(ticket.owner, ticket.request_id, "timed_out")
        if ticket.state == "timed_out":
            raise HTTPException(429, {"code":"prediction_queue_timeout", "message":"性质预测排队超时，请重试。"})
        if ticket.state == "cancelled":
            raise HTTPException(409, {"code":"prediction_cancelled", "message":"已取消排队中的性质预测。"})

    def wait(self, ticket: Ticket) -> None:
        try:
            ticket.notification.result(timeout=max(0, self.timeout - (monotonic() - ticket.submitted)))
        except TimeoutError:
            pass
        self._check_start(ticket)

    async def wait_http(self, ticket: Ticket, request: Request, *, check_queued=None) -> None:
        # Wait on the HTTP event loop, leaving the ordinary API thread pool free for portal reads.
        notification = asyncio.wrap_future(ticket.notification)
        next_check = ticket.submitted + 1
        while not ticket.notification.done():
            remaining = self.timeout - (monotonic() - ticket.submitted)
            if remaining <= 0:
                break
            if await request.is_disconnected():
                self.cancel(ticket.owner, ticket.request_id)
                break
            await asyncio.wait([notification], timeout=min(0.25, remaining))
            if check_queued and not ticket.notification.done() and monotonic() >= next_check:
                await check_queued()
                next_check = monotonic() + 1
        self._check_start(ticket)

    def handoff(self, ticket: Ticket) -> None:
        """Open an initial dispatch place without releasing the owner or CPU permit."""
        with self._lock:
            if (self.compute_slots is None or self._owners.get(ticket.owner) is not ticket
                    or ticket.state != "running" or ticket.handed_off):
                raise RuntimeError("Invalid RF queue handoff")
            ticket.handed_off = True
            ticket.timings.dispatch_hold_ms = (monotonic() - ticket.started) * 1000
            self._running -= 1
            self._dispatch_locked()

    def numeric_call_finished(self) -> None:
        """Retry dispatch after a numeric permit was returned, retaining the owner.

        A shared queue can defer dispatch at handoff while all workers are
        busy. Do not wait for the previous owner's settlement to check again.
        """
        with self._lock:
            if self._pending and self._running < self.dispatch_limit:
                self._dispatch_locked()

    def finish_compute(self, ticket: Ticket) -> None:
        """Return a non-split request's dispatch place once its RF work is over.

        The place bounds RF execution only. The owner stays registered until
        release, so a caller's remaining database work, such as a property
        query's similarity search or entitlement settlement, never delays other
        owners. Split execution hands off after feature extraction instead.
        """
        with self._lock:
            if (self.compute_slots is not None or self._owners.get(ticket.owner) is not ticket
                    or ticket.state != "running" or ticket.handed_off):
                return
            ticket.handed_off = True
            self._running -= 1
            self._dispatch_locked()

    def release(self, ticket: Ticket) -> None:
        with self._lock:
            if self._owners.get(ticket.owner) is not ticket:
                return
            if ticket.state == "queued":
                self._pending.remove(ticket)
            elif not ticket.handed_off:
                self._running -= 1
            del self._owners[ticket.owner]
            self._dispatch_locked()


def configured_queue() -> PredictionQueue | None:
    capacity = int(getenv("RF_PREDICTION_QUEUE_CAPACITY", "0"))
    timeout = float(getenv("RF_PREDICTION_QUEUE_TIMEOUT_SECONDS", "30"))
    if not 0 <= capacity <= 64 or not 0 < timeout <= 300:
        raise ValueError("Invalid RF prediction queue capacity or timeout")
    split = getenv("RF_PREDICTION_SPLIT") == "1"
    if split and (not capacity or not numeric_processes()):
        raise ValueError("Split RF execution requires a bounded queue and numeric processes")
    limit = getenv("RF_PREDICTION_DISPATCH_LIMIT")
    early = getenv("RF_PREDICTION_EARLY_HANDOFF", "0")
    if early not in ("0", "1") or (not split and (limit is not None or early == "1")):
        raise ValueError("Invalid RF dispatch settings")
    return PredictionQueue(capacity, timeout, workers=execution_slots(), split=split,
                           dispatch_limit=int(limit) if limit is not None else None,
                           early_handoff=early == "1") if capacity else None


prediction_queue = configured_queue()
