"""Opt-in Tg integration for the disposable portal or its separate delegated authority."""
from contextlib import closing
import hashlib
from importlib.metadata import version
import json
import math
import os
from threading import BoundedSemaphore
from pathlib import Path
import re
import sqlite3
import stat
from tempfile import TemporaryDirectory
from time import monotonic, monotonic_ns
from types import SimpleNamespace
from uuid import UUID

from task_usage import entitlements
from task_usage.entitlement_config import configured_policy
from task_usage.entitlement_policy import policy_sha256
from task_usage.ledger import metering_enabled

DATABASE = "nexpoly_dev9001_test"
TWENTY = os.getenv("DEV9001_CHAIN_TWENTY") == "1"
ASSISTANT = os.getenv("DEV9001_CHAIN_ASSISTANT") == "1"
COUNT = 20 if TWENTY else 2
SMILES = ("CC" * 84, "CCO" * 56)
PROPERTY = "Glass transition temperature"
MODEL = "rf_Glass transition temperature_exp.pkl"
MODEL_HASH = "f8a207538832b1d1ecdf80cc380194dcf8f92d13d2381042022170c217559df2"
POLICY_HASH = "241c0e8471b1788a73d385170978fcc76021cc74820b22e46bcd45610a23304d"
# Independent serial model.predict(smiles_to_features(...)), using MODEL_HASH
# and the public exercise inputs with 2 through 21 carbon atoms, in that order.
ASSISTANT_TG_C = (
    70.4328, 74.6038, 73.48112, 73.70632, 95.11972,
    114.2854533333, 115.67732, 99.0166866667, 92.1294866667, 88.55122,
    87.66412, 86.0208533333, 89.0201533333, 90.7677533333, 92.6839533333,
    92.9201533333, 92.2287533333, 87.01322, 84.84292, 82.2117866667,
)
REFERENCE_HASH = "97f927f1aa4c59faa758c9080fde40c5c38da06f2f72667044c1af6f915291df"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def verified(path, digest):
    data = path.read_bytes()
    require(hashlib.sha256(data).hexdigest() == digest, "Tg test asset mismatch")
    return data


def policy():
    require(os.getenv("DEV9001_DISPOSABLE_CI") == os.getenv("DEV9001_CHAIN_TG") == "1"
            and {p.name for p in Path("/sys/class/net").iterdir()} == {"lo"}
            and os.getenv("USAGE_ENTITLEMENTS_POLICY_FILE") == "/tg-policy.json"
            and entitlements.enabled() and metering_enabled(), "Requires isolated metered CI")
    frozen = json.loads(verified(Path("/tg-policy.json"), POLICY_HASH))
    configured = configured_policy()
    require(configured == frozen, "Unexpected entitlement policy")
    return configured


def check_fixture(conn, owners):
    require(len(owners) == len(set(owners)) == (21 if TWENTY else 2) and conn.execute(
        "SELECT current_database(), current_user, inet_server_addr(), current_setting('unix_socket_directories')"
    ).fetchone() == (DATABASE, "m2_admin", None, "/m2pg"), "Expected a fresh offline test database")


def prepare_tg(conn, owners):
    check_fixture(conn, owners)
    entitlements.install_policy(conn, policy())


