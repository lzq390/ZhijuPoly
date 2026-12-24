from __future__ import annotations

from contextlib import AbstractContextManager, contextmanager


class PostgresUnavailableError(RuntimeError):
    pass


def postgres_connection(dsn: str, *, readonly_snapshot: bool = False) -> AbstractContextManager:
    return _connection(dsn, readonly_snapshot, runtime=False)


def runtime_postgres_connection(dsn: str, *, readonly_snapshot: bool = False) -> AbstractContextManager:
    return _connection(dsn, readonly_snapshot, runtime=True)


def dev9001_lab_connection(dsn: str, *, readonly_snapshot: bool = False) -> AbstractContextManager:
    return _connection(dsn, readonly_snapshot, runtime=True, lab=True)


@contextmanager
def _connection(dsn, readonly_snapshot, *, runtime, lab=False):
    from app.auth.context import database_settings, is_service_context, current_owner_id
    from app.postgres_pool import runtime_connection
    import os
    settings = database_settings()
    role = None
    # Trusted background services explicitly opt in; an API request can never
    # elevate by supplying a header or owner argument.
    if lab:
        if (not runtime or os.getenv("NEXPOLY_DEV9001_RUNTIME") != "1"
                or os.getenv("NEXPOLY_DB_POOL_ENABLED") != "1" or is_service_context()
                or settings is None or not current_owner_id(required=False)
                or not dsn or dsn != os.getenv("LAB_DATA_POSTGRES_DSN")
                or dsn in (settings.application_dsn, settings.auth_dsn, settings.service_dsn)):
            raise PostgresUnavailableError("Expected an authenticated development Lab connection")
        role = "lab"
    elif is_service_context():
        dsn = getattr(settings, "service_dsn", None) or os.getenv("APP_SERVICE_POSTGRES_DSN", dsn)
        if dsn and dsn == getattr(settings, "service_dsn", None):
            role = "service"
    elif settings is not None and dsn == settings.application_dsn:
        role = "app"
    try:
        import psycopg
    except ImportError as exc:  # pragma: no cover - depends on deployment environment
        raise PostgresUnavailableError("Postgres driver is not installed") from exc

    try:
        with runtime_connection(role if runtime else None, dsn) as connection:
            if readonly_snapshot:
                connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            owner = current_owner_id(required=False)
            if owner is not None and not is_service_context():
                connection.execute("SELECT set_config('app.user_id', %s, true)", (owner,))
            yield connection
    except psycopg.OperationalError as exc:  # pragma: no cover - requires live Postgres failure
        raise PostgresUnavailableError("PI Postgres database is not reachable") from exc
