"""Session and delegation exercise for verify_runtime_db_pg16's disposable Unix cluster only."""
import asyncio
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
import hmac
import json
import os
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
from threading import Event
from time import time
from unittest.mock import patch
from uuid import uuid4

import httpx
import psycopg
from fastapi import HTTPException
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from app import dev9001_config as config
from app.auth import openscience_delegation_dev as m3, openscience_dev9001 as dev
from app.auth.context import Identity
from app.auth.dev9001_origins import HTTP_ORIGIN
from app.auth.openscience_m4_tools import PREDICT
from app.auth.service import csrf_token, hash_password
from app.postgres_pool import close_runtime_pools
import runtime_db

TOOL = "predict_polymer_properties"
TG = "Glass transition temperature"
STRUCTURE = "*OC(=O)c1ccc(CC*)cc1"


def _require(condition, message):
    if not condition:
        raise AssertionError(message)


def _targets(dsn):
    """No DSNs, hosts or credentials from environment or command-line arguments."""
    root = Path(conninfo_to_dict(dsn())["host"])
    if (not os.getuid() or root.resolve(strict=True) != root or root.name != "socket"
            or root.parent.parent != Path("/tmp") or not root.parent.name.startswith("dev9001-pg16-")
            or not (root / ".s.PGSQL.5432").is_socket()
            or any(p.stat().st_uid != os.getuid() or p.stat().st_mode & 0o077 for p in (root, root.parent))
            or any(k.startswith("PG") for k in os.environ)):
        raise RuntimeError("Expected the disposable PG16 socket")
    roles = ["offline", *("offline_" + k for k in config.DSNS)]
    local = {role: make_conninfo(host=str(root), port="5432", user=role, dbname="nexpoly_dev", connect_timeout=2)
             for role in roles}
    if any(dsn(role) != target for role, target in local.items()):
        raise RuntimeError("Unexpected verification DSN")
    return local


def _offline_provider(*, uds):
    """A deterministic worker response only. The M4 gateway and ledger are real."""
    _require(uds == "/m4provider/model.sock", "Unexpected local model socket")

    def worker(request):
        _require(request.method == "POST" and request.url.host == "local-worker", "Unexpected request")
        if request.url.path == "/tokenize":
            return httpx.Response(200, json={"input_tokens": 21})
        _require(request.url.path == "/generate", "Unexpected provider route")
        call = dict(name=PREDICT, arguments=dict(smiles="$current", properties=[TG]))
        packets = [{"text": json.dumps(call)}, {"usage": {"input_tokens": 21, "output_tokens": 8}}]
        return httpx.Response(200, text="".join(json.dumps(p) + "\n" for p in packets))

    return httpx.MockTransport(worker)


@contextmanager
def isolated_transports(local, profile, directory, *, http_dev=False):
    # Keep the real runtime factory, DSN validation, role checks and both
    # direct and pooled psycopg connections. Change only the final transport.
    settings = {key: make_conninfo(host="lab-postgres", user="offline_"+role, dbname="nexpoly_dev")
                for role, key in config.DSNS.items()}
    routes = {settings[key]: local["offline_"+role] for role, key in config.DSNS.items()}
    connect = psycopg.connect
    read = dev._operator_file

    def offline(target, **kwargs):
        if target not in routes or set(kwargs) - {
                "row_factory", "connect_timeout", "prepare_threshold", "application_name"}:
            raise AssertionError("Unexpected database connection")
        return connect(routes[target], **kwargs)

    def marker(path, mode, limit):
        if path.parent != Path("/m3generations") or path.name not in profile.owners:
            raise AssertionError("Unexpected marker")
        return read(directory / path.name, mode, limit)

    env = {**config.required_settings(http_dev=http_dev), **settings,
           config.PARENT: profile.parent, config.AGENT: profile.agent,
           "ALLOWED_ORIGINS": profile.parent, "USAGE_ENTITLEMENTS_POLICY_FILE": "/run/dev9001/policy.json"}
    close_runtime_pools()
    with patch.dict(os.environ, env), patch.object(psycopg, "connect", offline), \
            patch.object(psycopg.Connection, "connect", staticmethod(offline)), \
            patch.object(dev, "_operator_file", marker), \
            patch.object(httpx, "AsyncHTTPTransport", _offline_provider):
        try:
            yield
        finally:
            close_runtime_pools()


