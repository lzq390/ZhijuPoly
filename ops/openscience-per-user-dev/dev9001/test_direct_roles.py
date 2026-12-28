"""Synthetic pre-extension maintenance checks. Tests never connect to a database."""

from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace

import direct_roles as roles
import psycopg
import pytest

TARGET = roles.Target("/private/pg", "7165340128987654321", 16384, "offline", "a" * 40)
LAB, CONTROL = roles.plan(TARGET.role_revision)
LAB_TOKEN, CONTROL_TOKEN = b"L" * 48, b"C" * 48


class Session:
    def __init__(self, *, fault=None, count=0):
        self.info = SimpleNamespace(
            transaction_status=roles.TransactionStatus.IDLE,
            host=TARGET.socket_dir,
            port=5432,
            dbname="nexpoly_dev",
            user="offline",
        )
        self.pgconn = self
        self.fault = fault
        self.count = count
        self.statements = []
        self.outcome = None

    @contextmanager
    def transaction(self):
        self.outcome = "rollback"
        yield
        self.outcome = "commit"

    @staticmethod
    def encrypt_password(secret, login, algorithm):
        assert (secret, login) in ((LAB_TOKEN, LAB.encode()), (CONTROL_TOKEN, CONTROL.encode()))
        assert algorithm == b"scram-sha-256"
        return b"synthetic-verifier"

    def execute(self, statement, params=None):
        if not isinstance(statement, str):
            statement = statement.as_string()
        q = " ".join(statement.split())
        self.statements.append(q)
        if q.startswith(("SET ", "SELECT pg_advisory", "GRANT ", "CREATE ROLE ")):
            if self.fault == "second" and q.startswith("CREATE ROLE") and CONTROL in q:
                raise psycopg.OperationalError(q)
            return
        if "FROM pg_control_system()" in q:
            assert "current_user=session_user" in q and "inet_server_addr() IS NULL" in q
            one = (
                TARGET.system_identifier,
                TARGET.database_oid + int(self.fault == "oid"),
                TARGET.operator,
                self.fault != "capability",
            )
        elif "FROM pg_event_trigger" in q:
            one = (self.fault != "schema",)
        elif "FROM governance.schema_migrations" in q:
            ledger = [
                (r["version"], r["checksum"]) for r in roles.runtime_db.reviewed.registered_retrosynthesis_ledger()
            ]
            return SimpleNamespace(fetchall=lambda: ledger[:-1] if self.fault == "ledger" else ledger)
        elif "FROM pg_auth_members" in q:
            one = (self.fault != "membership" and (self.count == 2 or self.created()),)
        elif "aclexplode" in q:
            rows = [(k, *item, False) for k, grants in roles.plan(TARGET.role_revision).items() for item in grants]
            if self.fault == "extra":
                rows.append((None, "table", "auth.users", "SELECT", False))
            if self.fault == "missing":
                rows.pop()
            return SimpleNamespace(fetchall=lambda: rows)
        else:
            assert q.startswith("SELECT count(*) FROM pg_roles") and params == ([LAB, CONTROL],)
            one = (self.count,)
        return SimpleNamespace(fetchone=lambda: one)

    def created(self):
        return sum(s.startswith("CREATE ROLE ") for s in self.statements) == 2


def install(session, target=TARGET, lab=LAB_TOKEN, control=CONTROL_TOKEN):
    return roles.install(session, target=target, lab_password=lab, control_password=control)


def test_direct_role_plan_and_install():
    session = Session()
    assert install(session) == "verified" and session.created() and session.outcome == "commit"
    joined = " ".join(session.statements)
    assert all(secret.decode() not in joined for secret in (LAB_TOKEN, CONTROL_TOKEN))
    assert joined.count("NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS") == 2
    grants = [q for q in session.statements if q.startswith("GRANT ")]
    assert sum(q.startswith("GRANT INSERT (") and q.endswith(f'TO "{LAB}"') for q in grants) == 10
    assert sum(q.startswith("GRANT UPDATE (") and q.endswith(f'TO "{CONTROL}"') for q in grants) == 6
    assert sum(q.startswith("GRANT SELECT (") and q.endswith(f'TO "{CONTROL}"') for q in grants) == 3
    assert not any(
        any(text in q for text in ('"id"', "SEQUENCE", "WITH GRANT OPTION", "openscience_")) for q in grants
    )


@pytest.mark.parametrize("count,result", [(0, "absent"), (2, "verified")])
def test_inspect_is_read_only_and_install_never_adopts_existing(count, result):
    session = Session(count=count)
    assert roles.inspect(session, target=TARGET) == result
    assert session.statements[0] == "SET TRANSACTION READ ONLY"
    assert not any(s.startswith(("GRANT ", "CREATE ", "ALTER ", "DROP ")) for s in session.statements)
    for n in (1, 2):
        existing = Session(count=n)
        with pytest.raises(ValueError, match="already exists"):
            install(existing)
        assert not any(s.startswith("CREATE ") for s in existing.statements)
    with pytest.raises(ValueError):
        roles.inspect(Session(count=1), target=TARGET)


@pytest.mark.parametrize(
    "fault", ["oid", "capability", "schema", "ledger", "second", "membership", "extra", "missing"]
)
def test_failure_rolls_back_both_logins(fault):
    session = Session(fault=fault)
    with pytest.raises(ValueError) as exc:
        install(session)
    assert session.outcome == "rollback"
    assert "synthetic-verifier" not in str(exc.value)
    if fault in ("oid", "capability", "schema", "ledger"):
        assert not any(s.startswith("CREATE ") for s in session.statements)


def test_fail_before_sql_on_unpinned_inputs():
    session = Session()
    for change in (
        {"socket_dir": "/private/../pg"},
        {"role_revision": "a" * 7},
        {"system_identifier": ""},
        {"database_oid": True},
        {"operator": "other"},
        {"operator": "m2_admin"},
    ):
        with pytest.raises(ValueError):
            install(session, replace(TARGET, **change))
    for token in (b"short", b"\x00" * 36, None, "a" * 40, CONTROL_TOKEN):
        with pytest.raises(ValueError):
            install(session, lab=token)
    for key, value in (
        ("transaction_status", roles.TransactionStatus.INTRANS),
        ("host", "127.0.0.1"),
        ("port", 15532),
        ("dbname", "other"),
    ):
        session = Session()
        setattr(session.info, key, value)
        with pytest.raises(ValueError):
            install(session)
        assert session.statements == []
