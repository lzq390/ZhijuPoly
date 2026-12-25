"""Operator-only offline development extension. No connection or startup hooks.

Use install(conn, *read_roster(...)) once with an idle local maintenance
connection and the digest-verified roster. verify_closed takes the same
arguments. Neither function creates users, changes subscriptions or opens
the environment. Errors roll back the entire extension transaction.
"""
from hashlib import sha256
from pathlib import Path
import re
from uuid import UUID

from psycopg import sql
from psycopg.pq import TransactionStatus

import authority_db as reviewed

_NAMES = (
    "0001_workspace_access", "0002_membership_revocation", "0003_native_delegation",
    "0004_workspace_generation", "0005_adapter_scopes", "0006_m4_model",
    "0008_m4_model_retry", "0009_m4_model_generation",
)
_REVIEWED = dict(reviewed.EXTENSIONS + reviewed.ASSISTANT_EXTENSIONS)
EXTENSIONS = tuple((name, _REVIEWED[name]) for name in _NAMES) + (
    ("0012_m4_external_input", "54187c3df5c3ac25e8ae8a44f8bdbf9ad14f6b9450fdc1415eedb150f7d6c421"),
)
RUNTIME = ("runtime_db", "5192abec91ba0803aa60527c51f0ba1a245709cd9dcf82e8af11d803e27babce")
_SCHEMAS = [("openscience_m2",), ("openscience_m3",), ("openscience_m4",)]


def _scripts():
    bodies = [reviewed._script(*entry) for entry in EXTENSIONS]
    runtime = Path(__file__).with_suffix(".sql").read_bytes()
    if sha256(runtime).hexdigest() != RUNTIME[1]:
        raise ValueError("Unexpected development extension checksum")
    return [*bodies, runtime.decode()]


def _roster(owners, control):
    if (not isinstance(owners, frozenset) or len(owners) != 20 or not isinstance(control, str)
            or control in owners or any(not isinstance(value, str) or str(UUID(value)) != value
                                       or UUID(value).int <= 1 for value in (*owners, control))):
        raise ValueError("Expected 20 distinct workspace owners and one separate control")
    return sorted(UUID(value) for value in (*owners, control))


def _preflight(conn, roster, create):
    # The definer triggers must be able to revoke forced-RLS handoffs even
    # when the invoking login is not an authority role.
    valid = conn.execute("""
        SELECT current_database()='nexpoly_dev' AND current_user=session_user
               AND inet_server_addr() IS NULL AND NOT pg_is_in_recovery()
               AND current_setting('server_version_num')::int / 10000=16
               AND (rolsuper OR rolbypassrls) AND current_user<>'m2_admin'
          FROM pg_roles WHERE rolname=current_user
    """).fetchone()
    if valid != (True,):
        raise ValueError("Expected maintenance access to the dedicated local PG16 development database")
    conn.execute("SELECT pg_advisory_xact_lock(hashtext('openscience_m2_development_extensions'))")
    conn.execute("LOCK TABLE governance.schema_migrations IN SHARE ROW EXCLUSIVE MODE")
    expected = [(r["version"], r["checksum"]) for r in reviewed.registered_retrosynthesis_ledger()]
    actual = conn.execute("SELECT version,checksum FROM governance.schema_migrations ORDER BY version").fetchall()
    if len(expected) != 26 or actual != expected:
        raise ValueError("Expected the exact standard migration ledger through 0026")
    schemas = conn.execute("""
        SELECT nspname FROM pg_namespace WHERE starts_with(nspname, 'openscience_') ORDER BY nspname
    """).fetchall()
    if schemas != ([] if create else _SCHEMAS):
        raise ValueError("Unexpected OpenScience namespaces")
    if conn.execute("""
        SELECT EXISTS(SELECT FROM pg_default_acl WHERE defaclrole=current_user::regrole)
            OR EXISTS(SELECT FROM pg_event_trigger)
            OR (SELECT count(*) FROM pg_roles WHERE rolname IN ('nexpoly_auth','nexpoly_service','nexpoly_api')
                AND NOT (rolcanlogin OR rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb OR rolreplication)) <> 3
            OR EXISTS(SELECT FROM pg_roles WHERE NOT rolsuper AND pg_has_role(oid,'nexpoly_auth','MEMBER')
                      AND (rolbypassrls OR rolcreaterole OR pg_has_role(oid,'nexpoly_api','MEMBER')
                           OR pg_has_role(oid,'nexpoly_service','MEMBER')))
            OR EXISTS(SELECT FROM pg_roles WHERE NOT rolsuper AND rolcanlogin AND
                      (pg_has_role(oid,'pg_read_all_data','MEMBER') OR pg_has_role(oid,'pg_write_all_data','MEMBER')))
    """).fetchone() != (False,):
        raise ValueError("Unexpected role grants, default privileges or event triggers")
    rows = conn.execute("""
        SELECT user_id FROM auth.users WHERE user_id=ANY(%s::uuid[]) AND status='active'
          AND NOT is_system AND NOT must_change_password ORDER BY user_id FOR SHARE
    """, (roster,)).fetchall()
    if rows != [(uid,) for uid in roster]:
        raise ValueError("Expected 21 existing active non-system users with completed login setup")


