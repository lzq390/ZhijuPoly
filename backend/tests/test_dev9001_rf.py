"""Runtime RF wiring on two ASGI transports, without sockets, DB or model processes."""
import asyncio
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest

from app.auth.context import Identity, current_identity, user_context
from app.auth.middleware import AuthenticationMiddleware
from app.deployment_drain_middleware import DeploymentDrainMiddleware
from app.entitlement_middleware import EntitlementAccessMiddleware
from app.routers import predict, query
from app.services import dev9001_rf, prediction_queue as rf
from app.usage_middleware import UsageMeteringMiddleware
from task_usage import entitlements

pytestmark = pytest.mark.anyio
PREDICT = "/api/v1/predict"
PAYLOAD = {"smiles": "*CC*", "properties": ["Tg"]}
QUERY = "/api/v1/query/smiles"
PROPERTY = {"smiles": "*CC*", "match_mode": "property", "property_name": "Tg"}


@pytest.fixture
def anyio_backend():
    return "asyncio"


def identity():
    return Identity(str(uuid4()), str(uuid4()), str(uuid4()))


@pytest.fixture
def stack(monkeypatch):
    monkeypatch.setenv("NEXPOLY_DEV9001_RUNTIME", "1")
    from app.auth.openscience_dev import WorkspaceAuthenticationMiddleware

    actors = [identity() for _ in range(20)]
    owners = frozenset(actor.user_id for actor in actors)
    queue = rf.PredictionQueue(12, 120, workers=8, split=True, early_handoff=True)
    monkeypatch.setattr(rf, "prediction_queue", queue)
    monkeypatch.setattr(entitlements, "enabled", lambda: False)
    state = SimpleNamespace(actors=actors, checks=[], metered=[], computed=[], cookies=[], revoked=set(), bodies=[],
                            grant=lambda actor: actor not in state.revoked, delegate=True, tier=True)
    portal, authority = FastAPI(), FastAPI()
    settings = SimpleNamespace(model_enabled=True, model_dir_path=Path("/unused"),
                               structured_data_backend="postgres", app_postgres_dsn="offline")

    def check(actor):
        assert actor == current_identity()
        state.checks.append(actor)
        return state.grant(actor)

    async def verified(self, scope, receive, send):
        if scope["app"] is authority and state.delegate:
            scope.setdefault("state", {})["revalidate_delegation"] = lambda: check(current_identity())
        await self.app(scope, receive, send)

    async def metered(self, scope, receive, send):
        if scope["method"] == "POST":
            state.metered.append(current_identity())

        async def observe():
            message = await receive()
            if message["type"] == "http.request":
                state.bodies.append(message["body"])
            return message

        await self.app(scope, observe, send)

    def compute(smiles, properties, *, model_dir, slot, confirm_session):
        assert smiles == PAYLOAD["smiles"] and properties == PAYLOAD["properties"]
        assert queue.owns_running(current_identity().user_id, slot)
        confirm_session()
        state.computed.append(current_identity())
        return {"Tg": 123.4}

    def property_search(*args, target_value, **kwargs):
        assert target_value == 123.4  # no second prediction inside the query
        return target_value, "C", []

    portal.state.postgres_connection_factory = lambda dsn: nullcontext(object())
    portal.state.structure_similarity_index = None
    monkeypatch.setattr(query, "property_similarity_search_postgres", property_search)
    monkeypatch.setattr(query, "similarity_search_postgres", lambda *a, **kw: [])
    monkeypatch.setattr(query, "load_polymer_results_postgres", lambda *a, **kw: [])
    monkeypatch.setattr(AuthenticationMiddleware, "__call__", verified)
    monkeypatch.setattr(WorkspaceAuthenticationMiddleware, "__call__", verified)
    monkeypatch.setattr(UsageMeteringMiddleware, "__call__", metered)
    monkeypatch.setattr(predict, "authorize_prediction_start", lambda owner: state.tier)
    monkeypatch.setattr(dev9001_rf, "authorize_prediction_start", lambda owner: state.tier)
    monkeypatch.setattr(predict, "confirm_http_identity", lambda request: state.cookies.append(current_identity()))
    monkeypatch.setattr(predict, "get_available_properties", lambda directory: ["Tg"])
    monkeypatch.setattr(predict, "predict_properties", compute)
    for app, auth in ((portal, AuthenticationMiddleware), (authority, WorkspaceAuthenticationMiddleware)):
        app.state.settings = settings
        app.add_middleware(UsageMeteringMiddleware, collector=None)
        repo = SimpleNamespace(resolve_access_tier=lambda **kwargs: "member")
        app.add_middleware(EntitlementAccessMiddleware, repository=repo)
        app.add_middleware(DeploymentDrainMiddleware)
        app.add_middleware(auth, auth_service=None)
    portal.include_router(predict.router)
    portal.include_router(query.router)
    authority.router.routes.extend(route for route in predict.router.routes if route.endpoint is predict.predict)
    state.gate = dev9001_rf.install(portal, authority, owners=owners, check_portal=check)
    state.portal, state.authority = portal, authority
    assert state.gate is portal.state.mixed_gate is authority.state.mixed_gate

    async def request(actor, *, assistant=False, command=None, uid=None, path=PREDICT, **options):
        transport = ASGITransport(app=authority if assistant else portal)
        async with AsyncClient(transport=transport, base_url="https://test") as client:
            with user_context(actor):
                if command:
                    return await client.request(command, f"{PREDICT}/queue/{uid or actor.request_id}")
                if "headers" not in options:
                    options["headers"] = {"x-prediction-request-id": actor.request_id} if not assistant else {}
                if "content" not in options:
                    options.setdefault("json", PAYLOAD)
                return await client.post(path, **options)

    state.request = request
    yield state
    assert not state.gate.active and not state.gate._followers
    assert not queue._pending and not queue._owners and not queue._running
    assert queue.compute_slots.available_count() == 8


