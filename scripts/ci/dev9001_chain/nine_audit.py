"""Read-only reconciliation of the disposable portal RF waves."""
from collections import Counter, defaultdict
import json
import math
from uuid import UUID

from task_usage import entitlements
from task_usage.entitlement_policy import normalize_spec

from mixed_audit import digest, metrics, portal_routes, portal_timings
from nine import PORTAL_OWNERS, PORTAL_WAVES, TG, UNITS, _business_nine, _offline, check_values, verify_pool, wave_input
from tg import check_fixture, policy, require


def _id(text):
    value = UUID(text)
    require(str(value) == text, "Invalid RF receipt ID")
    return value


def _receipts(owners, receipts, waves, *, offset=None):
    require(len(owners) == PORTAL_OWNERS + 1 and len(receipts) == waves, "Unexpected portal wave count")
    records = {}
    for wave, batch in enumerate(receipts):
        require(len(batch) == PORTAL_OWNERS, "Incomplete portal wave")
        for index, (owner, row) in enumerate(zip(owners[:PORTAL_OWNERS], batch, strict=True)):
            key = row["key"]
            if offset is None:
                smiles, names = wave_input(index, wave, waves=waves)
            else:
                # Supplemental login uses the exact inputs of the last raw wave.
                smiles, names = wave_input(index, offset+min(wave,2))
            require(key not in records and row["smiles"] == smiles and tuple(row["properties"]) == names
                    and type(row["elapsed_ms"]) in (int, float) and 0 < row["elapsed_ms"] < math.inf,
                    "Unexpected RF request, wave or elapsed time")
            check_values(smiles, names, row["predictions"])
            records[key] = dict(owner=owner, operation=_id(row["operation"]), request=_id(row["request"]),
                                smiles=smiles, properties=names, predictions=row["predictions"])
    ids = {_id(key) for key in records}
    ids.update(r[k] for r in records.values() for k in ("operation", "request"))
    require(len(ids) == 3 * len(records), "Reused RF receipt")
    return records


def _settlements(conn, records, frozen):
    operations = conn.execute("""
        SELECT q.owner_user_id, q.operation_id, q.module, q.pool_id, q.tier, q.policy_version,
               q.key_hash, q.request_fingerprint, q.spec_id, q.spec, q.state, q.outcome, q.qualified,
               q.result_json, q.event_count,
               ARRAY(SELECT action FROM usage_entitlements.operation_events e
                     WHERE e.owner_user_id=q.owner_user_id AND e.operation_id=q.operation_id)
          FROM usage_entitlements.operations q
         WHERE q.module='predict' OR q.pool_id='chemistry_small'
    """).fetchall()
    by_op = {r["operation"]: key for key, r in records.items()}
    specifications = {n: normalize_spec(frozen, "predict", {"property_count": n}) for n in (1, 9)}
    queries, observations, events = {}, set(), Counter()
    for owner, op, module, pool, tier, version, key_hash, fingerprint, spec_id, spec, state, outcome, \
            qualified, result, count, actions in operations:
        require(op in by_op and by_op[op] not in queries, "Extra or duplicate chemistry operation")
        key = by_op[op]
        item = records[key]
        delegated = item.get("lane") == "assistant"
        body = dict(smiles=item["smiles"], properties=item["properties"])
        normalized = specifications[len(item["properties"])]
        require((owner, module, pool, tier, version) ==
                (item["owner"], "predict", "chemistry_small", "member", frozen["version"])
                and key_hash == digest("openscience-"+key if delegated else item.get("portal_key", key))
                and fingerprint == digest(json.dumps(body, sort_keys=True, separators=(",", ":")))
                and spec == normalized["canonical_spec"] and spec_id == normalized["spec_id"],
                "RF owner, idempotency, input fingerprint or specification mismatch")
        require((state, outcome, count) == ("succeeded", "service_completed", 4) and qualified is True
                and Counter(actions) == Counter(("reserve", "begin_dispatch", "claim_running", "settle"))
                and result["http_status"] == 200, "RF operation did not settle exactly once")
        events.update(actions)
        payload = result["payload"]
        check_values(item["smiles"], item["properties"], payload["predictions"])
        queries[key] = payload["query_time_ms"]
        # The original dual-channel Tg browser receipt binds the displayed
        # value at six decimals. Full precision was checked above independently.
        if "portal_key" in item:
            require(not delegated and tuple(item["properties"]) == (TG,)
                    and item["tg_sha256"] == digest(f"{payload['predictions'][TG]:.6f}"),
                    "Portal Tg receipt mismatch")
        elif not delegated:
            require(item["predictions"] == payload["predictions"], "RF portal values differ")
        require(type(queries[key]) in (float, int) and 0 < queries[key] < math.inf,
                "RF browser and settled response differ")
        observations.add((owner, item["request"], "received", None, None, None))
        observations.add((owner, item["request"], "finished", op, 200, "response_finished"))
    observed = conn.execute("""
        SELECT owner_user_id, request_id, phase, operation_id, http_status, outcome
          FROM usage_entitlements.request_observations WHERE module='predict'
    """).fetchall()
    require(queries.keys() == records.keys() and len(observed) == len(observations)
            and set(observed) == observations, "Missing or unmatched prediction observation")
    return queries, dict(operations=len(operations), observations=len(observed), reservations=events["reserve"],
                         settled=events["settle"], released=events["release"])


