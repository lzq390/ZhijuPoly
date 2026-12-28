"""Offline PG16 verification. Run directly with the locked backend Python.

Requires the CI PostgreSQL image in the local Docker cache. No arguments,
network, published ports, external DSNs, persistent volumes or credentials.
"""
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
import os
from pathlib import Path
from secrets import token_urlsafe
import subprocess
import tempfile
from time import monotonic, sleep
from unittest.mock import patch
from uuid import uuid4

import psycopg
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row

import direct_roles
import runtime_db
from app import dev9001_config, dev9001_runtime
from app.auth.cutover import apply_identity_cutover
from app.auth.service_privileges import apply_service_auth_least_privilege
from app.billing_migrations import migrate_memberships
from app.postgres_migrations import MIGRATIONS_DIR, apply_postgres_migrations
from app.retrosynthesis_migrations import migrate_retrosynthesis

IMAGE = "postgres:16-alpine@sha256:57c72fd2a128e416c7fcc499958864df5301e940bca0a56f58fddf30ffc07777"
DIRECT_REVISION = "a" * 40
DIRECT_LAB, DIRECT_CONTROL = direct_roles.plan(DIRECT_REVISION)


@contextmanager
def _cluster():
    with _recoverable_cluster() as (dsn, _):
        yield dsn


@contextmanager
def _recoverable_cluster():
    uid, gid = os.getuid(), os.getgid()
    if not uid:
        raise RuntimeError("Run this check as the unprivileged CI user")
    with tempfile.TemporaryDirectory(prefix="dev9001-pg16-", dir="/tmp") as private:
        root = Path(private)
        server = root / "socket"
        server.mkdir(mode=0o700)
        passwd = root / "passwd"
        passwd.write_text(f"offline:x:{uid}:{gid}:Offline PG16:/tmp:/bin/sh\n")
        container = subprocess.check_output([
            "docker", "run", "--detach", "--rm", "--pull=never", "--network=none", "--read-only",
            "--cap-drop=ALL", "--security-opt=no-new-privileges", "--user", f"{uid}:{gid}",
            "--mount", f"type=bind,src={passwd},dst=/etc/passwd,readonly",
            "--mount", f"type=bind,src={server},dst=/pgsocket",
            "--tmpfs", f"/tmp:uid={uid},gid={gid},mode=0700,size=512m",
            "--tmpfs", "/var/lib/postgresql/data:size=1m", "--entrypoint", "sh", IMAGE, "-ec",
            "initdb -D /tmp/pg --locale=C --encoding=UTF8 --auth-host=reject --auth-local=trust >/dev/null; "
            # Require SCRAM only for the two new fixture logins. Other disposable
            # clients still use the existing private, socket-only test setup.
            f"echo 'local nexpoly_dev {DIRECT_LAB},{DIRECT_CONTROL} scram-sha-256' > /tmp/hba; "
            "cat /tmp/pg/pg_hba.conf >> /tmp/hba; mv /tmp/hba /tmp/pg/pg_hba.conf; "
            "exec postgres -D /tmp/pg -k /pgsocket -c listen_addresses= -c unix_socket_permissions=0700",
        ], text=True).strip()
        try:
            # The host socket directory was created exclusively for this
            # process. Never fall back to libpq's default target.
            def dsn(user="offline", db="nexpoly_dev"):
                return make_conninfo(host=str(server), port="5432", user=user, dbname=db, connect_timeout=2)

            deadline = monotonic() + 30
            while True:
                try:
                    with psycopg.connect(dsn(db="postgres"), autocommit=True) as conn:
                        if conn.execute("""SELECT inet_server_addr() IS NULL AND current_setting('listen_addresses')=''
                            AND current_setting('unix_socket_directories')='/pgsocket'
                            AND current_setting('data_directory')='/tmp/pg'
                            AND current_setting('server_version_num')::int/10000=16""").fetchone() != (True,):
                            raise RuntimeError("Unexpected verification cluster")
                        conn.execute("CREATE DATABASE nexpoly_dev")
                    break
                except psycopg.OperationalError:
                    if monotonic() > deadline:
                        raise
                    sleep(0.1)
            def restore_ledger():
                # This fixture owns the server and the only client socket.
                # Never accept an external target for the clean restore.
                prefix = ["docker", "exec", "-i", container]
                target = ["-h", "/pgsocket", "-U", "offline", "-d", "nexpoly_dev", "--no-password"]
                archive = subprocess.check_output([
                    *prefix, "pg_dump", *target, "-Fc", "-t", "openscience_m2.dev9001_migrations",
                ], stdin=subprocess.DEVNULL)
                subprocess.run([*prefix, "pg_restore", *target, "--clean", "--exit-on-error"],
                               input=archive, check=True)

            yield dsn, restore_ledger
        finally:
            subprocess.run(["docker", "rm", "-f", container], check=True, stdout=subprocess.DEVNULL)


