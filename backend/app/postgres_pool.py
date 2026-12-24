"""Bounded physical connections for trusted API runtime roles."""
from __future__ import annotations

import atexit
import json
import logging
import os
import selectors
from threading import Lock

_ROLE_LIMITS = {"app": 24, "auth": 8, "service": 8}
_STAT_FIELDS = ("pool_size", "pool_max", "pool_available", "requests_num", "requests_waiting",
                "requests_queued", "requests_wait_ms", "requests_errors")
_lock = Lock()
_pools = {}
_inherited_pools = []


def _after_fork():
    # Pool workers and locks belong to the parent. Do not run their shutdown
    # callbacks, or use their libpq sockets, in the forked copy.
    global _lock, _pools
    if _pools:
        _inherited_pools.append(_pools)
    _pools = {}
    _lock = Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)


def _reset_session(connection):
    # Pool.connection() already committed or rolled back this borrower's work.
    # Also clear session-scoped settings, role, advisory locks and temporary objects.
    # Prepared statements are disabled on these connections so DISCARD ALL cannot
    # invalidate a cached statement name in the client.
    connection.autocommit = True
    connection.execute("DISCARD ALL", prepare=False)
    connection.autocommit = False


def _check_idle_connection(connection):
    # EOF and server-initiated shutdowns make an idle libpq socket readable.
    # Only those sockets need a database round trip before the next borrower.
    from psycopg_pool import ConnectionPool

    with selectors.DefaultSelector() as selector:
        selector.register(connection, selectors.EVENT_READ)
        if selector.select(timeout=0):
            ConnectionPool.check_connection(connection)


def _get_pool(role, dsn):
    import psycopg
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool

    with _lock:
        if role in _pools:
            saved_dsn, pool = _pools[role]
            if dsn != saved_dsn:
                raise psycopg.OperationalError("Runtime database configuration changed; restart the API worker")
            return pool
        if os.getenv("NEXPOLY_DEV9001_RUNTIME") == "1" and role in ("app", "lab"):
            from app.dev9001_config import LAB_POOL_SIZE, POOL_LIMITS

            # Both logins have their own physical sessions. Never add Lab
            # slots on top of the fixed application connection budget.
            if os.getenv("NEXPOLY_DB_POOL_APP_MAX") != str(POOL_LIMITS["app"]):
                raise ValueError("Expected the development application pool budget")
            size = LAB_POOL_SIZE if role == "lab" else POOL_LIMITS["app"] - LAB_POOL_SIZE
        else:
            size = int(os.getenv(f"NEXPOLY_DB_POOL_{role.upper()}_MAX", str(_ROLE_LIMITS[role])))
        timeout = float(os.getenv("NEXPOLY_DB_POOL_TIMEOUT_SECONDS", "3"))
        if not 1 <= size <= 128 or not 0 < timeout <= 30:
            raise ValueError("Database pool size must be 1–128 and checkout timeout must be in (0, 30] seconds")
        name = "nexpoly_pool_" + role
        pool = ConnectionPool(dsn, name=name, min_size=0, max_size=size, timeout=timeout,
                              max_waiting=max(32, 2 * size), open=False,
                              check=_check_idle_connection, reset=_reset_session,
                              kwargs={"row_factory": dict_row, "connect_timeout": 3,
                                      "prepare_threshold": None, "application_name": name})
        pool.open()
        _pools[role] = (dsn, pool)
        return pool


def runtime_connection(role, dsn):
    import psycopg
    from psycopg.rows import dict_row

    if role is not None and os.getenv("NEXPOLY_DB_POOL_ENABLED") == "1":
        return _get_pool(role, dsn).connection()
    return psycopg.connect(dsn, row_factory=dict_row, connect_timeout=3)


def close_runtime_pools():
    with _lock:
        pools = list(_pools.items())
        _pools.clear()
    for role, (_, pool) in pools:
        stats = pool.get_stats()
        metrics = {key: stats.get(key, 0) for key in _STAT_FIELDS}
        logging.getLogger("uvicorn.error").info("%s", json.dumps({"event": "postgres_pool_shutdown", "role": role,
                                                                  **metrics}, separators=(",", ":")))
        pool.close()


atexit.register(close_runtime_pools)
