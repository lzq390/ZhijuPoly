"""CI only: validate two Uvicorn listeners against a new, disposable PG16 database.

No application URL or arbitrary database target is accepted. The CI script has
already built the dedicated dev-m1 template and owns its lifetime.
"""
from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
import os
from pathlib import Path
import secrets
import sys
import tempfile
from uuid import uuid4

from fastapi import FastAPI
import httpx
import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo
import uvicorn

from app.auth.dev9001_origins import HTTP_COOKIE, HTTP_ORIGIN, HTTP_SWITCH
from app.auth.middleware import AuthenticationMiddleware
from app.auth.openscience_dev9001 import authority_settings
from app.auth.router import router
from app.auth.service import AuthService, hash_password
from app.services.entitlement_repository import EntitlementRepository

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ops/openscience-per-user-dev/dev9001"))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ops/openscience-per-user-dev"))
from authority_db import export_members, install
from dev9001_registry import enrollment, plan
from verify_dev9001_extensions import rehearsal

HTTP_DEV = os.getenv("DEV9001_CHAIN_HTTP") == "1"
PARENT = HTTP_ORIGIN if HTTP_DEV else "https://app.dev.test:9001"
AGENT = HTTP_ORIGIN if HTTP_DEV else "https://agent.dev.test:9001"
DATABASE = "nexpoly_dev9001_test"
TICKET = "/api/v1/openscience/workspace-ticket"
REDEEM = "/internal/openscience/tickets/redeem"
VALIDATE = "/internal/openscience/sessions/validate"


def prepare():
    if not __debug__ or os.environ.get("DEV9001_DISPOSABLE_CI") != "1":
        raise RuntimeError("Requires the disposable authority CI harness with assertions enabled")
    source = os.environ.pop("OPENSCIENCE_M2_ADMIN_DSN")
    options = conninfo_to_dict(source)
    if (set(options) != {"dbname", "host", "user", "password"} or options["host"] != "/m2pg"
            or options["user"] != "m2_admin" or options["dbname"] != "nexpoly_m2_dev"):
        raise ValueError("Unexpected template database")
    for name, role in (("APP_POSTGRES_DSN", "api"), ("AUTH_POSTGRES_DSN", "auth"),
                       ("APP_SERVICE_POSTGRES_DSN", "service")):
        dsn = conninfo_to_dict(os.environ[name])
        if (set(dsn) != set(options) or dsn["host"] != "/m2pg" or dsn["dbname"] != "nexpoly_m2_dev"
                or dsn["user"] != "m2_" + role):
            raise ValueError("Expected scoped test credentials")
        os.environ[name] = make_conninfo(os.environ[name], dbname=DATABASE)
    for suffix in ("A", "B"):
        os.environ.pop(f"OPENSCIENCE_M2_PASSWORD_{suffix}_FILE", None)
    with psycopg.connect(source, dbname="postgres", autocommit=True) as conn:
        # Never reuse a database, even from an earlier failed run.
        conn.execute("CREATE DATABASE nexpoly_dev9001_test TEMPLATE nexpoly_m2_dev")
    os.environ.update(OPENSCIENCE_M2_ENVIRONMENT="dev-9001", GPU_BROKER_ENVIRONMENT="dev",
                      ALLOWED_ORIGINS=PARENT, AUTH_COOKIE_SECURE="true", AUTH_COOKIE_NAME="nexpoly_dev_9001",
                      OPENSCIENCE_DEV9001_PARENT_ORIGIN=PARENT, OPENSCIENCE_DEV9001_AGENT_ORIGIN=AGENT)
    if HTTP_DEV:
        os.environ.update({HTTP_SWITCH: "1", "AUTH_COOKIE_SECURE": "false", "AUTH_COOKIE_NAME": HTTP_COOKIE})
    return make_conninfo(source, dbname=DATABASE)


def accounts(conn):
    # Remove the legacy fixture extension only from this newly created clone,
    # retaining the complete 0026 platform schema and pre-existing non-pilot users.
    assert conn.execute("SELECT current_database()").fetchone() == (DATABASE,)
    conn.execute("DROP SCHEMA IF EXISTS openscience_m3 CASCADE")
    conn.execute("DROP SCHEMA openscience_m2 CASCADE")
    users = [(uuid4(), f"ci-user-{n}", secrets.token_urlsafe(20)) for n in range(22)]
    with conn.transaction():
        for uid, name, password in users:
            conn.execute("INSERT INTO auth.users(user_id, username, password_hash, must_change_password) "
                         "VALUES (%s, %s, %s, false)", (uid, name, hash_password(password)))
            conn.execute("UPDATE billing.accounts SET override_tier='member' WHERE owner_user_id=%s", (uid,))
    return users


