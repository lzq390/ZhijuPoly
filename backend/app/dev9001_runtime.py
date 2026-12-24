"""Single-worker API for the 9001 edge. Never bind a TCP listener or migrate data."""
from __future__ import annotations

import argparse
import asyncio
from contextlib import AsyncExitStack, ExitStack, contextmanager, nullcontext
import os
import signal
import socket
import stat

import anyio
from starlette.middleware import Middleware
import uvicorn

from app import dev9001_config as config
from app.postgres_pool import close_runtime_pools, runtime_connection


def compose(profile):
    # Import after validating environment. Queue configuration is import-time.
    token = config.assembling.set(True)
    try:
        from app.main import app as portal
    finally:
        config.assembling.reset(token)
    from app.auth.openscience_dev import create_runtime_authority
    from app.deployment_drain_middleware import DeploymentDrainMiddleware
    from app.entitlement_middleware import EntitlementAccessMiddleware
    from app.postgres_database import runtime_postgres_connection
    from app.routers import predict
    from app.services import dev9001_rf
    from app.services.entitlement_service import entitlement_exception_handler
    from app.usage_middleware import UsageMeteringMiddleware
    from task_usage.entitlements import EntitlementError

    authority = create_runtime_authority(profile)
    state = portal.state
    if (state.auth.settings != authority.state.auth.settings or not state.settings.model_enabled
            or not state.settings.deployment_drain_enabled or state.billing.settings.enabled
            or state.billing.settings.available_providers
            or state.settings.pi_postgres_dsn != state.settings.app_postgres_dsn
            or state.settings.lab_data_postgres_dsn != state.settings.app_postgres_dsn):
        raise RuntimeError("Inconsistent portal and development authority configuration")
    state.dev9001_runtime = True
    state.dev9001_owners = profile.owners
    state.login_limiter = anyio.CapacityLimiter(8)
    state.deployment_control_connection_factory = runtime_postgres_connection
    for name in ("settings", "entitlement_policy", "entitlement_repository", "usage_collector",
                 "deployment_control_connection_factory", "inflight_api_writes"):
        setattr(authority.state, name, getattr(state, name))
    # Share only the native prediction POST. Do not mount other platform APIs
    # or the disposable native installer on the private authority.
    route, = (r for r in predict.router.routes if r.endpoint is predict.predict)
    authority.router.routes.append(route)
    authority.add_exception_handler(EntitlementError, entitlement_exception_handler)
    authority.user_middleware.extend((
        Middleware(DeploymentDrainMiddleware),
        Middleware(EntitlementAccessMiddleware, repository=state.entitlement_repository,
                   policy=state.entitlement_policy),
        Middleware(UsageMeteringMiddleware, collector=state.usage_collector),
    ))
    dev9001_rf.install(portal, authority, owners=profile.owners, check_portal=authority.state.check_dev9001_portal)
    return portal, authority


def check_database(profile):
    """Read-only preflight before the platform lifespan starts any background jobs."""
    roles = {"auth": "nexpoly_auth", "app": "nexpoly_api", "service": "nexpoly_service"}
    for key, role in roles.items():
        with runtime_connection(key, os.environ[config.DSNS[key]]) as conn:
            conn.execute("SET TRANSACTION READ ONLY")
            row = conn.execute("""
                SELECT current_database()='nexpoly_dev' AND current_user=session_user
                       AND current_setting('server_version_num')::int/10000=16
                       AND current_setting('max_connections')::int
                           - current_setting('superuser_reserved_connections')::int
                           - current_setting('reserved_connections')::int >= %s
                       AND NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolbypassrls OR rolreplication)
                       AND pg_has_role(%s::name,'USAGE')
                       AND NOT EXISTS (SELECT FROM pg_namespace
                                       WHERE nspname IN ('openscience_m2','openscience_m3','openscience_m4')
                                         AND has_schema_privilege(oid, 'CREATE'))
                       AND NOT EXISTS (SELECT FROM pg_roles WHERE rolname=ANY(%s)
                                       AND pg_has_role(oid,'MEMBER')) AS valid,
                    ARRAY(SELECT has_schema_privilege(n,'USAGE')
                          FROM unnest(ARRAY['openscience_m2','openscience_m3','openscience_m4']) n) AS access
                FROM pg_roles WHERE rolname=current_user
            """, (sum(config.POOL_LIMITS.values()), role,
                  sorted((set(roles.values()) - {role}) | {"pg_read_all_data", "pg_write_all_data"}))).fetchone()
            if not row or not row["valid"] or row["access"] != [key == "auth"] * 3:
                raise RuntimeError(f"Unexpected development database role or capacity for {key}")
            if key == "auth":
                _check_bindings(conn, profile)