def _standard_database(dsn, users):
    apply_postgres_migrations(dsn(), allowed_kinds={"baseline", "expand"}, allow_contract_on_fresh_database=True)
    with psycopg.connect(dsn()) as conn:
        conn.execute("CREATE ROLE offline_auth LOGIN IN ROLE nexpoly_auth")
        conn.execute("CREATE ROLE offline_app LOGIN IN ROLE nexpoly_api")
        conn.execute("CREATE ROLE offline_service LOGIN IN ROLE nexpoly_service")
        conn.execute("CREATE ROLE offline_lab LOGIN NOINHERIT")
        conn.execute("GRANT USAGE ON SCHEMA lab TO offline_lab")
        conn.execute("GRANT SELECT ON lab.test_projects, lab.sample_measurements TO offline_lab")
        conn.execute("""GRANT INSERT (sample_id, experiment_project, instrument_id, operator,
            collection_time, temperature, concentration, result_value, result_unit, remarks)
            ON lab.sample_measurements TO offline_lab""")
        with conn.cursor() as cursor:
            cursor.executemany("""INSERT INTO auth.users(user_id,username,password_hash,must_change_password)
                                   VALUES (%s,%s,'!',false)""", [(uid, "offline" + str(i)) for i, uid in enumerate(users)])
    apply_identity_cutover(dsn(), users[0])
    apply_service_auth_least_privilege(dsn(), service_roles=["offline_service"], expected_database="nexpoly_dev")
    with psycopg.connect(dsn()) as conn:
        for entry in runtime_db.reviewed.registered_retrosynthesis_ledger()[19:24]:
            source = (MIGRATIONS_DIR / (entry["version"] + ".sql")).read_bytes()
            if sha256(source).hexdigest() != entry["checksum"]:
                raise ValueError("Standard extension checksum mismatch")
            conn.execute(source.decode())
            conn.execute("INSERT INTO governance.schema_migrations(version,checksum) VALUES (%s,%s)",
                         (entry["version"], entry["checksum"]))
    migrate_memberships(dsn(), apply=True)
    migrate_retrosynthesis(dsn(), apply=True)


@contextmanager
def _reject(error):
    try:
        yield
    except error:
        return
    raise AssertionError(f"Expected {error.__name__}")


@contextmanager
def _constraint(conn, name):
    try:
        with conn.transaction():
            yield
    except psycopg.errors.CheckViolation as exc:
        if exc.diag.constraint_name != name:
            raise
        return
    raise AssertionError(f"Expected check constraint {name}")


