"""Real role/transaction boundaries and bounded checkout for the opt-in API pools."""
import json
import os
from dataclasses import replace
from time import monotonic, sleep
from uuid import uuid4

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from app.auth.context import Identity, service_context, user_context
from app.auth.service import AuthService
from app.auth.settings import AuthSettings
from app.postgres_database import PostgresUnavailableError, postgres_connection, runtime_postgres_connection
from app.postgres_pool import close_runtime_pools
from test_auth_isolation import auth_database


@pytest.fixture
def settings(auth_database, monkeypatch):
    close_runtime_pools()
    monkeypatch.setenv("NEXPOLY_DB_POOL_ENABLED", "1")
    for role in ("APP", "AUTH", "SERVICE"):
        monkeypatch.setenv("NEXPOLY_DB_POOL_" + role + "_MAX", "1")
    monkeypatch.setenv("NEXPOLY_DB_POOL_TIMEOUT_SECONDS", "0.25")
    try:
        yield AuthSettings(application_dsn=auth_database["api"], auth_dsn=auth_database["auth"],
                           service_dsn=auth_database["service"])
    finally:
        close_runtime_pools()


def probe(connection):
    return connection.execute("""SELECT pg_backend_pid() AS pid, current_user AS role,
        nullif(current_setting('app.user_id', true), '') AS owner, txid_current() AS tx,
        current_setting('application_name') AS name""").fetchone()


def test_same_physical_session_clears_state_and_rebinds_owner(settings):
    a, b = Identity(str(uuid4())), Identity(str(uuid4()))
    with user_context(a, settings), runtime_postgres_connection(settings.application_dsn) as connection:
        before = probe(connection)
        assert before["owner"] == a.user_id
        connection.execute("SET SESSION application_name = 'previous-borrower'")
        connection.execute("SELECT pg_advisory_lock(27891233)")
    with user_context(b, settings), runtime_postgres_connection(settings.application_dsn) as connection:
        after = probe(connection)
        assert (after["pid"], after["owner"], after["name"]) == (before["pid"], b.user_id, "nexpoly_pool_app")
        assert after["tx"] != before["tx"]
        assert not connection.execute("""SELECT 1 FROM pg_locks WHERE locktype='advisory'
            AND pid=pg_backend_pid()""").fetchone()
    with user_context(b, settings), pytest.raises(psycopg.errors.DivisionByZero):
        with runtime_postgres_connection(settings.application_dsn) as connection:
            connection.execute("SELECT 1/0")
    with user_context(a, settings), runtime_postgres_connection(settings.application_dsn, readonly_snapshot=True) as connection:
        restored = probe(connection)
        assert (restored["pid"], restored["owner"]) == (before["pid"], a.user_id)
        assert connection.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"] == "on"
    auth = AuthService(settings)
    with auth.connection() as connection:
        auth_row = probe(connection)
    with service_context(settings), runtime_postgres_connection(settings.application_dsn) as connection:
        service_row = probe(connection)
    assert [r["role"] for r in (before, auth_row, service_row)] == [
        conninfo_to_dict(d)["user"] for d in (settings.application_dsn, settings.auth_dsn, settings.service_dsn)]
    assert len({r["pid"] for r in (before, auth_row, service_row)}) == 3
    assert auth_row["owner"] is None and service_row["owner"] is None
    with user_context(a, settings), postgres_connection(settings.application_dsn) as dedicated:
        assert probe(dedicated)["pid"] != before["pid"]


def test_saturated_pool_times_out_and_recovers(settings, caplog):
    with user_context(Identity(str(uuid4())), settings):
        with runtime_postgres_connection(settings.application_dsn) as held:
            previous = probe(held)
            start = monotonic()
            with pytest.raises(PostgresUnavailableError), runtime_postgres_connection(settings.application_dsn):
                pytest.fail("A second checkout exceeded the one-connection budget")
            assert 0.15 < monotonic() - start < 3
        with runtime_postgres_connection(settings.application_dsn) as fresh:
            assert probe(fresh)["pid"] == previous["pid"]
    with caplog.at_level("INFO", logger="uvicorn.error"):
        close_runtime_pools()
    lines = [json.loads(r.getMessage()) for r in caplog.records if "postgres_pool_shutdown" in r.getMessage()]
    assert len(lines) == 1
    row = lines[0]
    assert set(row) == {"event", "role", "pool_size", "pool_max", "pool_available", "requests_num", "requests_waiting",
                        "requests_queued", "requests_wait_ms", "requests_errors"}
    assert (row["role"], row["pool_size"], row["pool_max"], row["requests_errors"]) == ("app", 1, 1, 1)
    assert row["requests_queued"] >= 1 and row["requests_wait_ms"] >= 150


def test_first_request_after_database_idle_timeout_reconnects(settings, auth_database):
    dsn = make_conninfo(settings.application_dsn, options="-c idle_session_timeout=250ms")
    owner = Identity(str(uuid4()))
    with user_context(owner, replace(settings, application_dsn=dsn)):
        with runtime_postgres_connection(dsn) as connection:
            old_pid = probe(connection)["pid"]
        with psycopg.connect(auth_database["admin"], autocommit=True) as inspector:
            deadline = monotonic() + 5
            while inspector.execute("SELECT 1 FROM pg_stat_activity WHERE pid=%s", (old_pid,)).fetchone():
                assert monotonic() < deadline, "Idle test connection did not expire"
                sleep(0.03)
        with runtime_postgres_connection(dsn) as connection:
            recovered = probe(connection)
        assert recovered["pid"] != old_pid and recovered["owner"] == owner.user_id


@pytest.mark.skipif(not hasattr(os, "fork"), reason="fork is unavailable")
def test_forked_worker_opens_own_pool_without_closing_parent(settings):
    owner = Identity(str(uuid4()))
    with user_context(owner, settings), runtime_postgres_connection(settings.application_dsn) as c:
        parent_pid = probe(c)["pid"]
    child = os.fork()
    if child == 0:
        try:
            with user_context(owner, settings), runtime_postgres_connection(settings.application_dsn) as c:
                assert probe(c)["pid"] != parent_pid
            close_runtime_pools()
        except BaseException:
            os._exit(1)
        os._exit(0)
    assert os.waitpid(child, 0)[1] == 0
    with user_context(owner, settings), runtime_postgres_connection(settings.application_dsn) as c:
        assert probe(c)["pid"] == parent_pid
