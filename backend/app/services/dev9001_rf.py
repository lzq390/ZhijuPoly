"""Shared, pre-metering RF admission for the two private development listeners."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from functools import partial
import json
from time import monotonic
from uuid import UUID, uuid4

import anyio
from fastapi import HTTPException, Request
from starlette.middleware import Middleware
from starlette.requests import ClientDisconnect
from starlette.responses import JSONResponse

from app.auth.context import Identity, current_identity
from app.auth.middleware import AuthenticationMiddleware
from app.deployment_drain_middleware import DeploymentDrainMiddleware
from app.entitlement_middleware import EntitlementAccessMiddleware
from app.models import SmilesQueryRequest
from app.services import prediction_queue as rf
from app.task_control import authorize_prediction_start
from app.usage_middleware import UsageMeteringMiddleware

_PREDICT = "/api/v1/predict"
_QUERY = "/api/v1/query/smiles"
_PRIVATE = {"Cache-Control": "private, no-store"}
# The M3 router issues turns for at most 15 minutes. Retain cancellation
# decisions for their entire lifetime, even if a second native token arrives.
_TURN_SECONDS = 15 * 60
_MAX_OPERATIONS = 32768


def _query_mode(raw):
    # Starlette decodes JSON with the standard library before FastAPI checks
    # the typed body. Use the same model, including its exact/similarity aliases.
    def unique(pairs):
        value = dict(pairs)
        if len(value) != len(pairs):
            raise ValueError("Ambiguous query")
        return value

    try:
        return SmilesQueryRequest.model_validate(json.loads(raw, object_pairs_hook=unique)).match_mode
    except (ValueError, RecursionError):
        raise HTTPException(422, {"code": "invalid_smiles_query"}) from None


@dataclass
class _Run:
    login: str
    assistant: bool
    ticket: rf.Ticket
    finishing: bool = False
    released: asyncio.Event = field(default_factory=asyncio.Event)


def _insertion(app, auth):
    if app.middleware_stack is not None or getattr(app.state, "mixed_gate", None) is not None:
        raise RuntimeError("Install shared RF admission once before startup")
    stack = [layer.cls for layer in app.user_middleware]
    required = (auth, DeploymentDrainMiddleware, EntitlementAccessMiddleware, UsageMeteringMiddleware)
    if any(stack.count(cls) != 1 for cls in required):
        raise RuntimeError("Incomplete RF middleware stack")
    indices = [stack.index(cls) for cls in required]
    if indices != sorted(indices):
        raise RuntimeError("Unexpected RF middleware order")
    return indices[2]


def install(portal, authority, *, owners: frozenset[str], check_portal):
    """Only the authenticated development composition root can opt in."""
    from app.auth.openscience_dev import WorkspaceAuthenticationMiddleware

    queue = rf.prediction_queue
    if (queue is None or not callable(check_portal) or not isinstance(owners, frozenset)
            or len(owners) != 20 or not all(str(UUID(owner)) == owner for owner in owners)):
        raise RuntimeError("Expected a configured RF queue and 20 development owners")
    portal_index = _insertion(portal, AuthenticationMiddleware)
    assistant_index = _insertion(authority, WorkspaceAuthenticationMiddleware)
    gate = Gate(queue, owners, check_portal)
    queue.enable_dev9001_fifo()
    for app, index, assistant in ((portal, portal_index, False), (authority, assistant_index, True)):
        app.user_middleware.insert(index, Middleware(gate.wrap, assistant=assistant))
        app.state.mixed_gate = gate
    return gate


class Gate:
    """All admission and cancellation state is owned by one ASGI event loop."""

    def __init__(self, queue, owners, check_portal):
        self.queue = queue
        self.owners = owners
        self.check_portal = check_portal
        self.active: dict[str, _Run] = {}
        self._followers: dict[str, tuple[Identity, asyncio.Event]] = {}
        self._closed: dict[Identity, float] = {}
        # Do not let login bursts consume all recheck capacity. Final checks
        # can run while API workers are waiting for numeric calls to finish.
        self._ordinary = asyncio.BoundedSemaphore(10)
        self._checks = asyncio.BoundedSemaphore(12)
        self._delivery = anyio.CapacityLimiter(4)

    def _expire_operations(self):
        now = monotonic()
        while self._closed:
            first = next(iter(self._closed))
            if self._closed[first] > now:
                break
            del self._closed[first]

    def cancel_assistant(self, actor: Identity) -> bool:
        """Only called after M3 has bound the operation to a live handoff."""
        if actor.user_id not in self.owners:
            return False
        self._expire_operations()
        if actor in self._closed:
            return False
        run = self.active.get(actor.user_id)
        if run and str(run.ticket.request_id) == actor.request_id:
            if (not run.assistant or run.login != actor.session_id
                    or not self.queue.cancel(actor.user_id, run.ticket.request_id)):
                return False
        else:
            # The authenticated router abort can precede the POST on the
            # other socket. Never evict a still-valid cancellation.
            if len(self._closed) >= _MAX_OPERATIONS:
                return False
            follower = self._followers.get(actor.user_id)
            if follower and follower[0].request_id == actor.request_id:
                if follower[0] != actor:
                    return False
                follower[1].set()
        self._closed[actor] = monotonic() + _TURN_SECONDS
        return True

    async def portal_command(self, actor, request_id, *, cancel):
        run = self.active.get(actor.user_id)
        if (run and not run.assistant and run.login == actor.session_id
                and run.ticket.request_id == request_id):
            await self._check(partial(self.check_portal, actor), priority=True)
            # The awaited check can outlive the original ticket.
            if self.active.get(actor.user_id) is run:
                if not cancel:
                    return self.queue.status(actor.user_id, request_id)
                if self.queue.cancel(actor.user_id, request_id):
                    return {"state": "cancelled"}
        if cancel:
            raise HTTPException(409, {"code": "prediction_not_queued"})
        return {"state": "idle"}

    async def _check(self, granted, *, priority=False):
        try:
            if priority:
                async with self._checks:
                    allowed = await anyio.to_thread.run_sync(granted, limiter=self._delivery)
            else:
                async with self._ordinary, self._checks:
                    allowed = await anyio.to_thread.run_sync(granted)
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(503, {"code": "prediction_authorization_unavailable"}) from None
        if allowed is not True:
            raise HTTPException(403, {"code": "workspace_denied"})

    async def _follow(self, request, actor, assistant, granted):
        """One same-login tool may follow its portal POST without holding a ticket."""
        owner = actor.user_id
        run = self.active.get(owner)
        if owner in self._followers or (run and (run.login != actor.session_id or run.assistant)):
            raise HTTPException(429, {"code": "user_capacity"})
        if not run:
            return
        if not assistant:
            if not run.finishing:
                raise HTTPException(429, {"code": "user_capacity"})
            # The browser can submit its next property set after the last
            # byte and before the prior request's accounting cleanup returns.
            try:
                await asyncio.wait_for(run.released.wait(), 8)
            except TimeoutError:
                raise HTTPException(429, {"code": "prediction_queue_timeout"}) from None
            return
        wake = asyncio.Event()
        self._followers[owner] = actor, wake
        try:
            async with asyncio.timeout(15):
                while not wake.is_set():
                    try:
                        await asyncio.wait_for(wake.wait(), 1)
                    except TimeoutError:
                        await self._check(granted)
                        if await request.is_disconnected():
                            raise HTTPException(409, {"code": "prediction_cancelled"})
        except TimeoutError:
            raise HTTPException(429, {"code": "prediction_queue_timeout"}) from None
        finally:
            del self._followers[owner]

    def wrap(self, app, *, assistant):
        routes = {_PREDICT} if assistant else {_PREDICT, _QUERY}

        async def wrapped(scope, receive, send):
            if scope["type"] != "http" or scope["method"] != "POST" or scope["path"] not in routes:
                return await app(scope, receive, send)
            actor = current_identity(required=False)
            started = False

            async def forward(message):
                nonlocal started
                if message["type"] == "http.response.start":
                    started = True
                await send(message)

            try:
                if not actor or not actor.session_id or (assistant and actor.user_id not in self.owners):
                    raise HTTPException(403, {"code": "workspace_denied"})
                request = Request(scope, receive)
                await self._admit(request, actor, assistant, app, forward)
            except ClientDisconnect:
                return
            except HTTPException as exc:
                if started:
                    raise
                await JSONResponse({"detail": exc.detail}, exc.status_code, headers=_PRIVATE)(
                    scope, receive, send)

        return wrapped

    async def _admit(self, request, actor, assistant, app, send):
        # Consume exactly once before is_disconnected() can poll the receive
        # channel. Replay the original bytes for native fingerprinting.
        query = request.scope["path"] == _QUERY
        limit = (25 if query else 1) * 1024 * 1024  # preserve the portal query edge limit
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > limit:
                raise HTTPException(413, {"code": "prediction_too_large"})
            body.extend(chunk)
        offered = False

        async def replay():
            nonlocal offered
            if offered:
                return await request.receive()
            offered = True
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        if query and _query_mode(body) == "structure":
            return await app(request.scope, replay, send)

        if assistant:
            granted = getattr(request.state, "revalidate_delegation", None)
            if not callable(granted):
                raise HTTPException(403, {"code": "workspace_denied"})
            ids = [actor.request_id]
        else:
            granted = partial(self.check_portal, actor)
            ids = request.headers.getlist("x-prediction-request-id")
        try:
            if len(ids) > 1:
                raise ValueError
            uid = UUID(ids[0]) if ids else uuid4()
        except ValueError:
            raise HTTPException(422, {"code": "invalid_prediction_id"}) from None

        await self._check(granted)
        owner = actor.user_id
        if assistant and actor in self._closed:
            raise HTTPException(409, {"code": "prediction_cancelled"})
        await self._follow(request, actor, assistant, granted)
        if assistant:
            self._expire_operations()
            if actor in self._closed:
                raise HTTPException(409, {"code": "prediction_cancelled"})
            if len(self._closed) >= _MAX_OPERATIONS:
                raise HTTPException(429, {"code": "channel_capacity"})
        # No suspension between checking a pending abort and publishing the
        # live ticket. Release retains owner exclusivity through settlement.
        ticket = self.queue.register(owner, uid)
        self.active[owner] = run = _Run(actor.session_id, assistant, ticket)
        denied = False

        async def deliver(message):
            nonlocal denied
            if denied:
                return
            # The M3 dispatch wrapper already verifies delegation, deadline
            # and generation after recording the native usage receipt.
            if not assistant and message["type"] == "http.response.start":
                try:
                    await self._check(granted, priority=True)
                except HTTPException:
                    denied = True
                    request.state.rf_delivery_denied = True
                    return await JSONResponse({"detail": {"code": "workspace_denied"}}, 403, headers=_PRIVATE)(
                        request.scope, replay, send)
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                run.finishing = True
            await send(message)

        try:
            await self.queue.wait_http(ticket, request, check_queued=lambda: self._check(granted))
            if assistant:
                await self._check(partial(authorize_prediction_start, owner))
            await self._check(granted)
            if await request.is_disconnected():
                raise HTTPException(409, {"code": "prediction_cancelled"})
            request.state.prediction_admission = ticket, granted
            request.state.prediction_slot = ticket
            await app(request.scope, replay, deliver)
        finally:
            self.queue.release(ticket)
            del self.active[owner]
            if assistant:
                self._closed.setdefault(actor, monotonic() + _TURN_SECONDS)
            run.released.set()
            if owner in self._followers:
                self._followers[owner][1].set()
