"""Bounded, closed groups for the ten-owner pilot's simultaneous catalog checks."""
from dataclasses import dataclass, field
import json
from threading import Condition, Event, Thread
from time import monotonic

import psycopg
from psycopg.rows import dict_row

from app.services.entitlement_repository import validate_access_tier_schema


def connection_identity(connection, owner=None):
    row = connection.execute("""SELECT current_user AS role, current_database() AS db,
        (SELECT oid FROM pg_database WHERE datname=current_database()) AS oid,
        pg_postmaster_start_time() AS started, current_setting('app.user_id',true) AS owner""").fetchone()
    if row["role"] != "m2_api" or row["db"] != "nexpoly_deploy_m6" or (row["owner"] or None) != owner:
        raise ValueError("Unexpected catalog or owner database context")
    return row["role"], row["db"], row["oid"], row["started"]


def catalog_check(dsn, key):
    # No owner/session GUC or service credential is used by the shared worker.
    with psycopg.connect(dsn, row_factory=dict_row, connect_timeout=3,
                         options="-c statement_timeout=2000") as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        if connection_identity(conn) != key:
            raise ValueError("Catalog check connected to a different database")
        started = monotonic()
        # The release ledger is the only non-catalog data read in this check.
        # Hold the relation stable through validation and reject owner-dependent views.
        conn.execute("LOCK TABLE governance.schema_migrations IN ACCESS SHARE MODE")
        ledger = conn.execute("""SELECT relkind = 'r' AND NOT relrowsecurity AS common
            FROM pg_catalog.pg_class WHERE oid='governance.schema_migrations'::regclass""").fetchone()
        if not ledger or not ledger["common"]:
            raise ValueError("The migration ledger is not shared across API owners")
        if not validate_access_tier_schema(conn):
            raise ValueError("Ten-owner catalog requires completed entitlement cutover")
        return (monotonic() - started) * 1000


@dataclass
class _Group:
    key: tuple
    close_at: float
    deadline: float
    members: int = 0
    done: Event = field(default_factory=Event)
    schema_ms: float | None = None


class CatalogBatchBusy(RuntimeError):
    """This caller has never been assigned to a shared check."""


class ClosedSchemaBatches:
    def __init__(self, check, *, collect_seconds=0.045, timeout_seconds=4.0, max_groups=3):
        self.check = check
        self.collect_seconds = collect_seconds
        self.timeout_seconds = timeout_seconds
        self.max_groups = max_groups
        self.condition = Condition()
        self.pending = None
        self.active = 0

    def verify(self, key):
        with self.condition:
            now = monotonic()
            group = self.pending
            if group is None or group.key != key or now >= group.close_at:
                if self.active >= self.max_groups:
                    raise CatalogBatchBusy("Catalog check capacity exceeded")
                group = _Group(key, now + self.collect_seconds, now + self.timeout_seconds)
                self.pending = group
                self.active += 1
                try:
                    Thread(target=self._run, args=(group,), daemon=True).start()
                except RuntimeError as exc:
                    self.pending = None
                    self.active -= 1
                    raise CatalogBatchBusy("Catalog worker unavailable") from exc
            group.members += 1
            if group.members >= 10:
                self.pending = None
            self.condition.notify_all()

        if not group.done.wait(max(0, group.deadline - monotonic())) or group.schema_ms is None:
            raise RuntimeError("Catalog check unavailable")
        return group.schema_ms

    def _run(self, group):
        try:
            with self.condition:
                while self.pending is group:
                    remaining = group.close_at - monotonic()
                    if remaining <= 0:
                        self.pending = None
                        break
                    self.condition.wait(remaining)
            # Membership has closed under the same lock used by every joiner.
            duration = self.check(group.key)
            if monotonic() < group.deadline:
                group.schema_ms = duration
        except Exception:
            pass  # All collected requests fail closed, including checker connection errors.
        finally:
            with self.condition:
                if self.pending is group:
                    self.pending = None
                self.active -= 1
                group.done.set()
            try:
                print(json.dumps({"event": "openscience_authority_schema_group", "members": group.members,
                                  "ok": group.schema_ms is not None, "schema_ms": group.schema_ms}), flush=True)
            except OSError:
                pass
