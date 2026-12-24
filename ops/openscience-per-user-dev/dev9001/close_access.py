"""Close an installed dev-9001 authority. No connection, startup or enable path."""
from dataclasses import dataclass
from pathlib import PurePosixPath
import re

import runtime_db
from app.dev9001_config import read_roster


@dataclass(frozen=True)
class Target:
    """Independently pinned values for the maintenance connection and installation."""
    socket_dir: str
    system_identifier: str
    database_oid: int
    plan_sha256: str
    catalog_sha256: str


@dataclass(frozen=True)
class Closure:
    environment_changed: bool
    bindings_closed: int
    handoffs_revoked: int


def _target(conn, target):
    if (not isinstance(target, Target)
            or not isinstance(target.socket_dir, str) or not target.socket_dir.startswith("/")
            or target.socket_dir.startswith("//") or ".." in PurePosixPath(target.socket_dir).parts
            or str(PurePosixPath(target.socket_dir)) != target.socket_dir
            or not isinstance(target.system_identifier, str)
            or not re.fullmatch("[1-9][0-9]{0,19}", target.system_identifier)
            or type(target.database_oid) is not int or not 0 < target.database_oid < 2**32
            or any(not isinstance(pin, str) or not re.fullmatch("[a-f0-9]{64}", pin)
                   or pin == "0" * 64 for pin in (target.plan_sha256, target.catalog_sha256))):
        raise ValueError("Invalid development maintenance target")
    if (conn.info.transaction_status != runtime_db.TransactionStatus.IDLE
            or conn.info.host != target.socket_dir or conn.info.port != 5432
            or conn.info.dbname != "nexpoly_dev"):
        raise ValueError("Expected an idle connection to the pinned development socket")


def _installation(conn, target):
    if runtime_db.reviewed._catalog_digest(conn) != target.catalog_sha256:
        raise ValueError("Unexpected development authority catalog")
    ledger = [(name, checksum, target.catalog_sha256)
              for name, checksum in (*runtime_db.EXTENSIONS, runtime_db.RUNTIME)]
    if conn.execute("""SELECT version, checksum, catalog_sha256
                         FROM openscience_m2.dev9001_migrations ORDER BY version""").fetchall() != ledger:
        raise ValueError("Unexpected development extension ledger")
    # The original catalog includes trigger definitions. Also reject rules
    # or inheritance that could redirect writes outside the installed tables.
    if conn.execute("""
        SELECT count(*)=3 AND bool_and(relkind='r' AND NOT relhasrules AND NOT relhassubclass)
          FROM pg_class WHERE oid IN ('openscience_m2.environments'::regclass,
               'openscience_m2.workspace_bindings'::regclass, 'openscience_m2.handoffs'::regclass)
    """).fetchone() != (True,):
        raise ValueError("Unexpected authority write targets")


def _state(conn, roster, control):
    switches = conn.execute("SELECT environment,enabled FROM ONLY openscience_m2.environments").fetchall()
    bindings = conn.execute("""SELECT environment,user_id,workspace_user_id,is_control,enabled
             FROM ONLY openscience_m2.workspace_bindings ORDER BY user_id""").fetchall()
    if (len(switches) != 1 or switches[0][0] != "dev-9001" or type(switches[0][1]) is not bool
            or [row[:4] for row in bindings] != [
                ("dev-9001", uid, str(uid), str(uid) == control) for uid in roster]
            or any(type(row[4]) is not bool or (row[3] and row[4]) for row in bindings)):
        raise ValueError("Unexpected development switches or bindings")
    total, live = conn.execute("""SELECT count(*), count(*) FILTER (WHERE revoked_at IS NULL)
            FROM ONLY openscience_m2.handoffs WHERE environment='dev-9001'""").fetchone()
    return switches[0][1], sum(row[4] for row in bindings), total, live


def close_access(conn, plan: bytes, *, target: Target) -> Closure:
    """Close only existing dev-9001 access and check revocation before commit.

    The caller owns the idle local psycopg connection and has independently
    verified the 9001 database container. This does not drain other writers.
    """
    _target(conn, target)
    if not isinstance(plan, bytes) or not 0 < len(plan) <= 65536:
        raise ValueError("Expected the original development plan bytes")
    owners, control = read_roster(plan, target.plan_sha256)
    roster = runtime_db._roster(owners, control)
    runtime_db._scripts()
    with conn.transaction():
        # Take a fresh snapshot after waiting for earlier issuers to finish.
        conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        conn.execute("SET LOCAL search_path=pg_catalog,pg_temp")
        conn.execute("SET LOCAL lock_timeout='5s'")
        conn.execute("SET LOCAL statement_timeout='60s'")
        identity = conn.execute("""
            SELECT system_identifier::text, d.oid
              FROM pg_control_system() CROSS JOIN pg_database d
             WHERE d.datname=current_database() AND d.datname='nexpoly_dev'
               AND inet_server_addr() IS NULL AND current_setting('session_replication_role')='origin'
        """).fetchone()
        if identity != (target.system_identifier, target.database_oid):
            raise ValueError("Unexpected database identity or disabled triggers")
        runtime_db._preflight(conn, roster, create=False)
        conn.execute("""LOCK TABLE openscience_m2.dev9001_migrations, openscience_m2.environments,
            openscience_m2.workspace_bindings, openscience_m2.handoffs IN EXCLUSIVE MODE""")
        conn.execute("""LOCK TABLE openscience_m3.operations, openscience_m3.delegations,
            openscience_m4.model_requests IN SHARE MODE""")
        _installation(conn, target)
        enabled, count, total, live = _state(conn, roster, control)
        if enabled or count:
            changed = conn.execute("""UPDATE ONLY openscience_m2.environments SET enabled=false
                    WHERE environment='dev-9001' AND enabled""").rowcount
            closed = conn.execute("""UPDATE ONLY openscience_m2.workspace_bindings SET enabled=false
                    WHERE environment='dev-9001' AND enabled AND NOT is_control""").rowcount
            if changed != int(enabled) or closed != count:
                raise ValueError("Development switch update mismatch")
        if _state(conn, roster, control) != (False, 0, total, 0):
            raise ValueError("Incomplete closure or handoff revocation")
        _installation(conn, target)
    return Closure(enabled, count, live)
