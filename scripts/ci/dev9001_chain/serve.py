"""Disposable CI authority for a pair, or 20 owners and one disabled control."""
import asyncio
from contextlib import AsyncExitStack
import json
import logging
import os
from pathlib import Path
import secrets
import stat
import subprocess
import sys
import time
import traceback
from uuid import uuid4

import psycopg
import uvicorn

sys.path.insert(0, "/repo/scripts/ci")
from verify_dev9001_authority import AGENT, DATABASE, PARENT, hash_password, portal_app, prepare
from authority_db import export_members, install
from dev9001_registry import ROLES as LABELS, enrollment, plan

ROOT = Path("/exchange")
TG = os.getenv("DEV9001_CHAIN_TG") == "1"
ASSISTANT = os.getenv("DEV9001_CHAIN_ASSISTANT") == "1"
MIXED = os.getenv("DEV9001_CHAIN_MIXED") == "1"
BUSINESS = os.getenv("DEV9001_CHAIN_BUSINESS") == "1"
BUSINESS_NINE = os.getenv("DEV9001_CHAIN_BUSINESS_NINE") == "1"
AUTH_POOL = int(os.getenv("DEV9001_CHAIN_AUTH_POOL","8"))
JOINT = int(os.getenv("DEV9001_CHAIN_JOINT","0"))
EXTRA = os.getenv("DEV9001_CHAIN_EXTRA") == "1"
CONTINUOUS = os.getenv("DEV9001_CHAIN_CONTINUOUS") == "1"
LOGINS = 3 + int(EXTRA) if JOINT else 1
NINE = os.getenv("DEV9001_CHAIN_NINE") == "1"
SOAK = os.getenv("DEV9001_CHAIN_SOAK") == "1"
TWENTY = os.getenv("DEV9001_CHAIN_TWENTY") == "1"
ACTIVE = 20 if TWENTY else 2
COUNT = 21 if TWENTY else 2
STEPS = ("revoke-a", "enable-a", "close-all", "open-all")
ROLES = {"api": "APP_POSTGRES_DSN", "auth": "AUTH_POSTGRES_DSN", "service": "APP_SERVICE_POSTGRES_DSN"}


