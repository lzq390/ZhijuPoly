"""Development-only entry checks and an advisory login preload hint.

The hint never authorizes a ticket. The authority must independently check the
active login, membership and workspace binding on every grant and revalidation.
"""
from __future__ import annotations

from ipaddress import ip_address
import logging
import os
from pathlib import Path
import re
import stat
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import Request

from .dev9001_origins import HTTP_COOKIE, HTTP_ORIGIN, http_enabled, validate_origins
from .settings import AuthSettings


_PARENT = "OPENSCIENCE_DEV9001_PARENT_ORIGIN"
_AGENT = "OPENSCIENCE_DEV9001_AGENT_ORIGIN"
_LOG = logging.getLogger(__name__)


def dev9001_config(settings: AuthSettings) -> tuple[str, str] | None:
    parent, agent = os.getenv(_PARENT, ""), os.getenv(_AGENT, "")
    try:
        http_dev = http_enabled(os.environ)
        secure, cookie = (False, HTTP_COOKIE) if http_dev else (True, "nexpoly_dev_9001")
        if (settings.runtime_environment != "dev" or settings.cookie_secure is not secure
                or settings.cookie_name != cookie
                or settings.dev9001_http is not http_dev or settings.allowed_origins != (parent,)):
            return None
        return validate_origins(parent, agent, http_dev=http_dev)
    except ValueError:
        return None


def dev9001_origins(request: Request, settings: AuthSettings) -> tuple[str, str] | None:
    origins = dev9001_config(settings)
    if not origins:
        return None
    parent, _ = origins
    host = urlsplit(parent).netloc
    if request.headers.getlist("host") != [host]:
        return None
    if settings.dev9001_http or request.scope.get("scheme") != "https":
        # Uvicorn with --no-proxy-headers exposes both addresses as None on
        # a Unix listener. Only the dedicated development edge may reach it.
        # A TCP request must never qualify merely by supplying proxy headers.
        scope = request.scope
        if (scope.get("scheme") != "http" or "client" not in scope or "server" not in scope
                or scope["client"] is not None or scope["server"] is not None
                or request.headers.getlist("x-forwarded-proto") != ["http" if settings.dev9001_http else "https"]
                or request.headers.getlist("x-forwarded-host") != [host]
                or request.headers.getlist("x-forwarded-port") != ["9001"]
                or "forwarded" in request.headers):
            return None
    supplied = request.headers.getlist("origin")
    # Same-origin session GETs can omit Origin. A login or ticket POST cannot.
    read = request.method == "GET" or (settings.dev9001_http and request.method == "HEAD")
    if supplied != [parent] and not (read and not supplied):
        return None
    return origins


def authentication_peer(request: Request, settings: AuthSettings) -> str:
    """Preserve per-peer throttling behind the dedicated Unix edge."""
    if request.client:
        return request.client.host
    if request.scope.get("scheme") != "http" or not dev9001_origins(request, settings):
        return "unknown"
    addresses = request.headers.getlist("x-real-ip")
    if len(addresses) != 1 or addresses != request.headers.getlist("x-forwarded-for") or "%" in addresses[0]:
        return "unknown"
    try:
        return str(ip_address(addresses[0]))
    except ValueError:
        return "unknown"


def allowed_database(conn, *, runtime=False) -> bool:
    row = conn.execute("""
        SELECT (current_database() = 'nexpoly_dev'
                OR (%s AND current_database() = 'nexpoly_dev9001_test'))
           AND current_user = session_user
           AND pg_has_role(current_user, 'nexpoly_auth', 'member')
           AND NOT pg_has_role(current_user, 'nexpoly_api', 'member')
           AND NOT pg_has_role(current_user, 'nexpoly_service', 'member') AS allowed
    """, (not runtime,)).fetchone()
    return bool(row and row["allowed"] is True)