def _check_bindings(conn, profile):
    guarded = conn.execute("""
        SELECT count(*)=4 AND bool_and(relrowsecurity AND relforcerowsecurity)
               AND has_function_privilege('openscience_m2.lock_workspace(text,uuid)','EXECUTE')
               AND NOT EXISTS (
                   SELECT FROM pg_class
                    WHERE oid IN ('openscience_m2.environments'::regclass,
                                  'openscience_m2.workspace_bindings'::regclass)
                      AND (has_any_column_privilege(oid,'INSERT,UPDATE')
                           OR has_table_privilege(oid,'DELETE,TRUNCATE,TRIGGER')))
               AND (SELECT count(*)=5 FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid
                    JOIN pg_namespace n ON n.oid=c.relnamespace
                    WHERE NOT t.tgisinternal AND t.tgenabled IN ('O','A')
                      AND (n.nspname,c.relname,t.tgname,t.tgfoid) IN (
                        ('auth','sessions','openscience_logout',
                            'openscience_m2.revoke_handoffs()'::regprocedure),
                        ('openscience_m2','environments','openscience_disable_environment',
                            'openscience_m2.revoke_handoffs()'::regprocedure),
                        ('openscience_m2','workspace_bindings','openscience_rebind_or_disable',
                            'openscience_m2.revoke_handoffs()'::regprocedure),
                        ('billing','accounts','openscience_member_access',
                            'openscience_m2.membership_transition()'::regprocedure),
                        ('billing','subscriptions','openscience_paid_access',
                            'openscience_m2.membership_transition()'::regprocedure)))
               AND (SELECT count(*)=10 FROM pg_constraint WHERE contype='c' AND convalidated
                    AND (conrelid,conname) IN (
                        ('openscience_m2.environments'::regclass,'dev9001_only'),
                        ('openscience_m2.workspace_bindings'::regclass,'dev9001_binding'),
                        ('openscience_m2.workspace_bindings'::regclass,'dev9001_control_closed'),
                        ('openscience_m2.handoffs'::regclass,'dev9001_owner'),
                        ('openscience_m3.operations'::regclass,'dev9001_owner'),
                        ('openscience_m4.model_requests'::regclass,'dev9001_owner'),
                        ('openscience_m3.operations'::regclass,'dev9001_only'),
                        ('openscience_m3.operations'::regclass,'dev9001_prediction'),
                        ('openscience_m3.delegations'::regclass,'dev9001_native'),
                        ('openscience_m4.model_requests'::regclass,'dev9001_only'))) AS valid
          FROM pg_class WHERE oid IN ('openscience_m2.handoffs'::regclass,
              'openscience_m3.operations'::regclass,'openscience_m3.delegations'::regclass,
              'openscience_m4.model_requests'::regclass)
    """).fetchone()
    rows = conn.execute("""
        SELECT environment, user_id::text AS owner, workspace_user_id, enabled, is_control
          FROM openscience_m2.workspace_bindings LIMIT 22
    """).fetchall()
    if (not guarded["valid"] or len(rows) != 21
            or {r["owner"] for r in rows} != profile.owners | {profile.control}
            or any(r["environment"] != "dev-9001" or r["workspace_user_id"] != r["owner"]
                   or r["is_control"] != (r["owner"] == profile.control) or (r["is_control"] and r["enabled"]) for r in rows)):
        raise RuntimeError("Invalid authority schema, RLS or workspace bindings")


@contextmanager
def listener(path):
    """Reserve a private socket without replacing a live or stale entry."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        previous = os.umask(0o117)
        try:
            sock.bind(os.fspath(path))
        finally:
            os.umask(previous)
        bound = path.lstat()
        try:
            if not stat.S_ISSOCK(bound.st_mode) or stat.S_IMODE(bound.st_mode) != 0o660:
                raise RuntimeError("Expected a private development socket")
            sock.setblocking(False)
            yield sock
        finally:
            if path.exists() and os.path.samestat(path.lstat(), bound):
                path.unlink()


class _Server(uvicorn.Server):
    def capture_signals(self):
        return nullcontext()  # one signal handler for both listeners


async def serve(apps, sockets, stop):
    servers = [_Server(uvicorn.Config(
        app, workers=1, proxy_headers=False, forwarded_allow_ips="", lifespan="off",
        log_config=None, access_log=False, ws="none", timeout_graceful_shutdown=40,
    )) for app in apps]
    async with AsyncExitStack() as stack:
        for app in apps:
            await stack.enter_async_context(app.router.lifespan_context(app))
            if getattr(app.state, "database_preflight_errors", ()):
                raise RuntimeError("Development platform preflight failed")
        tasks = [asyncio.create_task(server.serve(sockets=[sock]))
                 for server, sock in zip(servers, sockets, strict=True)]
        signal_task = asyncio.create_task(stop.wait())
        try:
            await asyncio.wait([signal_task, *tasks], return_when=asyncio.FIRST_COMPLETED)
        finally:
            for server in servers:
                server.should_exit = True
            signal_task.cancel()
            await asyncio.gather(signal_task, *tasks, return_exceptions=True)
            # Uvicorn cancels requests after its grace period. Wait for their
            # finally blocks to release admission before closing workers/pools.
            pending = [request for server in servers for request in tuple(server.server_state.tasks)]
            for request in pending:
                if not request.cancelling():
                    request.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        for task in tasks:
            task.result()
        if not stop.is_set():
            raise RuntimeError("One of the private listeners stopped unexpectedly")


async def run(check_only=False):
    profile = config.load_profile()
    with ExitStack() as stack:
        if not check_only:
            sockets = [stack.enter_context(listener(config.ROOT / name))
                       for name in ("platform.sock", "authority.sock")]
        stack.callback(close_runtime_pools)
        apps = compose(profile)
        from app.services.predictor import PROPERTY_MODELS, get_available_properties
        if set(get_available_properties(apps[0].state.settings.model_dir_path)) != set(PROPERTY_MODELS):
            raise RuntimeError("Expected all nine portal prediction properties")
        if check_only:
            return  # offline configuration check, no pool checkout or worker startup
        await anyio.to_thread.run_sync(check_database, profile)
        limiter = anyio.to_thread.current_default_thread_limiter()
        stack.callback(setattr, limiter, "total_tokens", limiter.total_tokens)
        limiter.total_tokens = 18
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
            stack.callback(loop.remove_signal_handler, sig)
        await serve(apps, sockets, stop)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="offline settings, bindings and RF model inventory")
    asyncio.run(run(parser.parse_args().check))
