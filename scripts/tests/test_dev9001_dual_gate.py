"""Synthetic, offline regressions for browser timings and station evidence."""
from collections import Counter
import json
import unittest

from scripts.ci.dev9001_chain.dual_gate import evaluate


def fixture(mode="mixed", *, slow_regular=0):
    mixed, smoke = mode == "mixed", mode == "smoke"
    successes = 76 if mixed else 40 if smoke else 120
    turns = 32 if mixed else 60+successes//2
    lines = [
        "PASS PG 21 member logins, 20 distinct exchanges, 19 live after revoking A",
        "PASS same workspace generations and credentials through all live assistant turns",
        "RF catalog batched schema checks and pipeline enabled", "RF parallel execution metering enabled",
        "RF shared API outstanding blocking calls 0", "PG shutdown runner=0 database=0 files=0",
        "PASS PG container exited cleanly with reconciled ticket counts",
        "PASS initial residents released, guards stopped, mounts detached",
        "PASS PG connections sampled_peak 46 max_connections 160 reserved 3",
        f"M4 provider interrupted before EOS {int(mixed)}",
        "M4 provider prefill 220 public prefix hits 100 max batch 2",
    ]

    def put(prefix, **fields):
        lines.append(prefix+" "+json.dumps(fields))

    put("20 PASS assistant signed in and isolated", logins=21, tickets=20, exchanges=20, shared=0)
    put("20 login ms", loginCommonOverlap=100, logins=dict(n=20), tickets=dict(n=20),
        exchanges=dict(n=20), prepared=dict(n=20, p95=22000))
    lines[-1] += " failures []"
    for _ in range(2):
        put("PG/API/RF cgroup", oom_kill=0)
    for name, size in (("app", 24), ("service", 8), ("auth", 8)):
        put("PASS PG pool "+name, pool_max=size, requests_errors=0, requests_waiting=0)
    put("Tg RF", workers=8, waiting_capacity=12)
    waves = ["normal", "dual"] if mixed else [f"burst-{i+1}" for i in range(successes//40)]
    offset = 0
    for name in waves:
        normal = name == "normal"
        samples = []
        for lane, indices in (("portal", range(6, 20) if normal else range(20)),
                              ("assistant", range(6) if normal else range(20))):
            phases = ("submitted_dispatched", "dispatched_started", "started_feature", "feature_computed",
                      "computed_ended")
            put("PASS RF phases", lane=lane, offset=offset, count=len(indices),
                ms={k: dict(n=len(indices), p95=100) for k in phases})
            for i in indices:
                if lane == "portal":
                    samples.append(dict(index=i, channel=lane, http_ms=5001 if i == 0 else 5000))
                else:
                    samples.append(dict(index=i, channel=lane, first_visible_ms=45000, visible_answer_ms=60000))
        put("Mixed normal", wave=name, verified=len(samples), foreign404=len(samples), samples=samples,
            same_owner_browser_inflight=dict(observed=20, owners=20, peak_owners=20, overlap_ms=[10]*20))
        offset += len(samples)
    put("PASS RF unpaced", peak=2, count=offset)
    put("RF same owner wait", count=0, max_ms=0)
    states, statuses, operations = dict(succeeded=successes), {"200": successes}, dict(succeeded=successes)
    attempts = {"execution/completed": successes, "task/completed": successes}
    checkpoints = []
    tool_owners = list(range(20))
    if mixed:
        tool_owners += [0, 1, 2, 3, 4, 5, 2, 3, 4, 5]
        lines.extend(["PASS RF live dispatch 8 queued 12 distinct owners 20", "PASS RF interrupted trees 400 of 500"])
        put("PASS RF eight actual workers", workers=8, owners=20, waiting=12, common_us=5, min_cpu_us=8, min_trees=400)
        put("Assistant stop", abort_http=200, aborted=True, stopped=False, drain_ms=200)
        put("Mixed controlled", verified=16, held=8, waiting=12, foreign_queue_denied=2,
            assistant_cancelled=1, revoked=1, portal_cancelled=2, measured_latency=False, revoke_ms=30000,
            running_ms=700, queued_ms=200)
        checkpoints = ["four", "eight", "full", "release", "partial"]
        states.update(revoked=1, cancelled=3)
        statuses.update({"409": 3, "403": 1})
        operations.update(released=1)
        attempts.update({"execution/interrupted": 1, "task/rejected": 1})
    else:
        tool_owners *= successes//40
        minutes = 1 if smoke else 30
        extra = 60 if smoke else 360
        put("Business plan", smoke=smoke, planned=minutes*400, extra=extra, tg=successes)
        for i in range(3):
            put("Soak conversation", round=i+1, verified=20, foreign404=20,
                first_visible_ms=dict(observed=20, p95=30000), visible_answer_ms=dict(observed=20, p95=60000, max=90000))
        put("Soak verified", turns=60, predictions=successes, revoke_to_verified_ms=500)

        def business(kind, n, denied=0, late=0, **kwargs):
            # All 20 overview burst calls at minute zero exceed 2s. Only
            # regular calls that exceed 2s should count against the gate.
            put("Business "+kind, smoke=smoke, planned=n, verified=n, success=n-denied, expected404=denied,
                missed=0, missing=0, errors=0, timeouts=0, foreign=0, http429=0, http5xx=0,
                over_2s_or_failed=[(late+19-i)//20 for i in range(20)],
                p95_ms=2100 if late > n//20 else 1000, max_ms=2100, **kwargs)

        for kind, routes in (("initial", ["session", "create", "detail"]),
                             ("final", ["detail", "operations", "usage_records"])):
            for route in routes:
                business(kind, 20, route=route)
        routes = ["session", "subscription", "orders", "allowances", "operations", "usage_records", "library_list",
                  "knowledge_sources", "overview", "detail", "foreign", "standardize", "rename"]
        counts = Counter()
        for minute in range(minutes):
            scheduled = Counter(routes[(minute*20+t+i) % 13] for i in range(20) for t in range(20))
            counts.update(scheduled)
            if minute % 5 == 0:
                for route in ("overview", "library_list", "rename"):
                    counts[route] += 20
                    business("burst", 20, late=20 if minute == 0 and route == "overview" else 0,
                             minute=minute, route=route)
            business("minute", 460 if minute % 5 == 0 else 400, scheduled["foreign"],
                     0 if minute else 20+slow_regular, minute=minute+1)
        for route, n in counts.items():
            business("route", n, n if route == "foreign" else 0, 20+slow_regular if route == "overview" else 0,
                     route=route)
        business("total", minutes*400+extra, counts["foreign"], 20+slow_regular, wall_ms=minutes*60000,
                 bursts=successes//40)
        business("regular", minutes*400, counts["foreign"], slow_regular)
        business("extra", extra, late=20)
        put("PASS Business", owners=20, structures=20, rls_checked=21, knowledge_documents=2000,
            prediction_settlements=successes, renames=counts["rename"], requests_matched=counts["standardize"],
            standardizations=counts["standardize"])
    for owner in tool_owners:
        put("Assistant Tg", index=owner, calls=1, properties=1, tg=True, smiles=True,
            args=2, native_c=42.5, celsius=True, saved=dict(location="ok"), rendered=dict(location="ok"),
            tool="predict_polymer_properties", status="completed", finish="stop")
    put("RF final", states=states, statuses=statuses, checkpoints=checkpoints, forests=successes+int(mixed))
    put("RF PG", operations=operations, attempts=attempts, observations=sum(attempts.values()))
    put("PASS Assistant", model_turns=turns, predictions=successes, owners=20, released=int(mixed),
        never_started=3 if mixed else 0, provider_matched=220)
    return lines+["PASS removed the test mounts, containers, private files and temporary databases"]


class DualGateTests(unittest.TestCase):
    def test_nearest_rank_one_outlier_per_twenty_is_allowed(self):
        for mode in ("mixed", "smoke", "business"):
            with self.subTest(mode=mode):
                result = evaluate(fixture(mode), mode)
                self.assertEqual(result["errors"], [])
                self.assertEqual(result["waves"][-1]["portal_ms"], dict(n=20, p95=5000, max=5001, over_target=1))

    def test_two_outliers_fail_even_when_station_exited_cleanly(self):
        lines = [s.replace('"http_ms": 5000', '"http_ms": 5022', 1) for s in fixture("smoke")]
        self.assertEqual(evaluate(lines, "smoke")["errors"], ["burst-1 portal P95"])

    def test_regular_p95_excludes_overview_bursts(self):
        result = evaluate(fixture("smoke", slow_regular=1), "smoke")
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["routes"]["overview"]["regular_over_2s"], 1)
        self.assertEqual(result["routes"]["overview"]["combined"]["p95_ms"], 2100)
        self.assertEqual(result["bursts"][0]["over_2s"], 20)
        self.assertEqual(evaluate(fixture("smoke", slow_regular=2), "smoke")["errors"], ["overview regular P95"])

    def test_regular_summary_must_match_unrounded_counts(self):
        lines = []
        for text in fixture("smoke", slow_regular=1):
            prefix = "Business route "
            if text.startswith(prefix):
                row = json.loads(text[len(prefix):])
                row.update(regular_p95_ms=1000, regular_max_ms=2100)
                text = prefix + json.dumps(row)
            lines.append(text)
        result = evaluate(lines, "smoke")
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["routes"]["overview"]["regular_p95_ms"], 1000)
        changed = [s.replace('"regular_p95_ms": 1000', '"regular_p95_ms": 2020')
                   if '"route": "overview"' in s else s for s in lines]
        self.assertEqual(evaluate(changed, "smoke")["errors"], ["overview regular timing"])

    def test_submillisecond_overrun_is_not_rounded_down(self):
        lines = [s.replace('"http_ms": 5000', '"http_ms": 5000.1', 1) for s in fixture("smoke")]
        self.assertEqual(evaluate(lines, "smoke")["errors"], ["burst-1 portal P95"])

    def test_corrupt_or_incomplete_evidence_fails_closed(self):
        for mode, prefix, old, new in (
                ("mixed", "Mixed normal", '"peak_owners": 20', '"peak_owners": 19'),
                ("mixed", "Mixed normal", '"index": 19', '"index": 18'),
                ("mixed", "Mixed normal", '"visible_answer_ms": 60000', '"visible_answer_ms": 120001'),
                ("mixed", "Mixed controlled", '"revoke_ms": 30000', '"revoke_ms": 30001'),
                ("mixed", "Assistant stop", '"aborted": true', '"aborted": false'),
                ("mixed", "RF PG", '"released": 1', '"released": 0'),
                ("mixed", "PASS RF eight", '"common_us": 5', '"common_us": 0'),
                ("mixed", "PASS PG pool app", '"requests_waiting": 0', '"requests_waiting": 1'),
                ("mixed", "PASS removed", "removed", "failed"),
                ("smoke", "Assistant Tg", '"index": 19', '"index": 18'),
                ("smoke", "Assistant Tg", '"location": "ok"', '"location": "invalid"'),
                ("smoke", "Mixed normal", '"first_visible_ms": 45000', '"first_visible_ms": null'),
                ("smoke", "PASS Assistant", '"provider_matched": 220', '"provider_matched": 219'),
                ("smoke", "Business burst", '"overview"', '"other"'),
                ("smoke", "Business total", '"missed": 0', '"missed": 1'),
                ("business", "Business minute", '"minute": 30', '"minute": 29'),
                ("business", "PASS Business", '"rls_checked": 21', '"rls_checked": 20')):
            with self.subTest(mode=mode, old=old):
                lines = [s.replace(old, new, 1) if s.startswith(prefix) else s for s in fixture(mode)]
                self.assertTrue(evaluate(lines, mode)["errors"])
        self.assertTrue(evaluate([], "mixed")["errors"])
        self.assertTrue(evaluate(fixture("smoke"), "business")["errors"])
