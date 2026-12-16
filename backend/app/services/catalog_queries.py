"""Read a bounded set of independent catalog queries on the current transaction."""
from contextlib import ExitStack

from psycopg.rows import dict_row


def catalog_reader(connection, cursor, queries, *, pipeline):
    if pipeline:
        # One result per (table OID, check). Synchronize before fetching,
        # and close every cursor on success or error. Results are local to
        # this validation only. No application rows enter the pipeline.
        pending = {}
        with ExitStack() as stack:
            with connection.pipeline():
                for oid, checks in queries.items():
                    for key, args in checks.items():
                        result = stack.enter_context(connection.cursor(row_factory=dict_row))
                        result.execute(*args)
                        pending[oid, key] = result
            results = {key: result.fetchall() for key, result in pending.items()}
        return lambda oid, key: results[oid, key]

    def rows(oid, key):
        cursor.execute(*queries[oid][key])
        return cursor.fetchall()

    return rows