def prediction_usage(conn, owners, frozen):
    """Verify one admission, task, execution, and settlement per active owner."""
    for owner in owners[:COUNT]:
        operations = conn.execute("""
            SELECT operation_id,tier,policy_version,state,qualified,result_json,
                   (SELECT count(*) FROM usage_entitlements.operation_events e
                    WHERE e.owner_user_id=q.owner_user_id AND e.operation_id=q.operation_id
                      AND e.action='settle')
            FROM usage_entitlements.operations q WHERE owner_user_id=%s AND module='predict'
        """, (owner,)).fetchall()
        require(len(operations) == 1, "Expected one charged operation per owner")
        operation, tier, pv, state, qualified, result, settlements = operations[0]
        require((tier, pv, state, qualified, settlements) == ("member", frozen["version"], "succeeded", True, 1)
                and result["http_status"] == 200 and set(result["payload"]["predictions"]) == {PROPERTY},
                "Incorrect Tg settlement")
        if TWENTY and not ASSISTANT:
            times = result["payload"]
            require(0 < times["feature_slot_ms"] < times["compute_slot_ms"]
                    and times["dispatch_hold_ms"] > 0 and times["queue_wait_ms"] >= 0,
                    "Expected real split RF dispatch and compute timings")
        requests = conn.execute("""
            SELECT phase,request_id,operation_id,http_status,outcome FROM usage_entitlements.request_observations
            WHERE owner_user_id=%s AND module='predict' ORDER BY phase DESC
        """, (owner,)).fetchall()
        require(len(requests) == 2, "Unexpected number of admitted requests")
        request = requests[0][1]
        require(requests == [("received", request, None, None, None),
                             ("finished", request, operation, 200, "response_finished")],
                "Missing native request receipt")
        attempts = conn.execute("""
            SELECT kind,status,root_task_id FROM usage.attempts
            WHERE owner_user_id=%s AND module='predict' ORDER BY kind
        """, (owner,)).fetchall()
        require(len(attempts) == 2 and attempts[0][2] == attempts[1][2]
                and [a[:2] for a in attempts] == [("execution", "completed"), ("task", "completed")],
                "Unexpected RF task or execution count")
        yield operation, request, result["payload"]["predictions"][PROPERTY]


def verify_tg(conn, owners):
    """Include denied submissions in the audit by counting all rows, even unlinked ones."""
    check_fixture(conn, owners)
    frozen = policy()
    reference = json.loads(verified(Path("/repo/scripts/tests/fixtures/station-rf-reference.json"), REFERENCE_HASH))
    require(reference["weights_sha256"][MODEL] == MODEL_HASH, "Reference uses another model")
    digests = []
    for index, (operation, request, value) in enumerate(prediction_usage(conn, owners, frozen)):
        smiles = SMILES[index % len(SMILES)]
        expected = reference["oligomer_nine"][smiles][PROPERTY]
        require(math.isclose(value, expected, rel_tol=1e-10), "Incorrect Tg prediction")
        digests.append(hashlib.sha256(f"{operation}/{request}".encode("ascii")).hexdigest())
    exchange = Path("/exchange")
    source = exchange / "tg-receipts.json"
    info = source.lstat()
    require(stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1
            and info.st_uid == exchange.stat().st_uid and info.st_size <= (2048 if TWENTY else 256)
            and len(set(digests)) == COUNT
            and json.loads(source.read_bytes()) == {"receipts_sha256": digests}, "Browser receipt mismatch")
    report = dict(owners=COUNT, settled=COUNT, executions=COUNT, admitted=COUNT, matched=COUNT)
    if TWENTY:
        # U is a member without a workspace binding. Neither U nor an attempted
        # crossed handoff may acquire even a received observation.
        require(conn.execute("""
            SELECT NOT EXISTS(SELECT FROM usage_entitlements.operations WHERE owner_user_id=%s AND module='predict')
               AND NOT EXISTS(SELECT FROM usage_entitlements.request_observations WHERE owner_user_id=%s AND module='predict')
               AND NOT EXISTS(SELECT FROM usage.attempts WHERE owner_user_id=%s AND module='predict')
        """, (owners[-1],) * 3).fetchone() == (True,), "Unbound owner acquired prediction usage")
        # True overlap inside the authenticated portal, independently of browser clocks.
        overlap = conn.execute("""
            SELECT min(occurred_at) FILTER (WHERE phase='finished') -
                   max(occurred_at) FILTER (WHERE phase='received')
              FROM usage_entitlements.request_observations
             WHERE module='predict' AND owner_user_id=ANY(%s)
        """, (owners[:COUNT],)).fetchone()[0].total_seconds() * 1000
        report.update(unbound_admitted=0, all_admissions_overlap_ms=round(max(0, overlap), 2))
    else:
        report.update(receipts_sha256=digests)
    return report


# Leave at least half of the 24 app connections for callers which already
# hold an auth connection, as well as for usage events and owner reads.
_catalog_readers = BoundedSemaphore(12)


