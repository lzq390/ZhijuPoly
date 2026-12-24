"""Install the M2 extensions and opt-in assistant schema only in disposable PG16.

The caller owns the connection and account lifecycle. No live database, seed
users, membership changes, feature activation or candidate runner are supported.
"""
from __future__ import annotations

from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from uuid import UUID

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "backend"), str(ROOT)]
from app.retrosynthesis_contract import registered_retrosynthesis_ledger

SQL = ROOT / "backend/migrations/openscience-dev"
EXTENSIONS = (
    ("0001_workspace_access", "434bab28672b094c3bb950775ee0df2a9ee43603cb703d5ff16a31e729059792"),
    ("0002_membership_revocation", "9bc4976ae52fa86ab87dc2154d1f50f57500481ed7abf6b860e44c5ab6ccc3fe"),
)
ASSISTANT_EXTENSIONS = (
    ("0003_native_delegation", "c1ba53d64c7af187f79ab4d30ae188f2a2cc15673b0a4891d0608721593c9858"),
    ("0004_workspace_generation", "f7f297c36e4cc1c852f045862d8573658a4864112c7165b378848c3c4bb0ebcb"),
    ("0005_adapter_scopes", "cdd9a61262c8cbf39055af65c8405cc9a37b7076e74c3179760ead19cca7eadd"),
    ("0006_m4_model", "a5b60c8ae2b687ccdb1cb411c14bae21f85e2184a00a42950ca617fb68609e59"),
    ("0008_m4_model_retry", "ff613ab42fe17be426f57e892559a6d7940b1bcb4fead599a563f4faf0f820c9"),
    ("0009_m4_model_generation", "c15b50843cfdb6202789ea004e545665a9ce73a07144965465c0b4ffce25d62d"),
    ("0013_dev9001_disposable_assistant", "6d2bceb3dbb3db27e9011a466872afebc09d1ee81b5409e480ee549c9e6efd20"),
)


def _script(version, checksum):
    source = (SQL / f"{version}.sql").read_bytes()
    if sha256(source).hexdigest() != checksum:
        raise ValueError("Unrecognized M2 extension checksum")
    # The reviewed scripts each own one outer transaction. Keep the PL/pgSQL
    # BEGIN/END blocks intact and execute the verified bytes without rereading.
    _, marker, body = source.decode().partition("\nBEGIN;\n")
    if not marker or not body.endswith("\nCOMMIT;\n"):
        raise ValueError("Unexpected M2 transaction wrapper")
    return body.removesuffix("\nCOMMIT;\n")


def _catalog_digest(conn):
    # Include grants down to individual UPDATE columns, definer routines,
    # forced RLS, and the revocation triggers on auth/billing as well as M2.
    rows = conn.execute("""
        WITH ns AS (SELECT oid FROM pg_namespace WHERE nspname IN ('openscience_m2','openscience_m3','openscience_m4')),
             rel AS (SELECT * FROM pg_class WHERE relnamespace IN (SELECT oid FROM ns))
        SELECT 'schema', nspname::text, json_build_array(nspowner, nspacl)::text
          FROM pg_namespace WHERE oid IN (SELECT oid FROM ns)
        UNION ALL
        SELECT 'relation', relname, json_build_array(relowner, relkind, relacl,
               relrowsecurity, relforcerowsecurity)::text FROM rel
        UNION ALL
        SELECT 'column', relname, json_build_array(attname, attacl, atttypid, attnotnull,
               pg_get_expr(d.adbin, d.adrelid))::text
          FROM rel JOIN pg_attribute a ON a.attrelid=rel.oid AND a.attnum>0
          LEFT JOIN pg_attrdef d ON d.adrelid=a.attrelid AND d.adnum=a.attnum
        UNION ALL
        SELECT 'constraint', conname, pg_get_constraintdef(oid)
          FROM pg_constraint WHERE connamespace IN (SELECT oid FROM ns)
        UNION ALL
        SELECT 'policy', policyname, row_to_json(p)::text
          FROM pg_policies p WHERE schemaname IN ('openscience_m2','openscience_m3','openscience_m4')
        UNION ALL
        SELECT 'function', proname, json_build_array(proowner, proacl, pg_get_functiondef(oid))::text
          FROM pg_proc WHERE pronamespace IN (SELECT oid FROM ns)
        UNION ALL
        SELECT 'trigger', tgname, json_build_array(tgenabled, pg_get_triggerdef(t.oid))::text
          FROM pg_trigger t JOIN pg_proc p ON p.oid=t.tgfoid
         WHERE NOT tgisinternal AND (p.pronamespace IN (SELECT oid FROM ns)
            OR tgrelid IN (SELECT oid FROM rel) OR starts_with(tgname,'openscience_'))
        UNION ALL
        SELECT 'authority', rolname, json_build_array(rolcanlogin, rolinherit,
               pg_has_role(oid,'nexpoly_auth','USAGE'))::text
          FROM pg_roles WHERE NOT rolsuper AND pg_has_role(oid,'nexpoly_auth','MEMBER')
    """).fetchall()
    return sha256(json.dumps(sorted(rows)).encode()).hexdigest()