def _scope_guards(conn, owner, control):
    """Probe the native authority's effective grants. Keep no synthetic receipts."""
    operation = uuid4()
    with conn.transaction(force_rollback=True):
        def tool(user, name):
            conn.execute("""INSERT INTO openscience_m3.operations
                (operation_id, environment, owner_id, login_id, workspace_user_id, workspace_session,
                 turn_id, call_id, tool, arguments_sha256, confirmed, workspace_generation, turn_expires_ms)
                VALUES (%s,'dev-9001',%s,%s,%s,'session','turn','call',%s,repeat('a',64),false,repeat('b',64),1)
                """, (operation, user, uuid4(), user, name))

        with _constraint(conn, "dev9001_owner"):
            tool(control, "predict_polymer_properties")
        with _constraint(conn, "dev9001_prediction"):
            tool(owner, "polymerize_monomers")
        tool(owner, "predict_polymer_properties")
        for method, path in ((None, "/api/v1/predict"), ("GET", "/api/v1/predict"), ("POST", "/other")):
            with _constraint(conn, "dev9001_native"):
                conn.execute("""INSERT INTO openscience_m3.delegations
                    (token_hash, operation_id, audience, expires_at, method, path, query, request_sha256)
                    VALUES (%s,%s,'nexpoly-native',now(),%s,%s,'',repeat('c',64))
                    """, (os.urandom(32), operation, method, path))
        with _constraint(conn, "dev9001_only"):
            conn.execute("""INSERT INTO openscience_m4.model_requests
                (request_id, environment, owner_id, login_id, workspace_user_id, workspace_session,
                 turn_id, model, protocol, reserved_input, max_output, request_tag, workspace_generation_fingerprint)
                VALUES (%s,'dev-9001',%s,%s,%s,'session','turn','external','responses',1,1,%s,repeat('d',64))
                """, (uuid4(), owner, uuid4(), owner, os.urandom(32)))


def _verify_direct_roles(conn, dsn):
    """Exercise the real installer on the same disposable, pre-extension cluster."""
    identifier, oid = conn.execute("""SELECT system_identifier::text, d.oid
        FROM pg_control_system(), pg_database d WHERE d.datname=current_database()""").fetchone()
    target = direct_roles.Target(conn.info.host, identifier, oid, "offline", DIRECT_REVISION)
    lab_password, control_password = token_urlsafe(40), token_urlsafe(40)

    def install():
        return direct_roles.install(conn, target=target, lab_password=lab_password.encode(),
                                    control_password=control_password.encode())

    if direct_roles.inspect(conn, target=target) != "absent":
        raise AssertionError("Expected fresh direct-update identities")
    # The failure occurs after both CREATE ROLEs, at effective ACL verification.
    conn.execute("GRANT SELECT ON auth.sessions TO PUBLIC")
    with _reject(ValueError):
        install()
    conn.execute("REVOKE SELECT ON auth.sessions FROM PUBLIC")
    if direct_roles.inspect(conn, target=target) != "absent":
        raise AssertionError("Rejected installation left a partial login")
    if install() != "verified" or direct_roles.inspect(conn, target=target) != "verified":
        raise AssertionError("Direct-update login verification failed")
    with _reject(ValueError):
        install()
    with psycopg.connect(dsn(DIRECT_LAB), password=lab_password, autocommit=True, row_factory=dict_row) as lab:
        if not lab.pgconn.used_password:
            raise AssertionError("Lab fixture bypassed SCRAM")
        dev9001_runtime._check_lab(lab)
        with _reject(psycopg.errors.InsufficientPrivilege):
            lab.execute("UPDATE governance.deployment_control SET drain_enabled=false WHERE false")
    with psycopg.connect(dsn(DIRECT_CONTROL), password=control_password, autocommit=True) as operator:
        if not operator.pgconn.used_password:
            raise AssertionError("Control fixture bypassed SCRAM")
        operator.execute("SELECT singleton, available, heartbeat_at FROM polymerization_batch.worker_status")
        operator.execute("SELECT * FROM governance.deployment_control")
        operator.execute("""UPDATE governance.deployment_control SET drain_enabled=false, activated_at=NULL,
            updated_at=now(), activated_by=NULL, reason=NULL, release_sha=NULL WHERE false""")
        for query in ("SELECT engine FROM polymerization_batch.worker_status",
                      "UPDATE governance.deployment_control SET control_key=control_key WHERE false",
                      "SELECT * FROM auth.sessions", "SELECT * FROM lab.sample_measurements"):
            with _reject(psycopg.errors.InsufficientPrivilege):
                operator.execute(query)
    print("PASS direct-update PG16 role rollback, SCRAM, minimum grants and duplicate rejection")