def live_grant(request, *, native_start=False, delivery=False):
    worker = monotonic_ns()
    # The browser never sends an assistant cookie or page key to the portal.
    # A handoff identifier cannot authorize anything without the matching current
    # authenticated platform owner, login, origins and live workspace binding.
    from app.auth.openscience_dev9001 import dev9001_origins

    state = request.app.state
    auth = state.auth
    origins = dev9001_origins(request, auth.settings)
    session = request.state.auth_session
    handoffs = request.headers.getlist("x-dev9001-tg-handoff")
    if not origins or not session or len(handoffs) != 1:
        return False
    try:
        handoff = UUID(handoffs[0])
    except ValueError:
        return False
    owner, login = session["user_id"], session["session_id"]
    if native_start:
        # Only predictor.predict's confirm_session callback uses this path.
        # It checks the workspace and login. The next instruction performs
        # the mandatory account and tier check on the service connection.
        from app.auth.context import current_owner_id
        if os.getenv("DEV9001_CHAIN_MIXED") != "1" or str(owner) != current_owner_id():
            return False
        return _bound_member(auth, owner, login, handoff, origins, None)
    if os.getenv("DEV9001_CHAIN_MIXED") == os.getenv("DEV9001_CHAIN_CATALOG") == "1":
        from app.postgres_database import runtime_postgres_connection
        from app.services.entitlement_catalog import check_catalog
        from task_usage.entitlement_access import resolve_billing_membership

        # Check only owner-independent schema before taking the login locks.
        # Keep the same owner-bound transaction. READ COMMITTED gives the tier
        # lookup below a new snapshot after waiting for the user/session locks.
        with _catalog_readers, runtime_postgres_connection(state.entitlement_repository.dsn) as app:
            acquired = monotonic_ns()
            if delivery:
                check_catalog(app, owner=str(owner), delivery=True)
            else:
                check_catalog(app, owner=str(owner))
            catalog = monotonic_ns()
            def read_tier():
                row = resolve_billing_membership(app, owner_user_id=str(owner))
                return row["tier"] if row else "free"

            trace = {} if delivery else None
            allowed = _bound_member(auth, owner, login, handoff, origins, read_tier, trace=trace)
        # One check at a time on this request. The gate snapshots the
        # dispatch stamps before the native start and final delivery checks.
        if delivery:
            if allowed:
                request.state.rf_delivery_stamps = dict(final_worker_ns=worker, final_app_ns=acquired,
                                                        final_catalog_ns=catalog, **trace, final_return_ns=monotonic_ns())
        else:
            request.state.rf_grant_stamps = worker, catalog, monotonic_ns()
        return allowed
    return _bound_member(auth, owner, login, handoff, origins,
                         lambda: state.entitlement_repository.resolve_access_tier(owner_user_id=str(owner)))


def _bound_member(auth, owner, login, handoff, origins, read_tier, *, trace=None):
    from app.auth.openscience_dev9001 import allowed_database

    with auth.connection() as conn:
        if trace is not None:
            trace["final_auth_ns"] = monotonic_ns()
        if not allowed_database(conn):
            return False
        # The locking CTE must produce a row before the volatile binding
        # function can run. Keep the handoff read in a fresh statement after
        # both lock waits, and keep all locks through the live tier read.
        # Send two separate READ COMMITTED statements in one round trip.
        # Never use the second result on its own. The session's lifetime
        # can run out even while its row is locked against concurrent edits.
        with conn.pipeline():
            locked = conn.execute("""
                WITH active AS MATERIALIZED (
                    SELECT s.user_id FROM auth.sessions s JOIN auth.users u USING(user_id)
                    WHERE s.session_id=%s AND s.user_id=%s AND s.revoked_at IS NULL
                      AND s.expires_at>clock_timestamp() AND u.status='active'
                      AND NOT u.is_system AND NOT u.must_change_password FOR SHARE OF u,s
                )
                SELECT openscience_m2.lock_workspace('dev-9001',user_id) AS binding FROM active
            """, (login, owner))
            live = conn.execute("""
                SELECT 1 FROM openscience_m2.handoffs h
                JOIN auth.sessions s ON s.session_id=h.login_id AND s.user_id=h.owner_id
                WHERE h.handoff_id=%s AND h.owner_id=%s AND h.login_id=%s
                  AND h.workspace_user_id=%s AND h.environment='dev-9001'
                  AND h.parent_origin=%s AND h.agent_origin=%s
                  AND h.redeemed_at IS NOT NULL AND h.revoked_at IS NULL
                  AND s.revoked_at IS NULL AND s.expires_at>clock_timestamp()
            """, (handoff, owner, login, str(owner), *origins))
        binding = locked.fetchone()
        if not binding or binding["binding"] != str(owner):
            return False
        row = live.fetchone()
        if trace is not None:
            trace["final_binding_ns"] = monotonic_ns()
        allowed = bool(row) and (read_tier is None or read_tier() == "member")
        if trace is not None:
            trace["final_tier_ns"] = monotonic_ns()
        return allowed