def _metering(conn, records, rows):
    # A task contains one feature pass. Only a property forest creates a child execution.
    attempts, events = set(), set()
    for row in rows:
        root = row["root_task_id"]
        task = row["property"] is None
        identity = (records[row["key"]]["owner"], row["task_id"], "1", "task" if task else "execution",
                    root, None if task else root, "runtime")
        elapsed = None if task else row["execution_ms"]
        attempts.add((*identity, "completed", elapsed, 2))
        events.add((*identity, "running", None))
        events.add((*identity, "completed", elapsed))
    stored = conn.execute("""
        SELECT owner_user_id, task_id, attempt_id, kind, root_task_id, parent_task_id, source,
               status, execution_ms, event_count FROM usage.attempts WHERE module='predict'
    """).fetchall()
    ledger = conn.execute("""
        SELECT owner_user_id, task_id, attempt_id, kind, root_task_id, parent_task_id, source,
               status, execution_ms FROM usage.events WHERE module='predict'
    """).fetchall()
    require(len(stored) == len(attempts) == len(rows) and set(stored) == attempts
            and len(ledger) == len(events) == 2 * len(rows) and set(ledger) == events,
            "RF task, execution, duration or immutable event mismatch")
    return dict(tasks=len(records), executions=len(stored)-len(records), usage_events=len(ledger))


def _quota(conn, owners, frozen, waves):
    limit = frozen["tiers"]["member"]["pools"]["chemistry_small"]
    require(limit >= waves, "Insufficient per-member RF quota for the requested waves")
    charged = 0
    for index, owner in enumerate(owners):
        account = entitlements.summary(conn, owner_user_id=owner, policy_version=frozen["version"])
        pool, = (p for p in account["pools"] if p["pool_id"] == "chemistry_small")
        used = waves if index < PORTAL_OWNERS else 0
        require(account["enabled"] and account["tier"] == "member" and pool["limit"] == limit
                and pool["success_used"] == used and pool["remaining"] == limit-used
                and not (pool["unknown"] or pool["reserved"] or pool["active_across_periods"]
                         or pool["admission_blocked_by_period"]), "Incorrect chemistry quota")
        charged += pool["success_used"]
    return dict(pool="chemistry_small", charged=charged, per_owner_limit=limit,
                per_owner_remaining=limit-waves, unbound_charged=0, held=0)


def _peak(gates, begin, end):
    active = peak = 0
    for _, change in sorted((gate[key], delta) for gate in gates if gate[begin] < gate[end]
                            for key, delta in ((begin, 1), (end, -1))):
        active += change
        peak = max(peak, active)
    return peak


def _delivery_samples(rows):
    """Keep the components of an actual slow POST together, without keys or clocks."""
    marks = ("response", "final_gate", "final_limiter", "final_token", "final_worker", "final_app",
             "final_catalog", "final_auth", "final_binding", "final_tier", "final_return", "checked")
    return [dict(index=i, reserved=r["final_reserved"], queued=r["final_contended"],
                 **{a+"_"+b: round((r[b+"_ns"]-r[a+"_ns"])/1e6, 3)
                    for a, b in [*zip(marks, marks[1:]), ("response", "final_worker"), ("response", "checked")]})
            for i, r in enumerate(rows)]


def _prepare_timings(rows):
    labels = ("observed", "tier", "metered", "request", "reserve", "worker", "native")
    spans = []
    for row in rows:
        prep = row.get("prepare", {})
        markers = [row["started_ns"], *(prep.get(k+"_ns") for k in
                   ("observed", "tier", "metered", "request", "running", "native")), row["feature_ns"]]
        require(all(type(x) is int and x > 0 for x in markers) and markers == sorted(markers),
                "Invalid RF pre-compute timing")
        spans.append([(b-a)/1e6 for a,b in zip(markers, markers[1:])])
    return {name: metrics(values) for name,values in zip(labels, zip(*spans), strict=True)}