def _prepare_control(conn, owners, control):
    with _reject(ValueError):
        runtime_db.install(conn, owners, control, control_login="offline_control")
    conn.execute("CREATE ROLE offline_control LOGIN NOINHERIT")
    conn.execute("GRANT USAGE ON SCHEMA governance, polymerization_batch TO offline_control")
    conn.execute("""GRANT SELECT, UPDATE(drain_enabled, activated_at, updated_at, activated_by, reason, release_sha)
                    ON governance.deployment_control TO offline_control""")
    conn.execute("""GRANT SELECT(singleton, available, heartbeat_at)
                    ON polymerization_batch.worker_status TO offline_control""")
    conn.execute("GRANT SELECT ON auth.sessions TO offline_control")
    with _reject(ValueError):
        runtime_db.install(conn, owners, control, control_login="offline_control")
    conn.execute("REVOKE SELECT ON auth.sessions FROM offline_control")
    if conn.execute("SELECT to_regnamespace('openscience_m2')").fetchone() != (None,):
        raise AssertionError("Invalid control role left a partial extension")


def _verify_control(conn, dsn, owners, control):
    runtime_db.verify_closed(conn, owners, control, control_login="offline_control")
    with _reject(ValueError):
        runtime_db.verify_closed(conn, owners, control, control_login="offline_auth")
    with psycopg.connect(dsn("offline_control"), autocommit=True) as reader:
        # Keep this aligned with the two ONLY checks in dev9001_host.Host.fence.
        if reader.execute("""SELECT
              (SELECT count(*)=1 AND bool_and(environment='dev-9001' AND enabled IS FALSE)
               FROM ONLY openscience_m2.environments)
              AND (SELECT count(*)=21 AND count(*) FILTER (WHERE is_control)=1
                   AND bool_and(environment='dev-9001' AND enabled IS FALSE)
                   FROM ONLY openscience_m2.workspace_bindings)""").fetchone() != (True,):
            raise AssertionError("Control login cannot verify closed switches")
        for query in (
            "SELECT user_id FROM openscience_m2.workspace_bindings",
            "SELECT workspace_user_id FROM openscience_m2.workspace_bindings",
            "SELECT * FROM openscience_m2.handoffs",
            "SELECT * FROM openscience_m2.dev9001_migrations",
            "SELECT * FROM openscience_m3.operations",
            "SELECT * FROM openscience_m4.model_requests",
            "UPDATE openscience_m2.workspace_bindings SET enabled=false WHERE false",
            "UPDATE openscience_m2.environments SET enabled=false WHERE false",
        ):
            with _reject(psycopg.errors.InsufficientPrivilege):
                reader.execute(query)
    # These changes leave M2's schema, table and column ACLs intact.
    for grant, revoke in (
        ("GRANT nexpoly_api TO offline_control WITH INHERIT FALSE, SET TRUE",
         "REVOKE nexpoly_api FROM offline_control"),
        ("GRANT offline_control TO offline_service", "REVOKE offline_control FROM offline_service"),
        ("ALTER ROLE offline_control CREATEDB", "ALTER ROLE offline_control NOCREATEDB"),
        ("GRANT UPDATE(control_key) ON governance.deployment_control TO offline_control",
         "REVOKE UPDATE(control_key) ON governance.deployment_control FROM offline_control"),
        ("GRANT SELECT(engine) ON polymerization_batch.worker_status TO offline_control",
         "REVOKE SELECT(engine) ON polymerization_batch.worker_status FROM offline_control"),
        ("REVOKE SELECT(heartbeat_at) ON polymerization_batch.worker_status FROM offline_control",
         "GRANT SELECT(heartbeat_at) ON polymerization_batch.worker_status TO offline_control"),
    ):
        conn.execute(grant)
        with _reject(ValueError):
            runtime_db.verify_closed(conn, owners, control)
        conn.execute(revoke)
        runtime_db.verify_closed(conn, owners, control)
    print("PASS control login can verify the closed state without roster or switch-write access")


