"""NexPoly browser identity and OpenScience ticket authority for the isolated M2 deployment."""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
from pathlib import Path
import secrets
from threading import BoundedSemaphore
import time
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import anyio
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from app.auth.context import Identity, user_context
from app.auth.openscience_candidate import PROFILES, authority_environment, candidate_members, candidate_profile, validate_candidate_dsn
from app.auth import openscience_delegation_dev as m3
from app.auth import openscience_dev9001 as dev9001
from app.auth import openscience_authority_timing as timing
from app.auth.middleware import AuthenticationMiddleware
from app.auth.policy import capabilities
from app.auth.router import router as login_router
from app.auth.service import AuthService
from app.auth.settings import AuthSettings
from app.postgres_database import runtime_postgres_connection
from app.services.entitlement_repository import EntitlementRepository
from task_usage.entitlement_access import resolve_access_tier, resolve_billing_membership

TOKEN = Field(min_length=43, max_length=43, pattern=r"^[a-zA-Z0-9_-]{43}$")
INTERNAL_ROUTES = {"/internal/openscience/tickets/redeem", "/internal/openscience/sessions/validate"}


class WorkspaceAuthenticationMiddleware(AuthenticationMiddleware):
    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and (getattr(scope["app"].state, "assistant_ci", False)
                                       or getattr(scope["app"].state, "dev9001_runtime", False)):
            if ("client" not in scope or "server" not in scope or
                    scope["client"] is not None or scope["server"] is not None or
                    (scope["path"].rstrip("/") == "/api/v1/predict" and
                     not any(k.lower() == b"x-openscience-delegation" for k, _ in scope["headers"]))):
                return await JSONResponse({"detail": "Private delegation required"}, status_code=403,
                                          headers=m3.PRIVATE)(scope, receive, send)
        # Uvicorn reports no Internet socket addresses for the private Unix
        # listener. Preserve the standard forwarded-header and service checks.
        if (
            scope["type"] == "http"
            and (
                (scope.get("method") == "POST" and scope["path"] in INTERNAL_ROUTES)
                or (
                    hasattr(scope["app"].state, "openscience_m4")
                    and scope["path"].startswith("/internal/openscience/m4/")
                )
                or (
                    scope.get("method") == "POST"
                    and hasattr(scope["app"].state, "openscience_m3")
                    and scope["path"] in {m3.ISSUE, m3.EXCHANGE, m3.ADAPTER_CONTEXT, m3.ADAPTER_EXCHANGE}
                )
            )
            and scope.get("client") is None
            and scope.get("server") is None
        ):
            scope = {**scope, "client": ("127.0.0.1", 0)}
        mode = scope["app"].state.ten_authority_mode if scope["type"] == "http" else "off"
        if mode in ("startup", "batch", "batch-reuse"):
            if not scope["app"].state.ten_authority_ready:
                return await JSONResponse({"detail": "Workspace authority is starting"}, status_code=503,
                                          headers={"Cache-Control": "no-store"})(scope, receive, send)
            self._ready = True  # The same full check succeeded before lifespan startup completed.
        if scope["type"] == "http" and hasattr(scope["app"].state, "openscience_m3"):
            if any(k.lower() == b"x-openscience-delegation" for k, _ in scope["headers"]):
                return await scope["app"].state.openscience_m3.dispatch(self.app, scope, receive, send)
        if mode != "off":
            route = timing.ROUTES.get(scope["path"])
            if route and scope["method"] == "POST":
                return await timing.measured_request(super().__call__, mode, route, scope, receive, send)
        return await super().__call__(scope, receive, send)


class Redeem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ticket: str = TOKEN
    handoff_id: UUID
    parent_origin: str = Field(max_length=256)
    agent_origin: str = Field(max_length=256)
    http_session_hash: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$", strict=True, max_length=64)


class Validate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent_session: str = TOKEN
    agent_origin: str = Field(max_length=256)


def digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("ascii")).digest()


def checked_origin(name, default):
    value = os.environ.get(name, default)
    parsed = urlsplit(value)
    if not (
        parsed.scheme == "https"
        and parsed.hostname
        and parsed.netloc
        and not parsed.username
        and not parsed.password
        and value == f"https://{parsed.netloc}"
        and "*" not in value
    ):
        raise ValueError("Expected one exact HTTPS origin for independent M2")
    return value


