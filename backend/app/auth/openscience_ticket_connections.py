"""Request-local, role-separated PostgreSQL connections for the ten-owner experiment."""
from contextlib import contextmanager
from contextvars import ContextVar
import json
from threading import BoundedSemaphore, Lock

import psycopg
from psycopg.pq import TransactionStatus
from psycopg.rows import dict_row

from app.auth.context import current_identity, is_service_context


current = ContextVar("openscience_ticket_connections", default=None)
_slots = BoundedSemaphore(10)


class TicketConnections:
    def __init__(self, mode, settings, timing_id, *, slots=None):
        self.slots = _slots if slots is None else slots
        self.reuse = mode == "batch-reuse" and self.slots.acquire(blocking=False)
        self.scope = "request" if self.reuse else ("baseline" if mode == "batch" else "capacity")
        self.mode, self.timing_id = mode, timing_id
        self.dsns = {"auth": settings.auth_dsn, "api": settings.application_dsn}
        self.counts = {role + "_" + key: 0 for role in self.dsns for key in ("open", "borrow", "close")}
        self.lock = Lock()
        self.handles = {}
        self.in_use = set()
        self.observing = 0
        self.actor = None
        self.status = None
        self.reported = False

    def bind_actor(self, login):
        if self.reuse and login is not None:
            actor = str(login["user_id"]), str(login["session_id"])
            with self.lock:
                if self.actor is not None and self.actor != actor:
                    raise RuntimeError("Ticket request changed its authenticated identity")
                self.actor = actor

    @contextmanager
    def observe(self, role, original):
        """Count the original factory without changing transaction or error handling."""
        conn = None
        with self.lock:
            self.observing += 1
        try:
            with original as conn:
                with self.lock:
                    self.counts[role + "_open"] += 1
                    self.counts[role + "_borrow"] += 1
                yield conn
        finally:
            with self.lock:
                if conn is not None and conn.closed:
                    self.counts[role + "_close"] += 1
                self.observing -= 1
                if self.status is not None:
                    self._close_idle()

    def _checkout(self, role, dsn):
        identity = current_identity(False)
        actor = (identity.user_id, identity.session_id) if identity is not None else None
        with self.lock:
            if (self.status is not None or dsn != self.dsns[role] or role in self.in_use or is_service_context()
                    or actor != self.actor or (role == "api" and actor is None)):
                raise RuntimeError("Invalid request-scoped database checkout")
            self.in_use.add(role)
            return self.handles.get(role), actor

    @contextmanager
    def borrow(self, role, dsn):
        conn, actor = self._checkout(role, dsn)
        try:
            if conn is None:
                conn = psycopg.connect(dsn, row_factory=dict_row, connect_timeout=3, autocommit=True)
                with self.lock:
                    self.handles[role] = conn
                    self.counts[role + "_open"] += 1
                    if self.status is not None:
                        raise RuntimeError("Ticket request finished during database connection")
            if conn.closed or conn.info.transaction_status != TransactionStatus.IDLE:
                raise RuntimeError("Ticket role did not start with an idle database connection")
            with conn.transaction():
                session = conn.execute("""SELECT current_user AS role, session_user AS login, current_database() AS db,
                    nullif(current_setting('app.user_id',true),'') AS owner,
                    current_setting('transaction_isolation') AS isolation""").fetchone()
                expected = "m2_" + role
                if (session["role"] != expected or session["login"] != expected or session["db"] != "nexpoly_deploy_m6"
                        or session["owner"] is not None or session["isolation"] != "read committed"):
                    raise RuntimeError("Unexpected ticket transaction identity or isolation")
                if role == "api":
                    bound = conn.execute("SELECT set_config('app.user_id',%s,true) AS owner", (actor[0],)).fetchone()
                    if bound["owner"] != actor[0]:
                        raise RuntimeError("Ticket transaction did not bind its authenticated owner")
                with self.lock:
                    self.counts[role + "_borrow"] += 1
                yield conn
                with self.lock:
                    if self.status is not None:
                        raise RuntimeError("Ticket request ended before transaction completion")
        finally:
            with self.lock:
                self.in_use.remove(role)
                if self.status is not None:
                    self._close_idle()

    def _close_idle(self):
        # In-flight SQL keeps its lease until commit/rollback. Closing a psycopg
        # connection while another thread is inside it could block the event loop.
        for role in tuple(self.handles):
            if role not in self.in_use:
                conn = self.handles.pop(role)
                try:
                    conn.close()
                except psycopg.Error:
                    # The handle is never reused. Terminate the underlying libpq session
                    # directly if its normal close reported a transport error.
                    conn.pgconn.finish()
                finally:
                    self.counts[role + "_close"] += int(conn.closed)
        if not self.in_use and not self.observing and not self.reported:
            self.reported = True
            if self.reuse:
                self.slots.release()
            try:
                print(json.dumps({"event": "openscience_authority_issue_connections", "route": "issue_connections",
                                  "timing_id": self.timing_id, "status": self.status, "scope": self.scope,
                                  "mode": self.mode, **self.counts}), flush=True)
            except OSError:
                pass

    def finish(self, status):
        with self.lock:
            self.status = status
            self._close_idle()