def _verify_restore(conn, restore_ledger, owners, control):
    def ledger():
        return conn.execute("SELECT * FROM openscience_m2.dev9001_migrations ORDER BY version").fetchall()

    original = ledger()
    with _reject(ValueError):
        runtime_db.restore_ledger_acl(conn, owners, control)
    restore_ledger()
    with _reject(ValueError):
        runtime_db.verify_closed(conn, owners, control)
    conn.execute("ALTER TABLE openscience_m3.operations NO FORCE ROW LEVEL SECURITY")
    with _reject(ValueError):
        runtime_db.restore_ledger_acl(conn, owners, control)
    if conn.execute("""SELECT relacl IS NULL FROM pg_class
                      WHERE oid='openscience_m2.dev9001_migrations'::regclass""").fetchone() != (True,):
        raise AssertionError("Recovery committed despite unrelated drift")
    conn.execute("ALTER TABLE openscience_m3.operations FORCE ROW LEVEL SECURITY")
    runtime_db.restore_ledger_acl(conn, owners, control, control_login="offline_control")
    runtime_db.verify_closed(conn, owners, control)
    if ledger() != original:
        raise AssertionError("Recovery changed the migration ledger")
    conn.execute("GRANT SELECT ON openscience_m2.dev9001_migrations TO nexpoly_api")
    with _reject(ValueError):
        runtime_db.restore_ledger_acl(conn, owners, control)
    with _reject(ValueError):
        runtime_db.verify_closed(conn, owners, control)
    conn.execute("REVOKE SELECT ON openscience_m2.dev9001_migrations FROM nexpoly_api")
    runtime_db.verify_closed(conn, owners, control)