def _preflight(conn, owners):
    target = conn.execute("""
        SELECT current_database(), inet_server_addr(), session_user, current_user,
               current_setting('is_superuser'), current_setting('server_version_num')::int / 10000
    """).fetchone()
    if target != ("nexpoly_dev9001_test", None, "m2_admin", "m2_admin", "on", 16):
        raise ValueError("Expected the disposable PG16 administrator over a private Unix socket")
    conn.execute("SELECT pg_advisory_xact_lock(hashtext('openscience_m2_development_extensions'))")
    conn.execute("LOCK TABLE governance.schema_migrations IN SHARE ROW EXCLUSIVE MODE")
    expected = [(r["version"], r["checksum"]) for r in registered_retrosynthesis_ledger()]
    actual = conn.execute("SELECT version,checksum FROM governance.schema_migrations ORDER BY version").fetchall()
    if actual != expected:
        raise ValueError("Expected the exact platform ledger through 0026")
    if conn.execute("""
        SELECT EXISTS(SELECT FROM pg_default_acl WHERE defaclrole=current_user::regrole)
            OR EXISTS(SELECT FROM pg_event_trigger)
            OR EXISTS(SELECT FROM pg_roles WHERE rolname IN ('nexpoly_auth','nexpoly_service','nexpoly_api')
                      AND (rolcanlogin OR rolsuper OR rolbypassrls OR rolcreaterole))
            OR EXISTS(SELECT FROM pg_roles WHERE NOT rolsuper AND pg_has_role(oid,'nexpoly_auth','MEMBER')
                      AND (rolbypassrls OR rolcreaterole OR pg_has_role(oid,'nexpoly_api','MEMBER')
                           OR pg_has_role(oid,'nexpoly_service','MEMBER')))
            OR EXISTS(SELECT FROM pg_roles WHERE NOT rolsuper AND rolcanlogin AND
                      (pg_has_role(oid,'pg_read_all_data','MEMBER') OR pg_has_role(oid,'pg_write_all_data','MEMBER')))
    """).fetchone()[0]:
        raise ValueError("Unexpected role, default privileges or event triggers")
    rows = conn.execute("""
        SELECT user_id FROM auth.users WHERE user_id=ANY(%s::uuid[]) AND status='active' AND NOT is_system
         ORDER BY user_id FOR SHARE
    """, (owners,)).fetchall()
    if [row[0] for row in rows] != owners:
        raise ValueError("All workspace owners must be existing active non-system users")


def install(conn, owners: list[UUID], *, assistant=False) -> None:
    """Install once, or verify the exact same roster without changing either switch."""
    _check(conn, owners, create=True, assistant=assistant)


def export_members(conn, owners: list[UUID], *, assistant=False) -> dict:
    """Export only verified, closed bindings in the operator's explicit role order."""
    if not isinstance(owners, list) or len(owners) not in (2, 21):
        raise ValueError("Expected 2 or 21 workspace owners")
    bindings = _check(conn, owners, create=False, assistant=assistant)
    return {"environment": "dev-9001", "members": [
        {"user_id": str(user), "workspace_user_id": bindings[user]} for user in owners
    ]}


