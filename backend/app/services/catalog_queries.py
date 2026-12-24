"""Read a bounded set of independent catalog queries on the current transaction."""
from contextlib import ExitStack

from psycopg.rows import dict_row


def catalog_reader(connection, cursor, queries, *, pipeline):
    if pipeline:
        # Billing and entitlement checks use the same SQL for every
        # relation. Plan each unordered single-OID query once per check.
        # Owner membership depends on the SQL, roles and owner OIDs, not
        # the relation. Share only identical checks within this one call.
        grouped, results, owners, aliases = {}, {}, {}, {}
        with ExitStack() as stack:
            def execute(query, params):
                result = stack.enter_context(connection.cursor(row_factory=dict_row))
                result.execute(query, params)
                return result

            with connection.pipeline():
                pending = {}
                for oid, checks in queries.items():
                    for key, (query, params) in checks.items():
                        if key == "ownership":
                            signature = (query, tuple(params[0]), *params[1:])
                            first = owners.setdefault(signature, oid)
                            if first != oid:
                                aliases[oid, key] = (first, key)
                                continue
                        if (key in {"table_acl", "column_acl", "policies", "constraints",
                                    "primary_key", "foreign_key", "triggers", "function_acl"}
                                and params == (oid,) and query.count("%s") == 1):
                            grouped.setdefault((key, query), []).append(oid)
                            results[oid, key] = []
                        else:
                            pending[oid, key] = execute(query, params)
                batches = []
                for (key, query), oids in grouped.items():
                    # Only the static catalog SQL templates enter this
                    # expression. All identifiers from PG remain bound values.
                    sql = ("SELECT src.relid AS catalog_relid, checked.* "
                           "FROM pg_catalog.unnest(%s::pg_catalog.oid[]) AS src(relid) "
                           "CROSS JOIN LATERAL (" + query.replace("%s", "src.relid") + ") AS checked")
                    batches.append((key, execute(sql, (oids,))))
            for pair, result in pending.items():
                results[pair] = result.fetchall()
            for pair, first in aliases.items():
                results[pair] = results[first]
            for key, result in batches:
                for row in result:
                    results[row.pop("catalog_relid"), key].append(row)
        return lambda oid, key: results[oid, key]

    def rows(oid, key):
        cursor.execute(*queries[oid][key])
        return cursor.fetchall()

    return rows