def add_preload_hint(request: Request, session, grants: dict[str, bool]) -> None:
    if _PARENT not in os.environ and _AGENT not in os.environ:
        return
    grants["openscience.private"] = False
    if (not session or session["must_change_password"] or grants.get("openscience.use") is not True
            or getattr(request.app.state, "entitlement_repository", None) is None):
        return
    runtime = os.getenv("NEXPOLY_DEV9001_RUNTIME") == "1"
    if runtime and str(session["user_id"]) not in getattr(request.app.state, "dev9001_owners", ()):
        return
    auth = request.app.state.auth
    if not dev9001_origins(request, auth.settings):
        return
    try:
        with auth.connection() as conn:
            conn.execute("SET LOCAL statement_timeout = '500ms'")
            if not allowed_database(conn, runtime=runtime):
                return
            row = conn.execute("""
                SELECT b.workspace_user_id
                  FROM openscience_m2.workspace_bindings b
                  JOIN openscience_m2.environments e USING (environment)
                  JOIN auth.sessions s ON s.user_id = b.user_id
                 WHERE b.environment = 'dev-9001' AND e.enabled AND b.enabled
                   AND b.user_id = %s AND s.session_id = %s
                   AND s.revoked_at IS NULL AND s.expires_at > clock_timestamp()
            """, (session["user_id"], session["session_id"])).fetchone()
        grants["openscience.private"] = bool(row and row["workspace_user_id"] == str(session["user_id"]))
    except Exception as exc:
        # A missing extension, timeout or failed connection must not take down
        # platform login. Never log query text, credentials or user identifiers.
        _LOG.warning("Private workspace preload unavailable (%s)", type(exc).__name__)


def authority_settings() -> tuple[AuthSettings, str, str]:
    """The ticket service shares platform sessions, never the seed/bootstrap flow."""
    from types import SimpleNamespace

    from psycopg.conninfo import conninfo_to_dict

    if any(key.startswith(("OPENSCIENCE_M3_", "OPENSCIENCE_M4_")) and val for key, val in os.environ.items()) or any(
        os.environ.get(key) for key in (
        "M4_MODEL_KEY_FILE", "M4_KNOWLEDGE_KEY_FILE", "OPENSCIENCE_M6_AUTH_POOL",
        "OPENSCIENCE_CANDIDATE_MEMBERS_FILE", "OPENSCIENCE_M6_OPERATOR_ID", "OPENSCIENCE_M2_ADMIN_DSN",
        "OPENSCIENCE_M2_PASSWORD_A_FILE", "OPENSCIENCE_M2_PASSWORD_B_FILE",
    )):
        raise ValueError("The 9001 ticket authority cannot run candidate workers, seeds or admin access")
    settings = AuthSettings.from_settings(SimpleNamespace(
        app_postgres_dsn=os.environ["APP_POSTGRES_DSN"],
        gpu_broker_environment=os.environ["GPU_BROKER_ENVIRONMENT"],
        allowed_origins_list=os.environ["ALLOWED_ORIGINS"].split(","),
    ))
    origins = dev9001_config(settings)
    if not origins:
        raise ValueError("Missing or inconsistent 9001 authentication configuration")
    targets = []
    for role, dsn in (("api", settings.application_dsn), ("auth", settings.auth_dsn),
                      ("service", settings.service_dsn)):
        options = conninfo_to_dict(dsn)
        db = options.get("dbname")
        target = (db, options.get("host"), options.get("port", "5432"))
        if (target not in {("nexpoly_dev", "lab-postgres", "5432"), ("nexpoly_dev9001_test", "/m2pg", "5432")}
                or not options.get("user")
                or options["user"] in ("postgres", "nexpoly_dev", "m2_admin")
                or (db == "nexpoly_dev9001_test" and options["user"] != "m2_" + role)
                or any(options.get(k) for k in ("hostaddr", "service", "options"))):
            raise ValueError("Use the private 9001 development PostgreSQL target")
        targets.append((target, options["user"]))
    if len({target for target, _ in targets}) != 1 or len({user for _, user in targets}) != 3:
        raise ValueError("Expected three scoped identities on the same development database")
    if os.getenv("DEV9001_CHAIN_ASSISTANT", "0") not in ("0", "1"):
        raise ValueError("Invalid disposable assistant switch")
    if os.getenv("DEV9001_CHAIN_ASSISTANT") == "1":
        from .openscience_m4_instruct_release import INSTRUCT_MODEL

        if (os.getenv("DEV9001_DISPOSABLE_CI") != "1" or os.getenv("DEV9001_CHAIN_TG") != "1"
                or os.getenv("OPENSCIENCE_M2_ENVIRONMENT") != "dev-9001"
                or targets[0][0] != ("nexpoly_dev9001_test", "/m2pg", "5432")
                or origins != ((HTTP_ORIGIN, HTTP_ORIGIN) if settings.dev9001_http else
                               ("https://app.dev.test:9001", "https://agent.dev.test:9001"))
                or os.getenv("OPENSCIENCE_M2_ROUTER_TOKEN_FILE") != "/exchange/key"
                or os.getenv("M4_LOCAL_MODEL") != INSTRUCT_MODEL
                or any(k.startswith(("M3_", "M4_")) and k != "M4_LOCAL_MODEL" for k in os.environ)):
            raise ValueError("Assistant routes require the disposable local model authority")
    return settings, *origins