def _phases(gates, rows, expected, receipts, queries, records, *, continuous=False):
    by_key = {r["key"]: r for r in gates}
    require(len(gates) == len(expected) and by_key.keys() == expected.keys(), "Unmatched RF dispatch")
    calls = defaultdict(list)
    for row in rows:
        calls[row["key"]].append(row)
    ordered = sorted(gates, key=lambda r: r["submitted_ns"])
    require(all(a["dispatched_ns"] <= b["dispatched_ns"] for a, b in zip(ordered, ordered[1:])),
            "RF FIFO dispatch mismatch")
    for key, gate in by_key.items():
        require((gate["owner"], gate["lane"], gate["state"], gate["status"]) ==
                (str(records[key]["owner"]), records[key].get("lane", "portal"), "succeeded", 200)
                and gate["controlled"] is False and "cancel_source" not in gate
                and gate["submitted_ns"] <= gate["dispatched_ns"] <= gate["started_ns"]
                <= gate["feature_ns"] <= calls[key][0]["start_ns"]
                < calls[key][-1]["end_ns"] <= gate["computed_ns"] <= gate["ended_ns"],
                "Incorrect RF identity or phase order")
    # Split admission hands off before a request finishes all its forests. Up to
    # 20 requests can remain in flight, including waits between numeric calls.
    # Only overlapping feature/forest intervals count against the eight workers.
    require(_peak(gates, "dispatched_ns", "computed_ns") <= PORTAL_OWNERS, "RF dispatch exceeded twenty requests")
    waves = []
    previous_compute_end = 0
    previous = {}
    for wave, batch in enumerate(receipts, 1):
        selected = {r["key"]: expected[r["key"]] for r in batch}
        subset = [by_key[key] for key in selected]
        # Only consecutive requests inside the separate diagnostic have no
        # global barrier. The prior ticket must be released for that same
        # owner, even when every request has the same input fingerprint.
        if continuous and wave > 4:
            require(all(previous[r["owner"]]["ended_ns"] <= r["submitted_ns"] for r in subset),
                    "RF continuous owner order mismatch")
            for r in subset:
                prior = previous[r["owner"]]
                require(r.get("previous_key") == prior["key"]
                        and prior["ended_ns"] <= prior.get("released_ns", 0) <= r["submitted_ns"]
                        and 0 <= r.get("release_wait_ns", -1) <= r["submitted_ns"] - prior["submitted_ns"],
                        "RF continuous release mismatch")
        else:
            require(all("previous_key" not in r and "release_wait_ns" not in r for r in subset),
                    "Unexpected RF predecessor")
            require(previous_compute_end <= min(r["submitted_ns"] for r in subset), "RF wave order mismatch")
            previous_compute_end = max(r["computed_ns"] for r in subset)
        if continuous:
            previous = {r["owner"]: r for r in subset}
        stats = verify_pool([r for r in rows if r["key"] in selected], selected)

        def phase(a, b):
            return metrics((r[b+"_ns"] - r[a+"_ns"]) / 1e6 for r in subset)

        detail = {}
        if any("entry_ns" in r for r in subset):
            require(all(0 < r["entry_ns"] <= r["submitted_ns"] and
                        r["dispatched_ns"] <= r["awake_ns"] <= r["started_ns"] and
                        r["start_auth_ms"] >= 0 and r["slot_wait_ms"] >= 0 and
                        r["renewals"] >= 0 for r in subset), "Invalid RF admission timing")
            detail = dict(entry_ms=phase("entry", "submitted"), wake_ms=phase("dispatched", "awake"),
                          dispatch_check_ms=phase("awake", "started"),
                          start_auth_ms=metrics(r["start_auth_ms"] for r in subset),
                          first_permit_wait_ms=metrics(r["slot_wait_ms"] for r in subset),
                          start_renewals=sum(r["renewals"] for r in subset),
                          portal_ms=portal_timings(subset), final_routes=portal_routes(subset))
            if detail["final_routes"]:
                detail["delivery_samples"] = _delivery_samples(subset)
        if continuous and wave > 4:
            detail["release_wait_ms"] = metrics(r["release_wait_ns"]/1e6 for r in subset)
        if any("prepare" in r for r in subset):
            detail["prepare_ms"] = _prepare_timings(subset)
        waves.append(dict(wave=wave, properties=len(batch[0]["properties"]),
                          browser_ms=metrics(r["elapsed_ms"] for r in batch),
                          dispatch_peak=_peak(subset, "dispatched_ns", "computed_ns"), worker_peak=stats["peak"],
                          waiting_peak=_peak(subset, "submitted_ns", "dispatched_ns"),
                          query_ms=metrics(queries[key] for key in selected), queue_wait_ms=phase("submitted", "dispatched"),
                          recheck_ms=phase("dispatched", "started"), before_features_ms=phase("started", "feature"),
                          compute_path_ms=phase("feature", "computed"), after_compute_ms=phase("computed", "ended"),
                          server_ms=phase("submitted", "ended"), pool=stats, **detail))
    return waves


