"""Shared, pre-metering RF admission for the disposable mixed rehearsal only."""
import asyncio
from contextlib import asynccontextmanager, contextmanager, nullcontext
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import sys
from time import monotonic_ns
from uuid import UUID, uuid4

from anyio import WouldBlock
from anyio.to_thread import current_default_thread_limiter, run_sync
from fastapi import HTTPException, Request
from starlette.middleware import Middleware
from starlette.responses import JSONResponse

from app.auth.context import current_identity
from app.services import prediction_queue, prediction_workers
from app.task_control import authorize_prediction_start
from tg import TgCheck, live_grant, require

ROOT = Path("/exchange")
PREDICT = "/api/v1/predict"
PRIVATE = {"Cache-Control": "private, no-store"}


def failure_summary(status, lane, stage):
    """Preserve only structural failure data before the temporary database exits."""
    from app import postgres_pool

    chain = []
    exc = sys.exception()
    while exc is not None and len(chain) < 5:
        tb = exc.__traceback__
        while tb and tb.tb_next:
            tb = tb.tb_next
        chain.append((type(exc).__name__, getattr(exc, "sqlstate", None), tb and Path(tb.tb_frame.f_code.co_filename).name,
                      tb and tb.tb_lineno))
        exc = exc.__cause__ or exc.__context__
    stats = {role: pool.get_stats().get("requests_errors", 0)
             for role, (_, pool) in postgres_pool._pools.copy().items()}
    print("RF failure", json.dumps(dict(status=status, lane=lane, stage=stage,
          exceptions=chain, pool_errors=stats)), flush=True)


def install(portal, authority, probe, *, priority_limiter, dispatch_limiter):
    require(all(os.getenv(k) == "1" for k in (
        "DEV9001_DISPOSABLE_CI", "DEV9001_CHAIN_MIXED", "DEV9001_CHAIN_TG",
        "DEV9001_CHAIN_ASSISTANT", "DEV9001_CHAIN_TWENTY"))
        and portal.middleware_stack is authority.middleware_stack is None
        and portal.user_middleware[-1].cls is TgCheck and authority.state.assistant_ci
        and portal.state.settings is authority.state.settings
        and prediction_queue.prediction_queue is None and prediction_workers.workers.count == 8,
        "Expected the private mixed RF stack")
    owners = json.loads((ROOT / "registry.json").read_bytes())["owners"]
    gate = Gate(probe, owners["g"]["user_id"], dispatch_limit=10,
                priority_limiter=priority_limiter, dispatch_limiter=dispatch_limiter)
    prediction_queue.prediction_queue = gate.queue
    # Both stacks have already authenticated the user here. TgCheck calls
    # wrap after verifying the portal handoff and before metering.
    portal.state.mixed_gate = authority.state.mixed_gate = gate
    authority.user_middleware.insert(1, Middleware(gate.wrap, lane="assistant"))
    portal.add_api_route(PREDICT + "/queue/{request_id}", gate.command, methods=["GET", "DELETE"])
    return gate


class SharedQueue(prediction_queue.PredictionQueue):
    """Allow admission to overlap computation, but keep cancellation before metering."""

    def _dispatch_locked(self):
        # A fully occupied worker pool must leave new tickets in the FIFO.
        # Completing a numeric call wakes the FIFO even before settlement.
        if isinstance(self.compute_slots, prediction_queue._FifoComputeSlots):
            # Cap preparation at one wave, including the initial burst.
            # Each feature handoff opens a preparation place while any
            # numeric slot is free. Don't throttle a second time based on
            # occupancy sampled before the next owner's DB checks.
            if self.compute_slots.available_count():
                self._dispatch_up_to_locked(self.workers)
            return
        if self.compute_slots.acquire(blocking=False):
            self.compute_slots.release()
            super()._dispatch_locked()


@asynccontextmanager
async def _ordinary_slot(trace):
    """Measure the normal FIFO without changing its capacity or ordering."""
    trace["limiter_ns"] = monotonic_ns()
    async with current_default_thread_limiter():
        trace["token_ns"] = monotonic_ns()
        yield