def runtime_settings(profile) -> AuthSettings:
    """Bind the development authority to the approved profile and matching sessions."""
    from app.dev9001_config import RuntimeProfile, validate_environment

    if type(profile) is not RuntimeProfile:
        raise ValueError("Expected the dedicated 9001 runtime profile")
    # Check again at assembly, including the database target, disabled legacy
    # features, fixed local model and socket. No process-global profile cache.
    validate_environment(os.environ)
    settings, parent, agent = authority_settings()
    if (profile.parent, profile.agent) != (parent, agent):
        raise ValueError("Unexpected 9001 runtime origins")
    keys = profile.router_key, profile.gateway_key, profile.model_key
    if (not all(type(key) is bytes and re.fullmatch(rb"[A-Za-z0-9_-]{32,256}", key) for key in keys)
            or len(set(keys)) != len(keys)):
        raise ValueError("Three distinct private service credentials required")
    if (type(profile.owners) is not frozenset or len(profile.owners) != 20
            or profile.control in profile.owners
            or not all(isinstance(v, str) and str(UUID(v)) == v and UUID(v).int > 1
                       for v in (*profile.owners, profile.control))):
        raise ValueError("Expected twenty runtime owners and a separate control")
    return settings


def _operator_file(path, mode, limit):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as source:
        info = os.fstat(source.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != mode or info.st_size > limit):
            raise ValueError("Unexpected operator file")
        return source.read(limit + 1)


def generation(owner):
    """Read the supervisor's current marker anew for every credential check."""
    try:
        if str(UUID(owner)) != owner:
            return None
        marker = _operator_file(Path("/m3generations") / owner, 0o444, 64)
        if re.fullmatch(rb"[0-9a-f]{64}", marker):
            return marker.decode("ascii")
    except (OSError, ValueError):
        pass
    return None


def assistant_credentials(auth, router_secret):
    if (os.getenv("DEV9001_CHAIN_ASSISTANT") != "1" or os.getuid() == 0
            or {p.name for p in Path("/sys/class/net").iterdir()} != {"lo"}):
        raise ValueError("Expected an isolated non-root assistant authority")
    router, gateway, model = (
        _operator_file(Path("/exchange") / name, 0o600, 256).strip()
        for name in ("key", "gateway.key", "model.key"))
    if (router_secret != router or len({router, gateway, model}) != 3
            or not all(re.fullmatch(rb"[A-Za-z0-9_-]{32,256}", token) for token in (router, gateway, model))):
        raise ValueError("Three distinct private service credentials required")
    with auth.connection() as conn:
        if not allowed_database(conn):
            raise ValueError("Unexpected assistant role")
        owners = conn.execute("""
            SELECT b.workspace_user_id FROM openscience_m2.workspace_bindings b
            JOIN openscience_m2.environments e USING(environment)
            WHERE current_database()='nexpoly_dev9001_test' AND inet_server_addr() IS NULL
              AND b.environment='dev-9001' AND e.enabled AND b.enabled AND b.workspace_user_id=b.user_id::text
        """).fetchall()
    workspaces = frozenset(r["workspace_user_id"] for r in owners)
    if len(workspaces) != (20 if os.getenv("DEV9001_CHAIN_TWENTY") == "1" else 2):
        raise ValueError("Unexpected assistant roster")
    return gateway, model, workspaces