def _verify_lab(conn, profile, users):
    """Exercise the authenticated Lab route with the existing application budget."""
    from contextlib import ExitStack
    from types import SimpleNamespace

    from app.auth.context import Identity, service_context, user_context
    from app.auth.settings import AuthSettings
    from app.models import LabDataSampleMeasurementCreate
    from app.postgres_database import PostgresUnavailableError, dev9001_lab_connection, runtime_postgres_connection
    from app.postgres_pool import _get_pool
    from app.routers.lab_data import get_lab_data_service
    from app.services.lab_data_repository import LabDataDuplicateSampleIdError

    dsns = {key: os.environ[name] for key, name in dev9001_config.DSNS.items()}
    auth = AuthSettings(dsns["app"], dsns["auth"], dsns["service"])
    state = SimpleNamespace(dev9001_runtime=True, auth=SimpleNamespace(settings=auth),
                            settings=SimpleNamespace(lab_data_postgres_dsn=dsns["lab"]))
    request = SimpleNamespace(app=SimpleNamespace(state=state), method="POST")
    lab = contextmanager(get_lab_data_service)
    if {k: _get_pool(k, v).max_size for k, v in dsns.items()} != {
            "auth": 8, "app": 22, "lab": 2, "service": 8}:
        raise AssertionError("Unexpected physical connection limits")

    class Rollback(Exception):
        pass

    with _reject(PostgresUnavailableError), dev9001_lab_connection(dsns["lab"]):
        pass
    with user_context(Identity(users[0]), auth):
        with service_context(auth), _reject(PostgresUnavailableError), dev9001_lab_connection(dsns["lab"]):
            pass
        with _reject(PostgresUnavailableError), dev9001_lab_connection(dsns["app"]):
            pass
        sample = LabDataSampleMeasurementCreate(
            sample_id=str(uuid4()), experiment_project="Tg", instrument_id="offline",
            operator="test", collection_time="2026-01-01T00:00:00", result_value=301, result_unit="K")
        with _reject(Rollback), lab(request) as service:
            service.create_measurement(sample)
            raise Rollback()
        with lab(request) as service:
            saved = service.create_measurement(sample)
        with _reject(LabDataDuplicateSampleIdError), lab(request) as service:
            service.create_measurement(sample)
        for statement in ("SELECT * FROM auth.sessions", "SELECT * FROM openscience_m2.handoffs",
                          "INSERT INTO lab.sample_measurements(id) VALUES (1)",
                          "DELETE FROM lab.sample_measurements", "UPDATE lab.test_projects SET id=1"):
            with _reject(psycopg.errors.InsufficientPrivilege), dev9001_lab_connection(dsns["lab"]) as cur:
                cur.execute(statement)
        with _reject(psycopg.errors.InsufficientPrivilege), runtime_postgres_connection(dsns["app"]) as cur:
            cur.execute("SELECT * FROM lab.test_projects")
        with ExitStack() as held:
            for _ in range(2):
                held.enter_context(dev9001_lab_connection(dsns["lab"]))
            # A saturated Lab pool cannot steal a general application connection.
            with runtime_postgres_connection(dsns["app"]) as app:
                app.execute("SELECT 1")
            started = monotonic()
            with _reject(PostgresUnavailableError), dev9001_lab_connection(dsns["lab"]):
                pass
            if not 2.9 <= monotonic() - started < 5:
                raise AssertionError("Expected the three-second Lab checkout timeout")
    with user_context(Identity(users[1]), auth):
        request.method = "GET"
        with lab(request) as service:
            service.list_test_projects()
            if service.count_measurements().count != 1 or service.list_measurements().items != [saved]:
                raise AssertionError("Unexpected shared Lab result")
        with dev9001_lab_connection(dsns["lab"], readonly_snapshot=True) as cur:
            probe = cur.execute("""SELECT current_user AS login, current_setting('app.user_id') AS owner,
                current_setting('transaction_read_only') AS readonly""").fetchone()
            if probe != {"login": "offline_lab", "owner": users[1], "readonly": "on"}:
                raise AssertionError("Lab checkout did not rebind the request")

    for privilege, role in (("SELECT ON auth.sessions", "offline_lab"),
                            ("INSERT (id) ON lab.sample_measurements", "offline_lab"),
                            ("USAGE ON SEQUENCE lab.sample_measurements_id_seq", "offline_lab"),
                            ("CREATE ON SCHEMA lab", "offline_service"),
                            ("UPDATE ON lab.test_projects", "offline_service"),
                            ("INSERT (remarks) ON lab.sample_measurements", "offline_service"),
                            ("USAGE ON SEQUENCE lab.sample_measurements_id_seq", "offline_auth"),
                            ("nexpoly_api", "offline_lab"), ("SELECT ON lab.test_projects", "offline_app")):
        conn.execute(f"GRANT {privilege} TO {role}")
        with _reject(RuntimeError):
            dev9001_runtime.check_database(profile)
        conn.execute(f"REVOKE {privilege} FROM {role}")
        dev9001_runtime.check_database(profile)
    for change, undo in (
        ("REVOKE SELECT ON lab.test_projects FROM nexpoly_service",
         "GRANT SELECT ON lab.test_projects TO nexpoly_service"),
        ("ALTER ROLE offline_lab INHERIT", "ALTER ROLE offline_lab NOINHERIT"),
        ("CREATE TYPE public.probe AS ENUM ('a'); ALTER TYPE public.probe OWNER TO offline_lab",
         "DROP TYPE public.probe"),
        ("CREATE FUNCTION lab.probe() RETURNS int LANGUAGE sql SECURITY DEFINER AS 'SELECT 1'",
         "DROP FUNCTION lab.probe()"),
        ("REVOKE INSERT (remarks) ON lab.sample_measurements FROM offline_lab",
         "GRANT INSERT (remarks) ON lab.sample_measurements TO offline_lab"),
    ):
        conn.execute(change)
        with _reject(RuntimeError):
            dev9001_runtime.check_database(profile)
        conn.execute(undo)
        dev9001_runtime.check_database(profile)
    for privilege in ("SELECT ON lab.test_projects", "CONNECT ON DATABASE nexpoly_dev", "USAGE ON SCHEMA public"):
        conn.execute(f"GRANT {privilege} TO offline_lab WITH GRANT OPTION")
        with _reject(RuntimeError):
            dev9001_runtime.check_database(profile)
        conn.execute(f"REVOKE GRANT OPTION FOR {privilege} FROM offline_lab")
        dev9001_runtime.check_database(profile)


