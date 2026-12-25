"""Fast development extension checks. Real SQL runs in verify_runtime_db_pg16.py."""
from pathlib import Path
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest

import runtime_db as db


def test_extension_allowlist_and_checksums(monkeypatch):
    seen = []
    read = Path.read_bytes

    def tracked(path):
        seen.append(path.name)
        return read(path)

    monkeypatch.setattr(Path, "read_bytes", tracked)
    bodies = db._scripts()
    assert [name[:4] for name in seen[:-1]] == [
        "0001", "0002", "0003", "0004", "0005", "0006", "0008", "0009", "0012"]
    assert seen[-1] == "runtime_db.sql"
    assert len(bodies) == 10
    for body in bodies:
        assert "BEGIN;" not in body and "COMMIT;" not in body
        assert "INSERT INTO auth.users" not in body and "CREATE ROLE" not in body
        assert "INSERT INTO governance.schema_migrations" not in body
    monkeypatch.setattr(db, "RUNTIME", (db.RUNTIME[0], "0" * 64))
    with pytest.raises(ValueError, match="checksum"):
        db._scripts()


def test_only_complete_distinct_canonical_roster_is_accepted():
    users = [str(uuid4()) for _ in range(21)]
    owners, control = frozenset(users[:20]), users[20]
    assert db._roster(owners, control) == sorted(map(UUID, users))
    conn = Mock()
    for invalid, excluded in (
        (frozenset(users[:19]), control), (frozenset(users), control), (owners, users[0]),
        (owners, str(UUID(int=1))), (owners, str(UUID(int=0))), (owners, "malformed"),
        (owners, UUID(control)), (owners, "{" + control + "}"), (set(owners), control),
        ((owners - {users[0]}) | {"bad"}, control),
    ):
        with pytest.raises(ValueError):
            db.install(conn, invalid, excluded)
    conn.transaction.assert_not_called()
    conn.execute.assert_not_called()


@pytest.mark.parametrize("failed", ["target", "ledger", "namespace", "roles", "user"])
def test_preflight_rejects_wrong_target_legacy_extensions_and_incomplete_accounts(failed):
    roster = sorted(uuid4() for _ in range(21))
    ledger = [(row["version"], row["checksum"]) for row in db.reviewed.registered_retrosynthesis_ledger()]

    def query(statement, *args):
        result = Mock()
        if "current_database()" in statement:
            result.fetchone.return_value = (failed != "target",)
        elif "SELECT version,checksum" in statement:
            result.fetchall.return_value = ledger[:-1] if failed == "ledger" else ledger
        elif "SELECT nspname" in statement:
            result.fetchall.return_value = [("openscience_m2",)] if failed == "namespace" else []
        elif "pg_default_acl" in statement:
            result.fetchone.return_value = (failed == "roles",)
        elif "FROM auth.users" in statement:
            selected = roster[:-1] if failed == "user" else roster
            result.fetchall.return_value = [(user,) for user in selected]
        else:
            assert statement.startswith(("SELECT pg_advisory_xact_lock", "LOCK TABLE"))
        return result

    with pytest.raises(ValueError):
        db._preflight(Mock(execute=query), roster, True)


def test_cannot_nest_a_partial_install():
    conn = Mock()
    conn.info.transaction_status = db.TransactionStatus.INTRANS
    with pytest.raises(ValueError, match="idle"):
        db.install(conn, frozenset(str(uuid4()) for _ in range(20)), str(uuid4()))
    conn.transaction.assert_not_called()


@pytest.mark.parametrize("login", [
    "", False, 1, "public", "postgres", "nexpoly_auth", "nexpoly_service", "nexpoly_api", "nexpoly_dev",
    "m2_admin", "pg_read_all_data", "control ", "Someone", "operator;reset role", "a" * 64,
])
def test_reject_invalid_control_login_before_any_statement(login):
    conn = Mock()
    owners, control = frozenset(str(uuid4()) for _ in range(20)), str(uuid4())
    for operation in (db.install, db.verify_closed, db.restore_ledger_acl):
        with pytest.raises(ValueError, match="control login"):
            operation(conn, owners, control, control_login=login)
    conn.transaction.assert_not_called()
    conn.execute.assert_not_called()


def test_control_reader_is_optional_and_cannot_be_ambiguous():
    conn = Mock()
    conn.execute.return_value.fetchall.return_value = []
    db._control_access(conn, None, create=True)
    conn.execute.assert_called_once()
    with pytest.raises(ValueError, match="control login"):
        db._control_access(conn, "control_login", create=False)
    conn.execute.return_value.fetchall.return_value = [("first",), ("second",)]
    with pytest.raises(ValueError, match="control login"):
        db._control_access(conn, None, create=False)
