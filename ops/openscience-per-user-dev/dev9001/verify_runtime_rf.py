"""Exercise both real ASGI lifespans and RF workers in a disposable PG16 cluster.

Invoked by CI in a fresh interpreter. The two HTTP clients use private Unix
sockets. No browser test headers, synthetic RF values, live DSNs or GPU.
"""
import asyncio
from contextlib import AsyncExitStack, ExitStack
from hashlib import sha256
import json
import os
from pathlib import Path
import runpy
import secrets
import socket
from tempfile import TemporaryDirectory
from time import time
from uuid import uuid4

import httpx
import psycopg

from app import dev9001_config as config, dev9001_runtime as api

BASE = Path(__file__).resolve().parents[3]
PREDICT = "/api/v1/predict"
QUERY = "/api/v1/query/smiles"
# Keep the real UDS transport when the session fixture blocks provider traffic.
UnixTransport = httpx.AsyncHTTPTransport


class Edge(UnixTransport):
    async def handle_async_request(self, request):
        headers = request.headers.copy()
        headers.update({"X-Forwarded-Proto": "https", "X-Forwarded-Host": request.url.netloc.decode(),
                        "X-Forwarded-Port": "9001", "X-Real-IP": "192.0.2.12", "X-Forwarded-For": "192.0.2.12"})
        return await super().handle_async_request(httpx.Request(
            request.method, request.url.copy_with(scheme="http"), headers=headers,
            stream=request.stream, extensions=request.extensions))


async def post(client, path, status=200, **kwargs):
    response = await client.post(path, **kwargs)
    if response.status_code != status:
        raise AssertionError(f"{path}: expected {status}, got {response.status_code}")
    return response.json()


async def check_lab_denied(*portals):
    """A shared Lab login must not grant portal users access to operations data."""
    from app.postgres_pool import _get_pool

    pool = _get_pool("lab", os.environ[config.DSNS["lab"]])
    before = pool.get_stats()["requests_num"]
    for portal in portals:
        for method, path in (
            ("GET", "test-projects"),
            ("GET", "sample-measurements"),
            ("GET", "sample-measurements/count"),
            ("GET", "sample-measurements/stats/by-project"),
            ("GET", "sample-measurements/stats/summary"),
            ("POST", "sample-measurements"),
        ):
            response = await portal.request(method, "/api/v1/lab-data/" + path)
            if response.status_code != 403 or response.json().get("code") != "operation_forbidden":
                raise AssertionError(f"Expected an operations-only response for {method} {path}")
    if pool.get_stats()["requests_num"] != before:
        raise AssertionError("Denied Lab requests used the dedicated connection pool")