async def _check_cancellations(conn, app, profile, post, issue, body, raw):
    """Keep credentials, session and generation live across a fresh authority."""
    from app.auth.openscience_dev import create_runtime_authority
    from app.services.dev9001_rf import Gate
    from app.services.prediction_queue import PredictionQueue
    from starlette.middleware import Middleware

    def gate(authority):
        queue = PredictionQueue(12, 120, workers=8, split=True, early_handoff=True)
        queue.enable_dev9001_fifo()
        return Gate(queue, profile.owners, authority.state.check_dev9001_portal)

    delegate = app.state.openscience_m3
    app.state.mixed_gate = gate(app)
    headers = {"Authorization": "Bearer " + profile.gateway_key.decode()}
    for stage in ("before_exchange", "after_exchange", "during_exchange"):
        operation = await post(m3.ISSUE, {**issue, "operation_id": str(uuid4()), "call_id": stage})
        exchange = {**body, "operation_token": operation["operation_token"]}
        cancel = dict(action="cancel", operation_id=operation["operation_id"], operation_token=operation["operation_token"],
                      agent_session=issue["agent_session"], agent_origin=issue["agent_origin"])
        access = None
        if stage == "during_exchange":
            # Hold the actual exchange between its UPDATE and INSERT. A
            # concurrent close must wait for that lock and see the new token.
            consumed, resume = Event(), Event()
            consume = delegate._consume

            def pause_after_consume(connection, digest):
                consume(connection, digest)
                consumed.set()
                _require(resume.wait(10), "Cancellation failed to reach exchange")

            with patch.object(delegate, "_consume", pause_after_consume):
                pending = asyncio.create_task(post(m3.EXCHANGE, exchange, headers=headers))
                try:
                    _require(await asyncio.to_thread(consumed.wait, 5), "Missing exchange")
                    abort = asyncio.create_task(post(m3.ISSUE, cancel))
                    async with asyncio.timeout(5):
                        while not conn.execute("""
                            SELECT EXISTS(SELECT FROM pg_stat_activity WHERE usename='offline_auth'
                              AND wait_event_type='Lock' AND query LIKE '%UPDATE openscience_m3.delegations%')
                        """).fetchone()[0]:
                            await asyncio.sleep(.01)
                finally:
                    resume.set()
                access, reply = await asyncio.gather(pending, abort)
        else:
            if stage == "after_exchange":
                access = await post(m3.EXCHANGE, exchange, headers=headers)
            reply = await post(m3.ISSUE, cancel)
        _require(reply == {"state": "cancelled"}, "Durable cancellation not acknowledged")
        close_runtime_pools()
        restarted = create_runtime_authority(profile)
        restarted.state.mixed_gate = gate(restarted)
        fresh = restarted.state.openscience_m3
        try:
            fresh.cancellation_identity(m3.CancelPrediction(**cancel))
        except HTTPException as exc:
            _require(exc.status_code == 409, "Cancellation replay status")
        else:
            raise AssertionError("Cancellation replay accepted")
        try:
            if access is None:
                fresh.exchange(m3.Exchange(**exchange))
            else:
                fresh.claim(m3.token_hash(access["access_token"]), "POST", body["path"], "",
                            body["request_sha256"], "gateway", raw)
        except HTTPException as exc:
            _require(exc.status_code == 401 and "consumed" in exc.detail, "Expected retired grant")
        else:
            raise AssertionError("Cancelled authorization survived restart")

    for stage in ("finished", "no_receipt", "queued"):
        op = await post(m3.ISSUE, {**issue, "operation_id": str(uuid4()), "call_id": stage})
        exchange = {**body, "operation_token": op["operation_token"]}
        access = await post(m3.EXCHANGE, exchange, headers=headers)
        cancel = dict(action="cancel", operation_id=op["operation_id"], operation_token=op["operation_token"],
                      agent_session=issue["agent_session"], agent_origin=issue["agent_origin"])
        if stage != "queued":
            native = m3.token_hash(access["access_token"])
            delegate.claim(native, "POST", body["path"], "", body["request_sha256"], "gateway", raw)
            if stage == "finished":
                delegate.receipt(native, 200, str(uuid4()), str(uuid4()))
        close_runtime_pools()
        restarted = create_runtime_authority(profile)
        current = restarted.state.mixed_gate = gate(restarted)
        restarted.user_middleware.append(Middleware(current.wrap, assistant=True))

        async def uds(scope, receive, send):
            await restarted({**scope, "client": None, "server": None}, receive, send)

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=uds), base_url=profile.agent) as client:
            # For the live case, keep all dispatch places occupied until
            # cancellation. This path must never run a numeric prediction.
            held = []
            try:
                if stage == "queued":
                    held = [current.queue.register(str(uuid4())) for _ in range(8)]
                    pending = asyncio.create_task(client.post(body["path"], content=raw, headers={
                        **headers, "x-openscience-delegation": access["access_token"]}))
                    async with asyncio.timeout(5):
                        while not current.active:
                            await asyncio.sleep(.01)
                response = await client.post(m3.ISSUE, json=cancel,
                                             headers={"Authorization": "Bearer " + profile.router_key.decode()})
                expected = 200 if stage == "queued" else 409
                _require(response.status_code == expected, f"Unexpected cancellation status for {stage}")
                if stage == "queued":
                    _require((await asyncio.wait_for(pending, 5)).status_code == 409, "Queued POST survived cancel")
            finally:
                for slot in held:
                    current.queue.release(slot)
        receipts = dict(conn.execute("""
            SELECT audience,response_status FROM openscience_m3.delegations WHERE operation_id=%s
        """, (op["operation_id"],)).fetchall())
        _require(receipts == {"capability-gateway": 409 if stage == "queued" else None,
                              "nexpoly-native": {"finished": 200, "no_receipt": None, "queued": 409}[stage]},
                 f"Incorrect cancellation receipt for {stage}")
        _require(not current.active and not restarted.state.openscience_m3._inflight_native,
                 "Native admission did not release")