def account_state(conn):
    return conn.execute("""
        SELECT u.user_id, u.username, u.password_hash, a.override_tier, a.legacy_member
          FROM auth.users u LEFT JOIN billing.accounts a ON a.owner_user_id=u.user_id ORDER BY u.user_id
    """).fetchall()


def portal_app():
    # Same authentication routes, tier resolver and session middleware as the
    # business app, without booting scientific workers or external callbacks.
    settings, _, _ = authority_settings()
    portal = FastAPI()
    portal.state.auth = AuthService(settings)
    portal.state.entitlement_repository = EntitlementRepository(settings.application_dsn)
    portal.include_router(router)
    portal.add_middleware(AuthenticationMiddleware, auth_service=portal.state.auth)
    return portal


class EdgeTransport(httpx.AsyncHTTPTransport):
    """Terminate the test HTTPS request as the dedicated Nginx location would."""

    async def handle_async_request(self, request):
        assert request.url.scheme == "https" and str(request.url).startswith(PARENT + "/")
        host = request.url.netloc.decode()
        headers = request.headers.copy()
        headers.update({"X-Forwarded-Proto": "https", "X-Forwarded-Host": host, "X-Forwarded-Port": "9001",
                        "X-Real-IP": "192.0.2.12", "X-Forwarded-For": "192.0.2.12"})
        return await super().handle_async_request(httpx.Request(
            request.method, request.url.copy_with(scheme="http"), headers=headers,
            stream=request.stream, extensions=request.extensions))


async def listen(stack, app, name):
    # Private directory per listener. No TCP fallback, including during restart.
    directory = stack.enter_context(tempfile.TemporaryDirectory(dir="/tmp"))
    path = str(Path(directory) / (name + ".sock"))
    config = uvicorn.Config(app, uds=path, proxy_headers=False, lifespan="off",
                            http="h11", access_log=False, log_level="error")
    config.load()
    server = uvicorn.Server(config)
    server.lifespan = config.lifespan_class(config)
    await server.startup()
    stack.push_async_callback(server.shutdown)
    return path