def verify_nine(conn, owners, evidence, receipts, *, waves=PORTAL_WAVES):
    """Expect the nine-wave plan unless the smaller three-wave regression is selected explicitly."""
    _offline()
    require(type(waves) is int and waves in (3, PORTAL_WAVES), "Invalid portal wave count")
    check_fixture(conn, owners)
    frozen = policy()
    records = _receipts(owners, receipts, waves)
    return _reconcile(conn, owners, evidence, receipts, frozen, records, waves)


def verify_joint_rf(conn, owners, evidence, receipts, round_number, extra, tools, *, continuous=False):
    from nine import _joint
    _offline()
    check_fixture(conn, owners)
    require(_joint() and type(round_number) is int and round_number in (1, 2, 3) and type(extra) is bool,
            "Invalid joint round")
    require(type(continuous) is bool and (not continuous or (extra and round_number in (2, 3))),
            "Invalid continuous diagnostic")
    count = 3 + (4 if continuous else int(extra))
    records = _receipts(owners, receipts, count, offset=3*(round_number-1))
    require(len(tools) == PORTAL_OWNERS and not (set(tools) & set(records))
            and {r["owner"] for r in tools.values()} == set(owners[:PORTAL_OWNERS])
            and all(r["lane"] == "assistant" for r in tools.values()), "Missing assistant tools")
    records.update(tools)
    return _reconcile(conn, owners, evidence, receipts, policy(), records, count+1, continuous=continuous)


def verify_business_rf(conn, owners, evidence, receipts, dual):
    """Reconcile the two browser protocols against one unfiltered RF ledger."""
    _offline()
    require(_business_nine(), "Unexpected business RF profile")
    check_fixture(conn, owners)
    records = _receipts(owners, receipts, 3, offset=3)
    require(len(dual) == 120 and records.keys().isdisjoint(dual)
            and Counter((r["owner"], r["lane"]) for r in dual.values()) == Counter(
                {(owner, lane): 3 for owner in owners[:PORTAL_OWNERS] for lane in ("portal", "assistant")}),
            "Incomplete dual-channel Tg operations")
    # The three nine-property waves precede each dual burst. Check the
    # order on actual admission, independently of the browser schedule.
    gates = evidence["gates"]
    for i, batch in enumerate(receipts):
        first = 60 * i
        require({r["key"] for r in gates[first:first+20]} == {r["key"] for r in batch}
                and all(r["key"] in dual for r in gates[first+20:first+60]),
                "Unexpected business RF burst order")
    records.update(dual)
    identities = {_id(key) for key in records}
    identities.update(r[field] for r in records.values() for field in ("operation", "request"))
    for row in dual.values():
        if row["lane"] == "portal":
            key = row["portal_key"]
            require(key.startswith("tg-"), "Missing portal Tg idempotency key")
            identities.add(_id(key[3:]))
    require(len(identities) == 3*len(records)+60, "Reused business RF receipt")
    return _reconcile(conn, owners, evidence, receipts, policy(), records, 9)


def _reconcile(conn, owners, evidence, receipts, frozen, records, waves, *, continuous=False):
    expected = {k: (r["smiles"], r["properties"]) for k, r in records.items()}
    rows = evidence["results"]
    pool = verify_pool(rows, expected)
    require(pool["peak"] <= 8, "RF numeric computation exceeded eight workers")
    queries, settlement = _settlements(conn, records, frozen)
    return dict(units=UNITS.copy(), pool=pool, settlement=settlement, quota=_quota(conn, owners, frozen, waves),
                metering=_metering(conn, records, rows),
                waves=_phases(evidence["gates"], rows, expected, receipts, queries, records, continuous=continuous))
