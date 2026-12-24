"""Operator-only offline development extension. No connection or startup hooks.

Use install(conn, *read_roster(...)) once with an idle local maintenance
connection and the digest-verified roster. verify_closed takes the same
arguments. Neither function creates users, changes subscriptions or opens
the environment. Errors roll back the entire extension transaction.
"""
from hashlib import sha256
from pathlib import Path
from uuid import UUID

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


def _check(conn, owners, control, *, create, restore_acl=False):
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


def install(conn, owners: frozenset[str], control: str) -> None:
    """Only accept a fresh standard database. A repeated install is rejected."""
    _check(conn, owners, control, create=True)


def verify_closed(conn, owners: frozenset[str], control: str) -> None:
    """Recheck the installed catalog and disabled bindings without modifying them."""
    _check(conn, owners, control, create=False)


def restore_ledger_acl(conn, owners: frozenset[str], control: str) -> None:
    """Only on an independently verified, offline restore, before verify_closed.

    Do not edit the recorded fingerprints. Any remaining drift, enabled switch
    or roster mismatch rolls the ACL change back with the transaction.
    """
    _check(conn, owners, control, create=False, restore_acl=True)
