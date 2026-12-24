"""Dedicated PostgreSQL fixture only. No portal credentials, queue or model calls."""
from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from threading import Barrier, Event
from time import monotonic, sleep

import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row
import pytest

from app.auth.cli import manage_user
from app.auth.context import Identity, user_context
from app.auth.service import AuthService
from app.auth.settings import AuthSettings
from app.services import entitlement_catalog as catalog
from app.services.entitlement_repository import EntitlementRepository
from task_usage import _entitlement_store, entitlements
from test_billing_migration import _register, auth_database, billing_db


@pytest.fixture(params=[False, True], ids=["serial", "pipeline"])
def member(billing_db, monkeypatch, request):
    # The existing fixture creates distinct temporary roles and a new database.
    # Keep the identity checks in force against those actual login roles.
    monkeypatch.setattr(catalog, "_DATABASE", conninfo_to_dict(billing_db["admin"])["dbname"])
    for role in ("api", "service"):
        monkeypatch.setattr(catalog, f"_{role.upper()}_LOGIN", conninfo_to_dict(billing_db[role])["user"])
    monkeypatch.setenv("NEXPOLY_CAPACITY20_CATALOG", "1")
    monkeypatch.setenv("NEXPOLY_CAPACITY20_PIPELINE", "1" if request.param else "0")
    monkeypatch.delenv("NEXPOLY_DB_POOL_ENABLED", raising=False)
    monkeypatch.delenv("USAGE_ENTITLEMENTS_ENABLED", raising=False)
    owner = _register(billing_db)
    with psycopg.connect(billing_db["service"], row_factory=dict_row) as conn:
        _entitlement_store.set_owner_tier(conn, owner_user_id=owner, tier="member")
    settings = AuthSettings(billing_db["api"], billing_db["auth"], billing_db["service"])
    return owner, AuthService(settings)


def _assert_blocked(observer, blocked, blocking, pending):
    deadline = monotonic() + 3
    while monotonic() < deadline and not pending.done():
        if blocking in observer.execute("SELECT pg_blocking_pids(%s) AS pids", (blocked,)).fetchone()["pids"]:
            return
        sleep(0.01)
    pytest.fail("expected a conflicting account lock")


def test_rolled_back_public_check_restores_rls_and_revalidates_each_entry(member, billing_db):
    owner, auth = member
    repo = EntitlementRepository(billing_db["api"])
    with user_context(Identity(owner), auth.settings):
        assert repo.resolve_access_tier(owner_user_id=owner) == "member"
        with psycopg.connect(billing_db["service"], row_factory=dict_row) as conn:
            _entitlement_store.set_owner_tier(conn, owner_user_id=owner, tier="free")
        assert repo.resolve_access_tier(owner_user_id=owner) == "free"
        assert not auth.authorize_prediction_start(owner)


def test_twenty_concurrent_mixed_tiers_are_resolved_for_each_role(member, billing_db, monkeypatch):
    first, auth = member
    owners = [first] + [_register(billing_db) for _ in range(19)]
    with psycopg.connect(billing_db["service"], row_factory=dict_row) as conn:
        for owner in owners[2::2]:
            _entitlement_store.set_owner_tier(conn, owner_user_id=owner, tier="member")
    public, barrier = [], Barrier(20, timeout=6)
    original = catalog.validate_access_tier_schema

    def count_checks(conn, **kwargs):
        assert not conn.execute("SELECT current_setting('app.user_id',true) AS actor").fetchone()["actor"]
        public.append(conn.info.user)
        return original(conn, **kwargs)

    # Allow all test connections to open before the fixed-size group closes.
    monkeypatch.setattr(catalog, "check_catalog", catalog._Batches(window=2, timeout=5).check)
    monkeypatch.setattr(catalog, "validate_access_tier_schema", count_checks)
    repo = EntitlementRepository(billing_db["api"])

    def check(owner):
        with user_context(Identity(owner), auth.settings):
            barrier.wait()
            tier = repo.resolve_access_tier(owner_user_id=owner)
            barrier.wait()
            return tier, auth.authorize_prediction_start(owner)

    with ThreadPoolExecutor(max_workers=20) as pool:
        assert list(pool.map(check, owners)) == [("member", True), ("free", False)] * 10
    assert public == [catalog._API_LOGIN, catalog._SERVICE_LOGIN]