def _control_access(conn, login, *, create):
    """Grant only the switch columns read by dev9001_host.Host.fence, before sealing the ACLs."""
    if create and login is not None:
        if not conn.execute("SELECT 1 FROM pg_roles WHERE rolname=%s AND rolcanlogin", (login,)).fetchone():
            raise ValueError("Missing development control login")
        role = sql.Identifier(login)
        conn.execute(sql.SQL("GRANT USAGE ON SCHEMA openscience_m2 TO {}").format(role))
        conn.execute(sql.SQL("GRANT SELECT(environment, enabled) ON openscience_m2.environments TO {}").format(role))
        conn.execute(sql.SQL("GRANT SELECT(environment, enabled, is_control) "
                             "ON openscience_m2.workspace_bindings TO {}").format(role))

    # Rediscover the grant on verification, including calls made with the old
    # three-argument API. Role attributes and memberships can drift without
    # changing any of the catalog ACLs.
    readers = conn.execute("""
        SELECT r.rolname FROM pg_namespace n, LATERAL aclexplode(n.nspacl) a
        JOIN pg_roles r ON r.oid=a.grantee
        WHERE n.nspname='openscience_m2' AND a.grantee<>n.nspowner
          AND r.rolname<>'nexpoly_auth' AND a.privilege_type='USAGE'
    """).fetchall()
    if login is None and not readers:
        return
    if len(readers) != 1 or (login is not None and readers != [(login,)]):
        raise ValueError("Unexpected development control login")
    valid = conn.execute("""
        WITH objects AS (
            SELECT c.oid, c.relkind
              FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
             WHERE NOT starts_with(n.nspname,'pg_') AND n.nspname<>'information_schema'
        )
        SELECT rolcanlogin AND NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolbypassrls OR rolreplication)
           AND NOT EXISTS (SELECT FROM pg_auth_members WHERE member=r.oid OR roleid=r.oid)
           AND NOT EXISTS (SELECT FROM pg_shdepend WHERE refclassid='pg_authid'::regclass
                           AND refobjid=r.oid AND deptype='o'
                           AND dbid IN (0, (SELECT oid FROM pg_database WHERE datname=current_database())))
           AND has_database_privilege(r.oid,current_database(),'CONNECT')
           AND NOT has_database_privilege(r.oid,current_database(),
                   'CREATE,CONNECT WITH GRANT OPTION,TEMPORARY WITH GRANT OPTION')
           AND has_schema_privilege(r.oid,'governance','USAGE')
           AND has_schema_privilege(r.oid,'polymerization_batch','USAGE')
           AND NOT EXISTS (
               SELECT FROM pg_namespace n WHERE NOT starts_with(n.nspname,'pg_')
                 AND n.nspname<>'information_schema' AND (
                     has_schema_privilege(r.oid,n.oid,'CREATE,USAGE WITH GRANT OPTION')
                     OR (n.nspname NOT IN ('public','governance','polymerization_batch','openscience_m2')
                         AND has_schema_privilege(r.oid,n.oid,'USAGE'))))
           AND NOT EXISTS (
               SELECT FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
                WHERE n.nspname IN ('public','governance','polymerization_batch','openscience_m2')
                  AND p.prosecdef AND has_function_privilege(r.oid,p.oid,'EXECUTE'))
           AND NOT EXISTS (
               SELECT FROM objects o WHERE CASE WHEN relkind='S' THEN
                   has_sequence_privilege(r.oid,o.oid,'USAGE,SELECT,UPDATE')
               WHEN relkind IN ('r','p','v','m','f') THEN
                   has_table_privilege(r.oid,o.oid,'UPDATE,DELETE,TRUNCATE,TRIGGER')
                   OR has_any_column_privilege(r.oid,o.oid,
                         'INSERT,REFERENCES,UPDATE WITH GRANT OPTION,SELECT WITH GRANT OPTION')
                   OR (has_any_column_privilege(r.oid,o.oid,'UPDATE')
                       AND o.oid<>'governance.deployment_control'::regclass)
                   OR (has_any_column_privilege(r.oid,o.oid,'SELECT') AND o.oid NOT IN
                      ('governance.deployment_control'::regclass,'polymerization_batch.worker_status'::regclass,
                       'openscience_m2.environments'::regclass,'openscience_m2.workspace_bindings'::regclass))
               ELSE false END)
           AND has_table_privilege(r.oid,'governance.deployment_control','SELECT')
           AND ARRAY(SELECT attname::text FROM pg_attribute
                      WHERE attrelid='governance.deployment_control'::regclass AND attnum>0 AND NOT attisdropped
                        AND has_column_privilege(r.oid,attrelid,attnum,'UPDATE') ORDER BY attname)
               = ARRAY['activated_at','activated_by','drain_enabled','reason','release_sha','updated_at']
           AND ARRAY(SELECT attname::text FROM pg_attribute
                      WHERE attrelid='polymerization_batch.worker_status'::regclass AND attnum>0 AND NOT attisdropped
                        AND has_column_privilege(r.oid,attrelid,attnum,'SELECT') ORDER BY attname)
               = ARRAY['available','heartbeat_at','singleton']
           AND NOT EXISTS (
               SELECT FROM pg_attribute WHERE attnum>0 AND NOT attisdropped
                 AND attrelid IN ('openscience_m2.environments'::regclass,'openscience_m2.workspace_bindings'::regclass)
                 AND has_column_privilege(r.oid,attrelid,attnum,'SELECT')
                     <> (attname IN ('environment','enabled','is_control')))
          FROM pg_roles r WHERE r.rolname=%s
    """, readers[0]).fetchone()
    if valid != (True,):
        raise ValueError("Invalid development control login privileges")


