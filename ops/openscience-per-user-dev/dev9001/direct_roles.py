"""9001 pre-extension PostgreSQL roles. Caller owns the maintenance connection.

No environment, connection, automatic provisioning or general-purpose GRANT path.
Existing roles are never adopted, modified or dropped.
"""

import re
from dataclasses import dataclass
from pathlib import PurePosixPath

import runtime_db
from psycopg import Error, sql
from psycopg.pq import TransactionStatus


@dataclass(frozen=True)
class Target:
    socket_dir: str
    system_identifier: str
    database_oid: int
    operator: str
    role_revision: str


# One row per grant. Use the same specification for generation and catalog checks.
_LAB = (
    ("database", "nexpoly_dev", "CONNECT"),
    ("schema", "lab", "USAGE"),
    ("table", "lab.test_projects", "SELECT"),
    ("table", "lab.sample_measurements", "SELECT"),
    *(
        ("column", "lab.sample_measurements." + col, "INSERT")
        for col in (
            "sample_id",
            "experiment_project",
            "instrument_id",
            "operator",
            "collection_time",
            "temperature",
            "concentration",
            "result_value",
            "result_unit",
            "remarks",
        )
    ),
)
_CONTROL = (
    ("database", "nexpoly_dev", "CONNECT"),
    ("schema", "governance", "USAGE"),
    ("schema", "polymerization_batch", "USAGE"),
    ("table", "governance.deployment_control", "SELECT"),
    *(
        ("column", "governance.deployment_control." + col, "UPDATE")
        for col in ("drain_enabled", "activated_at", "updated_at", "activated_by", "reason", "release_sha")
    ),
    *(
        ("column", "polymerization_batch.worker_status." + col, "SELECT")
        for col in ("singleton", "available", "heartbeat_at")
    ),
)


def plan(role_revision: str):
    """Return a fresh password-free role plan from a pinned provisioning revision."""
    if (
        not isinstance(role_revision, str)
        or not re.fullmatch("[0-9a-f]{40}", role_revision)
        or role_revision.startswith("0000000")
    ):
        raise ValueError("Invalid development role revision")
    return {"dev9001_lab_" + role_revision[:7]: _LAB, "dev9001_control_" + role_revision[:7]: _CONTROL}


def _target(conn, target):
    if (
        not isinstance(target, Target)
        or not isinstance(target.socket_dir, str)
        or not target.socket_dir.startswith("/")
        or target.socket_dir.startswith("//")
        or str(PurePosixPath(target.socket_dir)) != target.socket_dir
        or ".." in PurePosixPath(target.socket_dir).parts
        or not isinstance(target.system_identifier, str)
        or not re.fullmatch("[1-9][0-9]{0,19}", target.system_identifier)
        or type(target.database_oid) is not int
        or not 0 < target.database_oid < 2**32
        or not isinstance(target.operator, str)
        or not re.fullmatch("[a-z_][a-z0-9_]{0,62}", target.operator)
        or target.operator.startswith(("pg_", "m2_", "dev9001_"))
    ):
        raise ValueError("Invalid development maintenance target")
    if (
        conn.info.transaction_status != TransactionStatus.IDLE
        or conn.info.host != target.socket_dir
        or conn.info.port != 5432
        or conn.info.dbname != "nexpoly_dev"
        or conn.info.user != target.operator
    ):
        raise ValueError("Expected an idle connection to the pinned maintenance socket")
    return plan(target.role_revision)


def _preflight(conn, target, *, create):
    identity = conn.execute("""
        SELECT system_identifier::text, d.oid, current_user, r.rolsuper OR r.rolcreaterole
          FROM pg_control_system() CROSS JOIN pg_database d CROSS JOIN pg_roles r
         WHERE d.datname=current_database() AND current_database()='nexpoly_dev'
           AND r.rolname=current_user AND current_user=session_user
           AND current_setting('server_version_num')::int / 10000=16
           AND inet_server_addr() IS NULL AND NOT pg_is_in_recovery()
           AND current_setting('session_replication_role')='origin'
    """).fetchone()
    if identity != (target.system_identifier, target.database_oid, target.operator, True):
        raise ValueError("Unexpected development database or maintenance authority")
    if create:
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('openscience_m2_development_extensions'))")
    if conn.execute("""
        SELECT NOT EXISTS (SELECT FROM pg_event_trigger)
           AND NOT EXISTS (SELECT FROM pg_namespace WHERE starts_with(nspname,'openscience_'))
           AND EXISTS (SELECT FROM pg_attribute WHERE attrelid='lab.sample_measurements'::regclass
                       AND attname='id' AND attidentity IN ('a','d') AND NOT attisdropped)
           AND (SELECT count(*)=4 AND bool_and(relkind='r' AND NOT relhasrules AND NOT relhassubclass)
                  FROM pg_class WHERE oid IN ('lab.test_projects'::regclass,
                      'lab.sample_measurements'::regclass, 'governance.deployment_control'::regclass,
                      'polymerization_batch.worker_status'::regclass))
    """).fetchone() != (True,):
        raise ValueError("Expected a fresh development schema before extension installation")
    expected = [(r["version"], r["checksum"]) for r in runtime_db.reviewed.registered_retrosynthesis_ledger()]
    if (
        conn.execute("SELECT version,checksum FROM governance.schema_migrations ORDER BY version").fetchall()
        != expected
    ):
        raise ValueError("Unexpected platform migration ledger")