@asynccontextmanager
async def _competing_slot(trace, dispatch, priority=None):
    """Borrow one AnyIO token at worker dispatch, after run_sync's checkpoint."""
    trace["final_limiter_ns" if priority is not None else "limiter_ns"] = monotonic_ns()
    shared = current_default_thread_limiter()
    if priority is not None:
        pools = (priority, dispatch, shared) if dispatch is not None else (priority, shared)
    else:
        # Leave dispatch capacity free for delivery when ordinary tokens are idle.
        pools = (shared, dispatch)
    held = None
    waiting = []

    def claim(pool, *, contended):
        nonlocal held
        held = pool, asyncio.current_task()
        if priority is not None:
            trace.update(final_token_ns=monotonic_ns(), final_reserved=pool is not shared,
                         final_contended=contended)
        else:
            trace["token_ns"] = monotonic_ns()

    async def compete(pool, ready):
        try:
            await pool.acquire()
        except BaseException as exc:
            if not ready.done():
                ready.set_exception(exc)
            return
        if ready.done():
            # Simultaneous wakeup or the caller already cancelled.
            pool.release()
        else:
            claim(pool, contended=True)
            ready.set_result(None)

    try:
        for pool in pools:
            try:
                pool.acquire_nowait()
            except WouldBlock:
                continue
            claim(pool, contended=False)
            break
        else:
            # Wait in each eligible FIFO. Only the caller runs work, once,
            # on the first token available, even on simultaneous releases.
            ready = asyncio.get_running_loop().create_future()
            try:
                for pool in pools:
                    waiting.append(asyncio.create_task(compete(pool, ready)))
                await ready
            finally:
                ready.cancel()
                for task in waiting:
                    if not task.done():
                        task.cancel()
            # Do not wait extra event-loop turns for the other queues to
            # unwind before starting the worker. Only one task can claim.
        assert held is not None
        yield
    finally:
        if held is not None:
            held[0].release_on_behalf_of(held[1])
        if any(not task.done() for task in waiting):
            await asyncio.gather(*waiting, return_exceptions=True)


@dataclass
class _PortalRun:
    login: str
    handoff: str | None
    key: str
    released: asyncio.Event = field(default_factory=asyncio.Event)