def _check(conn, owners, control, *, create, restore_acl=False, control_login=None):
    if control_login is not None and (not isinstance(control_login, str)
            or not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", control_login)
            or control_login in {"public", "postgres", "nexpoly_dev", "nexpoly_auth", "nexpoly_api", "nexpoly_service"}
            or control_login.startswith(("pg_", "m2_"))):
        raise ValueError("Invalid development control login")
    roster = _roster(owners, control)
    scripts = _scripts()
    if conn.info.transaction_status != TransactionStatus.IDLE:
        raise ValueError("Use a dedicated idle maintenance connection")
    with conn.transaction():
        conn.execute("SET LOCAL search_path=pg_catalog,pg_temp")
        conn.execute("SET LOCAL lock_timeout='5s'")
        conn.execute("SET LOCAL statement_timeout='60s'")
        _preflight(conn, roster, create)
        if create:
            conn.execute("""CREATE TEMP TABLE dev9001_roster (
                user_id uuid PRIMARY KEY, is_control boolean NOT NULL) ON COMMIT DROP""")
            conn.execute("""INSERT INTO pg_temp.dev9001_roster
                SELECT uid,uid=%s::uuid FROM unnest(%s::uuid[]) AS owners(uid)""", (control, roster))
            for body in scripts:
                conn.execute(body)
        _control_access(conn, control_login, create=create)
        conn.execute("""LOCK TABLE openscience_m2.dev9001_migrations, openscience_m2.environments,
            openscience_m2.workspace_bindings, openscience_m2.handoffs, openscience_m3.operations,
            openscience_m3.delegations, openscience_m4.model_requests IN SHARE MODE""")
        if restore_acl:
            # pg_dump omits an explicit owner-only ACL equal to the default.
            # Replay only the original REVOKE on a fresh default ACL. All
            # existing digests and the closed-roster checks still apply below.
            if conn.execute("""
                SELECT relacl IS NULL AND relowner=current_user::regrole AND relkind='r'
                  FROM pg_class WHERE oid='openscience_m2.dev9001_migrations'::regclass
            """).fetchone() != (True,):
                raise ValueError("Expected the restored ledger with a default ACL")
            conn.execute("""REVOKE ALL ON openscience_m2.dev9001_migrations
                          FROM PUBLIC, nexpoly_auth, nexpoly_api, nexpoly_service""")
        digest = reviewed._catalog_digest(conn)
        ledger = [(name, checksum, digest) for name, checksum in (*EXTENSIONS, RUNTIME)]
        if create:
            with conn.cursor() as cursor:
                cursor.executemany("INSERT INTO openscience_m2.dev9001_migrations VALUES (%s,%s,%s)", ledger)
        if conn.execute("""SELECT version, checksum, catalog_sha256
                            FROM openscience_m2.dev9001_migrations ORDER BY version""").fetchall() != ledger:
            raise ValueError("Development extension ledger or catalog drift")
        switches = conn.execute("SELECT environment,enabled FROM openscience_m2.environments").fetchall()
        bindings = conn.execute("""SELECT environment,user_id,workspace_user_id,is_control,enabled
            FROM openscience_m2.workspace_bindings ORDER BY user_id""").fetchall()
        if (switches != [("dev-9001", False)] or
                bindings != [("dev-9001", uid, str(uid), str(uid) == control, False) for uid in roster]):
            raise ValueError("Expected the original development roster and all switches closed")


def install(conn, owners: frozenset[str], control: str, *, control_login: str | None = None) -> None:
    """Only accept a fresh standard database. A repeated install is rejected."""
    _check(conn, owners, control, create=True, control_login=control_login)


def verify_closed(conn, owners: frozenset[str], control: str, *, control_login: str | None = None) -> None:
    """Recheck the installed catalog and disabled bindings without modifying them."""
    _check(conn, owners, control, create=False, control_login=control_login)


def restore_ledger_acl(conn, owners: frozenset[str], control: str, *, control_login: str | None = None) -> None:
    """Only on an independently verified, offline restore, before verify_closed.

    Do not edit the recorded fingerprints. Any remaining drift, enabled switch
    or roster mismatch rolls the ACL change back with the transaction.
    """
    _check(conn, owners, control, create=False, restore_acl=True, control_login=control_login)
