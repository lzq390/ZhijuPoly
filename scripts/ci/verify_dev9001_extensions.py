"""Rehearse optional extension DDL only in a rolled-back CI transaction.

Requires the dedicated test authority and its two installed extensions. The
deploy-m6 constraints must reject this database. Future 9001-specific constraints
are exercised separately without editing the historical migration files.
"""
import psycopg

from authority_db import _preflight, _script


OPTIONAL = (
    ("0003_native_delegation", "c1ba53d64c7af187f79ab4d30ae188f2a2cc15673b0a4891d0608721593c9858"),
    ("0004_workspace_generation", "f7f297c36e4cc1c852f045862d8573658a4864112c7165b378848c3c4bb0ebcb"),
    ("0005_adapter_scopes", "cdd9a61262c8cbf39055af65c8405cc9a37b7076e74c3179760ead19cca7eadd"),
    ("0006_m4_model", "a5b60c8ae2b687ccdb1cb411c14bae21f85e2184a00a42950ca617fb68609e59"),
    ("0007_m4_knowledge", "2aa6d43b501453e5aafc9442eb1c12c0e962457721fd4842bb77973e4eaf5103"),
    ("0008_m4_model_retry", "ff613ab42fe17be426f57e892559a6d7940b1bcb4fead599a563f4faf0f820c9"),
    ("0009_m4_model_generation", "c15b50843cfdb6202789ea004e545665a9ce73a07144965465c0b4ffce25d62d"),
    ("0010_deploy_candidate", "3ac96561670f7183f36f068e4790fc3c930b424c23740be54e804a1649b49c5c"),
    ("0011_deploy_model", "622c1602928ef6734b2b536367e869122fd0b51c237e90868bbbdf1ad03e88c5"),
    ("0012_m4_external_input", "54187c3df5c3ac25e8ae8a44f8bdbf9ad14f6b9450fdc1415eedb150f7d6c421"),
)


def rehearsal(conn, owners):
    if not __debug__:
        raise RuntimeError("Assertions required")

    def namespaces():
        return conn.execute("""
            SELECT nspname FROM pg_namespace WHERE starts_with(nspname,'openscience_') ORDER BY nspname
        """).fetchall()

    with conn.transaction(force_rollback=True):
        conn.execute("SET LOCAL search_path = pg_catalog, pg_temp")
        _preflight(conn, sorted(owners))
        assert namespaces() == [("openscience_m2",)]
        assert conn.execute("SELECT environment,enabled FROM openscience_m2.environments").fetchall() == [
            ("dev-9001", False)]
        for version, checksum in OPTIONAL:
            sql = _script(version, checksum)
            if version.startswith(("0010_", "0011_")):
                # Exercise the original guard under a savepoint. A successful
                # deployment-candidate migration here is a regression.
                try:
                    with conn.transaction():
                        conn.execute(sql)
                except psycopg.errors.RaiseException as error:
                    assert error.diag.message_primary == "Expected the private deployment candidate database"
                else:
                    raise AssertionError("Unexpected deploy-m6 authorization")
            else:
                conn.execute(sql)
        conn.execute("""
            ALTER TABLE openscience_m2.environments DROP CONSTRAINT environments_environment_check,
                ADD CONSTRAINT dev9001_only CHECK (environment='dev-9001');
            ALTER TABLE openscience_m3.operations DROP CONSTRAINT operations_environment_check,
                ADD CONSTRAINT dev9001_only CHECK (environment='dev-9001');
            ALTER TABLE openscience_m4.model_requests DROP CONSTRAINT model_requests_environment_check,
                ADD CONSTRAINT dev9001_only CHECK (environment='dev-9001')
        """)
        expected = {
            "openscience_m3.operations": "nexpoly_auth", "openscience_m3.delegations": "nexpoly_auth",
            "openscience_m4.model_requests": "nexpoly_auth", "openscience_m4_knowledge.collections": "nexpoly_api",
            "openscience_m4_knowledge.documents": "nexpoly_api", "openscience_m4_knowledge.chunks": "nexpoly_api"}
        for table, role in expected.items():
            assert conn.execute("""
                SELECT relrowsecurity,relforcerowsecurity FROM pg_class WHERE oid=%s::regclass
            """, (table,)).fetchone() == (True, True)
            for candidate in ("nexpoly_api", "nexpoly_auth", "nexpoly_service"):
                assert conn.execute("""
                    SELECT has_table_privilege(%s,%s,'SELECT'), has_table_privilege(%s,%s,'INSERT'),
                           has_table_privilege(%s,%s,'DELETE,TRUNCATE')
                """, (candidate, table, candidate, table, candidate, table)).fetchone() == (
                    role == candidate, role == candidate, False)

        # PostgreSQL enforces owner visibility for the ordinary API role.
        conn.execute("SET LOCAL ROLE nexpoly_api")
        for owner in owners[:2]:
            conn.execute("SELECT set_config('app.user_id',%s,true)", (str(owner),))
            conn.execute("INSERT INTO openscience_m4_knowledge.collections(owner_id,name) VALUES (%s,'private')",
                         (owner,))
            assert conn.execute("SELECT owner_id FROM openscience_m4_knowledge.collections").fetchall() == [(owner,)]
        try:
            with conn.transaction():
                conn.execute("INSERT INTO openscience_m4_knowledge.collections(owner_id,name) VALUES (%s,'other')",
                             (owners[0],))
        except psycopg.errors.InsufficientPrivilege:
            pass
        else:
            raise AssertionError("Owner check missing")
    assert namespaces() == [("openscience_m2",)]
    print("dev9001: optional DDL rolled back, both deploy-m6 scripts refused, six forced RLS tables, "
          "three role boundaries and knowledge owner isolation passed")
