"""The ten-owner candidate only reuses a same-role connection inside one ticket request."""
import asyncio
from contextlib import contextmanager
from types import SimpleNamespace
from threading import BoundedSemaphore, Event
from unittest.mock import Mock
from uuid import uuid4
import json
import os

import psycopg
from psycopg.pq import TransactionStatus
import pytest

from app.auth.context import Identity, service_context, user_context
from app.auth import openscience_authority_timing as timing, openscience_ticket_connections as tickets


SETTINGS = SimpleNamespace(auth_dsn="auth", application_dsn="api")


class FakeConnection:
    def __init__(self, dsn):
        self.role, self.owner, self.closed = "m2_" + dsn, None, False
        self.info = SimpleNamespace(transaction_status=TransactionStatus.IDLE)
        self.commits = self.rollbacks = 0

    @contextmanager
    def transaction(self):
        assert self.info.transaction_status == TransactionStatus.IDLE
        self.info.transaction_status = TransactionStatus.INTRANS
        try:
            yield
            self.commits += 1
        except BaseException:
            self.rollbacks += 1
            raise
        finally:
            self.owner = None
            self.info.transaction_status = TransactionStatus.IDLE

    def execute(self, sql, params=()):
        if "set_config" in sql:
            self.owner = params[0]
            return Mock(fetchone=lambda: {"owner": self.owner})
        return Mock(fetchone=lambda: {"role": self.role, "login": self.role, "db": "nexpoly_deploy_m6",
                                      "owner": self.owner, "isolation": "read committed"})

    def close(self):
        assert self.info.transaction_status == TransactionStatus.IDLE
        self.closed = True


@pytest.fixture
def db(monkeypatch):
    handles = []

    def connect(dsn, **kwargs):
        assert kwargs["autocommit"] and kwargs["connect_timeout"] == 3
        handles.append(FakeConnection(dsn))
        return handles[-1]

    monkeypatch.setattr(tickets.psycopg, "connect", connect)
    monkeypatch.setattr(tickets, "_slots", BoundedSemaphore(10))
    return handles


def identity():
    return Identity(str(uuid4()), str(uuid4()))


def bind(request, actor):
    request.bind_actor({"user_id": actor.user_id, "session_id": actor.session_id})


def test_two_roles_keep_separate_transactions_and_never_cross_owners(db, capsys):
    req = tickets.TicketConnections("batch-reuse", SETTINGS, "0" * 16)
    one, other = identity(), identity()
    with req.borrow("auth", "auth") as auth:
        assert auth.owner is None
    bind(req, one)
    with user_context(one):
        with req.borrow("api", "api") as api:
            assert api.owner == one.user_id
        with req.borrow("auth", "auth") as second_auth, req.borrow("api", "api") as second_api:
            assert auth is second_auth and api is second_api and auth is not api
            with pytest.raises(RuntimeError):
                with req.borrow("api", "api"):
                    pass
        with pytest.raises(RuntimeError):
            with req.borrow("api", "auth"):
                pass
    with user_context(other), pytest.raises(RuntimeError):
        with req.borrow("api", "api"):
            pass
    with service_context(), pytest.raises(RuntimeError):
        with req.borrow("auth", "auth"):
            pass
    with pytest.raises(RuntimeError):
        bind(req, Identity(one.user_id, other.session_id))
    req.finish(200)
    assert len(db) == 2 and all(x.closed and x.commits == 2 and x.owner is None for x in db)
    row = json.loads(capsys.readouterr().out)
    assert (row["auth_borrow"], row["auth_open"], row["auth_close"]) == (2, 1, 1)
    assert (row["api_borrow"], row["api_open"], row["api_close"]) == (2, 1, 1)
    assert one.user_id not in str(row) and one.session_id not in str(row)