def _verify(conn, spec):
    # Newly created logins must have no indirect grants or owned objects. Include
    # PUBLIC rights for application relations, schemas and definer functions.
    names = list(spec)
    if conn.execute(
        """
        SELECT count(*)=2 AND bool_and(rolcanlogin AND NOT (rolinherit OR rolsuper OR rolcreatedb
            OR rolcreaterole OR rolbypassrls OR rolreplication)
            AND NOT EXISTS (SELECT FROM pg_auth_members WHERE member=r.oid OR roleid=r.oid)
            AND NOT EXISTS (SELECT FROM pg_shdepend WHERE refclassid='pg_authid'::regclass
                            AND refobjid=r.oid AND deptype='o')
            AND NOT has_database_privilege(r.oid,current_database(),
                'CREATE,CONNECT WITH GRANT OPTION,TEMPORARY WITH GRANT OPTION')
            AND NOT EXISTS (SELECT FROM pg_namespace n WHERE NOT starts_with(nspname,'pg_')
                AND nspname<>'information_schema' AND has_schema_privilege(r.oid,n.oid,'CREATE,USAGE WITH GRANT OPTION'))
            AND NOT EXISTS (SELECT FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
                WHERE NOT starts_with(nspname,'pg_') AND nspname<>'information_schema'
                  AND has_schema_privilege(r.oid,n.oid,'USAGE')
                  AND ((p.prosecdef AND has_function_privilege(r.oid,p.oid,'EXECUTE'))
                       OR has_function_privilege(r.oid,p.oid,'EXECUTE WITH GRANT OPTION'))))
          FROM pg_roles r WHERE r.rolname=ANY(%s)
    """,
        (names,),
    ).fetchone() != (True,):
        raise ValueError("Unexpected development role capabilities")
    rows = conn.execute(
        """
        WITH ns AS (SELECT * FROM pg_namespace WHERE NOT starts_with(nspname,'pg_')
                     AND nspname<>'information_schema'),
        rel AS (SELECT c.oid, n.nspname||'.'||c.relname AS name, relacl
                  FROM pg_class c JOIN ns n ON n.oid=c.relnamespace),
        grants(kind, object_name, acl) AS (
            SELECT 'database', datname::text, datacl FROM pg_database WHERE datname=current_database()
            UNION ALL SELECT 'schema', nspname, nspacl FROM ns
            UNION ALL SELECT 'table', name, relacl FROM rel
            UNION ALL SELECT 'column', name||'.'||attname, attacl FROM rel JOIN pg_attribute ON attrelid=rel.oid
        )
        SELECT r.rolname,kind,object_name,a.privilege_type,a.is_grantable
          FROM grants CROSS JOIN LATERAL aclexplode(acl) a LEFT JOIN pg_roles r ON r.oid=a.grantee
         WHERE r.rolname=ANY(%s) OR (a.grantee=0 AND kind<>'database'
               AND NOT (kind='schema' AND object_name='public' AND a.privilege_type='USAGE'))
    """,
        (names,),
    ).fetchall()
    expected = {(name, *grant, False) for name, grants in spec.items() for grant in grants}
    if len(rows) != len(expected) or set(rows) != expected:
        raise ValueError("Unexpected development object privileges")


def _create(conn, name, grants, secret):
    role = sql.Identifier(name)
    # Do not send the plaintext token to Postgres, even on the private socket.
    verifier = conn.pgconn.encrypt_password(secret, name.encode(), b"scram-sha-256")
    conn.execute(
        sql.SQL(
            "CREATE ROLE {} LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE "
            "NOREPLICATION NOBYPASSRLS PASSWORD {}"
        ).format(role, sql.Literal(verifier.decode("ascii")))
    )
    for kind, path, privilege in grants:
        components = path.split(".")
        action = sql.SQL(privilege)
        if kind == "column":
            action = sql.SQL("{} ({})").format(action, sql.Identifier(components.pop()))
            kind = "table"
        conn.execute(
            sql.SQL("GRANT {} ON {} {} TO {}").format(action, sql.SQL(kind), sql.Identifier(*components), role)
        )


def _run(conn, target, secrets=None):
    spec = _target(conn, target)
    with conn.transaction():
        if secrets is None:
            conn.execute("SET TRANSACTION READ ONLY")
        conn.execute("SET LOCAL search_path=pg_catalog,pg_temp")
        conn.execute("SET LOCAL lock_timeout='5s'")
        conn.execute("SET LOCAL statement_timeout='30s'")
        _preflight(conn, target, create=secrets is not None)
        found = conn.execute("SELECT count(*) FROM pg_roles WHERE rolname=ANY(%s)", (list(spec),)).fetchone()
        if secrets is None:
            if found == (0,):
                return "absent"
        else:
            if found != (0,):
                raise ValueError("Development role already exists")
            for (name, grants), secret in zip(spec.items(), secrets, strict=True):
                _create(conn, name, grants, secret)
        _verify(conn, spec)
    return "verified"


def inspect(conn, *, target: Target) -> str:
    """Read-only pre-extension catalog check. Does not verify credentials."""
    return _run(conn, target)


def install(conn, *, target: Target, lab_password: bytes, control_password: bytes) -> str:
    """Create a fresh pair atomically, using two distinct, caller-provided tokens."""
    if lab_password == control_password or not all(
        isinstance(value, bytes) and re.fullmatch(rb"[A-Za-z0-9_-]{32,128}", value)
        for value in (lab_password, control_password)
    ):
        raise ValueError("Expected distinct development credentials")
    try:
        return _run(conn, target, (lab_password, control_password))
    except Error:
        # A database diagnostic can include the failed SQL (and a verifier).
        raise ValueError("Could not provision development logins. Recheck catalog state.") from None