class TgCheck:
    """Run inside AuthenticationMiddleware, before accounting and again before returning data."""
    def __init__(self, app, *, state):
        from app.entitlement_middleware import EntitlementAccessMiddleware
        from app.middleware import BrowserCrossSiteProtectionMiddleware
        from app.usage_middleware import UsageMeteringMiddleware

        self.app = app
        metered = UsageMeteringMiddleware(BrowserCrossSiteProtectionMiddleware(app), collector=state.usage_collector)
        self.predict = EntitlementAccessMiddleware(metered, repository=state.entitlement_repository,
                                                   policy=state.entitlement_policy)
        if getattr(state, "mixed_gate", None) is not None:
            self.gate = state.mixed_gate
            self.predict = self.gate.wrap(self.predict, lane="portal")

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] != "/api/v1/predict":
            return await self.app(scope, receive, send)
        from anyio.to_thread import run_sync
        from starlette.requests import Request
        from starlette.responses import JSONResponse

        request = Request(scope)
        denied = JSONResponse({"detail": {"code": "workspace_denied"}}, status_code=403,
                              headers={"Cache-Control": "no-store"})
        request.state.rf_grant_start_ns = monotonic_ns()
        if request.method != "POST":
            return await denied(scope, receive, send)
        if hasattr(self, "gate"):
            entry = {}
            allowed = await self.gate.portal_check(live_grant, request, schedule=entry)
            # The dispatch grant overwrites rf_grant_stamps on this request.
            if hasattr(request.state, "rf_grant_stamps"):
                request.state.rf_entry_schedule = dict(entry, worker_ns=request.state.rf_grant_stamps[0])
        else:
            allowed = await run_sync(live_grant, request)
        if not allowed:
            return await denied(scope, receive, send)
        # A grant withdrawn during execution suppresses delivery, not a prior settlement.
        blocked = False

        def final_grant(request):
            return live_grant(request, delivery=True)

        async def checked_send(message):
            nonlocal blocked
            if message["type"] == "http.response.start":
                # Submit only when the settled response reaches the send
                # boundary. Never reuse a dispatch or pre-compute decision.
                schedule = {}
                allowed = (await self.gate.portal_check(final_grant, request, priority=True, schedule=schedule)
                           if hasattr(self, "gate") else await run_sync(final_grant, request))
                if not allowed:
                    blocked = True
                    request.state.rf_delivery_denied = True
                    return await denied(scope, receive, send)
                request.state.rf_checked_ns = monotonic_ns()
                if hasattr(request.state, "rf_delivery_stamps"):
                    request.state.rf_delivery_stamps.update(schedule)
            if not blocked:
                await send(message)

        await self.predict(scope, receive, checked_send)