async def until(predicate):
    async with asyncio.timeout(4):
        while not predicate():
            await asyncio.sleep(0.005)


def occupy_all(queue):
    running = []
    for _ in range(8):
        ticket = queue.register(identity().user_id)
        assert ticket.state == "running" and queue.compute_slots.acquire(blocking=False)
        queue.handoff(ticket)
        running.append(ticket)
    assert not queue.compute_slots.acquire(blocking=False)
    return running


def finish(queue, running):
    while running:
        queue.compute_slots.release()
        queue.numeric_call_finished()
        queue.release(running.pop())


async def test_native_route_rechecks_without_test_headers_and_preserves_ordinary_path(stack):
    actor = stack.actors[0]
    response = await stack.request(actor, headers={})
    assert response.status_code == 200 and response.json()["predictions"] == {"Tg": 123.4}
    assert response.json()["queue_wait_ms"] >= 0
    assert stack.checks == [actor] * 4  # entry, dispatch, numeric start, delivery
    assert not stack.cookies
    ordinary = identity()
    assert (await stack.request(ordinary, headers={})).status_code == 200
    assert not stack.cookies and stack.checks[-4:] == [ordinary] * 4
    assert (await stack.request(ordinary, assistant=True)).status_code == 403
    assert (await stack.request(actor, assistant=True)).status_code == 200
    assert stack.metered == stack.computed == [actor, ordinary, actor]
    assert not stack.gate.cancel_assistant(actor)


@pytest.mark.parametrize("revoke_at", [1, 2, 3, 4])
async def test_revoke_at_entry_dispatch_compute_or_delivery(stack, revoke_at):
    stack.grant = lambda actor: len(stack.checks) < revoke_at
    result = await stack.request(stack.actors[0])
    assert result.status_code == 403 and "predictions" not in result.json()
    assert len(stack.metered) == int(revoke_at >= 3)
    assert len(stack.computed) == int(revoke_at == 4)


