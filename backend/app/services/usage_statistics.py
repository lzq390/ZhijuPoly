"""Personal task cohorts. Observations are statistics, never billable quantities."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.auth.context import current_owner_id
from app.postgres_database import runtime_postgres_connection as postgres_connection
from app.usage_groups import resolve_group_modules
from task_usage.ledger import METRICS, STATUSES, _MODULE


class UsageQueryError(ValueError):
    """A caller-supplied usage filter failed validation before database access."""


def period(start: datetime | None, end: datetime | None, *, now=None):
    now = now or datetime.now(timezone.utc)
    end = end or now
    start = start or end - timedelta(days=30)
    if any(value.tzinfo is None or value.utcoffset() is None for value in (start, end)):
        raise UsageQueryError("Date filters require an explicit timezone")
    start, end = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
    if start >= end or end - start > timedelta(days=366):
        raise UsageQueryError("Choose a positive interval of at most 366 days")
    return start, end


# Children inherit their root's submission cohort, even when they finish after
# midnight. Retry attempts are retained, but the task counter uses one root ID.
# Numeric attempt ordinals order retries; opaque attempts use their start/first
# occurrence. Late reports from older attempts never promote them to latest.
LATEST_ATTEMPT_ORDER = """
    CASE WHEN numeric_attempts THEN attempt_id::numeric END DESC NULLS LAST,
    coalesce(started_at,first_occurred_at) DESC,first_occurred_at DESC,attempt_id DESC