def install_tg(portal, *, mixed_portal=None):
    from psycopg.conninfo import conninfo_to_dict
    from starlette.middleware import Middleware
    from app.auth.context import service_context
    from app.auth.middleware import AuthenticationMiddleware
    from app.services.entitlement_service import entitlement_exception_handler
    from app.task_control import configure_task_control
    from app.usage_context import UsageCollector

    mixed = os.getenv("DEV9001_CHAIN_MIXED", "0")
    require(mixed in ("0", "1") and (mixed == "1") == (mixed_portal is not None)
            and (mixed == "0" or (ASSISTANT and TWENTY)), "Unexpected mixed RF profile")
    state = portal.state
    state.entitlement_policy = policy()
    settings = state.auth.settings
    require(os.getuid() != 0 and all(conninfo_to_dict(dsn)["dbname"] == DATABASE
            for dsn in (settings.application_dsn, settings.auth_dsn, settings.service_dsn)),
            "Only isolated, unprivileged CI API workers may load Tg")
    middleware = AuthenticationMiddleware
    if ASSISTANT:
        from app.auth.openscience_dev import WorkspaceAuthenticationMiddleware
        middleware = WorkspaceAuthenticationMiddleware
        require(state.assistant_ci and state.openscience_m3.environment == "dev-9001"
                and state.openscience_m4, "Missing private assistant routes")
    if os.getenv("DEV9001_CHAIN_CATALOG") == "1":
        from app.services import entitlement_catalog

        require(mixed_portal is not None and os.getenv("DEV9001_DISPOSABLE_CI") == "1"
                and all(
                    conninfo_to_dict(dsn).get("host") == "/m2pg"
                    for dsn in (settings.application_dsn, settings.auth_dsn, settings.service_dsn)),
                "Catalog comparison requires the isolated mixed fixture")
        # Bind the schema validator to this disposable PG identity, as in
        # test_capacity20_catalog_postgres. Roles and actor checks stay intact.
        entitlement_catalog._DATABASE = DATABASE
        os.environ.update(NEXPOLY_CAPACITY20_CATALOG="1", NEXPOLY_CAPACITY20_PIPELINE="1")
        print("RF catalog batched schema checks and pipeline enabled", flush=True)
        if os.getenv("DEV9001_CHAIN_PARALLEL_METERING") == "1":
            from anyio import CapacityLimiter
            from app.auth.isolation_ledger import pin_readonly_release
            pin_readonly_release()
            # Keep API threads available to the RF queue and M2 checks.
            # Each genuine Argon2 login can use four native threads.
            mixed_portal.state.login_limiter = CapacityLimiter(8)
            os.environ["RF_PREDICTION_PARALLEL_METERING"] = "1"
            os.environ["NEXPOLY_CAPACITY20_RF_START"] = "1"
            print("RF durable start with one checkout, portal login concurrency 8", flush=True)
    require(portal.middleware_stack is None and len(portal.user_middleware) == 1
            and portal.user_middleware[0].cls is middleware, "Unexpected portal authentication")
    state.auth.assert_application_ready()
    with service_context(settings):
        installed = state.entitlement_repository.get_policy(policy_version=state.entitlement_policy["version"])
    require(policy_sha256(installed) == policy_sha256(state.entitlement_policy), "Policy mismatch")
    state.usage_collector = UsageCollector(settings.application_dsn, settings=settings)
    require(state.usage_collector.enabled, "Metering required")
    if (TWENTY and not ASSISTANT and
            os.getenv("DEV9001_CHAIN_HTTP") == os.getenv("DEV9001_CHAIN_POOLED") == "1"):
        from anyio import CapacityLimiter
        from app.dev9001_config import REQUIRED

        require(state.usage_collector._parallel_rf and all(
            os.environ.get(k) == v for k, v in REQUIRED.items() if k.startswith("RF_PREDICTION_")
        ), "HTTP portal RF configuration differs from the candidate")
        state.login_limiter = CapacityLimiter(8)
        print("RF HTTP portal settings verified, parallel metering, login concurrency 8", flush=True)
    configure_task_control(state.auth.authorize_memory_start)

    dependencies = {"scikit-learn": "1.8.0", "rdkit": "2023.9.1", "numpy": "1.26.4",
                    "scipy": "1.17.1", "joblib": "1.5.3", "threadpoolctl": "3.6.0"}
    require(all(version(key) == val for key, val in dependencies.items()), "RF dependency mismatch")
    from app.routers import predict
    from app.services import prediction_queue, prediction_workers, predictor
    from sklearn.ensemble import RandomForestRegressor

    # Never unpickle a mutable bind mount. Load a private copy of verified bytes.
    data = verified(Path("/tg-model") / MODEL, MODEL_HASH)
    require(len(data) == 11_669_921, "Incorrect RF artifact size")
    state.tg_directory = TemporaryDirectory(dir="/tmp", prefix="rf-")
    directory = Path(state.tg_directory.name)
    if os.getenv("DEV9001_CHAIN_NINE") == "1":
        from nine import install_models
        install_models(directory)
    else:
        artifact = directory / MODEL
        with artifact.open("xb") as stream:
            stream.write(data)
        artifact.chmod(0o400)
        verified(artifact, MODEL_HASH)
        require(predictor.DESCRIPTOR_COUNT == 210 and predictor.PROPERTY_UNITS[PROPERTY] == "°C"
                and predictor.get_available_properties(directory) == [PROPERTY], "Expected only Tg")
        model = predictor.load_model(PROPERTY, directory)
        require(isinstance(model, RandomForestRegressor), "Expected RF model")
        model.n_jobs = 1
    state.settings = SimpleNamespace(model_dir_path=directory, model_enabled=True,
                                     allowed_origins_list=settings.allowed_origins)
    portal.add_exception_handler(entitlements.EntitlementError, entitlement_exception_handler)
    if ASSISTANT:
        from app.entitlement_middleware import EntitlementAccessMiddleware
        from app.usage_middleware import UsageMeteringMiddleware

        # M3 establishes the actor and the operation-scoped idempotency key.
        # Keep the same inner middleware order as the native M3 installation.
        portal.user_middleware.extend([
            Middleware(EntitlementAccessMiddleware, repository=state.entitlement_repository,
                       policy=state.entitlement_policy),
            Middleware(UsageMeteringMiddleware, collector=state.usage_collector),
        ])
    else:
        portal.user_middleware.append(Middleware(TgCheck, state=state))
    route, = [r for r in predict.router.routes if r.endpoint is predict.predict]
    portal.router.routes.append(route)
    if mixed_portal is not None:
        # One model directory, verified policy and numeric pool. The two apps
        # retain their own authentication, repository and middleware stacks.
        other = mixed_portal.state
        require(mixed_portal is not portal and mixed_portal.middleware_stack is None
                and len(mixed_portal.user_middleware) == 1
                and mixed_portal.user_middleware[0].cls is AuthenticationMiddleware
                and other.auth.settings == settings, "Unexpected mixed portal authority")
        other.auth.assert_application_ready()
        other.settings = state.settings
        other.entitlement_policy = state.entitlement_policy
        other.usage_collector = UsageCollector(settings.application_dsn, settings=settings)
        require(other.usage_collector.enabled, "Portal metering required")
        if os.getenv("DEV9001_CHAIN_PARALLEL_METERING") == "1":
            require(other.usage_collector._parallel_rf and state.usage_collector._parallel_rf,
                    "Both collectors must enable parallel execution accounting")
            print("RF parallel execution metering enabled", flush=True)
        mixed_portal.add_exception_handler(entitlements.EntitlementError, entitlement_exception_handler)
        mixed_portal.router.routes.append(route)
        mixed_portal.user_middleware.append(Middleware(TgCheck, state=other))
    queue = prediction_queue.prediction_queue
    if TWENTY:
        require(prediction_workers.numeric_processes() == 8 and os.getenv("RF_PREDICTION_SINGLE_ROW") == "1",
                "Expected eight RF processes")
        if ASSISTANT:
            require(queue is None, "Delegation must not inherit the browser HTTP queue")
        else:
            require(queue is not None and queue.workers == queue.dispatch_limit == 8 and queue.capacity == 12
                    and queue.timeout == 120 and queue.compute_slots is not None and queue.early_handoff,
                    "Expected 8 split RF slots and 12 waiting")
        # The harness runs with ASGI lifespan disabled. Use the platform's actual
        # initializer: each spawned process loads the immutable model at a barrier.
        started = monotonic()
        prediction_workers.start(directory)
        require(prediction_workers.workers.count == 8, "RF prewarm failed")
        capacity = 12 if mixed_portal is not None else ("router" if ASSISTANT else queue.capacity)
        print("Tg RF", json.dumps(dict(workers=8, waiting_capacity=capacity,
                                      prewarm_ms=round((monotonic() - started) * 1000))))
    else:
        require(prediction_workers.numeric_processes() == 0 and queue is None, "Expected in-process pair")