def _verify_lab_memberships(conn, profile):
    """Check PG16 SET paths, including privileges inherited only after switching."""
    # Keep the probes private so PUBLIC or the dedicated Lab login cannot
    # cause rejection independently of the service reader check.
    with conn.transaction():
        conn.execute("CREATE FUNCTION lab.privileged_read() RETURNS int LANGUAGE sql SECURITY DEFINER AS 'SELECT 1'")
        conn.execute("CREATE FUNCTION lab.plain_read() RETURNS int LANGUAGE sql AS 'SELECT 1'")
        conn.execute("REVOKE EXECUTE ON FUNCTION lab.privileged_read(), lab.plain_read() FROM PUBLIC")
    conn.execute("CREATE ROLE lab_bridge")
    conn.execute("CREATE ROLE lab_target")
    conn.execute("CREATE ROLE lab_grants")
    conn.execute("GRANT lab_target TO lab_bridge WITH INHERIT FALSE, SET TRUE")
    conn.execute("GRANT lab_grants TO lab_target WITH INHERIT TRUE, SET FALSE")
    for login, privileges in (
        ("offline_auth", ("USAGE ON SCHEMA lab", "USAGE ON SEQUENCE lab.sample_measurements_id_seq")),
        ("offline_app", ("SELECT ON lab.test_projects", "SELECT (remarks) ON lab.sample_measurements")),
        ("offline_service", ("CREATE ON SCHEMA lab", "INSERT (remarks) ON lab.sample_measurements",
                             "EXECUTE ON FUNCTION lab.privileged_read()",
                             "EXECUTE ON FUNCTION lab.plain_read() WITH GRANT OPTION",
                             "SELECT ON lab.test_projects WITH GRANT OPTION")),
    ):
        conn.execute(f"GRANT lab_bridge TO {login} WITH INHERIT FALSE, SET TRUE")
        # A switchable role with no privileges does not need the service login's reads.
        dev9001_runtime.check_database(profile)
        for privilege in privileges:
            grant, suffix, _ = privilege.partition(" WITH GRANT OPTION")
            conn.execute(f"GRANT {grant} TO lab_grants{suffix}")
            with _reject(RuntimeError):
                dev9001_runtime.check_database(profile)
            conn.execute(f"REVOKE {grant} FROM lab_grants")
            dev9001_runtime.check_database(profile)
        conn.execute(f"REVOKE lab_bridge FROM {login}")
    # The app cannot reach this grant. The service may switch to this
    # narrower reader, but must still have both reads without switching.
    conn.execute("GRANT SELECT ON lab.test_projects TO lab_grants")
    conn.execute("GRANT lab_bridge TO offline_app WITH INHERIT FALSE, SET FALSE")
    conn.execute("GRANT lab_bridge TO offline_service WITH INHERIT FALSE, SET TRUE")
    dev9001_runtime.check_database(profile)
    conn.execute("REVOKE SELECT ON lab.test_projects FROM nexpoly_service")
    with _reject(RuntimeError):
        dev9001_runtime.check_database(profile)
    conn.execute("GRANT SELECT ON lab.test_projects TO nexpoly_service")
    conn.execute("REVOKE SELECT ON lab.test_projects FROM lab_grants")
    conn.execute("DROP ROLE lab_bridge, lab_target, lab_grants")
    conn.execute("DROP FUNCTION lab.privileged_read(), lab.plain_read()")
    dev9001_runtime.check_database(profile)