@pytest.mark.parametrize("relation", ["billing.subscriptions", "usage_entitlements.owner_entitlements"])
def test_catalog_checks_each_tables_privileges_after_a_successful_grant(member, billing_db, relation):
    owner, auth = member
    assert auth.authorize_prediction_start(owner)
    table = psycopg.sql.Identifier(*relation.split("."))
    # The disposable database is module-scoped. Restore its original grant
    # even if an assertion fails, before the next independent scenario.
    with psycopg.connect(billing_db["admin"], autocommit=True) as conn:
        conn.execute(psycopg.sql.SQL("REVOKE SELECT ON {} FROM nexpoly_api").format(table))
        try:
            with pytest.raises(ValueError, match="ACL"):
                auth.authorize_prediction_start(owner)
        finally:
            conn.execute(psycopg.sql.SQL("GRANT SELECT ON {} TO nexpoly_api").format(table))
    assert auth.authorize_prediction_start(owner)


@pytest.mark.parametrize("action", ["disable", "downgrade"])
def test_committed_writer_before_start_revokes_waiting_grant(member, billing_db, monkeypatch, action):
    owner, auth = member
    ready = Queue()
    original = catalog.check_catalog

    def checked(conn, *, owner):
        original(conn, owner=owner)
        ready.put(conn.info.backend_pid)

    monkeypatch.setattr(catalog, "check_catalog", checked)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with psycopg.connect(billing_db["admin"], row_factory=dict_row) as writer:
            if action == "disable":
                manage_user(writer, "disable", user_id=owner)
            else:
                _entitlement_store.set_owner_tier(writer, owner_user_id=owner, tier="free")
            pending = pool.submit(auth.authorize_prediction_start, owner)
            _assert_blocked(writer, ready.get(timeout=4), writer.info.backend_pid, pending)
        assert not pending.result(timeout=4)


def test_subscription_expires_during_lock_wait(member, billing_db, monkeypatch):
    _, auth = member
    owner = _register(billing_db)
    ready = Queue()
    original = catalog.check_catalog

    def checked(conn, *, owner):
        original(conn, owner=owner)
        ready.put(conn.info.backend_pid)

    with psycopg.connect(billing_db["service"]) as conn:
        conn.execute("""INSERT INTO billing.subscriptions(owner_user_id,paid_through)
                        VALUES(%s,clock_timestamp()+interval '2 seconds')""", (owner,))
    assert auth.authorize_prediction_start(owner)
    monkeypatch.setattr(catalog, "check_catalog", checked)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with psycopg.connect(billing_db["service"], row_factory=dict_row) as writer:
            writer.execute("SELECT user_id FROM auth.users WHERE user_id=%s FOR UPDATE", (owner,))
            pending = pool.submit(auth.authorize_prediction_start, owner)
            _assert_blocked(writer, ready.get(timeout=4), writer.info.backend_pid, pending)
            seconds = writer.execute("""SELECT extract(epoch from (paid_through-clock_timestamp())) AS remaining
                FROM billing.subscriptions WHERE owner_user_id=%s""", (owner,)).fetchone()["remaining"]
            assert 0 < seconds <= 2
            sleep(float(seconds) + 0.02)
        assert not pending.result(timeout=4)


def test_start_allows_other_readers_then_serializes_downgrade(member, billing_db, monkeypatch):
    owner, auth = member
    ready, release = Queue(), Event()
    original = entitlements.resolve_access_tier

    def pause_after_tier(conn, *, owner_user_id):
        result = original(conn, owner_user_id=owner_user_id)
        ready.put(conn.info.backend_pid)
        assert release.wait(6)
        return result

    def downgrade():
        with psycopg.connect(billing_db["service"], row_factory=dict_row) as writer:
            ready.put(writer.info.backend_pid)
            return _entitlement_store.set_owner_tier(writer, owner_user_id=owner, tier="free")

    with ThreadPoolExecutor(max_workers=2) as pool, monkeypatch.context() as patch:
        patch.setattr(entitlements, "resolve_access_tier", pause_after_tier)
        grant = pool.submit(auth.authorize_prediction_start, owner)
        try:
            reader_pid = ready.get(timeout=4)
            with psycopg.connect(billing_db["auth"], row_factory=dict_row) as conn:
                conn.execute("SET LOCAL lock_timeout='1s'")
                assert conn.execute("SELECT user_id FROM auth.users WHERE user_id=%s FOR SHARE", (owner,)).fetchone()
            pending = pool.submit(downgrade)
            with psycopg.connect(billing_db["admin"], row_factory=dict_row) as observer:
                _assert_blocked(observer, ready.get(timeout=3), reader_pid, pending)
        finally:
            release.set()
        assert grant.result(timeout=3)
        assert pending.result(timeout=3)["changed"]
    assert not auth.authorize_prediction_start(owner)


