"""Exercise both real ASGI lifespans and RF workers in a disposable PG16 cluster.

Invoked by CI in a fresh interpreter. Use --http-dev for the fixed-IP profile.
The two HTTP clients use private Unix
sockets. No browser test headers, synthetic RF values, live DSNs or GPU.
"""
import argparse
import asyncio
from contextlib import AsyncExitStack, ExitStack
from hashlib import sha256
import hmac
import json
import math
import os
from pathlib import Path
import runpy
import secrets
import socket
from tempfile import TemporaryDirectory
from time import monotonic, time
from uuid import uuid4

import httpx
import psycopg

from app import dev9001_config as config, dev9001_runtime as api
from app.auth.dev9001_origins import HTTP_COOKIE, HTTP_ORIGIN

BASE = Path(__file__).resolve().parents[3]
PREDICT = "/api/v1/predict"
QUERY = "/api/v1/query/smiles"
# Keep the real UDS transport when the session fixture blocks provider traffic.
UnixTransport = httpx.AsyncHTTPTransport


class Edge(UnixTransport):
    async def handle_async_request(self, request):
        headers = request.headers.copy()
        headers.update({"X-Forwarded-Proto": request.url.scheme, "X-Forwarded-Host": request.url.netloc.decode(),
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


async def requests(conn, profile, root, password, paths, gate, twenty):
    from app.auth import openscience_delegation_dev as m3
    from app.services.predictor import PROPERTY_MODELS
    from verify_runtime_sessions import STRUCTURE, TG, TOOL, _require

    http_dev = profile.parent == HTTP_ORIGIN
    async with AsyncExitStack() as clients:
        async def client(path, internal=False):
            return await clients.enter_async_context(httpx.AsyncClient(
                transport=(UnixTransport if internal else Edge)(uds=str(path)), timeout=30,
                base_url="http://private" if internal else profile.parent))

        async def login(index):
            portal = await client(paths[0])
            state = await post(portal, "/api/v1/auth/login", headers={"Origin": profile.parent},
                               json=dict(username="offline"+str(index), password=password))
            cookie, = portal.cookies.jar
            _require(cookie.name == (HTTP_COOKIE if http_dev else "nexpoly_dev_9001")
                     and cookie.secure is not http_dev and cookie.path == "/" and not cookie.domain_specified
                     and cookie.has_nonstandard_attr("HttpOnly"), "Unexpected platform cookie profile")
            session = await portal.get("/api/v1/auth/session")
            _require(session.status_code == 200 and session.json()["session_id"] == state["session_id"],
                     "Missing same-origin session")
            portal.headers.update({"Origin": profile.parent, "X-CSRF-Token": state["csrf_token"],
                                   "X-Session-Context": state["session_id"]})
            _require(state["capabilities"]["openscience.private"] is (index != 20), "Unexpected login hint")
            return portal, state["user"]["id"]

        inner = await client(paths[1], internal=True)

        def bearer(key):
            return {"Authorization": "Bearer " + key.decode()}

        async def handoff(portal, uid, other):
            tickets = await client(paths[1])
            tickets.cookies = portal.cookies
            tickets.headers.update(portal.headers)
            if uid == profile.control:
                await post(tickets, "/api/v1/openscience/workspace-ticket", 403, json={})
                return
            ticket = await post(tickets, "/api/v1/openscience/workspace-ticket", json={})
            prefix = "/assistant" if http_dev else ""
            _require(ticket["exchange_url"] == profile.agent + prefix + "/_nexpoly/auth/exchange",
                     "Unexpected ticket exchange address")

            async def redeem(body, status=200):
                return await post(inner, "/internal/openscience/tickets/redeem", status,
                                  headers=bearer(profile.router_key), json=body)

            body = dict(handoff_id=ticket["handoff_id"], ticket=ticket["ticket"],
                        parent_origin=profile.parent, agent_origin=profile.agent)
            if http_dev:
                def session_hash(portal):
                    return hmac.digest(portal.cookies[HTTP_COOKIE].encode(), b"nexpoly/dev9001/http/session/v1",
                                       "sha256").hex()

                # Neither an absent cookie nor the other logged-in owner can
                # consume this ticket. Only the current session may redeem it once.
                await redeem(body, 403)
                await redeem({**body, "http_session_hash": session_hash(other)}, 401)
                body["http_session_hash"] = session_hash(portal)
            else:
                await redeem({**body, "http_session_hash": "a" * 64}, 403)
            red = await redeem(body)
            _require(red["user_id"] == uid and red["session_id"] == portal.headers["X-Session-Context"],
                     "Workspace grant identity mismatch")
            await redeem(body, 401)
            generation = secrets.token_hex(32)
            (root / uid).write_text(generation)
            (root / uid).chmod(0o444)
            return red, generation

        async def delegate(red, generation, smiles):
            raw = json.dumps(dict(smiles=smiles, properties=[TG]), sort_keys=True, separators=(",", ":")).encode()
            digest = sha256(raw).hexdigest()
            issue = dict(agent_origin=profile.agent, agent_session=red["agent_session"], operation_id=str(uuid4()),
                         tool=TOOL, arguments_sha256=digest, workspace_session="ses_" + str(uuid4()),
                         workspace_generation=generation, turn_id="msg_" + str(uuid4()),
                         turn_expires_ms=int(time()*1000)+60000, call_id="call_" + str(uuid4()))
            op = await post(inner, m3.ISSUE, headers=bearer(profile.router_key), json=issue)
            exchange = dict(operation_token=op["operation_token"], tool=TOOL, arguments_sha256=digest,
                            request_sha256=digest, method="POST", path=PREDICT)
            grant = await post(inner, m3.EXCHANGE, headers=bearer(profile.gateway_key), json=exchange)
            native = {**bearer(profile.gateway_key), "X-OpenScience-Delegation": grant["access_token"],
                      "Content-Type": "application/json"}
            return native, raw

        if twenty:
            since = monotonic()
            members = await asyncio.gather(*(login(i) for i in range(21)))
            elapsed = (monotonic() - since) * 1000
            return await mixed(conn, profile, gate, inner, members, handoff, delegate, elapsed)

        (a, uid), (b, other), (u, _) = await asyncio.gather(login(0), login(1), login(20))
        await check_lab_denied(a, u)
        red, generation = await handoff(a, uid, b)
        native, raw = await delegate(red, generation, STRUCTURE)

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


async def mixed(conn, profile, gate, inner, members, handoff, delegate, login_ms):
    """Two simultaneous 10+10 waves, swapping entry points for every owner."""
    from app import postgres_pool
    from app.services.predictor import PROPERTY_MODELS
    from scripts.ci.dev9001_chain.tg import ASSISTANT_TG_C, REFERENCE_HASH
    from verify_runtime_sessions import STRUCTURE, TG, _require

    portals, ids = zip(*members)
    _require(len(set(ids)) == 21 and set(ids[:20]) == profile.owners and ids[20] == profile.control
             and len({p.headers["X-Session-Context"] for p in portals}) == 21, "Login identities")
    await check_lab_denied(portals[0], portals[20])
    await post(portals[20], PREDICT, 403, json=dict(smiles=STRUCTURE, properties=[TG]),
               headers={"Idempotency-Key": str(uuid4())})
    await handoff(*members[20], portals[0])
    grants = await asyncio.gather(*(handoff(p, uid, portals[(i + 1) % 20])
                                    for i, (p, uid) in enumerate(members[:20])))
    _require(len({r["handoff_id"] for r, _ in grants}) == len({r["agent_session"] for r, _ in grants}) == 20,
             "Non-independent grants")
    raw_reference = (BASE / "scripts/tests/fixtures/station-rf-reference.json").read_bytes()
    _require(sha256(raw_reference).hexdigest() == REFERENCE_HASH, "Unexpected serial RF reference")
    reference = json.loads(raw_reference)["oligomer_nine"]
    _require(len(reference) == 5 and all(set(v) == set(PROPERTY_MODELS) for v in reference.values()),
             "Incomplete nine-property fixture")
    portal_structures = list(reference) * 4
    structures = ["*" + "C" * (i + 2) + "*" for i in range(20)]
    keys = [str(uuid4()) for _ in structures]
    report = dict(login_and_session_21_ms=round(login_ms, 2), tickets=20, waves=[])
    timings = {True: [], False: []}
    predictions = {}

    async def idle():
        async with asyncio.timeout(5):
            while gate.active or gate._followers:
                await asyncio.sleep(.005)
        queue = gate.queue
        with queue._lock:
            _require(not queue._owners and not queue._pending and queue._running == 0
                     and queue.compute_slots.available_count() == 8, "RF resources not reclaimed")

    async def wave(parity):
        tools = range(parity, 20, 2)
        prepared = await asyncio.gather(*(delegate(*grants[i], structures[i]) for i in tools))
        delegated = dict(zip(tools, prepared, strict=True))
        times = {}

        async def submit(i):
            before = monotonic()
            if i in delegated:
                headers, raw = delegated[i]
                result = await post(inner, PREDICT, headers=headers, content=raw)
            else:
                result = await post(portals[i], PREDICT, json=dict(smiles=portal_structures[i], properties=list(PROPERTY_MODELS)),
                                    headers={"X-Prediction-Request-Id": str(uuid4()), "Idempotency-Key": keys[i]})
            times[i] = before, monotonic()
            via_tool = i in delegated
            values = result["predictions"]
            expected = {TG: ASSISTANT_TG_C[i]} if via_tool else reference[portal_structures[i]]
            _require(set(values) == set(expected) and all(
                math.isfinite(v) and math.isclose(v, expected[k], rel_tol=1e-10, abs_tol=1e-10)
                for k, v in values.items()), "Wrong owner-specific RF result")
            predictions[ids[i], via_tool] = values
            timings[via_tool].append((times[i][1] - before) * 1000)

        peak = dict(active=0, queued=0, numeric=0, mixed=0)
        batch = asyncio.gather(*(submit(i) for i in range(20)), return_exceptions=True)
        while not batch.done():
            active = list(gate.active.values())
            assist = sum(r.assistant for r in active)
            peak["active"] = max(peak["active"], len(active))
            peak["mixed"] = max(peak["mixed"], min(assist, len(active) - assist))
            peak["queued"] = max(peak["queued"], sum(r.ticket.state == "queued" for r in active))
            peak["numeric"] = max(peak["numeric"], 8 - gate.queue.compute_slots.available_count())
            await asyncio.sleep(.001)
        for result in await batch:
            if isinstance(result, BaseException):
                raise result
        overlap = (min(t[1] for t in times.values()) - max(t[0] for t in times.values())) * 1000
        _require(overlap > 0 and peak["mixed"] and peak["active"] <= 20, "Missing 20-way RF overlap")
        report["waves"].append(dict(**peak, concurrent=20, portal=10, m3=10, overlap_ms=round(overlap, 2)))
        await idle()

    await wave(0)
    await wave(1)
    _require(any(w["numeric"] == 8 and w["queued"] > 0 for w in report["waves"]),
             f"Missing RF saturation and queuing {report['waves']}")
    for via_tool, name, limit in ((True, "m3_tg_ms", 5000), (False, "portal_nine_ms", 8000)):
        values = sorted(timings[via_tool])
        _require(len(values) == 20 and values[18] <= limit, "RF 20-owner latency")
        report[name] = dict(p50=round(values[9], 2), p95=round(values[18], 2), max=round(values[-1], 2))
    rows = conn.execute("""
        SELECT q.owner_user_id::text, q.operation_id, q.key_hash, q.result_json,
               (SELECT count(*) FROM usage_entitlements.operation_events e
                WHERE e.owner_user_id=q.owner_user_id AND e.operation_id=q.operation_id AND e.action='settle')
        FROM usage_entitlements.operations q WHERE module='predict' AND state='succeeded' AND qualified
          AND tier='member' AND pool_id='chemistry_small'
    """).fetchall()
    _require(len(rows) == conn.execute("SELECT count(*) FROM usage_entitlements.operations").fetchone()[0] == 40,
             "Unexpected number of settled predictions")
    assistants = conn.execute("""
        SELECT o.owner_id::text, o.login_id::text, o.handoff_id::text, o.workspace_generation, d.usage_operation_id
        FROM openscience_m3.operations o
        JOIN openscience_m2.handoffs h USING (handoff_id,environment,login_id,workspace_user_id)
        JOIN openscience_m3.delegations d USING (operation_id)
        JOIN usage_entitlements.operations q ON q.owner_user_id=o.owner_id AND q.operation_id=d.usage_operation_id
        WHERE h.owner_id=o.owner_id AND h.redeemed_at IS NOT NULL AND o.tool='predict_polymer_properties'
          AND d.audience='nexpoly-native' AND d.used_at IS NOT NULL AND d.response_status=200
          AND q.key_hash=encode(sha256(convert_to('openscience-'||o.operation_id::text,'UTF8')),'hex')
          AND EXISTS (SELECT FROM openscience_m3.delegations g WHERE g.operation_id=o.operation_id
                      AND g.audience='capability-gateway' AND g.used_at IS NOT NULL)
    """).fetchall()
    _require(len(assistants) == 20 and {r[:4] for r in assistants} == {
        (r["user_id"], r["session_id"], r["handoff_id"], generation) for r, generation in grants
    }, "Unbound tool delegations")
    tools = {op for *_, op in assistants}
    saved = {}
    for uid, op, key_hash, result, settlements in rows:
        tool = op in tools
        _require(settlements == 1 and uid in profile.owners and result["http_status"] == 200
                 and result["payload"]["predictions"] == predictions[uid, tool], "Incorrect RF receipt or owner")
        if not tool:
            _require(key_hash == sha256(keys[ids.index(uid)].encode()).hexdigest(), "Portal key mismatch")
            saved[uid] = f"/api/v1/usage/operations/{op}/result"
    _require(len(tools) == len(saved) == 20, "Missing owner receipts")
    for offset in range(20):
        reads = await asyncio.gather(*(portals[i].get(saved[ids[(i + offset) % 20]]) for i in range(20)))
        _require(all(r.status_code == (404 if offset else 200) for r in reads), "RF recovery boundary")
    report.update(settled=40, tool_grants=20, portal_values=180, tool_values=20, foreign_404=380)
    expected = {"auth": 8, "app": 22, "service": 8, "lab": 2}
    _require(set(postgres_pool._pools) == set(expected), "Missing database pool")
    report["pools"] = {}
    for role, (_, pool) in postgres_pool._pools.copy().items():
        async with asyncio.timeout(5):
            while True:
                stats = pool.get_stats()
                if stats["pool_size"] == stats["pool_available"] and not stats["requests_waiting"]:
                    break
                await asyncio.sleep(.01)
        _require(stats["pool_max"] == expected[role] and stats["pool_size"] <= stats["pool_max"]
                 and (role == "lab" or stats["requests_num"] > 0) and not stats.get("requests_errors", 0),
                 "Database pool failed or exceeded its budget")
        report["pools"][role] = {k: stats.get(k, 0) for k in
                                 ("pool_max", "pool_size", "pool_available", "requests_waiting", "requests_errors")}
    print("Native mixed RF", json.dumps(report, sort_keys=True), flush=True)


async def exercise(conn, profile, root, password, twenty):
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
                await requests(conn, profile, root, password, paths, gate, twenty)
                async with asyncio.timeout(5):
                    while gate.active:
                        await asyncio.sleep(0.05)
        finally:
            stop.set()
            await asyncio.wait_for(task, timeout=45)
    _require(not any(path.exists() for path in paths) and prediction_workers.workers is None, "API cleanup")


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--http-dev", action="store_true")
    parser.add_argument("--twenty", action="store_true", help="Run 20 independent tool and portal owners plus U")
    args = parser.parse_args()
    http_dev, twenty = args.http_dev, args.twenty
    # No inherited app, cloud or database settings. Queue sizing precedes
    # imports of all platform routes. Worker spawn inherits only this profile.
    keep = {"PATH", "HOME", "LANG", "PYTHONPATH", "PYTHONDONTWRITEBYTECODE"}
    for key in set(os.environ) - keep:
        del os.environ[key]
    required = config.required_settings(http_dev=http_dev)
    os.environ.update(required, OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1", MKL_NUM_THREADS="1",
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
        origins = ((HTTP_ORIGIN, HTTP_ORIGIN) if http_dev else
                   ("https://portal.dev.example.org:9001", "https://agent.dev.example.org:9001"))
        profile = config.RuntimeProfile(frozenset(users[:20]), *(secrets.token_urlsafe(32).encode() for _ in range(3)),
                                        *origins, users[20])
        root = Path(work)
        seeds["write_sample_csv"](root / "filter.csv")
        os.environ["PROPERTY_FILTER_CSV_PATH"] = str(root / "filter.csv")
        policy = json.loads((BASE / "config/examples/entitlements-example-v1.json").read_text())
        policy.update(example=False, version=entitlements.dev9001_policy_version(
            owners=profile.owners, control=profile.control))
        if twenty:
            for tier, spec in policy["tiers"].items():
                spec["pools"] = {k: 50 if tier == "member" and k == "chemistry_small" else 0
                                 for k in spec["pools"]}
        (root / "policy.json").write_text(json.dumps(policy))
        with psycopg.connect(local["offline"], autocommit=True) as conn:
            runtime_db.install(conn, profile.owners, profile.control)
            password = secrets.token_urlsafe(20)
            owners = users[:20 if twenty else 2]
            test_users = [*owners, profile.control]
            conn.execute("UPDATE auth.users SET password_hash=%s WHERE user_id=ANY(%s::uuid[])",
                         (hash_password(password), test_users))
            conn.execute("UPDATE billing.accounts SET override_tier='member' WHERE owner_user_id=ANY(%s::uuid[])",
                         (test_users,))
            if twenty:
                conn.execute("UPDATE billing.accounts SET override_tier='free' WHERE owner_user_id=%s", (profile.control,))
            conn.execute("UPDATE openscience_m2.environments SET enabled=true")
            conn.execute("UPDATE openscience_m2.workspace_bindings SET enabled=true WHERE user_id=ANY(%s::uuid[])",
                         (owners,))
            with isolated_transports(local, profile, root, http_dev=http_dev):
                os.environ.update(required, USAGE_ENTITLEMENTS_POLICY_FILE=str(root / "policy.json"))
                entitlements.install_policy(conn, policy)
                asyncio.run(exercise(conn, profile, root, password, twenty))
    if twenty:
        print("HTTP dev" if http_dev else "HTTPS", "offline twenty-owner RF integration and cleanup passed")
        return
    print("HTTP dev" if http_dev else "HTTPS", "offline native lifespans, A/B login, M2 binding, M3, "
          "RF x8, nine properties, Tg, query, replay, revocation and settlements passed")


if __name__ == "__main__":
    main()