def create_app(*, assistant_ci=False):
    if os.getenv("NEXPOLY_DEV9001_RUNTIME", "0") != "0":
        raise ValueError("Use the dedicated 9001 runtime factory")
    if assistant_ci and (os.getenv("OPENSCIENCE_M2_ENVIRONMENT") != "dev-9001" or
                         os.getenv("DEV9001_CHAIN_ASSISTANT") != "1"):
        raise ValueError("Not a disposable assistant authority")
    if os.getenv("OPENSCIENCE_M2_ENVIRONMENT") == "dev-9001":
        settings, parent, agent = dev9001.authority_settings()
        return _authority(auth=AuthService(settings), parent=parent, agent=agent, environment="dev-9001",
                          startup_seconds=30, mode="off", owner_workspaces={}, operator_id=None,
                          ticket_slots=20, entry_slots=None, assistant_ci=assistant_ci)

    # This ceiling is fixed before the candidate listens. The operator still
    # needs the ordinary environment, workspace, membership and login grants.
    operator = os.environ.get("OPENSCIENCE_M6_OPERATOR_ID")
    operator_id = UUID(operator) if operator is not None else None
    environment = authority_environment()
    profile = candidate_profile(environment)
    deploy = PROFILES["deploy-m6"]
    mode = timing.mode_for(profile in (deploy["capacity_ten"], deploy["capacity_twenty"]))
    pooled = os.environ.get("OPENSCIENCE_M6_AUTH_POOL") == "1"
    if pooled and (profile != deploy["capacity_twenty"] or mode != "batch-reuse"
                   or os.environ.get("NEXPOLY_DB_POOL_ENABLED") != "1"
                   or not os.environ.get("M4_DEEPSEEK_CAPACITY_FILE")):
        raise ValueError("Pooled entry checks require the complete twenty-owner DeepSeek station")
    entry_slots = anyio.CapacityLimiter(12) if pooled else None
    members = candidate_members(environment)
    owner_workspaces = {m["user_id"]: m["workspace_user_id"] for m in members}
    parent = checked_origin("OPENSCIENCE_M2_PARENT_ORIGIN", profile["parent"])
    agent = checked_origin("OPENSCIENCE_M2_AGENT_ORIGIN", profile["agent"])
    other_origins = {
        site[key] for site in (*PROFILES.values(), deploy["capacity_five"], deploy["capacity_ten"], deploy["capacity_twenty"])
        if site is not profile for key in ("parent", "agent")
    }
    if parent in other_origins or agent in other_origins:
        raise ValueError("Candidate origins belong to a different authority")
    if environment != "dev-m1" and (parent != profile["parent"] or agent != profile["agent"]):
        raise ValueError("Candidate origins differ from the registered browser profile")
    if environment == "dev-m6" and (
        os.environ.get("OPENSCIENCE_M3_GATEWAY_TOKEN_FILE") or os.environ.get("OPENSCIENCE_M4_ENABLED") == "1"
    ):
        raise ValueError("The AC-22 authority requires its own browser origins and workspace-only profile")
    startup_seconds = int(os.environ.get("OPENSCIENCE_M2_STARTUP_SECONDS", "35"))
    if not 1 <= startup_seconds <= 605:
        raise ValueError("Invalid development workspace startup deadline")
    if urlsplit(parent).hostname == urlsplit(agent).hostname:
        raise ValueError("M2 parent and workspace need separate cookie hosts")
    auth_type = timing.MeasuredAuthService if mode != "off" else AuthService
    auth = auth_type(
        AuthSettings(
            application_dsn=os.environ["APP_POSTGRES_DSN"],
            auth_dsn=os.environ["AUTH_POSTGRES_DSN"],
            service_dsn=os.environ["APP_SERVICE_POSTGRES_DSN"],
            cookie_name="__Host-nexpoly_m2_session",
            cookie_secure=True,
            allowed_origins=(parent,),
            runtime_environment="dev",
        )
    )
    for role, dsn in (
        ("api", auth.settings.application_dsn),
        ("auth", auth.settings.auth_dsn),
        ("service", auth.settings.service_dsn),
    ):
        validate_candidate_dsn(environment, dsn, role)
    return _authority(auth=auth, parent=parent, agent=agent, environment=environment,
                      startup_seconds=startup_seconds, mode=mode, owner_workspaces=owner_workspaces,
                      operator_id=operator_id, ticket_slots=profile.get("member_count", 2) - 1,
                      entry_slots=entry_slots)