async def _exercise(conn, app, profile, users, password, directory):
    auth = app.state.auth
    portal = app.state.check_dev9001_portal
    actors, cookies, bindings = {}, {}, {}
    for uid in users:
        username, = conn.execute("SELECT username FROM auth.users WHERE user_id=%s", (uid,)).fetchone()
        session, cookie = auth.login(username, password, "offline")
        actor = actors[uid] = auth.identity(auth.resolve(cookie))
        _require(actor.user_id == uid and actor.session_id == str(session["session_id"]), "Login identity")
        cookies[uid] = {"Cookie": f"{auth.settings.cookie_name}={cookie}", "Origin": profile.parent,
                        "X-CSRF-Token": csrf_token(cookie), "X-Session-Context": actor.session_id}
        if profile.parent == HTTP_ORIGIN:
            bindings[uid] = hmac.digest(cookie.encode(), b"nexpoly/dev9001/http/session/v1", "sha256").hex()
            cookies[uid].update({"X-Forwarded-Proto": "http", "X-Forwarded-Host": HTTP_ORIGIN.removeprefix("http://"),
                                 "X-Forwarded-Port": "9001", "X-Real-IP": "192.0.2.12", "X-Forwarded-For": "192.0.2.12"})
    a, b, u, ordinary = users

    async def uds(scope, receive, send):
        await app({**scope, "client": None, "server": None}, receive, send)

    def bearer(key):
        return {"Authorization": "Bearer " + key.decode()}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=uds), base_url=profile.parent) as client:
        async def post(path, body, status=200, headers=None):
            response = await client.post(path, headers=headers or bearer(profile.router_key), json=body)
            _require(response.status_code == status, f"{path}: expected {status}, got {response.status_code}")
            return response.json()

        async def ticket(uid, status=200):
            return await post("/api/v1/openscience/workspace-ticket", {}, status, cookies[uid])

        async def redeem(uid):
            raw = await ticket(uid)
            body = dict(handoff_id=raw["handoff_id"], ticket=raw["ticket"],
                        parent_origin=profile.parent, agent_origin=profile.agent)
            path = "/internal/openscience/tickets/redeem"
            if bindings:
                _require(raw["exchange_url"] == HTTP_ORIGIN + "/assistant/_nexpoly/auth/exchange", "HTTP entry")
                await post(path, body, 403)
                await post(path, {**body, "http_session_hash": bindings[b if uid == a else a]}, 401)
                body["http_session_hash"] = bindings[uid]
            grant = await post(path, body)
            _require(grant["workspace_user_id"] == uid and grant["session_id"] == actors[uid].session_id,
                     "Ticket identity")
            await post(path, body, 401)
            return dict(agent_session=grant["agent_session"], agent_origin=profile.agent)

        validate = "/internal/openscience/sessions/validate"
        _require(not portal(actors[a]) and portal(actors[ordinary]), "Disabled pilot vs ordinary member")
        await ticket(a, 403)
        conn.execute("UPDATE openscience_m2.environments SET enabled=true WHERE environment='dev-9001'")
        conn.execute("UPDATE openscience_m2.workspace_bindings SET enabled=true WHERE user_id IN (%s,%s)", (a, b))
        _require(portal(actors[a]) and portal(actors[b]) and not portal(actors[u]), "Pilot authorization")
        _require(not portal(Identity(a, actors[b].session_id)), "Cross-user portal session")
        await ticket(u, 403)
        await ticket(ordinary, 403)
        first, second = await redeem(a), await redeem(b)
        await post(validate, first)
        generation = secrets.token_hex(32)
        marker = directory / a
        marker.write_text(generation)
        marker.chmod(0o444)

        model = "/internal/openscience/m4/model"
        origin = {**bearer(profile.model_key), "x-m4-handoff": first["agent_session"],
                  "x-m4-generation": generation}
        invocation = {**origin, "x-m4-session": "ses_offline", "x-m4-turn": "msg_offline",
                      "x-m4-turn-expires-ms": str(int(time()*1000)+60000), "x-m4-request": str(uuid4())}

        async def usage(status):
            response = await client.get(model + "/usage", headers=origin)
            _require(response.status_code == status, f"Unexpected M4 authorization {response.status_code}")
            return response.json()

        _require((await usage(200))["records"] == [], "Unexpected usage records")
        chat = dict(model=config.MODEL, messages=[dict(role="user", content=f"Predict Tg for SMILES {STRUCTURE}")],
                    tools=[dict(type="function", function=dict(name=PREDICT, parameters={"type": "object"}))])
        output = await post(model + "/v1/chat/completions", chat, headers=invocation)
        await post(model + "/v1/chat/completions", chat, 409, invocation)
        call, = output["choices"][0]["message"]["tool_calls"]
        args = json.loads(call["function"]["arguments"])
        _require(call["function"]["name"] == PREDICT and args == dict(smiles=STRUCTURE, properties=[TG]),
                 "M4 tool not bound to the supplied structure")
        summary = await usage(200)
        record, = summary["records"]
        _require(record["state"] == "actual" and record["owner_id"] == a and record["model"] == config.MODEL
                 and record["request_id"] == invocation["x-m4-request"] and summary["reserved_tokens"] == 0
                 and summary["used_tokens"] == 29, "M4 reservation and settlement")
        raw = json.dumps(args, sort_keys=True, separators=(",", ":")).encode()
        digest = sha256(raw).hexdigest()
        issue = dict(**first, operation_id=str(uuid4()), tool=TOOL, arguments_sha256=digest,
                     workspace_session=invocation["x-m4-session"], workspace_generation=generation,
                     turn_id=invocation["x-m4-turn"], turn_expires_ms=int(invocation["x-m4-turn-expires-ms"]),
                     call_id=call["id"])
        operation = await post(m3.ISSUE, issue)
        await post(m3.ISSUE, issue, 409)
        body = dict(operation_token=operation["operation_token"], tool=issue["tool"], arguments_sha256=digest,
                    request_sha256=digest, method="POST", path="/api/v1/predict")
        access = await post(m3.EXCHANGE, body, headers=bearer(profile.gateway_key))
        await post(m3.EXCHANGE, body, 401, bearer(profile.gateway_key))
        native = m3.token_hash(access["access_token"])
        delegate = app.state.openscience_m3
        args = native, "POST", body["path"], "", digest, "gateway", raw
        actor, *_ = delegate.claim(*args)
        _require(actor == Identity(a, actors[a].session_id, issue["operation_id"]), "Delegated actor")
        try:
            delegate.claim(*args)
        except HTTPException as exc:
            _require(exc.status_code == 401, "Native replay status")
        else:
            raise AssertionError("Native replay accepted")
        _require(delegate.can_deliver(native), "Native delivery")
        cancel = dict(action="cancel", operation_id=issue["operation_id"], operation_token=body["operation_token"])
        await post(m3.ISSUE, {**second, **cancel}, 403)
        # This verification has no queue. Check the real cancellation identity
        # and confirm the endpoint refuses to acknowledge an absent RF job.
        _require(delegate.cancellation_identity(m3.CancelPrediction(**first, **cancel)) == actor,
                 "Cancellation actor differs from native caller")
        await post(m3.ISSUE, {**first, **cancel}, 409)
        await _check_cancellations(conn, app, profile, post, issue, body, raw)
        marker.unlink()
        await usage(401)
        _require(not delegate.can_deliver(native), "Missing generation")
        marker.write_text(generation)
        marker.chmod(0o444)
        conn.execute("UPDATE openscience_m2.workspace_bindings SET enabled=false WHERE user_id=%s", (a,))
        _require(not portal(actors[a]) and portal(actors[b]), "Owner revocation scope")
        await ticket(a, 403)
        await post(validate, first, 401)
        await post(validate, second)
        await usage(401)
        _require(not delegate.can_deliver(native), "Native response after revocation")
        await post(m3.ISSUE, {**first, **cancel}, 401)
        conn.execute("UPDATE openscience_m2.workspace_bindings SET enabled=true WHERE user_id=%s", (a,))
        await post(validate, first, 401)
        new = await redeem(a)
        conn.execute("UPDATE billing.accounts SET override_tier='free' WHERE owner_user_id=%s", (a,))
        _require(not portal(actors[a]), "Membership revocation")
        await post(validate, new, 401)
        auth.logout(actors[b].session_id)
        _require(not portal(actors[b]), "Logged-out portal session")
        await post(validate, second, 401)
        await ticket(b, 401)


