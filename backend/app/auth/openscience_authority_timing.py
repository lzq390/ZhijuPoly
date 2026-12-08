"""Request timings for the independent ten-owner OpenScience authority trial."""
from contextlib import ExitStack, asynccontextmanager, contextmanager, nullcontext
from contextvars import ContextVar
from functools import partial
import json
import os
import re
import secrets
from time import perf_counter

import anyio

from app.auth.service import AuthService
from app.auth.openscience_admission_batch import CatalogBatchBusy, ClosedSchemaBatches, catalog_check, connection_identity
from app.postgres_database import postgres_connection
from app.services.entitlement_repository import EntitlementRepository, read_access_tier


MODE_ENV = "OPENSCIENCE_M6_TEN_AUTH_MODE"
ROUTES = {
    "/api/v1/openscience/workspace-ticket": "issue",
    "/internal/openscience/tickets/redeem": "redeem",
    "/internal/openscience/sessions/validate": "validate",
}
_stages = ContextVar("openscience_authority_stages", default=None)
_batch_issue = ContextVar("openscience_batch_issue", default=False)


def mode_for(ten_station):
    mode = os.environ.get(MODE_ENV, "off")
    if mode not in ("off", "diagnostic", "startup", "batch") or (mode != "off" and not ten_station):
        raise ValueError("Authority timing modes require the isolated ten-user station")
    return mode


def elapsed(started):
    return (perf_counter() - started) * 1000


@contextmanager
def _measure(stages, name):
    started = perf_counter()
    try:
        yield
    finally:
        stages[name] = stages.get(name, 0.0) + elapsed(started)


def stage(name):
    stages = _stages.get()
    return _measure(stages, name) if stages is not None else nullcontext()


@contextmanager
def _measure_connection(connection, stages, prefix):
    closing = None
    try:
        with ExitStack() as stack:
            with _measure(stages, prefix + "_connect"):
                db = stack.enter_context(connection)
            try:
                yield db
            finally:
                closing = perf_counter()
    finally:
        # Includes commit/rollback and close. ExitStack propagates the original
        # exception to the real transaction context before this duration is reported.
        if closing is not None:
            name = prefix + "_commit"
            stages[name] = stages.get(name, 0.0) + elapsed(closing)


def database(connection, prefix):
    stages = _stages.get()
    return _measure_connection(connection, stages, prefix) if stages is not None else connection


class MeasuredEntitlementRepository(EntitlementRepository):
    def resolve_access_tier(self, *, owner_user_id, connection=None):
        with stage("admission_work"):
            if connection is not None:
                return read_access_tier(connection, owner_user_id=owner_user_id, measure=stage)
            with database(postgres_connection(self.dsn), "admission") as active:
                return read_access_tier(active, owner_user_id=owner_user_id, measure=stage)


class BatchedEntitlementRepository(MeasuredEntitlementRepository):
    def __init__(self, dsn):
        super().__init__(dsn)
        self.batches = ClosedSchemaBatches(partial(catalog_check, dsn))

    def resolve_access_tier(self, *, owner_user_id, connection=None):
        if connection is not None or not _batch_issue.get():
            return super().resolve_access_tier(owner_user_id=owner_user_id, connection=connection)
        from task_usage.entitlements import resolve_access_tier
        with stage("admission_work"), database(postgres_connection(self.dsn), "admission") as active:
            # Keep each owner's real transaction open across the shared check. A
            # restarted database invalidates either its identity or this connection.
            key = connection_identity(active, str(owner_user_id))
            try:
                with stage("admission_batch_wait"):
                    duration = self.batches.verify(key)
            except CatalogBatchBusy:
                with stage("admission_batch_fallback"):
                    return read_access_tier(active, owner_user_id=owner_user_id, measure=stage)
            _stages.get()["admission_schema"] = duration
            with stage("admission_tier"):
                return resolve_access_tier(active, owner_user_id=owner_user_id)


def emit(mode, route, status, stages, timing_id=None):
    try:
        print(json.dumps({"event": "openscience_authority_timing", "mode": mode, "route": route, "timing_id": timing_id,
                          "status": status, "stages_ms": {name: round(value, 3) for name, value in stages.items()}}),
              flush=True)
    except OSError:
        pass


class MeasuredAuthService(AuthService):
    def resolve(self, token):
        with stage("session_lookup"):
            return super().resolve(token)

    def assert_application_ready(self):
        if _stages.get() is not None:
            with stage("schema_ready"):
                return super().assert_application_ready()
        # A different authenticated endpoint may be the first one after startup.
        # Include that check in the diagnostic log without recording its path.
        started = perf_counter()
        try:
            result = super().assert_application_ready()
        except Exception:
            emit("diagnostic", "readiness", 503, {"schema_ready": elapsed(started)})
            raise
        emit("diagnostic", "readiness", 200, {"schema_ready": elapsed(started)})
        return result


@asynccontextmanager
async def startup_readiness(app):
    started = perf_counter()
    trace = _stages.set({})
    try:
        await anyio.to_thread.run_sync(app.state.auth.assert_application_ready)
    except Exception:
        emit(app.state.ten_authority_mode, "startup", 503, {"schema_ready": elapsed(started)})
        raise
    finally:
        _stages.reset(trace)
    app.state.ten_authority_ready = True
    emit(app.state.ten_authority_mode, "startup", 200, {"schema_ready": elapsed(started)})
    try:
        yield
    finally:
        app.state.ten_authority_ready = False


def install_startup_readiness(app):
    previous = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(application):
        async with previous(application) as state, startup_readiness(application):
            yield state

    app.router.lifespan_context = lifespan


async def measured_request(app, mode, route, scope, receive, send):
    stages = {}
    trace = _stages.set(stages)
    batch = _batch_issue.set(mode == "batch" and route == "issue")
    started = perf_counter()

    async def timed_send(message):
        if message["type"] == "http.response.start":
            stages["authority_total"] = elapsed(started)
            timing = ", ".join(f"{name};dur={value:.3f}" for name, value in stages.items())
            trace_id = secrets.token_hex(8)
            if route in ("redeem", "validate") and message["status"] == 200:
                # A successful internal route has verified the service credential.
                # An untrusted browser header never supplies an identifier for a log.
                ids = [value for key, value in scope["headers"] if key.lower() == b"x-nexpoly-timing-id"]
                if len(ids) == 1 and re.fullmatch(rb"[a-f0-9]{16}", ids[0]):
                    trace_id = ids[0].decode("ascii")
            message = {**message, "headers": [*message.get("headers", []), (b"server-timing", timing.encode("ascii")),
                                              (b"x-nexpoly-timing-id", trace_id.encode("ascii"))]}
            emit(mode, route, message["status"], stages, trace_id)
        await send(message)

    try:
        return await app(scope, receive, timed_send)
    finally:
        _batch_issue.reset(batch)
        _stages.reset(trace)