def stop_tg():
    from app.services import prediction_workers
    prediction_workers.stop()


def assistant_turns(proof, owners):
    require(isinstance(proof, dict)
            and set(proof) == {"members", "retained", "running_cancelled", "cancelled", "revoked"}
            and isinstance(proof["members"], list) and len(proof["members"]) == COUNT
            and isinstance(proof["retained"], list) and len(proof["retained"]) == (2 if TWENTY else 1),
            "Unexpected assistant receipt")
    recall = os.getenv("DEV9001_CHAIN_HTTP") == "1"
    fields = {"session", "turn", "call", "tg_sha256", "chat_session", "chat_turn"}
    if recall:
        fields.update(("recall_session", "recall_turns"))
    sessions, recorded = {}, set()

    def record(user, data, kind):
        session, turn = data["session"], data["turn"]
        turns = turn if kind == "recall" else [turn]
        require(isinstance(session, str) and re.fullmatch(r"ses_[\w-]{1,120}", session, re.ASCII)
                and session not in sessions, "Duplicate or invalid assistant session")
        require(isinstance(turns, list) and len(turns) == (3 if kind == "recall" else 1)
                and all(isinstance(t, str) and re.fullmatch(r"msg_[\w-]{1,120}", t, re.ASCII) for t in turns)
                and len(set(turns)) == len(turns) and (not recall or recorded.isdisjoint(turns)),
                "Duplicate or invalid assistant turn")
        recorded.update(turns)
        sessions[session] = (user, tuple(turns) if kind == "recall" else turn, kind)

    for owner, data in zip(owners[:COUNT], proof["members"], strict=True):
        require(isinstance(data, dict) and set(data) == fields, "Unexpected assistant member receipt")
        record(owner, data, "prediction")
        record(owner, dict(session=data["chat_session"], turn=data["chat_turn"]), "chat")
        if recall:
            record(owner, dict(session=data["recall_session"], turn=data["recall_turns"]), "recall")
    for index, data in enumerate(proof["retained"], 1):
        record(owners[index], data, "retained")
    record(owners[0], proof["cancelled"], "cancelled")
    record(owners[0], proof["revoked"], "revoked")
    record(owners[1], proof["running_cancelled"], "running_cancelled")
    return sessions