@pytest.mark.parametrize("mode", ["property", "similarity"])
async def test_property_match_replays_original_body_and_uses_shared_gate(stack, mode):
    ordinary = identity()
    raw = b' { "match_mode" : "' + mode.encode() + b'", "smiles":"*CC*", "property_name":"Tg" } '

    async def chunks():
        yield raw[:17]
        yield raw[17:]

    result = await stack.request(ordinary, path=QUERY, content=chunks(), headers={"Content-Type": "application/json"})
    assert result.status_code == 200 and result.json()["predicted_property_value"] == 123.4
    assert stack.bodies == [raw]
    assert stack.checks == [ordinary] * 4
    assert stack.metered == stack.computed == [ordinary] and not stack.cookies


@pytest.mark.parametrize("mode", ["property", "similarity"])
async def test_property_match_denies_control_and_rechecks_revocation_before_delivery(stack, mode):
    control = identity()
    stack.revoked.add(control)
    payload = {**PROPERTY, "match_mode": mode}
    assert (await stack.request(control, path=QUERY, json=payload)).status_code == 403
    assert not stack.metered and not stack.computed
    actor = stack.actors[0]
    stack.grant = lambda _: stack.checks.count(actor) < 4
    result = await stack.request(actor, path=QUERY, json=payload)
    assert result.status_code == 403 and "predicted_property_value" not in result.json()
    assert stack.computed == [actor]


@pytest.mark.parametrize("mode", [None, "structure", "exact"])
async def test_structure_match_keeps_original_access_without_rf_or_prediction_id(stack, mode):
    actor = stack.actors[0]
    stack.revoked.add(actor)
    payload = {"smiles": "*CC*"}
    if mode:
        payload["match_mode"] = mode
    response = await stack.request(actor, path=QUERY, json=payload, headers={"x-prediction-request-id": "unused"})
    assert response.status_code == 200 and response.json()["match_type"] == "structure"
    assert stack.metered == [actor] and not stack.checks and not stack.computed


@pytest.mark.parametrize("invalid", [
    b'{"smiles":"*CC*","match_mode":"property","match_mode":"exact","property_name":"Tg"}',
    b'{"smiles":"*CC*","match_mode":"unknown"}', b'{"smiles":', b'[]',
])
async def test_ambiguous_or_invalid_query_cannot_compute(stack, invalid):
    response = await stack.request(stack.actors[0], path=QUERY, content=invalid,
                                   headers={"Content-Type": "application/json"})
    assert response.status_code == 422
    assert not stack.computed and not stack.metered


async def test_property_match_waits_in_shared_queue_and_can_be_cancelled_or_revoked(stack):
    queue = stack.gate.queue
    running = occupy_all(queue)
    first, second = stack.actors[:2]
    pending = [asyncio.create_task(stack.request(actor, path=QUERY, json=PROPERTY)) for actor in (first, second)]
    try:
        await until(lambda: len(queue._pending) == 2)
        assert (await stack.request(first, command="GET")).json()["state"] == "queued"
        assert (await stack.request(first, command="DELETE")).status_code == 200
        stack.revoked.add(second)
        results = await asyncio.wait_for(asyncio.gather(*pending), 4)
        assert [response.status_code for response in results] == [409, 403]
        assert not stack.metered and not stack.computed
    finally:
        finish(queue, running)


async def test_both_lanes_share_eight_numeric_slots_and_twelve_waiters(stack):
    queue = stack.gate.queue
    running = occupy_all(queue)
    tasks = [asyncio.create_task(stack.request(actor, assistant=bool(i % 2)))
             for i, actor in enumerate(stack.actors[:12])]
    await until(lambda: len(queue._pending) == 12)
    assert len(queue._owners) == 20 and not stack.metered
    full = await stack.request(stack.actors[12])
    assert full.status_code == 429 and full.json()["detail"]["code"] == "channel_capacity"
    assert not stack.metered
    finish(queue, running)
    assert all(response.status_code == 200 for response in await asyncio.gather(*tasks))
    assert len(stack.metered) == len(stack.computed) == 12
    assert (await stack.request(stack.actors[12])).status_code == 200