def test_pipeline_maps_catalog_results_to_their_own_relations(billing_db):
    from app.services import billing_schema, entitlement_schema
    from app.services.catalog_queries import catalog_reader

    with psycopg.connect(billing_db["admin"], row_factory=dict_row) as conn, conn.cursor() as cursor:
        for name in ("billing", "usage_entitlements"):
            schema = conn.execute("SELECT oid,nspowner FROM pg_namespace WHERE nspname=%s", (name,)).fetchone()
            tables = conn.execute("SELECT oid,relowner FROM pg_class WHERE relnamespace=%s AND relkind='r'",
                                  (schema["oid"],)).fetchall()
            assert len(tables) > 1
            queries = {t["oid"]: (billing_schema._table_queries(t, schema) if name == "billing"
                                  else entitlement_schema._table_queries(t)) for t in tables}
            serial = catalog_reader(conn, cursor, queries, pipeline=False)
            grouped = catalog_reader(conn, cursor, queries, pipeline=True)
            for oid, checks in queries.items():
                for key in checks:
                    left, right = serial(oid, key), grouped(oid, key)
                    if key == "columns":
                        assert left == right
                    else:
                        assert sorted(left, key=repr) == sorted(right, key=repr), (name, oid, key)


def test_pipeline_groups_each_schema_in_two_catalog_batches(billing_db, monkeypatch):
    from app.services import billing_schema, entitlement_schema
    from app.services.catalog_queries import catalog_reader

    with psycopg.connect(billing_db["api"], row_factory=dict_row) as conn:
        for module, validate in ((billing_schema, billing_schema.validate_billing_schema),
                                 (entitlement_schema, entitlement_schema.validate_entitlement_schema)):
            groups = []

            def record(connection, cursor, queries, *, pipeline):
                if pipeline:
                    groups.append([key for checks in queries.values() for key in checks])
                return catalog_reader(connection, cursor, queries, pipeline=pipeline)

            monkeypatch.setattr(module, "catalog_reader", record)
            assert validate(conn, pipeline=True) == validate(conn)
            inventory, details = groups
            assert {"tables", "functions"} <= set(inventory)
            assert {"table_acl", "function_acl"} <= set(details)
            if module is billing_schema:
                assert "columns" not in details and details.count("table_columns") == 1
                assert {"registration_triggers", "insert_columns", "defaults"} <= set(details)


@pytest.mark.parametrize("change, reason", [
    ("ALTER TABLE billing.orders RENAME COLUMN merchant_id TO other_id", "orders columns"),
    ("ALTER TABLE billing.accounts ALTER COLUMN legacy_member SET DEFAULT true", "registration defaults"),
])
def test_grouped_billing_columns_and_registration_are_fresh(billing_db, change, reason):
    from app.services.billing_schema import validate_billing_schema

    with psycopg.connect(billing_db["admin"], row_factory=dict_row) as conn:
        assert validate_billing_schema(conn, pipeline=True)["validated"]
        with conn.transaction(force_rollback=True):
            conn.execute(change)
            for pipeline in (False, True):
                with pytest.raises(ValueError, match=reason):
                    validate_billing_schema(conn, pipeline=pipeline)
        assert validate_billing_schema(conn, pipeline=True)["validated"]


@pytest.mark.parametrize("schema, function", [
    ("billing", "initialize_account"),
    ("usage_entitlements", "validate_event"),
])
def test_single_function_acl_drift_is_rejected_by_both_readers(billing_db, schema, function):
    from app.services.billing_schema import validate_billing_schema
    from app.services.entitlement_schema import validate_entitlement_schema

    validate = validate_billing_schema if schema == "billing" else validate_entitlement_schema
    with psycopg.connect(billing_db["admin"], row_factory=dict_row) as conn:
        path = conn.execute("SHOW search_path").fetchone()
        assert validate(conn, pipeline=True) == validate(conn, pipeline=False)
        with conn.transaction(force_rollback=True):
            conn.execute(psycopg.sql.SQL("GRANT EXECUTE ON FUNCTION {}() TO PUBLIC").format(
                psycopg.sql.Identifier(schema, function)))
            for pipeline in (False, True):
                with pytest.raises(ValueError, match=function + " .*ACL"):
                    validate(conn, pipeline=pipeline)
                assert conn.execute("SHOW search_path").fetchone() == path
        assert validate(conn, pipeline=True)["validated"]


def test_grant_tier_and_expiry_are_owner_scoped_live_reads(member, billing_db):
    from task_usage.entitlement_access import resolve_billing_membership
    from uuid import uuid4
    owner, _ = member
    with psycopg.connect(billing_db["api"], row_factory=dict_row) as conn:
        conn.execute("SELECT set_config('app.user_id', %s, true)", (str(owner),))
        with pytest.raises(entitlements.EntitlementPolicyError):
            resolve_billing_membership(conn, owner_user_id=uuid4())
        result = resolve_billing_membership(conn, owner_user_id=owner)
        assert result == {"tier": "member", "paid_until": None}
        with psycopg.connect(billing_db["service"], row_factory=dict_row) as writer:
            _entitlement_store.set_owner_tier(writer, owner_user_id=owner, tier="free")
        assert resolve_billing_membership(conn, owner_user_id=owner)["tier"] == "free"