def verify_assistant(conn, owners, proof):
    """Reconcile all native predictions, model work and local worker receipts."""
    require(ASSISTANT, "Expected the assistant harness")
    check_fixture(conn, owners)
    sessions = assistant_turns(proof, owners)
    usage = list(prediction_usage(conn, owners, policy()))
    counts = conn.execute("""
        SELECT (SELECT count(*) FROM openscience_m3.operations),
               (SELECT count(*) FROM openscience_m3.delegations),
               (SELECT count(*) FROM usage_entitlements.operations WHERE module='predict'),
               (SELECT count(*) FROM usage_entitlements.request_observations WHERE module='predict'),
               (SELECT count(*) FROM usage.attempts WHERE module='predict')
    """).fetchone()
    require(counts == (COUNT, 2*COUNT, COUNT, 2*COUNT, 2*COUNT), "Unexpected assistant operations")
    actors = {}
    for index, owner in enumerate(owners[:COUNT]):
        data = proof["members"][index]
        operation, request, value = usage[index]
        record, = conn.execute("""
            SELECT o.login_id, o.workspace_generation, o.workspace_session, o.turn_id,
                   o.call_id, o.arguments_sha256, d.usage_operation_id, d.usage_request_id
              FROM openscience_m3.operations o
              JOIN openscience_m2.handoffs h USING(handoff_id,environment,login_id,workspace_user_id)
              JOIN openscience_m3.delegations d USING(operation_id)
              JOIN usage_entitlements.operations q ON q.owner_user_id=o.owner_id AND q.operation_id=d.usage_operation_id
             WHERE o.owner_id=%s AND h.owner_id=o.owner_id AND h.redeemed_at IS NOT NULL
               AND o.environment='dev-9001' AND o.workspace_user_id=o.owner_id::text
               AND h.revoked_at IS NOT NULL AND o.tool='predict_polymer_properties'
               AND d.audience='nexpoly-native' AND d.used_at IS NOT NULL AND d.response_status=200
               AND q.key_hash=encode(sha256(convert_to('openscience-'||o.operation_id::text,'UTF8')),'hex')
               AND EXISTS(SELECT FROM openscience_m3.delegations g WHERE g.operation_id=o.operation_id
                          AND g.audience='capability-gateway')
        """, (owner,)).fetchall()
        digest = hashlib.sha256(json.dumps({"properties": [PROPERTY], "smiles": "*" + "C"*(index+2) + "*"},
                                           separators=(",", ":")).encode()).hexdigest()
        require(record[2:] == (data["session"], data["turn"], data["call"], digest, operation, request)
                and math.isclose(value, ASSISTANT_TG_C[index], rel_tol=1e-10)
                and hashlib.sha256(f"{value:.6f}".encode()).hexdigest() == data["tg_sha256"],
                "Browser and native prediction differ")
        actors[owner] = (record[0], hashlib.sha256(record[1].encode()).hexdigest())
    if os.getenv("DEV9001_CHAIN_HTTP") == "1":
        require(len({login for login, _ in actors.values()}) == len({gen for _, gen in actors.values()}) == COUNT,
                "Shared assistant login or workspace generation")
    print("M3 verified", COUNT, "owner-bound delegated predictions and settlements")
    rows = conn.execute("""
        SELECT request_id,owner_id,login_id,workspace_generation_fingerprint,workspace_session,
               turn_id,state,input_tokens,output_tokens,max_output,workspace_user_id,environment
          FROM openscience_m4.model_requests ORDER BY created_at,request_id
    """).fetchall()
    require(all(row[10:] == (str(row[1]), "dev-9001") for row in rows), "Unexpected model workspace")
    with closing(sqlite3.connect("file:/m4receipts/receipts.sqlite?mode=ro", uri=True)) as db:
        receipts = {}
        for key, n, m in db.execute("SELECT request_id,input_tokens,output_tokens FROM receipts"):
            request = UUID(key)
            require(request not in receipts, "Duplicate provider receipt")
            receipts[request] = (n, m)
    report, candidates = verify_model_rows([row[:10] for row in rows], receipts, sessions, actors)
    return dict(owners=COUNT, predictions=COUNT, queued_cancelled=1, queued_revoked=1, **report), candidates