async def requests(conn, profile, root, password, paths):
    from app.auth import openscience_delegation_dev as m3
    from app.services.predictor import PROPERTY_MODELS
    from verify_runtime_sessions import STRUCTURE, TG, TOOL, _require

    async with AsyncExitStack() as clients:
        async def client(path, internal=False):
            return await clients.enter_async_context(httpx.AsyncClient(
                transport=(UnixTransport if internal else Edge)(uds=str(path)), timeout=30,
                base_url="http://private" if internal else profile.parent))

        async def login(index):
            portal = await client(paths[0])
            state = await post(portal, "/api/v1/auth/login", headers={"Origin": profile.parent},
                               json=dict(username="offline"+str(index), password=password))
            portal.headers.update({"Origin": profile.parent, "X-CSRF-Token": state["csrf_token"],
                                   "X-Session-Context": state["session_id"]})
            _require(state["capabilities"]["openscience.private"] is (index != 20), "Unexpected login hint")
            return portal, state["user"]["id"]

        (a, uid), (b, other), (u, _) = await asyncio.gather(login(0), login(1), login(20))
        await check_lab_denied(a, u)
        tickets = await client(paths[1])
        tickets.cookies = a.cookies
        tickets.headers.update(a.headers)
        ticket = await post(tickets, "/api/v1/openscience/workspace-ticket", json={})
        inner = await client(paths[1], internal=True)

        def bearer(key):
            return {"Authorization": "Bearer " + key.decode()}

        red = await post(inner, "/internal/openscience/tickets/redeem", headers=bearer(profile.router_key),
                         json=dict(handoff_id=ticket["handoff_id"], ticket=ticket["ticket"],
                                   parent_origin=profile.parent, agent_origin=profile.agent))
        generation = secrets.token_hex(32)
        (root / uid).write_text(generation)
        (root / uid).chmod(0o444)
        raw = json.dumps(dict(smiles=STRUCTURE, properties=[TG]), sort_keys=True, separators=(",", ":")).encode()
        digest = sha256(raw).hexdigest()
        issue = dict(agent_origin=profile.agent, agent_session=red["agent_session"], operation_id=str(uuid4()),
                     tool=TOOL, arguments_sha256=digest, workspace_session="ses_offline",
                     workspace_generation=generation, turn_id="msg_offline",
                     turn_expires_ms=int(time()*1000)+60000, call_id="call_offline")
        op = await post(inner, m3.ISSUE, headers=bearer(profile.router_key), json=issue)
        exchange = dict(operation_token=op["operation_token"], tool=TOOL, arguments_sha256=digest,
                        request_sha256=digest, method="POST", path=PREDICT)
        grant = await post(inner, m3.EXCHANGE, headers=bearer(profile.gateway_key), json=exchange)
        native = {**bearer(profile.gateway_key), "X-OpenScience-Delegation": grant["access_token"],
                  "Content-Type": "application/json"}

        def predict(portal, status=200, *, retry=None):
            return post(portal, PREDICT, status, json=dict(smiles=STRUCTURE, properties=list(PROPERTY_MODELS)),
                        headers={"X-Prediction-Request-Id": str(uuid4()), "Idempotency-Key": retry or str(uuid4())})

        def query(portal, mode, status):
            return post(portal, QUERY, status, headers={"Idempotency-Key": str(uuid4())},
                        json=dict(smiles=STRUCTURE, match_mode=mode, property_name=TG))

        key = str(uuid4())
        nine, tool = await asyncio.gather(predict(b, retry=key), post(inner, PREDICT, headers=native, content=raw))
        _require(len(nine["predictions"]) == 9 and set(nine["predictions"]) == set(PROPERTY_MODELS)
                 and tool["predictions"] == {TG: nine["predictions"][TG]}, "RF mismatch")
        _require((await predict(b, retry=key))["predictions"] == nine["predictions"], "Portal retry mismatch")
        await post(inner, PREDICT, 401, headers=native, content=raw)
        operation, = conn.execute("""
            SELECT operation_id FROM usage_entitlements.operations WHERE owner_user_id=%s AND module='predict'
        """, (other,)).fetchone()
        saved = f"/api/v1/usage/operations/{operation}"
        _require((await b.get(saved + "/result")).status_code == 200, "Missing own result")
        _require((await a.get(saved + "/result")).status_code == 404, "Cross-user result recovery")
        await predict(u, 403)
        await query(u, "similarity", 403)
        conn.execute("UPDATE openscience_m2.workspace_bindings SET enabled=false WHERE user_id=%s", (other,))
        _require((await b.get(saved)).status_code == 200, "Missing revoked owner's receipt")
        _require((await b.get(saved + "/result")).status_code == 403, "Recovered a revoked RF result")
        await predict(b, 403, retry=key)
        await query(b, "property", 403)
        await predict(a)
        result = await query(a, "property", 200)
        _require(result["predicted_property_value"] == nine["predictions"][TG], "Property query mismatch")
        charges = conn.execute("""
            SELECT module,state,qualified,count(*) FROM usage_entitlements.operations
             WHERE module IN ('predict','query') GROUP BY module,state,qualified ORDER BY module
        """).fetchall()
        events = conn.execute("""
            SELECT count(*),count(DISTINCT operation_id) FROM usage_entitlements.operation_events
             WHERE action='settle'
        """).fetchone()
        _require(charges == [("predict", "succeeded", True, 3), ("query", "succeeded", True, 1)]
                 and events == (4, 4), "Unexpected native charges or duplicate settlements")