def create_runtime_authority(profile) -> FastAPI:
    """Build the private Unix authority. The caller installs the shared RF gate."""
    settings = dev9001.runtime_settings(profile)
    return _authority(auth=AuthService(settings), parent=profile.parent, agent=profile.agent,
                      environment="dev-9001", startup_seconds=30, mode="off",
                      owner_workspaces={owner: owner for owner in profile.owners},
                      operator_id=None, ticket_slots=20, entry_slots=None, runtime_profile=profile)


def _membership_connection(*, platform_login, assistant_ci):
    if platform_login and assistant_ci and all(os.getenv(k) == "1" for k in (
        "DEV9001_DISPOSABLE_CI", "DEV9001_CHAIN_TWENTY", "DEV9001_CHAIN_MIXED",
        "DEV9001_CHAIN_CATALOG", "DEV9001_CHAIN_POOLED", "NEXPOLY_DB_POOL_ENABLED",
    )):
        # The mixed station limits app-first catalog readers to 12 of 24
        # connections. Do not open a fresh physical connection under each
        # auth lock. Each checkout still starts a new owner-bound transaction.
        return runtime_postgres_connection
    return timing.owner_connection


def _authority(*, auth, parent, agent, environment, startup_seconds, mode, owner_workspaces,
               operator_id, ticket_slots, entry_slots, assistant_ci=False, runtime_profile=None):
    platform_login = environment == "dev-9001"
    runtime = runtime_profile is not None
    if runtime:
        owner_connection = runtime_postgres_connection
        service_secret = runtime_profile.router_key
    else:
        owner_connection = _membership_connection(platform_login=platform_login, assistant_ci=assistant_ci)
        service_secret = Path(os.environ["OPENSCIENCE_M2_ROUTER_TOKEN_FILE"]).read_bytes().strip()
    if not 32 <= len(service_secret) <= 256:
        raise ValueError("Invalid M2 service credential")
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.state.ten_authority_mode = mode
    app.state.ten_authority_ready = False
    app.state.ticket_connection_slots = BoundedSemaphore(ticket_slots)
    app.state.auth = auth
    app.state.dev9001_runtime = runtime
    repository_type = timing.MeasuredEntitlementRepository if mode != "off" else EntitlementRepository
    if mode in ("batch", "batch-reuse"):
        repository_type = timing.BatchedEntitlementRepository
    app.state.entitlement_repository = repository_type(auth.settings.application_dsn)
    if not platform_login:
        app.include_router(login_router)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_request, _error):
        return JSONResponse(
            {"detail": "Invalid request"}, status_code=422, headers={"Cache-Control": "no-store"}
        )

    async def router_identity(request: Request):
        headers = request.headers.getlist("authorization")
        if (
            len(headers) != 1
            or not hmac.compare_digest(headers[0].encode(), b"Bearer " + service_secret)
            or request.headers.get("cookie")
            or request.headers.get("origin")
        ):
            raise HTTPException(
                403, "Workspace router authentication required", headers={"Cache-Control": "no-store"}
            )

    def current_grant(conn, owner, login_id, *, portal_prediction=False, http_session_hash=None):
        ordinary = runtime and portal_prediction and str(owner) not in owner_workspaces
        if runtime and (str(owner) == runtime_profile.control
                        or (str(owner) not in owner_workspaces and not ordinary)):
            raise HTTPException(403, "Workspace owner is outside the development plan")
        if platform_login and not dev9001.allowed_database(conn, runtime=runtime):
            raise HTTPException(403, "Unexpected workspace database role")
        with timing.stage("grant_login"):
            # Bind an HTTP exchange to the portal session under the same locks
            # as the ordinary login check. The raw cookie never reaches M2 here.
            binding = " AND s.token_hash=%s" if http_session_hash is not None else ""
            params = (login_id, owner) if not binding else (login_id, owner, bytes.fromhex(http_session_hash))
            row = conn.execute(
                """
                SELECT s.created_at AS login_issued_at,s.expires_at, clock_timestamp() AS checked_at
                  FROM auth.sessions s JOIN auth.users u USING(user_id)
                 WHERE s.session_id=%s AND s.user_id=%s AND s.revoked_at IS NULL
                   AND s.expires_at>clock_timestamp() AND u.status='active'
                   AND NOT u.is_system AND NOT u.must_change_password
            """ + binding + " FOR SHARE OF u,s",
                params,
            ).fetchone()
        if row is None:
            raise HTTPException(401, "Login is no longer active")
        with timing.stage("grant_binding"):
            if ordinary:
                # Only a non-roster platform prediction may omit a binding. An
                # unexpected or disabled mapping must never become a fallback.
                if conn.execute("""
                    SELECT 1 FROM openscience_m2.workspace_bindings
                     WHERE environment=%s AND (user_id=%s OR workspace_user_id=%s)
                """, (environment, owner, str(owner))).fetchone():
                    raise HTTPException(403, "Unexpected workspace mapping outside the development plan")
                workspace = None
            else:
                workspace = conn.execute(
                    "SELECT openscience_m2.lock_workspace(%s,%s) AS binding", (environment, owner)
                ).fetchone()["binding"]
                if workspace is None or (operator_id is not None and UUID(str(owner)) != operator_id):
                    raise HTTPException(403, "Workspace pilot access is disabled")
                if platform_login and workspace != str(owner):
                    raise HTTPException(403, "Invalid platform workspace binding")
                if environment == "deploy-m6" and owner_workspaces.get(str(owner)) != workspace:
                    raise HTTPException(403, "Workspace owner differs from the candidate registry")
        # Use the real billing/entitlement resolver and the API role's owner RLS.
        # Internal calls start in service_context, so explicitly restore the real owner.
        with user_context(Identity(str(owner), str(login_id)), auth.settings):
            with timing.database(owner_connection(auth.settings.application_dsn), "member") as app_conn:
                if owner_connection is runtime_postgres_connection:
                    # Both pooled profiles require the billing ledger and a live owner-bound read.
                    with timing.stage("member_tier"):
                        cutoff = resolve_billing_membership(app_conn, owner_user_id=owner)
                        member = cutoff is not None and cutoff["tier"] == "member"
                else:
                    with timing.stage("member_tier"):
                        member = resolve_access_tier(app_conn, owner_user_id=owner) == "member"
                    # Cap the current check at the paid period's true expiry for
                    # accounts relying exclusively on a subscription.
                    with timing.stage("member_expiry"):
                        cutoff = (
                            app_conn.execute(
                                """
                            SELECT CASE WHEN a.override_tier='member' OR (a.override_tier IS NULL AND a.legacy_member)
                                        THEN NULL ELSE s.paid_through END AS paid_until
                              FROM billing.accounts a LEFT JOIN billing.subscriptions s USING(owner_user_id)
                             WHERE a.owner_user_id=%s
                        """,
                                (owner,),
                            ).fetchone()
                            if member
                            else None
                        )
        grants = capabilities(member)
        if (not member or not cutoff or (not ordinary and not grants["openscience.use"])
                or (portal_prediction and not grants["prediction.use"])):
            raise HTTPException(403, "Workspace membership required")
        deadline = min(row["expires_at"].timestamp(), row["checked_at"].timestamp() + 30)
        if cutoff["paid_until"] is not None:
            deadline = min(deadline, cutoff["paid_until"].timestamp())
        if runtime and deadline <= time.time():
            raise HTTPException(401, "Workspace grant expired during verification")
        return {
            "user_id": str(owner),
            "session_id": str(login_id),
            "environment": environment,
            "workspace_user_id": workspace,
            "login_issued_at": row["login_issued_at"].timestamp(),
            "valid_until": deadline,
            "expires_at": row["expires_at"].timestamp(),
        }

    if runtime:
        def check_dev9001_portal(identity: Identity) -> bool:
            # Use the platform's authenticated actor, never browser-supplied
            # workspace identifiers. Each check repeats the locked grant read.
            if (not isinstance(identity, Identity) or identity.must_change_password
                    or identity.user_id == runtime_profile.control or not identity.session_id):
                return False
            try:
                with auth.connection() as conn:
                    grant = current_grant(conn, identity.user_id, UUID(identity.session_id),
                                          portal_prediction=True)
                return grant["valid_until"] > time.time()
            except HTTPException as exc:
                if exc.status_code < 500:
                    return False
                logging.getLogger(__name__).warning("Private portal authorization unavailable")
            except Exception as exc:
                logging.getLogger(__name__).warning("Private portal authorization unavailable (%s)",
                                                    type(exc).__name__)
            return False

        app.state.check_dev9001_portal = check_dev9001_portal

    @app.post("/api/v1/openscience/workspace-ticket")
    def issue(request: Request):
        if platform_login and dev9001.dev9001_origins(request, auth.settings) != (parent, agent):
            raise HTTPException(403, "Unexpected development portal")
        if request.headers.getlist("origin") != [parent]:
            raise HTTPException(403, "Unexpected workspace parent")
        login = request.state.auth_session
        ticket = secrets.token_urlsafe(32)
        handoff = uuid4()
        with timing.database(auth.connection(), "auth") as conn:
            grant = current_grant(conn, login["user_id"], login["session_id"])
            with timing.stage("handoff_cleanup"):
                conn.execute("""
                    DELETE FROM openscience_m2.handoffs h
                     WHERE (h.redeemed_at IS NULL AND h.ticket_expires_at<clock_timestamp())
                        OR h.revoked_at<clock_timestamp()-interval '1 day'
                        OR EXISTS (SELECT FROM auth.sessions s WHERE s.session_id=h.login_id
                                    AND s.expires_at<clock_timestamp())
                """)
            with timing.stage("handoff_insert"):
                conn.execute(
                    """
                    INSERT INTO openscience_m2.handoffs
                           (handoff_id,ticket_hash,environment,owner_id,workspace_user_id,login_id,
                            parent_origin,agent_origin,ticket_expires_at)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,clock_timestamp()+interval '60 seconds')
                """,
                    (
                        handoff,
                        digest(ticket),
                        environment,
                        login["user_id"],
                        grant["workspace_user_id"],
                        login["session_id"],
                        parent,
                        agent,
                    ),
                )
        return {
            "ticket": ticket,
            "handoff_id": str(handoff),
            "expires_in": 60,
            "startup_timeout_seconds": startup_seconds,
            "exchange_url": agent + ("/assistant" if auth.settings.dev9001_http else "") + "/_nexpoly/auth/exchange",
        }

    def inspect_handoff(conn, row, *, http_session_hash=None):
        if not row or row["revoked_at"] is not None:
            raise HTTPException(401, "Workspace handoff is no longer active")
        if (runtime or auth.settings.dev9001_http) and (row["parent_origin"], row["agent_origin"]) != (parent, agent):
            raise HTTPException(403, "Unexpected workspace handoff audience")
        grant = current_grant(conn, row["owner_id"], row["login_id"], http_session_hash=http_session_hash)
        if grant["workspace_user_id"] != row["workspace_user_id"]:
            raise HTTPException(403, "Workspace binding changed")
        return {**grant, "issued_at": row["issued_at"].timestamp(), "handoff_id": str(row["handoff_id"])}

    @app.post("/internal/openscience/tickets/redeem", dependencies=[Depends(router_identity)])
    def redeem(body: Redeem):
        if body.parent_origin != parent or body.agent_origin != agent:
            raise HTTPException(403, "Workspace audience mismatch")
        if ((auth.settings.dev9001_http and body.http_session_hash is None)
                or (not auth.settings.dev9001_http and "http_session_hash" in body.model_fields_set)):
            raise HTTPException(403, "Workspace HTTP session binding mismatch")
        credential = secrets.token_urlsafe(32)
        with timing.database(auth.connection(), "auth") as conn:
            with timing.stage("handoff_lookup"):
                row = conn.execute(
                    """
                    SELECT * FROM openscience_m2.handoffs WHERE handoff_id=%s AND ticket_hash=%s
                       AND environment=%s AND parent_origin=%s AND agent_origin=%s AND redeemed_at IS NULL
                       AND ticket_expires_at>clock_timestamp()
                """,
                    (body.handoff_id, digest(body.ticket), environment, parent, agent),
                ).fetchone()
            grant = inspect_handoff(conn, row, http_session_hash=body.http_session_hash)
            with timing.stage("handoff_consume"):
                redeemed = conn.execute(
                    """
                    UPDATE openscience_m2.handoffs SET redeemed_at=clock_timestamp(),agent_hash=%s
                     WHERE handoff_id=%s AND redeemed_at IS NULL AND revoked_at IS NULL
                       AND ticket_expires_at>clock_timestamp() RETURNING handoff_id
                """,
                    (digest(credential), body.handoff_id),
                ).fetchone()
            if not redeemed:
                raise HTTPException(401, "Workspace ticket already consumed or expired")
        return JSONResponse({**grant, "agent_session": credential}, headers={"Cache-Control": "no-store"})

    def validate_handoff(body: Validate):
        if body.agent_origin != agent:
            raise HTTPException(403, "Workspace audience mismatch")
        with timing.database(auth.connection(), "auth") as conn:
            with timing.stage("handoff_lookup"):
                row = conn.execute(
                    """
                    SELECT * FROM openscience_m2.handoffs WHERE agent_hash=%s AND environment=%s
                       AND agent_origin=%s AND parent_origin=%s AND redeemed_at IS NOT NULL
                """,
                    (digest(body.agent_session), environment, agent, parent),
                ).fetchone()
            grant = inspect_handoff(conn, row)
            # The pilot/user/login can have been revoked and re-enabled between
            # the initial lookup and taking the canonical authorization locks.
            with timing.stage("handoff_recheck"):
                active = conn.execute(
                    "SELECT 1 FROM openscience_m2.handoffs WHERE handoff_id=%s AND revoked_at IS NULL",
                    (row["handoff_id"],),
                ).fetchone()
            if not active:
                raise HTTPException(401, "Workspace session revoked")
        return JSONResponse(grant, headers={"Cache-Control": "no-store"})

    @app.post("/internal/openscience/sessions/validate", dependencies=[Depends(router_identity)])
    async def validate(body: Validate, request: Request):
        # Authenticate the private router before accepting the scheduling hint.
        # Each call still opens its own transactions, checks the login and
        # entitlement, and repeats the revocation read under the original locks.
        entry = request.headers.getlist("x-nexpoly-entry-check") == ["1"]
        return await timing.run_validation(validate_handoff, body, entry_slots if entry else None)

    m3_key_file = os.environ.get("OPENSCIENCE_M3_GATEWAY_TOKEN_FILE")
    if assistant_ci or runtime:
        from app.auth.openscience_m4_dev import install

        if runtime:
            gateway, model, workspaces = runtime_profile.gateway_key, runtime_profile.model_key, runtime_profile.owners
        else:
            gateway, model, workspaces = dev9001.assistant_credentials(auth, service_secret)
            app.state.assistant_ci = True
        m3.install(app, auth, agent, router_identity, gateway, inspect_handoff,
                   environment=environment, workspaces=workspaces)
        install(app, auth, agent, parent, inspect_handoff, environment=environment,
                workspaces=workspaces, model_key=model)
    elif m3_key_file:
        from app.auth.openscience_m3_native import install_native

        gateway_key = Path(m3_key_file).read_bytes().strip()
        if not 32 <= len(gateway_key) <= 256 or hmac.compare_digest(service_secret, gateway_key):
            raise ValueError("Use a distinct M3 gateway service credential")
        m3.install(
            app,
            auth,
            agent,
            router_identity,
            gateway_key,
            inspect_handoff,
            environment=environment,
            workspaces=frozenset(owner_workspaces.values()),
        )
        install_native(app, admission_timer=timing.stage if mode != "off" else None)
    if os.environ.get("OPENSCIENCE_M4_ENABLED") == "1":
        from app.auth.openscience_m4_dev import install

        install(
            app,
            auth,
            agent,
            parent,
            inspect_handoff,
            environment=environment,
            workspaces=frozenset(owner_workspaces.values()),
        )
    # Auth must establish the original actor before native entitlement and usage admission.
    if mode in ("startup", "batch", "batch-reuse"):
        timing.install_startup_readiness(app)
    app.add_middleware(WorkspaceAuthenticationMiddleware, auth_service=auth)
    return app


# The dedicated runtime owns the profile, middleware and lifespan. Importing
# this module must not initialize a second, unconfigured authority there.
app = None if os.getenv("NEXPOLY_DEV9001_RUNTIME") == "1" else create_app()