def verify_model_rows(rows, receipts, sessions, actors):
    actual, seen, candidates = {}, set(), []
    recall = {}
    for key, owner, login, generation, session, turn, state, inputs, outputs, maximum in rows:
        require(session in sessions and actors.get(owner) == (login, generation), "Unknown model actor")
        expected, original, kind = sessions[session]
        require(owner == expected and kind not in ("cancelled", "revoked")
                and (turn in original if kind == "recall" else original == turn),
                "Model work issued for a different owner or a blocked request")
        require(state == "actual" and inputs > 0 and 0 <= outputs <= maximum, "Unsettled local inference")
        actual[key] = (inputs, outputs)
        seen.add(session)
        if kind == "recall":
            # Titles and summaries can finish after the next foreground turn.
            # Compare the first reservation of each turn in PG creation order.
            turns = recall.setdefault(session, {})
            turns[turn] = turns.get(turn, 0) + outputs
        if kind == "running_cancelled" and outputs < maximum:
            # Short responses can also be EOS. The runner separately checks the
            # provider's cancellation and EOS flags for these request hashes.
            candidates.append(hashlib.sha256(str(key).encode("ascii")).hexdigest()[:16])
    require(actual == receipts and len(actual) == len(rows), "Provider and PG receipts differ")
    require(seen == {s for s, (_, _, kind) in sessions.items() if kind not in ("cancelled", "revoked")},
            "Missing foreground model receipt")
    extra = {}
    if os.getenv("DEV9001_CHAIN_HTTP") == "1":
        require(len(recall) == COUNT and all(len(turns) == 3 and tuple(turns) == sessions[session][1]
                and all(turns.values()) for session, turns in recall.items()), "Missing or unordered recall turn")
        extra["recall_turns"] = sum(map(len, recall.values()))
    require(candidates, "Missing interrupted foreground candidate")
    return dict(model_requests=len(rows), provider_matched=len(receipts),
                input_tokens=sum(pair[0] for pair in actual.values()),
                output_tokens=sum(pair[1] for pair in actual.values()), **extra), sorted(candidates)