@pytest.mark.parametrize("assistant", [True, False])
async def test_queue_commands_require_same_login_and_lane(stack, assistant):
    actor = stack.actors[0]
    other = replace(actor, session_id=str(uuid4()))
    queue = stack.gate.queue
    running = occupy_all(queue)
    pending = asyncio.create_task(stack.request(actor, assistant=assistant))
    await until(lambda: len(queue._pending) == 1)
    assert (await stack.request(other, command="GET")).json()["state"] == "idle"
    assert (await stack.request(other, command="DELETE")).status_code == 409
    assert not stack.gate.cancel_assistant(other)
    assert (await stack.request(stack.actors[1], command="DELETE", uid=actor.request_id)).status_code == 409
    if assistant:
        assert (await stack.request(actor, command="GET")).json()["state"] == "idle"
        assert (await stack.request(actor, command="DELETE")).status_code == 409
        assert stack.gate.cancel_assistant(actor)
        assert not stack.gate.cancel_assistant(actor)
    else:
        assert not stack.gate.cancel_assistant(actor)
        assert (await stack.request(actor, command="GET")).json() == {"state": "queued", "position": 1}
        assert (await stack.request(actor, command="DELETE")).status_code == 200
    assert (await pending).status_code == 409
    assert not stack.metered
    finish(queue, running)


async def test_expired_grant_leaves_saturated_fifo_before_metering(stack):
    queue = stack.gate.queue
    running = occupy_all(queue)
    tasks = [asyncio.create_task(stack.request(actor, assistant=bool(i)))
             for i, actor in enumerate(stack.actors[:2])]
    await until(lambda: len(queue._pending) == 2)
    stack.revoked.update(stack.actors[:2])
    results = await asyncio.wait_for(asyncio.gather(*tasks), 4)
    assert [response.status_code for response in results] == [403, 403]
    assert not queue._pending and not stack.metered
    finish(queue, running)


async def test_delegation_is_mandatory_and_early_cancellation_survives_native_retry(stack):
    actor = stack.actors[0]
    stack.delegate = False
    assert (await stack.request(actor, assistant=True)).status_code == 403
    stack.delegate = True
    assert stack.gate.cancel_assistant(actor)
    assert not stack.gate.cancel_assistant(actor)
    for _ in range(2):
        assert (await stack.request(actor, assistant=True)).status_code == 409
    stack.tier = False
    assert (await stack.request(stack.actors[1], assistant=True)).status_code == 403
    assert not stack.metered


@pytest.mark.parametrize("cancel", [True, False])
async def test_same_login_tool_follows_portal_without_second_ticket(stack, cancel):
    queue = stack.gate.queue
    running = occupy_all(queue)
    actor = stack.actors[0]
    operation = replace(actor, request_id=str(uuid4()))
    first = asyncio.create_task(stack.request(actor))
    await until(lambda: len(queue._pending) == 1)
    other = replace(operation, session_id=str(uuid4()))
    assert (await stack.request(other, assistant=True)).status_code == 429
    follower = asyncio.create_task(stack.request(operation, assistant=True))
    await until(lambda: actor.user_id in stack.gate._followers)
    assert len(queue._pending) == 1 and not stack.metered
    if cancel:
        assert stack.gate.cancel_assistant(operation)
        assert (await follower).status_code == 409
    finish(queue, running)
    assert (await first).status_code == 200
    if not cancel:
        assert (await follower).status_code == 200
    assert stack.metered == ([actor] if cancel else [actor, operation])


async def test_task_abort_and_downstream_errors_release_owner(stack):
    actor = stack.actors[0]
    queue = stack.gate.queue
    running = occupy_all(queue)
    pending = asyncio.create_task(stack.request(actor))
    await until(lambda: len(queue._pending) == 1)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert not stack.metered and actor.user_id not in queue._owners
    finish(queue, running)
    assert (await stack.request(actor, json={})).status_code == 422
    assert (await stack.request(actor)).status_code == 200


async def test_install_fails_closed_on_wrong_queue_or_repeated_startup(stack):
    with pytest.raises(RuntimeError):
        rf.PredictionQueue(11, 120, workers=8, split=True, early_handoff=True).enable_dev9001_fifo()
    with pytest.raises(RuntimeError):
        dev9001_rf.install(stack.portal, stack.authority, owners=stack.gate.owners, check_portal=lambda _: True)