def test_an_aborted_request_rolls_back_and_releases_slot_after_worker_returns(db, capsys, monkeypatch):
    monkeypatch.setattr(tickets, "_slots", BoundedSemaphore(1))
    actor = identity()
    app = SimpleNamespace(state=SimpleNamespace(auth=SimpleNamespace(settings=SETTINGS), ticket_connection_slots=tickets._slots))
    started, release = Event(), Event()
    worker = None

    def business():
        scope = tickets.current.get()
        bind(scope, actor)
        with user_context(actor), scope.borrow("api", "api"):
            started.set()
            assert release.wait(2)

    async def endpoint(*_):
        nonlocal worker
        worker = asyncio.create_task(asyncio.to_thread(business))
        await asyncio.shield(worker)

    async def run():
        task = asyncio.create_task(timing.measured_request(endpoint, "batch-reuse", "issue", {"app": app}, None, None))
        assert await asyncio.to_thread(started.wait, 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not db[0].closed and not tickets._slots.acquire(blocking=False)
        release.set()
        with pytest.raises(RuntimeError, match="ended"):
            await worker
        assert tickets._slots.acquire(blocking=False)
        tickets._slots.release()

    asyncio.run(run())
    assert db[0].closed and db[0].rollbacks == 1 and db[0].commits == 0
    row = json.loads(capsys.readouterr().out)
    assert row["scope"] == "request" and row["api_close"] == 1


def test_error_and_wrong_database_role_do_not_commit(db, monkeypatch):
    request = tickets.TicketConnections("batch-reuse", SETTINGS, "0" * 16)
    with pytest.raises(ValueError, match="denied"):
        with request.borrow("auth", "auth"):
            raise ValueError("denied")
    assert db[0].rollbacks == 1
    db[0].role = "m2_service"
    with pytest.raises(RuntimeError, match="identity"):
        with request.borrow("auth", "auth"):
            pytest.fail("wrong role was admitted")
    request.finish(503)
    assert db[0].closed and db[0].rollbacks == 2


def test_observed_baseline_and_capacity_use_original_connection_each_time(db, capsys, monkeypatch):
    monkeypatch.setattr(tickets, "_slots", BoundedSemaphore(1))
    owner = tickets.TicketConnections("batch-reuse", SETTINGS, "0" * 16)
    for mode, kind in (("batch", "baseline"), ("batch-reuse", "capacity")):
        request = tickets.TicketConnections(mode, SETTINGS, "0" * 16)
        assert request.scope == kind
        @contextmanager
        def original():
            conn = FakeConnection("auth")
            try:
                yield conn
            finally:
                conn.close()
        for _ in range(2):
            with request.observe("auth", original()) as conn:
                assert not conn.closed
        request.finish(200)
        row = json.loads(capsys.readouterr().out)
        assert row["auth_open"] == row["auth_borrow"] == row["auth_close"] == 2
    owner.finish(200)


@pytest.mark.skipif(os.environ.get("OPENSCIENCE_TEST_TICKET_ROLE_DB") != "1",
                    reason="requires a disposable private socket database with the test roles")
def test_real_role_connections_reread_changed_entitlement_and_rollback():
    prefix = "host=/m2pg dbname=nexpoly_deploy_m6 user="
    settings = SimpleNamespace(auth_dsn=prefix+"m2_auth", application_dsn=prefix+"m2_api")
    one, other = identity(), identity()
    request = tickets.TicketConnections("batch-reuse", settings, "0" * 16)
    with psycopg.connect(prefix+"postgres", autocommit=True) as admin:
        admin.execute("INSERT INTO test_access(owner,active) VALUES (%s,true),(%s,true)", (one.user_id, other.user_id))
        try:
            with request.borrow("auth", settings.auth_dsn) as auth:
                first = auth.execute("SELECT pg_backend_pid() AS pid, txid_current() AS tx").fetchone()
            bind(request, one)
            with user_context(one):
                with request.borrow("api", settings.application_dsn) as api:
                    original = api.execute("SELECT owner::text AS owner, active, pg_backend_pid() AS pid, txid_current() AS tx FROM test_access").fetchall()
                    assert len(original) == 1 and original[0]["owner"] == one.user_id and original[0]["active"]
                admin.execute("UPDATE test_access SET active=false WHERE owner=%s", (one.user_id,))
                with request.borrow("auth", settings.auth_dsn) as auth:
                    second = auth.execute("SELECT pg_backend_pid() AS pid, txid_current() AS tx").fetchone()
                    assert first["pid"] == second["pid"] and first["tx"] != second["tx"]
                    with request.borrow("api", settings.application_dsn) as api:
                        final = api.execute("SELECT owner::text AS owner, active, pg_backend_pid() AS pid, txid_current() AS tx FROM test_access").fetchall()
                        assert len(final) == 1 and final[0]["owner"] == one.user_id and not final[0]["active"]
                        assert original[0]["pid"] == final[0]["pid"] != first["pid"] and original[0]["tx"] != final[0]["tx"]
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    with request.borrow("auth", settings.auth_dsn) as auth:
                        auth.execute("SELECT * FROM test_access")
                with request.borrow("auth", settings.auth_dsn) as auth:
                    assert auth.execute("SELECT 1 AS ok").fetchone()["ok"]
        finally:
            request.finish(200)
            admin.execute("DELETE FROM test_access WHERE owner IN (%s,%s)", (one.user_id, other.user_id))
    assert api.closed and auth.closed


@pytest.mark.skipif(os.environ.get("OPENSCIENCE_TEST_TICKET_ROLE_DB") != "1",
                    reason="requires a disposable private socket database with the test roles")
def test_real_validation_pool_keeps_roles_transactions_and_rls_separate(monkeypatch):
    from app.postgres_pool import close_runtime_pools

    prefix = "host=/m2pg dbname=nexpoly_deploy_m6 user="
    settings = SimpleNamespace(auth_dsn=prefix+"m2_auth", application_dsn=prefix+"m2_api")
    for key in ("OPENSCIENCE_M6_AUTH_POOL", "NEXPOLY_DB_POOL_ENABLED", "NEXPOLY_DB_POOL_APP_MAX", "NEXPOLY_DB_POOL_AUTH_MAX"):
        monkeypatch.setenv(key, "1")
    service = timing.MeasuredAuthService(settings)
    one, other = identity(), identity()

    def read(actor):
        with user_context(actor, settings), timing.owner_connection(settings.application_dsn) as conn:
            rows = conn.execute("SELECT owner::text AS owner, active, pg_backend_pid() AS pid, txid_current() AS tx FROM test_access").fetchall()
            assert len(rows) == 1 and rows[0]["owner"] == actor.user_id
            return rows[0]

    close_runtime_pools()
    with psycopg.connect(prefix+"postgres", autocommit=True) as admin:
        admin.execute("INSERT INTO test_access(owner,active) VALUES (%s,true),(%s,true)", (one.user_id, other.user_id))
        try:
            original = read(one)
            with service.connection() as auth:
                auth_pid = auth.execute("SELECT pg_backend_pid() AS pid").fetchone()["pid"]
            admin.execute("UPDATE test_access SET active=false WHERE owner=%s", (one.user_id,))
            with pytest.raises(psycopg.errors.DivisionByZero):
                with user_context(one, settings), timing.owner_connection(settings.application_dsn) as conn:
                    conn.execute("SELECT 1/0")
            second, final = read(other), read(one)
            assert original["active"] and second["active"] and not final["active"]
            assert original["pid"] == second["pid"] == final["pid"] != auth_pid
            assert len({original["tx"], second["tx"], final["tx"]}) == 3
        finally:
            close_runtime_pools()
            admin.execute("DELETE FROM test_access WHERE owner IN (%s,%s)", (one.user_id, other.user_id))


@pytest.mark.parametrize("owners", [10, 20])
def test_overlapping_requests_never_share_handles_and_other_routes_stay_outside(db, owners):
    app = SimpleNamespace(state=SimpleNamespace(auth=SimpleNamespace(settings=SETTINGS), ticket_connection_slots=BoundedSemaphore(owners)))
    handles = []
    ready = asyncio.Event()

    async def one():
        actor = identity()
        async def endpoint(_scope, _receive, send):
            request = tickets.current.get()
            bind(request, actor)
            with user_context(actor), request.borrow("api", "api") as conn:
                handles.append(conn)
                if len(handles) == owners:
                    ready.set()
                await asyncio.wait_for(ready.wait(), 2)
                assert conn.owner == actor.user_id
            await send({"type": "http.response.start", "status": 200, "headers": []})
        async def send(_):
            pass
        await timing.measured_request(endpoint, "batch-reuse", "issue", {"app": app, "headers": []}, None, send)

    async def outside(_scope, _receive, _send):
        assert tickets.current.get() is None

    async def run():
        await asyncio.gather(*(one() for _ in range(owners)))
        for mode, route in (("batch-reuse", "redeem"), ("batch-reuse", "validate"), ("startup", "issue")):
            await timing.measured_request(outside, mode, route, {"app": app, "headers": []}, None, None)

    asyncio.run(run())
    assert len(set(handles)) == len(db) == owners and all(conn.closed for conn in handles)