"""

COHORTS = """
WITH roots AS (
  SELECT owner_user_id,module,task_id,
         min(coalesce(submitted_at,first_occurred_at)) AS cohort_at
  FROM usage.attempts
  WHERE owner_user_id=%s AND kind='task' AND parent_task_id IS NULL
  GROUP BY owner_user_id,module,task_id
), selected AS (
  SELECT * FROM roots WHERE cohort_at >= %s AND cohort_at < %s
  {module_filter}
), rows AS (
  SELECT a.*,r.module AS root_module,r.cohort_at,
    bool_or(a.kind='execution') OVER(PARTITION BY a.owner_user_id,a.root_task_id) AS has_execution
  FROM usage.attempts a JOIN selected r
    ON a.owner_user_id=r.owner_user_id AND a.root_task_id=r.task_id
  WHERE a.owner_user_id=%s
), root_attempts AS (
  SELECT *,bool_and(attempt_id ~ '^[0-9]+$') OVER(PARTITION BY root_module,task_id) AS numeric_attempts
  FROM rows WHERE kind='task' AND parent_task_id IS NULL
), latest AS (
  SELECT DISTINCT ON(root_module,task_id) * FROM root_attempts
  ORDER BY root_module,task_id,""" + LATEST_ATTEMPT_ORDER + """
)
"""

# Activity includes every retained root task, without the diagnostics date range.
# It reads the same projections and retry ordering; no admission or receipt writes.
ACTIVITY = """
WITH root_attempts AS (
  SELECT *,
    min(coalesce(submitted_at,first_occurred_at)) OVER(PARTITION BY module,task_id) AS cohort_at,
    count(*) OVER(PARTITION BY module,task_id) AS attempt_count,
    bool_and(attempt_id ~ '^[0-9]+$') OVER(PARTITION BY module,task_id) AS numeric_attempts
  FROM usage.attempts
  WHERE owner_user_id=%s AND kind='task' AND parent_task_id IS NULL
    {module_filter}
), latest AS (
  SELECT DISTINCT ON(module,task_id) * FROM root_attempts
  ORDER BY module,task_id,""" + LATEST_ATTEMPT_ORDER + """
)
"""


def _metric_scope(metric):
    if metric.endswith("tokens"):
        return "kind='provider'"
    if metric == "execution_ms":
        return "(kind='execution' OR (NOT has_execution AND kind='task' AND parent_task_id IS NULL))"
    return "kind='task' AND parent_task_id IS NULL"


def _empty():
    return {"tasks": 0, "attempts": 0, "child_calls": 0, "states": {},
            "metrics": {name: {"value": None, "known_count": 0, "unknown_count": 0} for name in METRICS}}


class UsageStatistics:
    def __init__(self, dsn):
        self.dsn = dsn

    def _query(self, start, end, module, module_group=None):
        start, end = period(start, end)
        owner = current_owner_id()
        members = resolve_group_modules(module, module_group)
        if module is not None and not _MODULE.fullmatch(module):
            raise UsageQueryError("Invalid module")
        args = [owner, start, end]
        if members is not None:
            args.append(list(members))
        elif module is not None:
            args.append(module)
        args.append(owner)
        module_filter = "AND module=ANY(%s)" if members is not None else "AND module=%s" if module else ""
        return COHORTS.format(module_filter=module_filter), args

    def summary(self, *, start, end, module=None, module_group=None, labels=None, timezone="UTC"):
        if timezone not in {"UTC", "Asia/Shanghai"}:
            raise UsageQueryError("Invalid timezone")
        start, end = period(start, end)
        query, params = self._query(start, end, module, module_group)
        groups, daily = {}, []
        metrics_sql = []
        for metric in METRICS:
            eligible = _metric_scope(metric)
            metrics_sql.extend([
                f"sum({metric}) FILTER(WHERE {eligible}) AS {metric}",
                f"count(*) FILTER(WHERE ({eligible}) AND {metric} IS NOT NULL) AS {metric}_known",
                f"count(*) FILTER(WHERE ({eligible}) AND {metric} IS NULL) AS {metric}_unknown",
            ])
        with postgres_connection(self.dsn, readonly_snapshot=True) as connection:
            # A consistent snapshot keeps counts and totals from different queries
            # coherent when a worker finishes while this dashboard is refreshing.
            for row in connection.execute(query + """SELECT root_module,
                count(*) FILTER(WHERE kind='task' AND parent_task_id IS NULL) AS attempts,
                count(*) FILTER(WHERE parent_task_id IS NOT NULL) AS child_calls,
                """ + ",".join(metrics_sql) + " FROM rows GROUP BY root_module ORDER BY root_module", params):
                item = _empty()
                item.update(module=row["root_module"], label=(labels or {}).get(row["root_module"], row["root_module"]),
                            attempts=row["attempts"], child_calls=row["child_calls"])
                for name in METRICS:
                    item["metrics"][name] = {"value": int(row[name]) if row[name] is not None else None,
                                             "known_count": row[name + "_known"], "unknown_count": row[name + "_unknown"]}
                groups[item["module"]] = item
            for row in connection.execute(query + "SELECT root_module,status,count(*) AS count FROM latest GROUP BY root_module,status", params):
                item = groups[row["root_module"]]
                item["states"][row["status"]] = row["count"]
                item["tasks"] += row["count"]
            dates = {}
            for row in connection.execute(query + """SELECT (cohort_at AT TIME ZONE %s)::date AS date,status,count(*) AS count
                FROM latest GROUP BY date,status ORDER BY date,status""", (*params, timezone)):
                key = row["date"].isoformat()
                item = dates.setdefault(key, {"date": key, "tasks": 0, "states": {}})
                item["tasks"] += row["count"]
                item["states"][row["status"]] = row["count"]
            daily = list(dates.values())
        totals = _empty()
        for item in groups.values():
            for key in ("tasks", "attempts", "child_calls"):
                totals[key] += item[key]
            for status, count in item["states"].items():
                totals["states"][status] = totals["states"].get(status, 0) + count
            for name, value in item["metrics"].items():
                target = totals["metrics"][name]
                for key in ("known_count", "unknown_count"):
                    target[key] += value[key]
                if value["value"] is not None:
                    target["value"] = (target["value"] or 0) + value["value"]
        return {"period": {"start": start.isoformat(), "end": end.isoformat(), "timezone": timezone, "basis": "task_submitted_at"},
                "totals": totals, "modules": list(groups.values()), "daily": daily}

    def knowledge_daily(self, start, end):
        start, end = period(start, end)
        members = resolve_group_modules(None, "knowledge")
        with postgres_connection(self.dsn, readonly_snapshot=True) as connection:
            # The heatmap needs one count per retained root, on the first
            # submission day. Retry metrics and child executions are not used.
            rows = connection.execute("""
                WITH roots AS (
                    SELECT module,task_id,min(coalesce(submitted_at,first_occurred_at)) AS cohort_at
                    FROM usage.attempts
                    WHERE owner_user_id=%s AND module=ANY(%s) AND kind='task' AND parent_task_id IS NULL
                    GROUP BY module,task_id
                )
                SELECT (cohort_at AT TIME ZONE 'Asia/Shanghai')::date AS date,count(*) AS tasks FROM roots
                WHERE cohort_at >= %s AND cohort_at < %s GROUP BY date ORDER BY date
            """, (current_owner_id(), list(members), start, end))
            return [{"date": row["date"].isoformat(), "tasks": row["tasks"]} for row in rows]

    def activity(self, *, module=None, module_group=None, offset=0, limit=25):
        owner = current_owner_id()
        members = resolve_group_modules(module, module_group)
        if module is not None and not _MODULE.fullmatch(module):
            raise UsageQueryError("Invalid module")
        if not 0 <= offset <= 100000 or not 1 <= limit <= 100:
            raise UsageQueryError("Invalid pagination")
        module_filter = "AND module=ANY(%s)" if members is not None else "AND module=%s" if module is not None else ""
        query = ACTIVITY.format(module_filter=module_filter)
        params = [owner]
        if members is not None:
            params.append(list(members))
        elif module is not None:
            params.append(module)
        with postgres_connection(self.dsn, readonly_snapshot=True) as connection:
            rows = connection.execute(query + """SELECT * FROM latest
                ORDER BY cohort_at DESC,module,task_id LIMIT %s OFFSET %s""",
                (*params, limit + 1, offset)).fetchall()
        keys = ("module", "task_id", "attempt_id", "kind", "status", "started_at", "finished_at",
                "parent_task_id", "root_task_id", "source", "attempt_count")
        items = [{**{key: row[key] for key in keys}, "submitted_at": row["cohort_at"],
                  "updated_at": row["last_occurred_at"],
                  "metrics": {name: row[name] for name in METRICS}} for row in rows[:limit]]
        return {"mode": "activity_only", "items": items, "offset": offset, "limit": limit,
                "has_more": len(rows) > limit}

    def records(self, *, start, end, module=None, module_group=None, status=None, page=1, page_size=25, include_children=False):
        if status is not None and status not in STATUSES:
            raise UsageQueryError("Invalid status")
        if not 1 <= page <= 10000 or not 1 <= page_size <= 100:
            raise UsageQueryError("Invalid pagination")
        query, params = self._query(start, end, module, module_group)
        filters = ["true"]
        if not include_children:
            filters.append("kind='task' AND parent_task_id IS NULL")
        if status is not None:
            filters.append("status=%s")
            params.append(status)
        where = " AND ".join(filters)
        with postgres_connection(self.dsn, readonly_snapshot=True) as connection:
            total = connection.execute(query + "SELECT count(*) AS count FROM rows WHERE " + where, params).fetchone()["count"]
            rows = connection.execute(query + "SELECT * FROM rows WHERE " + where +
                " ORDER BY cohort_at DESC,root_module,task_id,first_occurred_at DESC,attempt_id,kind LIMIT %s OFFSET %s",
                (*params, page_size, (page - 1) * page_size))
            keys = ("module", "task_id", "attempt_id", "kind", "status", "submitted_at", "started_at", "finished_at",
                    "parent_task_id", "root_task_id", "source")
            items = [{**{key: row[key] for key in keys}, "metrics": {name: row[name] for name in METRICS}} for row in rows]
        return {"items": items, "page": page, "page_size": page_size, "total": total}