class Gate:
    """All mutations run on the one ASGI loop shared by the two Unix listeners."""

    def __init__(self, probe, interrupt_owner, *, dispatch_limit=8, priority_limiter=None, dispatch_limiter=None):
        self.queue = SharedQueue(capacity=12, timeout=120, workers=8, split=True,
                                 dispatch_limit=dispatch_limit, early_handoff=True)
        self.probe = probe
        self.interrupt_owner = interrupt_owner
        self.records = {}
        self.active = {}
        self._early_cancels = set()
        self._probe_ids = set()
        self._followers = {}
        # Only the disposable continuous fixture links consecutive POSTs.
        # Session and handoff identities never enter the timing records.
        self._continuous = os.getenv("DEV9001_CHAIN_CONTINUOUS") == "1"
        self._last_portal = {}
        # Backpressure before submitting a worker. Threads waiting for a
        # catalog reader would otherwise displace native checks and commits.
        self._portal_checks = asyncio.BoundedSemaphore(12)

        # Reserve two of those same slots for a response or cancellation.
        # Ordinary checks must wait here before borrowing a thread.
        self._ordinary_checks = asyncio.BoundedSemaphore(10)
        self._priority_limiter = priority_limiter
        self._dispatch_limiter = dispatch_limiter

    async def portal_check(self, check, *args, priority=False, schedule=None, dispatched=False):
        async with nullcontext() if priority else self._ordinary_checks:
            async with self._portal_checks:
                if priority and self._priority_limiter is not None:
                    trace = schedule if schedule is not None else {}
                    trace["final_gate_ns"] = monotonic_ns()
                    slot = _competing_slot(trace, self._dispatch_limiter, self._priority_limiter)
                    return await run_sync(check, *args, limiter=slot)
                if not priority and schedule is not None:
                    schedule["gate_ns"] = monotonic_ns()
                    slot = (_competing_slot(schedule, self._dispatch_limiter)
                            if dispatched and self._dispatch_limiter is not None else _ordinary_slot(schedule))
                    return await run_sync(check, *args, limiter=slot)
                return await run_sync(check, *args)

    def report(self):
        return [r.copy() for r in self.records.values()]

    def _active_probe(self, actor, key, lane):
        entry = self.active.get((actor.user_id, key))
        if entry and entry[:2] == (actor.session_id, lane):
            return entry[2]
        return None

    def cancel_assistant(self, actor):
        # Only the authority's cancellation_identity result enters here. Its
        # authenticated abort may beat the gateway POST on the other socket.
        owner, key = actor.user_id, actor.request_id
        if (owner, key) not in self.records:
            operation = (owner, actor.session_id, key)
            if operation in self._early_cancels:
                return False
            self._early_cancels.add(operation)
            waiting = self._followers.get(owner)
            if waiting and waiting[0] == operation:
                waiting[1].set()
            return True
        # An admitted operation can only be stopped while it is still queued.
        if not self._active_probe(actor, key, "assistant") or not self.queue.cancel(owner, UUID(key)):
            return False
        self.records[owner, key]["cancel_source"] = "router"
        return True

    async def command(self, request: Request, request_id: UUID):
        if not await self.portal_check(live_grant, request, priority=True):
            raise HTTPException(403, {"code": "workspace_denied"})
        actor, key = current_identity(), str(request_id)
        status = {"state": "idle"}
        probe_key = self._active_probe(actor, key, "portal")
        if probe_key:
            status = self.queue.status(actor.user_id, request_id)
            if (status["state"] == "running" and actor.user_id == self.interrupt_owner
                    and self.records[actor.user_id, key]["controlled"]):
                status["partial"] = self.probe.partial(probe_key)
        if request.method == "GET":
            return JSONResponse(status, headers=PRIVATE)
        if status.get("partial") and not self.records[actor.user_id, key].get("cancel_source"):
            self.probe.cancel(probe_key)
        elif status["state"] != "queued" or not self.queue.cancel(actor.user_id, request_id):
            raise HTTPException(409, {"code": "prediction_not_queued"})
        self.records[actor.user_id, key]["cancel_source"] = "portal"
        return JSONResponse({"state": "cancelled"}, headers=PRIVATE)

    def wrap(self, app, *, lane):
        async def wrapped(scope, receive, send):
            if (scope["type"] != "http" or scope["method"] != "POST" or scope["path"] != PREDICT):
                return await app(scope, receive, send)
            request = Request(scope, receive)
            sent = False

            async def deliver(message):
                nonlocal sent
                # The portal still rechecks its handoff before forwarding
                # headers. That check can reject before the first byte.
                await send(message)
                if message["type"] == "http.response.start":
                    sent = True

            try:
                return await self.admit(request, app, deliver, lane)
            except HTTPException as exc:
                if sent:
                    raise
                return await JSONResponse({"detail": exc.detail}, status_code=exc.status_code,
                                          headers=PRIVATE)(scope, receive, send)

        return wrapped

    @contextmanager
    def numeric_scope(self, ticket, record, count):
        """Measure first feature and last forest without changing native admission."""
        from app.services import predictor
        context = prediction_workers._call_probe
        measured = context.get()
        remaining = count

        def call(pool, fn, args):
            nonlocal remaining
            if fn is predictor.smiles_to_features:
                record["feature_ns"] = monotonic_ns()
                record["start_auth_ms"] = ticket.timings.start_auth_ms
                record["slot_wait_ms"] = ticket.timings.first_compute_queue_ms
                record["renewals"] = ticket.timings.renew_count
            result = measured(pool, fn, args)
            if fn is predictor._predict_property:
                remaining -= 1
                if remaining == 0:
                    record["computed_ns"] = monotonic_ns()
                    record["dispatch_hold_ms"] = ticket.timings.dispatch_hold_ms
            return result

        token = context.set(call)
        try:
            yield
        finally:
            context.reset(token)

    async def wait(self, request, ticket, granted, lane):
        # A revoked queued handoff must leave even when all eight workers are
        # blocked. Revalidate again on dispatch, before any usage observations.
        def still_granted():
            # A check waiting for an API thread can outlive its queue position.
            # Dispatch has its own mandatory check below.
            return ticket.state != "queued" or granted()

        check = self.portal_check if lane == "portal" else run_sync
        if ticket.notification.done():
            # No waiter or poll task for immediate admission. Still let the
            # queue check timeouts and cancellations before reauthorization.
            await self.queue.wait_http(ticket, request)
        else:
            waiter = asyncio.create_task(self.queue.wait_http(ticket, request))
            try:
                while not waiter.done():
                    await asyncio.wait([waiter], timeout=1.0)
                    if not waiter.done() and ticket.state == "queued" and not await check(still_granted):
                        if self.queue.cancel(ticket.owner, ticket.request_id):
                            raise HTTPException(403, {"code": "workspace_denied"})
                await waiter
            finally:
                if not waiter.done():
                    waiter.cancel()
                await asyncio.gather(waiter, return_exceptions=True)
        # live_grant holds the active user and login locks across the fresh
        # tier lookup, so the portal does not need a second tier transaction
        # here. Native execution still authorizes both lanes at first compute.
        awake = monotonic_ns()
        if lane == "portal":
            request.state.rf_wake_schedule = {}
            allowed = await check(granted, schedule=request.state.rf_wake_schedule, dispatched=True)
        else:
            allowed = await run_sync(authorize_prediction_start, ticket.owner) and await check(granted)
        if not allowed:
            raise HTTPException(403, {"code": "workspace_denied"})
        if await request.is_disconnected():
            raise HTTPException(409, {"code": "prediction_cancelled"})
        return awake

    async def wait_for_portal(self, request, granted, operation, lane):
        """Keep one authenticated tool request behind its own in-flight portal POST.

        No second FIFO position or usage reservation until the previous
        owner ticket leaves. Another login or duplicate lane cannot join.
        """
        owner, login, _ = operation
        if owner in self._followers:
            raise HTTPException(429, {"code": "user_capacity"})
        if (lane != "assistant" or operation in self._early_cancels
                or not any(user == owner and item[:2] == (login, "portal")
                           for (user, _), item in self.active.items())):
            return 0
        started = monotonic_ns()
        ready = asyncio.Event()
        self._followers[owner] = operation, ready
        try:
            async with asyncio.timeout(15):
                while not ready.is_set():
                    try:
                        await asyncio.wait_for(ready.wait(), 1.0)
                    except TimeoutError:
                        pass
                    if operation in self._early_cancels:
                        break
                    if not await run_sync(granted):
                        raise HTTPException(403, {"code": "workspace_denied"})
                    if await request.is_disconnected():
                        raise HTTPException(409, {"code": "prediction_cancelled"})
            return monotonic_ns() - started
        except TimeoutError:
            raise HTTPException(429, {"code": "prediction_queue_timeout"}) from None
        finally:
            del self._followers[owner]

    async def previous_release(self, request, actor, lane, record):
        """Join the prior POST's cleanup before registering a new ticket."""
        keys = request.headers.getlist("x-dev9001-previous-prediction")
        if not keys:
            return
        owner = actor.user_id
        prior = self._last_portal.get(owner)
        handoffs = request.headers.getlist("x-dev9001-tg-handoff")
        if (not self._continuous or lane != "portal" or not prior or len(keys) != 1
                or not prior.handoff or handoffs != [prior.handoff] or prior.login != actor.session_id
                or keys[0] != prior.key):
            raise HTTPException(409, {"code": "invalid_predecessor"})
        started = monotonic_ns()
        released = prior.released
        if not released.is_set():
            # The client may already have the body while the server is
            # recording response_finished. No FIFO position or charge yet.
            try:
                async with asyncio.timeout(8):
                    await released.wait()
            except TimeoutError:
                raise HTTPException(409, {"code": "predecessor_timeout"}) from None
        record["release_wait_ns"] = monotonic_ns() - started
        if (self._last_portal.get(owner) is not prior
                or "released_ns" not in self.records[owner, keys[0]]):
            raise HTTPException(409, {"code": "invalid_predecessor"})
        record["previous_key"] = keys[0]
        # No cached authority. wait() still does its normal live check
        # after admission and before the new POST can reach metering.

    async def admit(self, request, app, send, lane):
        actor = current_identity()
        if lane == "assistant":
            key = actor.request_id
            granted = request.state.revalidate_delegation
        else:
            ids = request.headers.getlist("x-prediction-request-id")
            key = ids[0] if len(ids) == 1 else ""
            granted = lambda: live_grant(request)
        try:
            uid = UUID(key)
            if str(uid) != key:
                raise ValueError
        except ValueError:
            raise HTTPException(400, {"code": "invalid_prediction_id"}) from None
        # Drain the small test input before wait_http checks for disconnects.
        # Reproduce the exact bytes for native validation and fingerprinting.
        body = bytearray()
        async for part in request.stream():
            if len(body) + len(part) > 16384:
                raise HTTPException(413, {"code": "prediction_too_large"})
            body.extend(part)
        offered = False

        async def replay():
            nonlocal offered
            if offered:
                return await request.receive()
            offered = True
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        slot = (actor.user_id, key)
        if slot in self.records:
            raise HTTPException(409, {"code": "duplicate_prediction_id"})
        controlled = (ROOT / "controlled").exists()
        record = dict(key=key, lane=lane, controlled=controlled, owner=actor.user_id, state="queued",
                      status=None, dispatched_ns=None, started_ns=None, ended_ns=None)
        await self.previous_release(request, actor, lane, record)
        operation = (actor.user_id, actor.session_id, key)
        record["owner_wait_ns"] = await self.wait_for_portal(request, granted, operation, lane)
        # No await between checking this run's cancellation and publishing
        # admission. A cancelled POST never reserves a slot or reaches metering.
        if lane == "assistant" and operation in self._early_cancels:
            self._early_cancels.remove(operation)
            now = monotonic_ns()
            record.update(state="cancelled", status=409, cancel_source="router", submitted_ns=now, ended_ns=now)
            self.records[slot] = record
            raise HTTPException(409, {"code": "prediction_cancelled"})
        # The probe has a process-wide UUID namespace. Preserve the caller's
        # original UUID in the audit even when another owner chose it too.
        probe_key = key
        while probe_key in self._probe_ids:
            probe_key = str(uuid4())
        ticket = self.queue.register(actor.user_id, uid)
        record["submitted_ns"] = round(ticket.submitted * 1e9)
        self._probe_ids.add(probe_key)
        self.records[slot] = record
        self.active[slot] = actor.session_id, lane, probe_key
        run = None
        completed = False
        if self._continuous and lane == "portal":
            run = _PortalRun(actor.session_id, request.headers.get("x-dev9001-tg-handoff"), key)
            self._last_portal[actor.user_id] = run

        async def tracked(message):
            if message["type"] == "http.response.start":
                record["status"] = message["status"]
                if lane == "portal" and hasattr(request.state, "rf_settled_ns"):
                    record.update(settle_start_ns=request.state.rf_settle_start_ns,
                                  settled_ns=request.state.rf_settled_ns, response_ns=monotonic_ns())
                if message["status"] >= 500:
                    failure_summary(message["status"], lane, "metered")
            await send(message)
            if ("settled_ns" in record and message["type"] == "http.response.body"
                    and not message.get("more_body", False) and not getattr(request.state, "rf_delivery_denied", False)):
                record.update(checked_ns=request.state.rf_checked_ns, delivered_ns=monotonic_ns())
                if hasattr(request.state, "rf_delivery_stamps"):
                    record.update(request.state.rf_delivery_stamps)
            if lane == "portal" and getattr(request.state, "rf_delivery_denied", False):
                # TgCheck can replace a settled 200 with a final 403.
                record["status"] = 403

        try:
            awake = await self.wait(request, ticket, granted, lane)
            record.update(state="running", dispatched_ns=round(ticket.started * 1e9), started_ns=monotonic_ns())
            record["awake_ns"] = awake
            if lane == "portal" and hasattr(request.state, "rf_grant_start_ns"):
                record["entry_ns"] = request.state.rf_grant_start_ns
                if hasattr(request.state, "rf_grant_stamps"):
                    record["worker_ns"], record["catalog_ns"], record["grant_ns"] = request.state.rf_grant_stamps
                    for phase, stamps in (("entry", request.state.rf_entry_schedule),
                                          ("wake", request.state.rf_wake_schedule)):
                        record.update({phase+"_"+key: value for key, value in stamps.items()})
            if controlled and lane == "portal" and actor.user_id == self.interrupt_owner:
                self.probe.hold_for_cancel(probe_key)
            confirm = granted if lane == "assistant" else lambda: live_grant(request, native_start=True)
            request.state.prediction_admission = ticket, confirm
            options = {}
            count = 1
            if os.getenv("DEV9001_CHAIN_NINE") == "1":
                options["properties"] = json.loads(body)["properties"]
                count = len(options["properties"])
                if lane == "portal" and os.getenv("DEV9001_CHAIN_PARALLEL_METERING") == "1":
                    request.state.rf_prepare_stamps = record["prepare"] = {}
            with self.probe.bind(probe_key, lane, controlled, **options), self.numeric_scope(ticket, record, count):
                await app(request.scope, replay, tracked)
            completed = True
        except HTTPException as exc:
            record["status"] = exc.status_code
            if exc.status_code >= 500:
                failure_summary(exc.status_code, lane, "admission")
            raise
        finally:
            status = record["status"]
            state = "failed"
            if status in (401, 403):
                state = "revoked"
            elif status == 409 and record.get("cancel_source"):
                state = "cancelled"
            elif status == 200:
                state = "succeeded"
            record.update(state=state, ended_ns=monotonic_ns())
            self.queue.release(ticket)
            del self.active[slot]
            if run is not None:
                if completed and state == "succeeded" and "delivered_ns" in record:
                    record["released_ns"] = monotonic_ns()
                run.released.set()
            if lane == "portal" and actor.user_id in self._followers:
                self._followers[actor.user_id][1].set()