async def exercise(conn, users):
    from app.auth.openscience_dev import create_app

    authority = create_app()
    assert {route.path for route in authority.routes} == {TICKET, REDEEM, VALIDATE}
    service_key = Path(os.environ["OPENSCIENCE_M2_ROUTER_TOKEN_FILE"]).read_text().strip()
    owners = [user[0] for user in users[:21]]
    before = account_state(conn)
    install(conn, owners)
    members = export_members(conn, owners)
    manifest = plan(members, str(uuid4()), 32768, 36864)
    rows = enrollment(manifest, members)
    assert list(rows) == list("abcdefghijklmnopqrstu")
    assert [r["user_id"] for r in rows.values()] == list(map(str, owners))
    rehearsal(conn, owners)
    install(conn, owners)
    assert before == account_state(conn)
    assert conn.execute("SELECT enabled FROM openscience_m2.environments").fetchall() == [(False,)]
    assert conn.execute("SELECT count(*) FROM openscience_m2.workspace_bindings WHERE enabled").fetchone() == (0,)
    async with AsyncExitStack() as stack:
        platform = await listen(stack, portal_app(), "platform")
        tickets_path = await listen(stack, authority, "authority")

        async def login(user):
            uid, name, password = user
            client = await stack.enter_async_context(httpx.AsyncClient(
                transport=EdgeTransport(uds=platform), base_url=PARENT, timeout=20))
            response = await client.post("/api/v1/auth/login", json={"username": name, "password": password},
                                         headers={"Origin": PARENT})
            assert response.status_code == 200
            cookie, = client.cookies.jar
            assert cookie.name == "nexpoly_dev_9001" and cookie.secure and not cookie.domain_specified
            assert cookie.has_nonstandard_attr("HttpOnly") and cookie.get_nonstandard_attr("SameSite") == "lax"
            state = response.json()
            assert state["user"]["id"] == str(uid) and state["capabilities"]["openscience.use"]
            client.headers.update({"Origin": PARENT, "X-CSRF-Token": state["csrf_token"],
                                   "X-Session-Context": state["session_id"]})
            return client, state["capabilities"]["openscience.private"]

        async def sign(client):
            async with httpx.AsyncClient(transport=EdgeTransport(uds=tickets_path), base_url=PARENT,
                                         cookies=client.cookies, headers=client.headers, timeout=20) as tickets:
                return await tickets.post(TICKET)

        probe, hint = await login(users[-1])
        assert not hint and (await sign(probe)).status_code == 403
        conn.execute("UPDATE openscience_m2.workspace_bindings SET enabled=true WHERE user_id=ANY(%s)", (owners[:20],))
        conn.execute("UPDATE openscience_m2.environments SET enabled=true")
        install(conn, owners)
        try:
            export_members(conn, owners)
        except ValueError as exc:
            assert "disabled" in str(exc)
        else:
            raise AssertionError("An active roster must never be exported")
        assert (await sign(probe)).status_code == 403
        control, hint = await login(users[20])
        assert not hint and (await sign(control)).status_code == 403
        async def router():
            return await stack.enter_async_context(httpx.AsyncClient(
                transport=httpx.AsyncHTTPTransport(uds=tickets_path), timeout=20,
                base_url="http://127.0.0.1", headers={"Authorization": "Bearer " + service_key}))

        internal = await router()

        async def check(user):
            client, hint = await login(user)
            assert hint
            signed = await sign(client)
            assert signed.status_code == 200, signed.status_code
            data = signed.json()
            assert data["exchange_url"] == AGENT + "/_nexpoly/auth/exchange"
            request = dict(ticket=data["ticket"], handoff_id=data["handoff_id"], parent_origin=PARENT,
                           agent_origin=AGENT)
            response = await internal.post(REDEEM, json=request)
            assert response.status_code == 200
            assert (await internal.post(REDEEM, json=request)).status_code == 401
            grant = response.json()
            assert grant["user_id"] == grant["workspace_user_id"] == str(user[0])
            assert grant["environment"] == "dev-9001"
            return client, {"agent_origin": AGENT, "agent_session": grant["agent_session"]}

        sessions = await asyncio.gather(*(check(user) for user in users[:20]))

        async def statuses():
            results = await asyncio.gather(*(internal.post(VALIDATE, json=body) for _, body in sessions))
            return [r.status_code for r in results]

        assert await statuses() == [200] * 20
        client, _ = sessions[0]
        new_password = secrets.token_urlsafe(20)
        assert (await client.post("/api/v1/auth/password", json={
            "current_password": users[0][2], "new_password": new_password})).status_code == 204
        assert await statuses() == [401] + [200] * 19
        # A disabled binding, a lapsed membership and logout each revoke only
        # their own session, including after the first two rights are restored.
        unconsumed = (await sign(sessions[1][0])).json()
        conn.execute("UPDATE openscience_m2.workspace_bindings SET enabled=false WHERE user_id=%s", (owners[1],))
        assert (await sign(sessions[1][0])).status_code == 403
        conn.execute("UPDATE openscience_m2.workspace_bindings SET enabled=true WHERE user_id=%s", (owners[1],))
        assert (await internal.post(REDEEM, json={
            "ticket": unconsumed["ticket"], "handoff_id": unconsumed["handoff_id"],
            "parent_origin": PARENT, "agent_origin": AGENT})).status_code == 401
        conn.execute("UPDATE billing.accounts SET override_tier='free' WHERE owner_user_id=%s", (owners[2],))
        assert (await sign(sessions[2][0])).status_code == 403
        conn.execute("UPDATE billing.accounts SET override_tier='member' WHERE owner_user_id=%s", (owners[2],))
        assert (await sessions[3][0].post("/api/v1/auth/logout")).status_code == 204
        assert await statuses() == [401] * 4 + [200] * 16
        after = account_state(conn)
        install(conn, owners)
        assert after == account_state(conn) and before != after
        # Recreate both services after a legitimate password change. No seed is consulted.
        platform = await listen(stack, portal_app(), "platform")
        tickets_path = await listen(stack, create_app(), "authority")
        internal = await router()
        assert await statuses() == [401] * 4 + [200] * 16
        updated, hint = await login((*users[0][:2], new_password))
        assert hint and (await sign(updated)).status_code == 200
        conn.execute("UPDATE openscience_m2.environments SET enabled=false")
        assert (await sign(updated)).status_code == 403
        assert not (await updated.get("/api/v1/auth/session")).json()["capabilities"]["openscience.private"]
        conn.execute("UPDATE openscience_m2.environments SET enabled=true")
        assert await statuses() == [401] * 20
        conn.execute("UPDATE openscience_m2.environments SET enabled=false")
    print("dev9001: Unix sockets, 20 platform logins, secure cookies, tickets, exchanges and replay denials passed; "
          "unlisted and disabled U denied; password, binding, membership, logout, restart and closure passed")


if __name__ == "__main__":
    with psycopg.connect(prepare(), autocommit=True) as admin:
        asyncio.run(exercise(admin, accounts(admin)))
