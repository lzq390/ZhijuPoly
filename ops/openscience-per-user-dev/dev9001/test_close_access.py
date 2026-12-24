"""Synthetic idle-connection tests. No database or credentials are used."""
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
import json
from types import SimpleNamespace
from uuid import UUID

import pytest

from close_access import Closure, Target, close_access, runtime_db


def uuid(index):
    return str(UUID(int=index))


PLAN = json.dumps({
    "environment": "dev-9001", "deployment": "b" * 32, "backing_uuid": uuid(800),
    "low_mib": 99, "recover_mib": 100, "max_active": 20,
    "owners": {
        role: dict(environment="dev-9001", user_id=uuid(i), workspace=f"{i:032x}",
                   uid=210000 + i, gid=210000 + i, filesystem_uuid=uuid(100 + i))
        for i, role in enumerate("abcdefghijklmnopqrstu", start=10)
    },
}).encode()
TARGET = Target("/tmp/test-pg", "7201234567890123456", 16384, sha256(PLAN).hexdigest(), "b" * 64)


class Connection:
    def __init__(self, fault):
        self.fault = fault
        self.info = SimpleNamespace(transaction_status=runtime_db.TransactionStatus.IDLE,
                                    host=TARGET.socket_dir, port=5432, dbname="nexpoly_dev")
        self.outcome = None
        self.state = (True, 2, 3)
        self.updates = []
        self.locks = 0

    @contextmanager
    def transaction(self):
        original = self.state
        try:
            yield
        except Exception:
            self.outcome = "rollback"
            self.state = original
            raise
        self.outcome = "commit"

    def execute(self, sql):
        sql = " ".join(sql.split())
        enabled, active, live = self.state
        if sql.startswith("SET "):
            return
        if "pg_control_system()" in sql:
            assert "session_replication_role')='origin'" in sql and "inet_server_addr() IS NULL" in sql
            row = (TARGET.system_identifier, TARGET.database_oid + int(self.fault == "identity"))
            return SimpleNamespace(fetchone=lambda: row)
        if sql.startswith("LOCK TABLE"):
            self.locks += 1
            return
        if "FROM openscience_m2.dev9001_migrations" in sql:
            ledger = [(v, checksum, TARGET.catalog_sha256)
                      for v, checksum in (*runtime_db.EXTENSIONS, runtime_db.RUNTIME)]
            return SimpleNamespace(fetchall=lambda: ledger[:-1] if self.fault == "ledger" else ledger)
        if "FROM pg_class" in sql:
            return SimpleNamespace(fetchone=lambda: (self.fault != "rule",))
        if sql.startswith("SELECT environment,enabled"):
            rows = [("dev-9001", enabled)]
            if self.fault == "foreign":
                rows.append(("dev-other", True))
            return SimpleNamespace(fetchall=lambda: rows)
        if sql.startswith("SELECT environment,user_id"):
            rows = [("dev-9001", UUID(int=i), uuid(i), i == 30, i < 10 + active) for i in range(10, 31)]
            if self.fault == "control":
                rows[-1] = (*rows[-1][:-1], True)
            elif self.fault == "binding":
                rows[0] = (*rows[0][:2], uuid(420), False, True)
            return SimpleNamespace(fetchall=lambda: rows)
        if "count(*) FILTER (WHERE revoked_at IS NULL)" in sql:
            total = 10 - int(self.fault == "removed" and bool(self.updates))
            return SimpleNamespace(fetchone=lambda: (total, live))
        assert self.locks >= 2 and "SET enabled=false WHERE environment='dev-9001' AND enabled" in sql
        self.updates.append(sql)
        if sql.startswith("UPDATE ONLY openscience_m2.environments "):
            self.state = False, active, live if self.fault == "trigger" else 0
            return SimpleNamespace(rowcount=int(enabled))
        assert sql.startswith("UPDATE ONLY openscience_m2.workspace_bindings ") and "AND NOT is_control" in sql
        self.state = False, 0, live
        return SimpleNamespace(rowcount=active + int(self.fault == "changed"))


@pytest.fixture
def connection(monkeypatch):
    def preflight(conn, roster, *, create):
        assert not create and roster == [UUID(int=i) for i in range(10, 31)]
        if conn.fault == "preflight":
            raise ValueError("preflight")

    def catalog(conn):
        if conn.fault == "catalog" or (conn.fault == "late" and conn.updates):
            return "f" * 64
        return TARGET.catalog_sha256

    monkeypatch.setattr(runtime_db, "_preflight", preflight)
    monkeypatch.setattr(runtime_db.reviewed, "_catalog_digest", catalog)
    return Connection(None)


def test_closes_all_and_is_idempotent(connection):
    assert close_access(connection, PLAN, target=TARGET) == Closure(True, 2, 3)
    assert connection.state == (False, 0, 0) and connection.outcome == "commit"
    assert close_access(connection, PLAN, target=TARGET) == Closure(False, 0, 0)
    assert len(connection.updates) == 2


@pytest.mark.parametrize("fault", ["identity", "preflight", "ledger", "catalog", "rule",
                                   "foreign", "binding", "control", "trigger", "removed", "changed", "late"])
def test_invalid_input_or_incomplete_closure_rolls_back(connection, fault):
    connection.fault = fault
    with pytest.raises(ValueError):
        close_access(connection, PLAN, target=TARGET)
    assert connection.outcome == "rollback" and connection.state == (True, 2, 3)
    assert bool(connection.updates) == (fault in {"trigger", "removed", "changed", "late"})


def test_closed_but_unrevoked_is_not_a_success(connection):
    connection.state = False, 0, 1
    with pytest.raises(ValueError, match="revocation"):
        close_access(connection, PLAN, target=TARGET)
    assert not connection.updates and connection.outcome == "rollback"


def test_wrong_connection_or_plan_rejected_before_transaction(connection):
    for target in (replace(TARGET, socket_dir="/other"), replace(TARGET, socket_dir="localhost"),
                   replace(TARGET, database_oid=True), replace(TARGET, catalog_sha256=""),
                   replace(TARGET, plan_sha256="c" * 64)):
        with pytest.raises(ValueError):
            close_access(connection, PLAN, target=target)
    connection.info.transaction_status = runtime_db.TransactionStatus.INTRANS
    with pytest.raises(ValueError, match="idle"):
        close_access(connection, PLAN, target=TARGET)
    assert connection.outcome is None and not connection.updates
