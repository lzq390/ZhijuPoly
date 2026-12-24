"""Closed batches of concurrent catalog checks for the 20-owner portal trial.

Every caller already holds a fresh transaction. The first caller checks the
public contract on its own connection, so a full pool cannot starve the check.
Only completion is shared. No owner, connection or entitlement enters a batch.
"""
from contextlib import nullcontext
from dataclasses import dataclass, field
import json
import logging
import os
from threading import Condition, Event
from time import monotonic

from app.services.entitlement_repository import validate_access_tier_schema
from task_usage.entitlements import EntitlementPolicyError

_DATABASE = "nexpoly_deploy_m6"
_API_LOGIN = "m2_api"
_SERVICE_LOGIN = "m2_service"


def _identity(conn, owner):
    row = conn.execute("""
        SELECT current_user AS role, session_user AS login, current_database() AS db,
               (SELECT oid FROM pg_database WHERE datname=current_database()) AS oid,
               pg_postmaster_start_time() AS started, current_setting('search_path') AS path,
               current_setting('transaction_isolation') AS isolation,
               nullif(current_setting('app.user_id',true),'') AS actor
    """).fetchone()
    expected = _API_LOGIN if owner is not None else _SERVICE_LOGIN
    if (row["role"] != expected or row["login"] != expected or row["actor"] != owner
            or row["db"] != _DATABASE or row["isolation"] != "read committed"):
        raise EntitlementPolicyError("Unexpected portal catalog transaction")
    return (expected, row["db"], row["oid"], row["started"], row["path"], conn.info.host, conn.info.port)


def _validate(conn, key, owner):
    # Roll back the temporary GUC even on success. Keep the outer transaction
    # open and recheck the original role and owner before releasing the batch.
    with conn.transaction(force_rollback=True):
        pipeline = os.getenv("NEXPOLY_CAPACITY20_PIPELINE") == "1"
        # Send in order. Do not read the ledger until the lock and its
        # owner-independent visibility check have both succeeded.
        with conn.pipeline() if pipeline else nullcontext():
            conn.execute("SELECT set_config('app.user_id','',true)")
            conn.execute("LOCK TABLE governance.schema_migrations IN ACCESS SHARE MODE")
            checked = conn.execute("""
                SELECT relkind='r' AND NOT relrowsecurity AS common FROM pg_catalog.pg_class
                WHERE oid='governance.schema_migrations'::regclass
            """)
        ledger = checked.fetchone()
        options = {"pipeline": True} if pipeline else {}
        if not ledger or not ledger["common"] or not validate_access_tier_schema(conn, **options):
            raise EntitlementPolicyError("A shared release ledger and completed cutover are required")
    if _identity(conn, owner) != key:
        raise EntitlementPolicyError("Portal catalog transaction changed")


@dataclass
class _Batch:
    deadline: float
    members: int = 1
    flush: bool = False
    done: Event = field(default_factory=Event)
    passed: bool = False


class _Batches:
    def __init__(self, window=0.012, timeout=4.0):
        self.window = window
        self.timeout = timeout
        self.condition = Condition()
        self.pending = {}
        self.running = set()

    def check(self, conn, *, owner, delivery=False):
        key = _identity(conn, owner)
        with self.condition:
            deadline = monotonic() + self.timeout
            if not self.condition.wait_for(
                    lambda: key not in self.pending or self.pending[key].members < 20, self.timeout):
                raise EntitlementPolicyError("Portal catalog queue unavailable")
            batch = self.pending.get(key)
            leader = batch is None
            if leader:
                batch = self.pending[key] = _Batch(deadline)
                self.condition.notify_all()
                try:
                    # Form the NEXT group while the previous check runs. New
                    # arrivals can never join or reuse the in-flight check.
                    # Allow a small coalescing window on the delivery path.
                    # A delivery joining an open batch can end its idle wait,
                    # but must still wait behind any check already in progress.
                    window = min(self.window, 0.003) if delivery else self.window
                    self.condition.wait_for(lambda: batch.members >= 20 or batch.flush,
                                            min(window, self.timeout))
                    free = self.condition.wait_for(lambda: key not in self.running,
                                                   max(0, deadline - monotonic()))
                    if not free or monotonic() >= deadline:
                        batch.done.set()
                        raise EntitlementPolicyError("Portal catalog queue timeout")
                    self.running.add(key)
                finally:
                    del self.pending[key]
                    self.condition.notify_all()
            else:
                batch.members += 1
                if delivery:
                    batch.flush = True
                if batch.members == 20 or delivery:
                    self.condition.notify_all()

        if leader:
            started = monotonic()
            try:
                _validate(conn, key, owner)
                batch.passed = monotonic() < batch.deadline
            finally:
                batch.done.set()
                with self.condition:
                    self.running.remove(key)
                    self.condition.notify_all()
                logging.getLogger("uvicorn.error").info(json.dumps({
                    "event": "portal_catalog", "role": key[0], "members": batch.members,
                    "schema_ms": round((monotonic() - started) * 1000, 3), "ok": batch.passed,
                }, separators=(",", ":")))
        if not batch.done.wait(max(0, min(deadline, batch.deadline) - monotonic())) or not batch.passed:
            raise EntitlementPolicyError("Portal catalog validation unavailable")


check_catalog = _Batches().check