def test_grant_uses_current_subscription_deadline_inside_one_api_transaction(billing_db):
    from task_usage.entitlement_access import resolve_billing_membership

    owner = _register(billing_db)
    with psycopg.connect(billing_db["api"], row_factory=dict_row) as reader:
        reader.execute("SELECT set_config('app.user_id', %s, true)", (owner,))
        assert resolve_billing_membership(reader, owner_user_id=owner) == {"tier": "free", "paid_until": None}
        with psycopg.connect(billing_db["service"]) as writer:
            paid = writer.execute("""
                INSERT INTO billing.subscriptions(owner_user_id, paid_through)
                VALUES (%s, clock_timestamp() + interval '1 month') RETURNING paid_through
            """, (owner,)).fetchone()[0]
        assert resolve_billing_membership(reader, owner_user_id=owner) == {"tier": "member", "paid_until": paid}

        # Expire at the writer's database clock. This instant is later than
        # the reader's transaction start, yet already past on the next read.
        # A transaction-stable now() would incorrectly keep granting access.
        with psycopg.connect(billing_db["service"]) as writer:
            expired = writer.execute("""
                UPDATE billing.subscriptions SET paid_through=clock_timestamp()
                 WHERE owner_user_id=%s RETURNING paid_through
            """, (owner,)).fetchone()[0]
        assert resolve_billing_membership(reader, owner_user_id=owner) == {"tier": "free", "paid_until": expired}


@pytest.mark.parametrize("legacy", [False, True])
def test_grant_override_precedes_active_subscription_and_legacy_membership(billing_db, legacy):
    from task_usage.entitlement_access import resolve_billing_membership

    owner = _register(billing_db)
    with psycopg.connect(billing_db["service"]) as writer:
        if legacy:
            writer.execute("UPDATE billing.accounts SET legacy_member=true WHERE owner_user_id=%s", (owner,))
        paid = writer.execute("""
            INSERT INTO billing.subscriptions(owner_user_id, paid_through)
            VALUES (%s, clock_timestamp() + interval '1 month') RETURNING paid_through
        """, (owner,)).fetchone()[0]
    with psycopg.connect(billing_db["api"], row_factory=dict_row) as reader:
        reader.execute("SELECT set_config('app.user_id', %s, true)", (owner,))
        assert resolve_billing_membership(reader, owner_user_id=owner) == {
            "tier": "member", "paid_until": None if legacy else paid}
        with psycopg.connect(billing_db["service"], row_factory=dict_row) as writer:
            _entitlement_store.set_owner_tier(writer, owner_user_id=owner, tier="free")
        assert resolve_billing_membership(reader, owner_user_id=owner)["tier"] == "free"
        with psycopg.connect(billing_db["service"], row_factory=dict_row) as writer:
            _entitlement_store.set_owner_tier(writer, owner_user_id=owner, tier="member")
        assert resolve_billing_membership(reader, owner_user_id=owner) == {"tier": "member", "paid_until": None}


def test_disposable_billing_checks_live_owner_and_saved_snapshot(member, billing_db, monkeypatch):
    import os
    from app.services import entitlement_repository as repository
    from task_usage import entitlement_access

    owner, auth = member
    repo = EntitlementRepository(billing_db["api"])
    for name in ("DEV9001_DISPOSABLE_CI", "DEV9001_CHAIN_MIXED", "NEXPOLY_CAPACITY20_RF_START"):
        monkeypatch.setenv(name, "1")
    optimized = os.environ["NEXPOLY_CAPACITY20_PIPELINE"] == "1"
    assert repository._isolated_billing() is optimized
    seen = []
    lookup = entitlement_access.resolve_billing_membership

    def checked(connection, *, owner_user_id):
        assert owner_user_id == owner
        seen.append(owner)
        return lookup(connection, owner_user_id=owner)

    monkeypatch.setattr(entitlement_access, "resolve_billing_membership", checked)
    with user_context(Identity(owner), auth.settings):
        assert repo.resolve_access_tier(owner_user_id=owner) == "member"
        assert repo.read_saved_operations(owner_user_id=owner) == []
        with psycopg.connect(billing_db["service"], row_factory=dict_row) as writer:
            _entitlement_store.set_owner_tier(writer, owner_user_id=owner, tier="free")
        assert repo.resolve_access_tier(owner_user_id=owner) == "free"
        assert seen == ([owner, owner] if optimized else [])
        monkeypatch.delenv("DEV9001_DISPOSABLE_CI")
        assert not repository._isolated_billing()
        assert repo.resolve_access_tier(owner_user_id=owner) == "free"
        assert seen == ([owner, owner] if optimized else [])