def _exercise(dsn, restore_ledger):
    users = [str(uuid4()) for _ in range(21)]
    owners, control = frozenset(users[:20]), users[20]
    _standard_database(dsn, users)
    profile = dev9001_config.RuntimeProfile(owners, b"", b"", b"", "", "", control)
    os.environ.update({k: v for k, v in dev9001_config.REQUIRED.items() if k.startswith("NEXPOLY_DB_POOL_")})
    os.environ["NEXPOLY_DEV9001_RUNTIME"] = "1"
    os.environ.update({name: dsn("offline_" + key) for key, name in dev9001_config.DSNS.items()})

    with psycopg.connect(dsn(db="postgres"), autocommit=True) as other:
        with _reject(ValueError):
            runtime_db.install(other, owners, control)
    with psycopg.connect(dsn(), autocommit=True) as conn:
        _verify_direct_roles(conn, dsn)
        with _reject(ValueError):
            runtime_db.install(conn, owners, str(uuid4()))
        # Interrupt after all DDL, constraints and bindings, before recording
        # the catalog. Every extension and trigger must disappear together.
        with patch.object(runtime_db.reviewed, "_catalog_digest", side_effect=RuntimeError("interrupted")):
            with _reject(RuntimeError):
                runtime_db.install(conn, owners, control)
        if conn.execute("""SELECT EXISTS(SELECT FROM pg_namespace WHERE starts_with(nspname,'openscience_'))
            OR EXISTS(SELECT FROM pg_trigger WHERE starts_with(tgname,'openscience_'))""").fetchone() != (False,):
            raise AssertionError("Extension transaction did not roll back")
        _prepare_control(conn, owners, control)
        runtime_db.install(conn, owners, control, control_login="offline_control")
        runtime_db.verify_closed(conn, owners, control)
        _verify_restore(conn, restore_ledger, owners, control)
        _verify_control(conn, dsn, owners, control)
        with _reject(ValueError):
            runtime_db.install(conn, owners, control)
        dev9001_runtime.check_database(profile)
        _verify_lab(conn, profile, users)
        _verify_lab_memberships(conn, profile)
        for privilege in ("UPDATE(enabled) ON openscience_m2.environments",
                          "UPDATE(enabled) ON openscience_m2.workspace_bindings",
                          "CREATE ON SCHEMA openscience_m3"):
            conn.execute(f"GRANT {privilege} TO offline_auth")
            with _reject(RuntimeError):
                dev9001_runtime.check_database(profile)
            conn.execute(f"REVOKE {privilege} FROM offline_auth")
            dev9001_runtime.check_database(profile)
        for relation, trigger in (("auth.sessions", "openscience_logout"),
                                  ("openscience_m2.environments", "openscience_disable_environment"),
                                  ("openscience_m2.workspace_bindings", "openscience_rebind_or_disable"),
                                  ("billing.accounts", "openscience_member_access"),
                                  ("billing.subscriptions", "openscience_paid_access")):
            conn.execute(f"ALTER TABLE {relation} DISABLE TRIGGER {trigger}")
            with _reject(RuntimeError):
                dev9001_runtime.check_database(profile)
            conn.execute(f"ALTER TABLE {relation} ENABLE TRIGGER {trigger}")
            dev9001_runtime.check_database(profile)
        swapped = replace(profile, owners=(owners - {users[0]}) | {control}, control=users[0])
        with _reject(RuntimeError):
            dev9001_runtime.check_database(swapped)
        with _reject(psycopg.errors.CheckViolation):
            conn.execute("UPDATE openscience_m2.workspace_bindings SET enabled=true WHERE is_control")
        with _reject(psycopg.errors.CheckViolation):
            conn.execute("UPDATE openscience_m2.workspace_bindings SET workspace_user_id='other' WHERE is_control")
        with psycopg.connect(dsn("offline_auth"), autocommit=True) as auth:
            with _reject(psycopg.errors.InsufficientPrivilege):
                auth.execute("UPDATE openscience_m2.environments SET enabled=true")
            _scope_guards(auth, users[0], control)
        conn.execute("ALTER TABLE openscience_m3.operations NO FORCE ROW LEVEL SECURITY")
        with _reject(RuntimeError):
            dev9001_runtime.check_database(profile)
        with _reject(ValueError):
            runtime_db.verify_closed(conn, owners, control)
        conn.execute("ALTER TABLE openscience_m3.operations FORCE ROW LEVEL SECURITY")
        runtime_db.verify_closed(conn, owners, control)
        from verify_runtime_sessions import verify_sessions
        verify_sessions(dsn, users, profile)
        runtime_db.verify_closed(conn, owners, control)
        verify_sessions(dsn, users, profile, http_dev=True)
        runtime_db.verify_closed(conn, owners, control)
        print("PASS HTTPS and HTTP session binding, M4 fixture tool and ledger, M3 cancellation and revocation")


def main():
    for key in list(os.environ):
        if (key.startswith(("PG", "POSTGRES_", "DEV9001_", "OPENSCIENCE_", "NEXPOLY_", "AUTH_",
                            "M3_", "M4_", "RF_PREDICTION_", "USAGE_", "DATABASE_"))
                or key.endswith("_DSN")):
            del os.environ[key]
    with _recoverable_cluster() as (dsn, restore_ledger):
        try:
            _exercise(dsn, restore_ledger)
        finally:
            dev9001_runtime.close_runtime_pools()
    print("Offline PG16 extension, rollback, roster, four-role preflight, Lab, sessions, M2/M3 and M4 usage passed")


if __name__ == "__main__":
    main()
