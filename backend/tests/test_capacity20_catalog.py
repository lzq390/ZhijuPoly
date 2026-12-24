"""The portal can share concurrent structural checks, never an access decision."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Barrier, Event
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from app.auth.context import Identity, current_owner_id, user_context
from app.auth.service import AuthService
from app.services import entitlement_catalog as catalog, entitlement_repository as repository
from app.services.catalog_queries import catalog_reader
from task_usage import entitlements


class Connection:
    info = SimpleNamespace(host="/pg", port=5432)

    def __init__(self, owner):
        role = "m2_api" if owner else "m2_service"
        self.identity = dict(role=role, login=role, actor=owner, db="nexpoly_deploy_m6",
                             oid=42, started=1, isolation="read committed", path="public")
        self.pipelining = False
        self.steps = []
        self.common = True

    @contextmanager
    def pipeline(self):
        self.pipelining = True
        try:
            yield
        finally:
            self.pipelining = False

    @contextmanager
    def transaction(self, *, force_rollback):
        assert force_rollback
        original = self.identity["actor"]
        try:
            yield
        finally:
            self.identity["actor"] = original

    def execute(self, sql):
        if "current_user AS role" in sql:
            assert not self.pipelining
            return SimpleNamespace(fetchone=lambda: dict(self.identity))
        if "set_config('app.user_id','',true)" in sql:
            self.steps.append(("clear", self.pipelining))
            self.identity["actor"] = None
        elif "AS common" in sql:
            self.steps.append(("visibility", self.pipelining))
            def read():
                assert not self.pipelining
                return dict(common=self.common)
            return SimpleNamespace(fetchone=read)
        else:
            assert "LOCK TABLE governance.schema_migrations IN ACCESS SHARE MODE" in sql
            self.steps.append(("lock", self.pipelining))


@pytest.mark.parametrize("pipeline", [False, True])
def test_private_ledger_never_reaches_validation_and_restores_actor(monkeypatch, pipeline):
    monkeypatch.setenv("NEXPOLY_CAPACITY20_PIPELINE", "1" if pipeline else "0")
    owner = str(uuid4())
    conn = Connection(owner)
    conn.common = False
    validator = Mock()
    monkeypatch.setattr(catalog, "validate_access_tier_schema", validator)
    with pytest.raises(entitlements.EntitlementPolicyError, match="shared release ledger"):
        catalog._validate(conn, catalog._identity(conn, owner), owner)
    validator.assert_not_called()
    assert conn.steps == [(step, pipeline) for step in ("clear", "lock", "visibility")]
    assert conn.identity["actor"] == owner


@pytest.mark.parametrize("pipeline", [False, True])
def test_only_identical_owner_queries_share_one_read_per_pipeline(pipeline):
    executed = []

    class Database:
        active = False

        @contextmanager
        def pipeline(self):
            assert pipeline
            self.active = True
            try:
                yield
            finally:
                self.active = False

        @contextmanager
        def cursor(self, **kwargs):
            yield self

        def execute(self, query, params):
            assert self.active == pipeline
            executed.append((query, params))

        def fetchall(self):
            assert not self.active
            return [{"rolname": "owner"}]

    conn = Database()
    checks = [
        ("check", (["api"], 1, 2)), ("check", (["api"], 1, 2)),
        ("check", (["api"], 3, 2)), ("check", (["api"], 1, 3)),
        ("check", (["service"], 1, 2)), ("other", (["api"], 1, 2)),
    ]
    queries = {oid: {"ownership": check} for oid, check in enumerate(checks)}
    for _ in range(2):
        rows = catalog_reader(conn, conn, queries, pipeline=pipeline)
        for oid in queries:
            assert rows(oid, "ownership") == [{"rolname": "owner"}]
    assert executed == (checks[1:] if pipeline else checks) * 2


@pytest.mark.parametrize("pipeline", [False, True])
@pytest.mark.parametrize("passes", [True, False])
def test_simultaneous_owners_only_share_the_public_check(monkeypatch, passes, pipeline):
    monkeypatch.setenv("NEXPOLY_CAPACITY20_CATALOG", "1")
    monkeypatch.setenv("NEXPOLY_CAPACITY20_PIPELINE", "1" if pipeline else "0")
    monkeypatch.delenv("USAGE_ENTITLEMENTS_ENABLED", raising=False)
    monkeypatch.setattr(catalog, "check_catalog", catalog._Batches(window=1).check)
    tiers = {str(uuid4()): "member" if i % 2 else "free" for i in range(20)}
    barrier = Barrier(20, timeout=5)
    checks, reads = [], []

    @contextmanager
    def borrow(_dsn):
        conn = Connection(current_owner_id())
        barrier.wait()
        try:
            yield conn
        finally:
            assert conn.identity["actor"] == current_owner_id()

    def public(conn, **options):
        assert conn.identity["actor"] is None
        checks.append(options)
        return passes

    def resolve(conn, *, owner_user_id):
        assert owner_user_id == current_owner_id() == conn.identity["actor"]
        reads.append(owner_user_id)
        return tiers[owner_user_id]

    monkeypatch.setattr(repository, "postgres_connection", borrow)
    monkeypatch.setattr(catalog, "validate_access_tier_schema", public)
    monkeypatch.setattr(entitlements, "resolve_access_tier", resolve)

    def access(owner):
        with user_context(Identity(owner)):
            return repository.EntitlementRepository().resolve_access_tier(owner_user_id=owner)

    with ThreadPoolExecutor(max_workers=20) as pool:
        outcomes = [pool.submit(access, owner) for owner in tiers]
        if passes:
            assert [job.result(timeout=5) for job in outcomes] == list(tiers.values())
            assert sorted(reads) == sorted(tiers)
        else:
            assert all(isinstance(job.exception(timeout=5), entitlements.EntitlementPolicyError)
                       for job in outcomes)
            assert not reads
    assert checks == [{"pipeline": True} if pipeline else {}]


def test_arrivals_during_or_after_validation_always_start_fresh_checks(monkeypatch):
    monkeypatch.delenv("NEXPOLY_CAPACITY20_PIPELINE", raising=False)
    entered, release = Event(), Event()
    batches = catalog._Batches(window=0.001)
    first, second = Connection(None), Connection(None)

    def validate(conn):
        if conn is first:
            entered.set()
            assert release.wait(3)
            return True
        return False

    monkeypatch.setattr(catalog, "validate_access_tier_schema", validate)
    with ThreadPoolExecutor(max_workers=2) as pool:
        future = pool.submit(batches.check, first, owner=None)
        try:
            assert entered.wait(3)
            late = pool.submit(batches.check, second, owner=None)
            with batches.condition:
                assert batches.condition.wait_for(lambda: bool(batches.pending), 1)
            assert not late.done()
        finally:
            release.set()
        future.result(timeout=3)
        with pytest.raises(entitlements.EntitlementPolicyError):
            late.result(timeout=3)
    with pytest.raises(entitlements.EntitlementPolicyError):
        batches.check(second, owner=None)


@pytest.mark.parametrize("field", ["role", "login", "actor", "db", "isolation"])
def test_batch_rejects_wrong_role_database_owner_or_snapshot(field):
    owner = str(uuid4())
    conn = Connection(owner)
    conn.identity[field] = "different"
    with pytest.raises(entitlements.EntitlementPolicyError):
        catalog.check_catalog(conn, owner=owner)


def test_no_batch_for_caller_transaction_or_opt_out(monkeypatch):
    owner = str(uuid4())
    auth = AuthService(None)
    original = Mock(return_value=True)
    monkeypatch.setattr(auth, "authorize_memory_start", original)
    monkeypatch.delenv("NEXPOLY_CAPACITY20_CATALOG", raising=False)
    assert auth.authorize_prediction_start(owner)
    original.assert_called_once_with(owner)
    monkeypatch.setenv("NEXPOLY_CAPACITY20_CATALOG", "1")
    reader = Mock(return_value="free")
    monkeypatch.setattr(repository, "read_access_tier", reader)
    conn = Connection(owner)
    with user_context(Identity(owner)):
        assert repository.EntitlementRepository().resolve_access_tier(
            owner_user_id=owner, connection=conn) == "free"
    reader.assert_called_once_with(conn, owner_user_id=owner)


def test_prediction_locks_after_catalog_then_checks_current_tier_each_time(monkeypatch):
    monkeypatch.setenv("NEXPOLY_CAPACITY20_CATALOG", "1")
    owner = str(uuid4())
    auth = AuthService(None)
    stages = []
    user = dict(status="active", is_system=False)
    tiers = iter(["member", "free"])

    def lock(sql, args):
        assert "FROM auth.users" in sql and "FOR SHARE" in sql and args == (owner,)
        stages.append("lock")
        return SimpleNamespace(fetchone=lambda: user)

    @contextmanager
    def connection(*, service):
        assert service
        yield SimpleNamespace(execute=lock)
        stages.append("commit")

    def tier(conn, *, owner_user_id):
        assert owner_user_id == owner
        stages.append("tier")
        return next(tiers)

    monkeypatch.setattr(auth, "connection", connection)
    monkeypatch.setattr(catalog, "check_catalog", lambda conn, owner: stages.append("schema"))
    monkeypatch.setattr(entitlements, "resolve_access_tier", tier)
    assert auth.authorize_prediction_start(owner)
    assert not auth.authorize_prediction_start(owner)
    user["status"] = "disabled"
    assert not auth.authorize_prediction_start(owner)
    assert stages == ["schema", "lock", "tier", "commit"] * 2 + ["schema", "lock", "commit"]


def test_offline_release_pins_files_only_and_rejects_changed_database(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from app.auth import isolation_ledger as ledger
    import os

    monkeypatch.setattr(ledger, "_frozen_release", None)
    monkeypatch.setattr(os, "statvfs", lambda _: SimpleNamespace(f_flag=0))
    with pytest.raises(ValueError, match="read-only"):
        ledger.pin_readonly_release()
    monkeypatch.setattr(os, "statvfs", lambda _: SimpleNamespace(f_flag=os.ST_RDONLY))
    ledger.pin_readonly_release()
    with pytest.raises(ValueError, match="read-only"):
        ledger.pin_readonly_release()
    validator = Mock(wraps=ledger.validate_migration_manifest_entries)
    monkeypatch.setattr(ledger, "validate_migration_manifest_entries", validator)
    conn = Mock()
    conn.execute.return_value = []
    for pipeline in (True, False):
        with pytest.raises(ValueError, match="exact canonical"):
            ledger.validate_application_migration_ledger(conn, require_usage=False,
                                                          require_entitlements=False, pipeline=pipeline)
        assert validator.call_count == int(not pipeline)
    assert conn.execute.call_count == 2


@pytest.mark.parametrize("delivery_first", [False, True])
def test_delivery_closes_idle_window_but_not_current_validation(monkeypatch, delivery_first):
    # The ordinary batching window outlasts this test. A delivery either
    # opens a shorter one or wakes the waiting leader before its timeout.
    batches = catalog._Batches(window=30, timeout=5)
    validated = []
    monkeypatch.setattr(catalog, "_validate", lambda conn, key, owner: validated.append(owner))
    first, second = (str(uuid4()) for _ in range(2))
    with ThreadPoolExecutor(max_workers=2) as pool:
        job = pool.submit(batches.check, Connection(first), owner=first, delivery=delivery_first)
        if not delivery_first:
            with batches.condition:
                assert batches.condition.wait_for(lambda: bool(batches.pending), 2)
            peer = pool.submit(batches.check, Connection(second), owner=second, delivery=True)
            peer.result(timeout=2)
        job.result(timeout=2)
    assert validated == [first]
    assert not batches.pending and not batches.running