def transfer(name, data):
    """Publish only complete, owner-only files, never replacing a prior exchange."""
    info = ROOT.stat()
    tmp = ROOT / (".new-" + uuid4().hex)
    with os.fdopen(os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as out:
        out.write(data)
        out.flush()
        os.fchown(out.fileno(), info.st_uid, info.st_gid)
    os.link(tmp, ROOT / name)
    tmp.unlink()


def read_private(path, size=65536):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        info = os.fstat(f.fileno())
        assert stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == ROOT.stat().st_uid
        assert stat.S_IMODE(info.st_mode) == 0o600 and info.st_size <= size
        return f.read(size + 1)


def check_roles():
    # Exercise each application's actual SCRAM connection, before and after the run.
    for role, var in ROLES.items():
        with psycopg.connect(os.environ[var], connect_timeout=3) as conn:
            assert conn.execute("""
                SELECT current_database(), session_user, current_user, inet_server_addr(),
                       rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb,
                       pg_has_role('nexpoly_auth','MEMBER'), has_schema_privilege('openscience_m2','USAGE')
                FROM pg_roles WHERE rolname=current_user
            """).fetchone() == (DATABASE, "m2_" + role, "m2_" + role, None, False, role == "auth", role == "auth")
            assert conn.execute("""
                SELECT relname, has_table_privilege(c.oid,'SELECT'),
                       has_table_privilege(c.oid,'INSERT,DELETE,TRUNCATE') OR has_any_column_privilege(c.oid,'UPDATE')
                  FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                 WHERE n.nspname='openscience_m2' AND relname IN ('environments','workspace_bindings')
                 ORDER BY relname
            """).fetchall() == [(name, role == "auth", False) for name in ("environments", "workspace_bindings")]
            if ASSISTANT:
                auth = role == "auth"
                updates = {
                    "delegations": ["response_status", "usage_operation_id", "usage_request_id", "used_at"],
                    "model_requests": ["budget_date", "created_at", "estimated_tokens", "input_tokens",
                                       "output_tokens", "reason", "settled_at", "state"],
                    "operations": [],
                }
                assert conn.execute("""
                    SELECT relname,relrowsecurity AND relforcerowsecurity,
                           has_schema_privilege(n.oid,'USAGE'),
                           has_table_privilege(c.oid,'SELECT'), has_table_privilege(c.oid,'INSERT'),
                           has_any_column_privilege(c.oid,'SELECT,INSERT'),
                           has_table_privilege(c.oid,'UPDATE,DELETE,TRUNCATE,TRIGGER,REFERENCES'),
                           ARRAY(SELECT a.attname::text FROM pg_attribute a
                                  WHERE a.attrelid=c.oid AND a.attnum>0 AND NOT a.attisdropped
                                    AND has_column_privilege(c.oid,a.attnum,'UPDATE')
                                  ORDER BY a.attname)
                      FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                     WHERE n.nspname IN ('openscience_m3','openscience_m4') AND relkind='r'
                     ORDER BY relname
                """).fetchall() == [(name, True, auth, auth, auth, auth, False, columns if auth else [])
                                    for name, columns in updates.items()]


def initialize(conn):
    assert conn.execute("SELECT current_database(),session_user,inet_server_addr()").fetchone() == (
        DATABASE, "m2_admin", None)
    # Only this fresh clone has the template's legacy extensions removed.
    users = [(uuid4(), f"ci-pair-{n}", secrets.token_urlsafe(20)) for n in range(COUNT)]
    owners = [u[0] for u in users]
    with conn.transaction():
        conn.execute("DROP SCHEMA openscience_m3 CASCADE")
        conn.execute("DROP SCHEMA openscience_m2 CASCADE")
        for user_id, name, password in users:
            conn.execute("INSERT INTO auth.users(user_id, username, password_hash, must_change_password) "
                         "VALUES (%s, %s, %s, false)", (user_id, name, hash_password(password)))
            update(conn, "UPDATE billing.accounts SET override_tier='member' WHERE owner_user_id=%s", (user_id,))
        if TG:
            from tg import prepare_tg
            prepare_tg(conn, owners)
            if BUSINESS:
                from business import prepare_business
                prepare_business(conn, owners)
    install(conn, owners, assistant=ASSISTANT)
    check_roles()
    members = export_members(conn, owners, assistant=ASSISTANT)  # Requires all switches closed.
    registry = plan(members, os.environ["DEV9001_BACKING_UUID"], 32768, 36864)
    rows = enrollment(registry, members)
    assert list(rows) == list(LABELS[:COUNT]) and registry["max_active"] == ACTIVE
    assert [r["user_id"] for r in rows.values()] == list(map(str, owners))
    transfer("members", json.dumps(members, sort_keys=True))
    transfer("registry.json", json.dumps(registry, sort_keys=True))
    transfer("fixture", json.dumps(users, default=str))
    transfer("key", Path(os.environ["OPENSCIENCE_M2_ROUTER_TOKEN_FILE"]).read_text())
    if ASSISTANT:
        for name in ("model.key", "gateway.key"):
            transfer(name, secrets.token_urlsafe(40) + "\n")
    with conn.transaction():
        update(conn, "UPDATE openscience_m2.workspace_bindings SET enabled=true "
                     "WHERE user_id=ANY(%s) AND NOT enabled", (owners[:ACTIVE],), ACTIVE)
        environment(conn, True)
    return owners, members, registry


def update(conn, statement, params, expected=1):
    if conn.execute(statement, params).rowcount != expected:
        raise RuntimeError("Unexpected number of rows changed")


def environment(conn, enabled):
    update(conn, "UPDATE openscience_m2.environments SET enabled=%s "
                 "WHERE environment='dev-9001' AND enabled<>%s", (enabled, enabled))


def audit_pools():
    from app import postgres_pool
    bounds = {"app":24,"auth":AUTH_POOL,"service":8}
    assert set(postgres_pool._pools) == set(bounds)
    for role, (_, pool) in sorted(postgres_pool._pools.items()):
        stats = pool.get_stats()
        values = {key:stats.get(key,0) for key in ("pool_size","pool_max","requests_num","requests_waiting",
                                                  "requests_queued","requests_wait_ms","requests_errors")}
        print("PASS PG pool", role, json.dumps(values,sort_keys=True))
        assert 0 < values["pool_size"] <= values["pool_max"] == bounds[role]
        assert values["requests_num"] > 0 and not (values["requests_errors"] or values["requests_waiting"])


def place_api(portal):
    if os.environ.get("DEV9001_CHAIN_COMPACT_API") == "1":
        # RF processes are already running on the full eight cores.
        # Keep this single-interpreter API loop and the I/O
        # threads it starts on one shared CPU. Short blocking PG
        # calls otherwise repeatedly hand off the GIL across
        # cores. The PG server and RF pool keep all eight CPUs.
        available = sorted(os.sched_getaffinity(0))
        assert len(available) == 8
        # Keep the real hash parameters and eight-slot limiter.
        # The hash threads compete with PG and RF inside the
        # same eight-CPU cgroup, away from the event loop.
        portal.state.auth.login_verify_cpus = frozenset(available[1:])
        print("RF login verification cores", available[1:], flush=True)
        os.sched_setaffinity(0, available[:1])
        assert os.sched_getaffinity(0) == set(available[:1])
        print("RF API loop cores", available[:1], flush=True)


async def serve():
    """No inherited administrator connection, boot credentials or root privileges."""
    from app.auth.openscience_dev import create_app

    assert os.getuid() == ROOT.stat().st_uid != 0
    logging.disable(logging.CRITICAL)
    pooled = os.getenv("DEV9001_CHAIN_POOLED") == "1"
    if pooled:
        assert TWENTY and TG
        assert AUTH_POOL == 8 or (MIXED and AUTH_POOL == 16)
        os.environ["NEXPOLY_DB_POOL_AUTH_MAX"] = str(AUTH_POOL)
        os.environ["NEXPOLY_DB_POOL_ENABLED"] = "1"
    if MIXED:
        # One private ASGI process serves both listeners. Its default 40
        # synchronous callers can exceed the auth pool's 32 waiting places
        # while connections are opening or being reset. Apply backpressure
        # before checkout and leave room for dedicated model/entry checks.
        from anyio import CapacityLimiter
        from anyio.to_thread import current_default_thread_limiter
        assert pooled and ASSISTANT
        limiter = current_default_thread_limiter()
        # Protect both delivery and the recheck after dispatch from login
        # and metering bursts. Only that recheck may share two of the six
        # reserved slots with delivery and cancellation.
        assert limiter.total_tokens >= 24
        priority_limiter = CapacityLimiter(4)
        dispatch_limiter = CapacityLimiter(2)
        reserved = priority_limiter.total_tokens + dispatch_limiter.total_tokens
        limiter.total_tokens = 24 - reserved
        print("RF shared API blocking call limit", limiter.total_tokens + reserved, flush=True)
        print("RF shared API ordinary", limiter.total_tokens, "reserved", reserved, flush=True)
        print("RF shared API priority", priority_limiter.total_tokens, "dispatch overflow",
              dispatch_limiter.total_tokens, flush=True)
    portal = portal_app()
    authority = create_app(assistant_ci=ASSISTANT)
    async with AsyncExitStack() as stack:
        if pooled:
            from app.postgres_pool import close_runtime_pools
            stack.callback(close_runtime_pools)
            stack.callback(audit_pools)
        if TG:
            from tg import install_tg, stop_tg
            stack.callback(stop_tg)
            if MIXED:
                from mixed_gate import install as install_shared
                from mixed_probe import Probe
                from mixed_audit import Monitor
                assert ASSISTANT and TWENTY and pooled
                install_tg(authority, mixed_portal=portal)
                place_api(portal)
                if NINE:
                    from nine import NineProbe
                    probe = NineProbe()
                else:
                    probe = Probe()
                stack.callback(probe.close)
                gate = install_shared(portal, authority, probe, priority_limiter=priority_limiter,
                                      dispatch_limiter=dispatch_limiter)
                if BUSINESS:
                    from business import install_business
                    install_business(portal)
                monitor = Monitor(ROOT, gate, probe, SOAK, transfer)
            else:
                install_tg(authority if ASSISTANT else portal)
                if pooled and not ASSISTANT and os.getenv("DEV9001_CHAIN_HTTP") == "1":
                    from anyio.to_thread import current_default_thread_limiter
                    current_default_thread_limiter().total_tokens = 18
                    place_api(portal)
        for name, app in (("platform", portal), ("authority", authority)):
            if ASSISTANT and app is authority:
                await stack.enter_async_context(app.router.lifespan_context(app))
            path = ROOT / (name + ".sock")
            assert not os.path.lexists(path)
            config = uvicorn.Config(app, uds=str(path), proxy_headers=False, lifespan="off", http="h11",
                                    access_log=False, log_config=None)
            config.load()
            server = uvicorn.Server(config)
            server.lifespan = config.lifespan_class(config)
            await server.startup()
            stack.push_async_callback(server.shutdown)
            os.chmod(path, 0o600)
        sample_portal_queue = TWENTY and TG and not ASSISTANT
        if sample_portal_queue:
            from app.services.prediction_queue import prediction_queue as queue
            peak = dict(owners=0,dispatch=0,waiting=0,compute=0)
        transfer("ready", "1")
        while not (ROOT / "done").exists():
            if MIXED:
                monitor.sample()
            if sample_portal_queue:
                # The API and sampler share this process. Inspect the queue under its
                # lock. The semaphore's instantaneous value is an independent sample.
                with queue._lock:
                    values = dict(owners=len(queue._owners),dispatch=queue._running,waiting=len(queue._pending))
                values["compute"] = queue.workers - queue.compute_slots._value
                for key, value in values.items():
                    peak[key] = max(peak[key], value)
            await asyncio.sleep(.02 if TWENTY else .1)
        if MIXED:
            monitor.finish()
            if NINE:
                from app.auth.openscience_dev9001 import generation
                from mixed_audit import digest
                transfer("generations.json", json.dumps({owner:digest(generation(owner)) for owner in monitor.roles}))
            outstanding = limiter.borrowed_tokens + priority_limiter.borrowed_tokens + dispatch_limiter.borrowed_tokens
            print("RF shared API outstanding blocking calls", outstanding, flush=True)
        if sample_portal_queue:
            print("Tg RF sampled_peak", json.dumps(peak, sort_keys=True))
            assert peak["owners"] <= 20 and peak["dispatch"] <= 8 and peak["compute"] <= 8
            assert not queue._owners and not queue._pending and queue._running == 0
            assert queue.compute_slots._value == queue.workers


def active(conn, owners, signed, redeemed):
    # A later issue can purge an expired unspent ticket. Retain cumulative counts by ID.
    live = [set(), set()]
    for ticket, owner, login, used, revoked in conn.execute("""
            SELECT handoff_id, owner_id, login_id, redeemed_at IS NOT NULL, revoked_at IS NOT NULL
              FROM openscience_m2.handoffs WHERE environment='dev-9001'
    """):
        slot = owners.index(owner)
        signed.add(ticket)
        if used:
            redeemed.add(ticket)
        if not revoked:
            live[slot].add((ticket, login, used))
    return live


def wait_for(child, step, deadline, sample=None):
    path = ROOT / (step if step == "done" else step + ".request")
    while not path.exists() or (step != "done" and not path.lstat().st_size):
        if time.monotonic() > deadline or (step != "done" and (ROOT / "done").exists()):
            raise RuntimeError("Incomplete private exchange")
        if child.poll() is not None and not path.exists():
            raise RuntimeError("HTTP process exited early")
        if step != "done" and any((ROOT / (later + ".request")).exists()
                                  for later in STEPS[STEPS.index(step) + 1:]):
            raise RuntimeError("Out-of-order private exchange")
        if sample:
            sample()
        time.sleep(.05)
    if step != "done":
        assert read_private(path, 1) == b"1"


def verify_twenty(conn, owners, *, enabled, live):
    # Bind each redeemed ticket to its actual platform session. Include U's
    # platform login, but reject any U handoff, even one revoked or unspent.
    assert conn.execute("SELECT environment,enabled FROM openscience_m2.environments").fetchall() == [
        ("dev-9001", enabled)]
    bindings = conn.execute("""
        SELECT b.user_id,b.enabled,s.session_id FROM openscience_m2.workspace_bindings b
        JOIN auth.users u USING(user_id) JOIN auth.sessions s USING(user_id)
        JOIN billing.accounts a ON a.owner_user_id=b.user_id
        WHERE b.environment='dev-9001' AND b.workspace_user_id=b.user_id::text
          AND u.status='active' AND NOT u.is_system AND NOT u.must_change_password
          AND s.revoked_at IS NULL AND s.expires_at>clock_timestamp() AND a.override_tier='member'
    """).fetchall()
    from collections import Counter
    expected = Counter({u:LOGINS if u in owners[:ACTIVE] else 1 for u in owners})
    assert len(owners) == COUNT and Counter(u for u,_,_ in bindings) == expected
    assert {u for u, _, _ in bindings} == set(owners)
    assert {u for u, on, _ in bindings if on} == set(live)
    sessions = {(u,login) for u,_,login in bindings}
    assert len(sessions) == len(bindings)
    grants = conn.execute("""
        SELECT owner_id,login_id,handoff_id,revoked_at IS NULL,
               environment='dev-9001' AND workspace_user_id=owner_id::text
               AND parent_origin=%s AND agent_origin=%s
               AND redeemed_at IS NOT NULL AND redeemed_at<=ticket_expires_at AND agent_hash IS NOT NULL
        FROM openscience_m2.handoffs
    """, (PARENT, AGENT)).fetchall()
    assert len(grants) == ACTIVE*LOGINS and len({g[2] for g in grants}) == len(grants)
    assert all(valid for *_,valid in grants)
    assert {(u,login) for u,login,*_ in grants} == {(u,l) for u,l in sessions if u in owners[:ACTIVE]}
    assert all(on == (enabled and u in live) for u,_,_,on,_ in grants)
    if JOINT:
        return {(u, login):ticket for u, login, ticket, _, _ in grants}
    return {u: (login, ticket) for u, login, ticket, _, _ in grants}


def control_cohort(conn, owners, child):
    limit, reserved = conn.execute("""
        SELECT current_setting('max_connections')::int,
               current_setting('superuser_reserved_connections')::int + current_setting('reserved_connections')::int
    """).fetchone()
    assert (limit == 160 and limit - reserved >= 140) if TWENTY else limit - reserved >= 16
    peak = 0

    def sample():
        nonlocal peak
        current = conn.execute("SELECT count(*) FROM pg_stat_activity WHERE backend_type='client backend'").fetchone()[0]
        peak = max(peak, current)

    deadline = time.monotonic() + (3600 if ASSISTANT else 1200)
    wait_for(child, "revoke-a", deadline, sample)
    remaining = owners[1:ACTIVE]
    with conn.transaction():
        initial = verify_twenty(conn, owners, enabled=True, live=owners[:ACTIVE])
        if MIXED and not SOAK:
            transfer("revoking", str(time.monotonic_ns()))
        update(conn, "UPDATE openscience_m2.workspace_bindings SET enabled=false "
                     "WHERE environment='dev-9001' AND user_id=%s AND enabled", (owners[0],))
        assert verify_twenty(conn, owners, enabled=True, live=remaining) == initial
    print(f"PASS PG {COUNT+ACTIVE*(LOGINS-1)} member logins, {ACTIVE*LOGINS} distinct exchanges, "
          f"{len(remaining)*LOGINS} live after revoking A")
    transfer("revoke-a.ok", "1")
    wait_for(child, "done", deadline, sample)
    assert not any((ROOT / (step + ".request")).exists() for step in STEPS[1:])
    with conn.transaction():
        assert verify_twenty(conn, owners, enabled=True, live=remaining) == initial
        environment(conn, False)
        assert verify_twenty(conn, owners, enabled=False, live=remaining) == initial
        totals = conn.execute("SELECT count(*), count(redeemed_at) FROM openscience_m2.handoffs").fetchone()
        assert totals == (ACTIVE*LOGINS, ACTIVE*LOGINS)
    assert peak < limit - reserved
    print("PASS PG connections sampled_peak", peak, "max_connections", limit, "reserved", reserved)
    return totals


def control(conn, owners, child):
    if TWENTY or ASSISTANT:
        return control_cohort(conn, owners, child)
    signed, redeemed = set(), set()
    old = set()
    deadline = time.monotonic() + 1200
    for stage, step in enumerate((*STEPS, "done")):
        wait_for(child, step, deadline)
        with conn.transaction():
            a, b = active(conn, owners, signed, redeemed)
            assert (len(signed), len(redeemed)) == ((3, 2), (3, 2), (4, 3), (4, 3), (6, 5))[stage]
            assert not old.intersection(login for _, login, _ in a | b)
            if step in ("revoke-a", "close-all", "done"):
                assert sorted(used for _, _, used in a) == ([False, True] if step == "revoke-a" else [True])
                assert [used for _, _, used in b] == [True]
            elif step == "enable-a":
                assert not a and b == retained
            else:
                assert not a and not b
            if step in ("revoke-a", "enable-a"):
                retained = b
                old.update(login for _, login, _ in a)
                enabled = step == "enable-a"
                update(conn, "UPDATE openscience_m2.workspace_bindings SET enabled=%s "
                             "WHERE environment='dev-9001' AND user_id=%s AND enabled<>%s",
                       (enabled, owners[0], enabled))
                assert active(conn, owners, signed, redeemed) == [set(), retained]
            else:
                old.update(login for _, login, _ in a | b)
                environment(conn, step == "open-all")
                assert active(conn, owners, signed, redeemed) == [set(), set()]
        print(step, "signed, consumed:", (len(signed), len(redeemed)))
        if step != "done":
            transfer(step + ".ok", "1")
    return len(signed), len(redeemed)


def run():
    info = ROOT.stat()
    assert os.getuid() == 0 and info.st_uid != 0 and stat.S_IMODE(info.st_mode) == 0o700
    with psycopg.connect(prepare(), autocommit=True) as conn:
        owners, members, registry = initialize(conn)
        env = dict(os.environ, OPENSCIENCE_M2_ROUTER_TOKEN_FILE="/exchange/key", HOME="/tmp", TMPDIR="/tmp")
        with subprocess.Popen([sys.executable, "-u", __file__, "--http"], env=env, user=info.st_uid,
                              group=info.st_gid, extra_groups=[], stdin=subprocess.DEVNULL) as child:
            try:
                totals = control(conn, owners, child)
                assert child.wait(timeout=25) == 0
            finally:
                if child.poll() is None:
                    child.kill()
        with conn.transaction():
            update(conn, "UPDATE openscience_m2.workspace_bindings SET enabled=false WHERE enabled",
                   (), ACTIVE - 1 if TWENTY or ASSISTANT else 2)
            assert export_members(conn, owners, assistant=ASSISTANT) == members == json.loads(read_private(ROOT / "members"))
            assert json.loads(read_private(ROOT / "registry.json")) == registry
        check_roles()
        if MIXED:
            from mixed_audit import audit
            receipts = json.loads(read_private(ROOT / "assistant-receipts.json", 65536))
            # Include per-request dispatch stamps for up to 180 nine-property
            # requests or three dual-channel bursts of 40 Tg requests.
            limit = 2 * 1024 * 1024 if NINE else 256 * 1024
            records = json.loads(read_private(ROOT / "rf-evidence.json", limit))
            if not SOAK:
                records["steps"]["revoking"] = int(read_private(ROOT / "revoking", 32))
            if NINE:
                from mixed_audit import audit_nine_chats
                from nine_audit import verify_nine
                assert SOAK and BUSINESS == BUSINESS_NINE
                generations = json.loads(read_private(ROOT/"generations.json", 4096))
                portal = json.loads(read_private(ROOT/"nine-receipts.json", 262144))
                if JOINT:
                    from joint_audit import numeric_overlap, verify_joint
                    from nine_audit import verify_joint_rf
                    report, tools = verify_joint(conn, owners, receipts, generations)
                    check = verify_joint_rf(conn, owners, records, portal, JOINT, EXTRA, tools,
                                            continuous=CONTINUOUS)
                    check["numeric_overlap"] = numeric_overlap(records["results"], receipts["streams"])
                elif BUSINESS_NINE:
                    report, check = audit(conn, owners, receipts, records, SOAK, nine_receipts=portal,
                                          generations=generations)
                else:
                    report = audit_nine_chats(conn, owners, receipts, generations)
                    check = verify_nine(conn, owners, records, portal)
                print("PASS Nine", json.dumps(check, sort_keys=True, allow_nan=False))
            else:
                report = audit(conn, owners, receipts, records, SOAK)
            if BUSINESS:
                from business import verify_business
                check = verify_business(conn, owners, json.loads(read_private(ROOT/"business-receipts.json", 8192)))
                print("PASS Business", json.dumps(check, sort_keys=True, allow_nan=False))
            print("PASS Assistant", json.dumps(report, sort_keys=True, allow_nan=False))
        elif ASSISTANT:
            from tg import verify_assistant
            receipts = json.loads(read_private(ROOT / "assistant-receipts.json", 16384))
            report, candidates = verify_assistant(conn, owners, receipts)
            transfer("interrupted.json", json.dumps({"candidates": candidates}))
            print("PASS Assistant", json.dumps(report, sort_keys=True, allow_nan=False))
        elif TG:
            from tg import verify_tg
            print("Tg", json.dumps(verify_tg(conn, owners), sort_keys=True, allow_nan=False))
        print("signed, consumed:", totals)


if __name__ == "__main__":
    try:
        if not __debug__ or os.environ.get("DEV9001_DISPOSABLE_CI") != "1":
            raise RuntimeError("Requires the offline disposable PG16 harness")
        if sys.argv[1:] == ["--http"]:
            asyncio.run(serve())
        else:
            run()
    except Exception as exc:
        # Cleanup checks can fail as well if startup never populated a
        # pool. Keep both locations without printing exception arguments.
        cause = exc
        for _ in range(5):
            if cause is None:
                break
            lines = [(Path(f.filename).name, f.lineno) for f in traceback.extract_tb(cause.__traceback__)
                     if f.filename.endswith(".py")][-8:]
            print("CI authority failure", type(cause).__name__, lines, file=sys.stderr)
            cause = cause.__cause__ or cause.__context__
        if MIXED and sys.argv[1:] == ["--http"]:
            (ROOT/"rf-error").touch(mode=0o600)
        sys.exit(1)