def _check(conn, owners, *, create, assistant):
    if (not isinstance(owners, list) or not 1 <= len(owners) <= 21
            or not all(isinstance(owner, UUID) for owner in owners) or len(set(owners)) != len(owners)):
        raise ValueError("Expected 1–21 distinct UUID owners")
    owners = sorted(owners)
    if assistant and (os.getenv("DEV9001_DISPOSABLE_CI") != "1" or os.getenv("DEV9001_CHAIN_ASSISTANT") != "1"
                      or len(owners) not in (2, 21)):
        raise ValueError("Requires explicit disposable assistant CI")
    extensions = EXTENSIONS + (ASSISTANT_EXTENSIONS if assistant else ())
    scripts = [_script(*item) for item in extensions]
    with conn.transaction():
        previous = conn.execute("SHOW search_path").fetchone()[0]
        conn.execute("SET LOCAL search_path = pg_catalog, pg_temp")
        _preflight(conn, owners)
        namespaces = conn.execute("""
            SELECT nspname FROM pg_namespace WHERE starts_with(nspname,'openscience_') ORDER BY nspname
        """).fetchall()
        allowed = [("openscience_m2",)] + ([("openscience_m3",), ("openscience_m4",)] if assistant else [])
        if namespaces and namespaces != allowed:
            raise ValueError("Unexpected OpenScience extension namespaces")
        fresh = not namespaces
        if fresh and not create:
            raise ValueError("No installed 9001 bindings to export")
        if fresh:
            for script in scripts:
                conn.execute(script)
            conn.execute("""CREATE TABLE openscience_m2.dev9001_migrations(
                version text PRIMARY KEY, checksum text NOT NULL, catalog_sha256 text NOT NULL)""")
        elif not conn.execute("SELECT to_regclass('openscience_m2.dev9001_migrations')").fetchone()[0]:
            raise ValueError("Unmanaged M2 extension")
        conn.execute("""LOCK TABLE openscience_m2.dev9001_migrations, openscience_m2.environments,
                        openscience_m2.workspace_bindings, openscience_m2.handoffs IN SHARE MODE""")
        if assistant:
            conn.execute("""LOCK TABLE openscience_m3.operations, openscience_m3.delegations,
                            openscience_m4.model_requests IN SHARE MODE""")
        digest = _catalog_digest(conn)
        expected = [(version, checksum, digest) for version, checksum in extensions]
        if fresh:
            for entry in expected:
                conn.execute("INSERT INTO openscience_m2.dev9001_migrations VALUES (%s,%s,%s)", entry)
            conn.execute("INSERT INTO openscience_m2.environments VALUES ('dev-9001',false)")
            conn.execute("""INSERT INTO openscience_m2.workspace_bindings
                SELECT 'dev-9001', id, id::text, false FROM unnest(%s::uuid[]) AS owners(id)""", (owners,))
        if conn.execute("""SELECT version,checksum,catalog_sha256 FROM openscience_m2.dev9001_migrations
                            ORDER BY version""").fetchall() != expected:
            raise ValueError("M2 migration ledger, grants or schema drift")
        envs = conn.execute("SELECT environment FROM openscience_m2.environments").fetchall()
        bindings = conn.execute("""SELECT environment,user_id,workspace_user_id
            FROM openscience_m2.workspace_bindings ORDER BY user_id""").fetchall()
        if envs != [("dev-9001",)] or bindings != [("dev-9001", owner, str(owner)) for owner in owners]:
            raise ValueError("Unexpected M2 environment or workspace bindings")
        if not create and conn.execute("""
            SELECT EXISTS (SELECT FROM openscience_m2.environments WHERE enabled)
                OR EXISTS (SELECT FROM openscience_m2.workspace_bindings WHERE enabled)
        """).fetchone()[0]:
            raise ValueError("Export requires disabled environment and workspace bindings")
        conn.execute("SELECT set_config('search_path', %s, true)", (previous,))
        return {user: workspace for _, user, workspace in bindings}