async def exercise(conn, profile, root, password):
    from app.services import prediction_workers
    from verify_runtime_sessions import _require

    api.check_database(profile)
    apps = api.compose(profile)
    stop = asyncio.Event()
    with ExitStack() as stack:
        paths = [root / name for name in ("platform.sock", "authority.sock")]
        sockets = [stack.enter_context(api.listener(path)) for path in paths]
        task = asyncio.create_task(api.serve(apps, sockets, stop))
        try:
            async with asyncio.timeout(140):
                while not all(s.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN) for s in sockets):
                    if task.done():
                        task.result()
                        raise AssertionError("Server stopped before serving both sockets")
                    await asyncio.sleep(0.05)
                gate = apps[0].state.mixed_gate
                _require(gate is apps[1].state.mixed_gate and prediction_workers.workers.count == 8, "RF pool")
                await requests(conn, profile, root, password, paths)
                async with asyncio.timeout(5):
                    while gate.active:
                        await asyncio.sleep(0.05)
        finally:
            stop.set()
            await asyncio.wait_for(task, timeout=45)
    _require(not any(path.exists() for path in paths) and prediction_workers.workers is None, "API cleanup")


def main():
    # No inherited app, cloud or database settings. Queue sizing precedes
    # imports of all platform routes. Worker spawn inherits only this profile.
    keep = {"PATH", "HOME", "LANG", "PYTHONPATH", "PYTHONDONTWRITEBYTECODE"}
    for key in set(os.environ) - keep:
        del os.environ[key]
    os.environ.update(config.REQUIRED, OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1", MKL_NUM_THREADS="1",
                      DOCKER_HOST="unix:///var/run/docker.sock")
    from verify_runtime_db_pg16 import _cluster, _standard_database, runtime_db
    from verify_runtime_sessions import _targets, isolated_transports
    from app.auth.service import hash_password
    from app.services.postgres_database_browser import get_database_analytics_postgres
    from app.services.analytics_snapshot_store import save_analytics_snapshot
    from task_usage import entitlements

    with _cluster() as dsn, TemporaryDirectory(dir="/tmp") as work:
        local = _targets(dsn)
        users = [str(uuid4()) for _ in range(21)]
        _standard_database(dsn, users)
        seeds = runpy.run_path(str(BASE / "backend/tests/conftest.py"))
        with psycopg.connect(local["offline"], row_factory=psycopg.rows.dict_row) as setup:
            for func in ("_seed_governance", "_seed_core_polymers", "_seed_property_filter_records",
                         "rebuild_property_filter_catalog", "_seed_pi_candidates", "_seed_dft"):
                seeds[func](setup)
            save_analytics_snapshot(setup, get_database_analytics_postgres(setup))
        profile = config.RuntimeProfile(frozenset(users[:20]), *(secrets.token_urlsafe(32).encode() for _ in range(3)),
                                        "https://portal.dev.example.org:9001", "https://agent.dev.example.org:9001",
                                        users[20])
        root = Path(work)
        seeds["write_sample_csv"](root / "filter.csv")
        os.environ["PROPERTY_FILTER_CSV_PATH"] = str(root / "filter.csv")
        policy = json.loads((BASE / "config/examples/entitlements-example-v1.json").read_text())
        policy.update(example=False, version=entitlements.dev9001_policy_version(
            owners=profile.owners, control=profile.control))
        (root / "policy.json").write_text(json.dumps(policy))
        with psycopg.connect(local["offline"], autocommit=True) as conn:
            runtime_db.install(conn, profile.owners, profile.control)
            password = secrets.token_urlsafe(20)
            test_users = [*users[:2], profile.control]
            conn.execute("UPDATE auth.users SET password_hash=%s WHERE user_id=ANY(%s::uuid[])",
                         (hash_password(password), test_users))
            conn.execute("UPDATE billing.accounts SET override_tier='member' WHERE owner_user_id=ANY(%s::uuid[])",
                         (test_users,))
            conn.execute("UPDATE openscience_m2.environments SET enabled=true")
            conn.execute("UPDATE openscience_m2.workspace_bindings SET enabled=true WHERE user_id IN (%s,%s)",
                         tuple(users[:2]))
            with isolated_transports(local, profile, root):
                os.environ["USAGE_ENTITLEMENTS_POLICY_FILE"] = str(root / "policy.json")
                entitlements.install_policy(conn, policy)
                asyncio.run(exercise(conn, profile, root, password))
    print("Offline native lifespans, RF x8, nine properties, Tg, query, replay, revocation and settlements passed")


if __name__ == "__main__":
    main()