def verify_sessions(dsn, users, profile, *, http_dev=False):
    local = _targets(dsn)
    profile = replace(profile, router_key=secrets.token_urlsafe(32).encode(),
                      gateway_key=secrets.token_urlsafe(32).encode(), model_key=secrets.token_urlsafe(32).encode(),
                      parent=HTTP_ORIGIN if http_dev else "https://portal.offline.example.org:9001",
                      agent=HTTP_ORIGIN if http_dev else "https://assistant.offline.example.org:9001")
    pilot = [users[0], users[1], profile.control]
    ordinary, password = str(uuid4()), secrets.token_urlsafe(32)
    test_users = [*pilot, ordinary]
    with psycopg.connect(local["offline"], autocommit=True) as conn, TemporaryDirectory() as directory:
        valid = conn.execute("""
            SELECT current_user='offline' AND current_database()='nexpoly_dev' AND inet_server_addr() IS NULL
               AND current_setting('listen_addresses')='' AND current_setting('unix_socket_directories')='/pgsocket'
               AND current_setting('data_directory')='/tmp/pg' AND current_setting('server_version_num')::int/10000=16
               AND NOT EXISTS(SELECT FROM auth.sessions)
               AND NOT EXISTS(SELECT FROM openscience_m3.operations)
               AND NOT EXISTS(SELECT FROM openscience_m4.model_requests)
               AND (SELECT count(*)=3 FROM auth.users u JOIN billing.accounts b ON b.owner_user_id=u.user_id
                    WHERE u.user_id=ANY(%s::uuid[]) AND u.password_hash='!' AND b.override_tier IS NULL)
        """, (pilot,)).fetchone()
        _require(valid == (True,), "Expected the freshly migrated offline session fixture")
        runtime_db.verify_closed(conn, profile.owners, profile.control)
        try:
            with conn.transaction():
                conn.execute("""INSERT INTO auth.users(user_id,username,password_hash,must_change_password)
                                VALUES (%s,'offlineordinary','!',false)""", (ordinary,))
                conn.execute("UPDATE auth.users SET password_hash=%s WHERE user_id=ANY(%s::uuid[])",
                             (hash_password(password), test_users))
                conn.execute("UPDATE billing.accounts SET override_tier='member' WHERE owner_user_id=ANY(%s::uuid[])",
                             (test_users,))
            with isolated_transports(local, profile, Path(directory), http_dev=http_dev):
                from app.auth.openscience_dev import create_runtime_authority
                app = create_runtime_authority(profile)
                asyncio.run(_exercise(conn, app, profile, test_users, password, Path(directory)))
        finally:
            with conn.transaction():
                conn.execute("UPDATE openscience_m2.environments SET enabled=false WHERE enabled")
                conn.execute("UPDATE openscience_m2.workspace_bindings SET enabled=false WHERE enabled")
                conn.execute("""DELETE FROM openscience_m3.delegations WHERE operation_id IN
                                (SELECT operation_id FROM openscience_m3.operations WHERE owner_id=%s)""", (pilot[0],))
                conn.execute("DELETE FROM openscience_m3.operations WHERE owner_id=%s", (pilot[0],))
                conn.execute("DELETE FROM openscience_m4.model_requests WHERE owner_id=%s", (pilot[0],))
                conn.execute("DELETE FROM auth.sessions WHERE user_id=ANY(%s::uuid[])", (test_users,))
                conn.execute("DELETE FROM billing.accounts WHERE owner_user_id=%s", (ordinary,))
                conn.execute("DELETE FROM auth.users WHERE user_id=%s", (ordinary,))
                conn.execute("UPDATE auth.users SET password_hash='!' WHERE user_id=ANY(%s::uuid[])", (pilot,))
                conn.execute("UPDATE billing.accounts SET override_tier=NULL WHERE owner_user_id=ANY(%s::uuid[])",
                             (pilot,))
            _require(conn.execute("""
                SELECT NOT EXISTS(SELECT FROM auth.sessions)
                   AND NOT EXISTS(SELECT FROM auth.users WHERE user_id=%s)
                   AND NOT EXISTS(SELECT FROM openscience_m2.handoffs)
                   AND NOT EXISTS(SELECT FROM openscience_m3.delegations)
                   AND NOT EXISTS(SELECT FROM openscience_m3.operations)
                   AND NOT EXISTS(SELECT FROM openscience_m4.model_requests)
            """, (ordinary,)).fetchone() == (True,), "Offline session cleanup")
