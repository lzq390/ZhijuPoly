"""Check one disposable 20-owner mixed, short or sustained business run.

P95 is nearest rank, sorted sample ceil(95*N/100), without interpolation.
Use the browser's logged millisecond samples for each unpaced RF wave. Business
logs contain summaries, not raw timings. For each route subtract burst counts
from its per-owner counters. With no failures P95 <= 2 s iff at most N//20
regular requests exceed 2 s. Report the observed combined and burst P95s
separately. New logs also report regular P95 rounded to a tenth of a millisecond.
"""
import argparse
from collections import Counter
import json
import math
from pathlib import Path
import re


ROUTES = ("session", "subscription", "orders", "allowances", "operations", "usage_records",
          "library_list", "knowledge_sources", "overview", "detail", "foreign", "standardize", "rename")
EXTRA = ("overview", "library_list", "rename")
OWNERS = range(20)


def timing(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def stats(values, target):
    if not values or not all(map(timing, values)):
        raise ValueError("missing timing")
    ordered = sorted(values)
    return dict(n=len(values), p95=ordered[(95*len(values)-1)//100], max=ordered[-1],
                over_target=sum(t > target for t in values))


class Gate:
    def __init__(self, lines, mode):
        self.lines = lines
        self.errors = []
        self.result = dict(mode=mode, waves=[], errors=self.errors)

    def check(self, ok, label):
        if not ok:
            self.errors.append(label)

    def rows(self, name):
        rows = []
        for line in self.lines:
            if line.startswith(name+" "):
                text = line[len(name)+1:]
                if name == "20 login ms":
                    text = text.removesuffix(" failures []")
                value = json.loads(text)
                if not isinstance(value, dict):
                    raise ValueError(name)
                rows.append(value)
        return rows

    def one(self, name):
        rows = self.rows(name)
        if len(rows) != 1:
            self.errors.append(name+" count")
            raise ValueError(name)
        return rows[0]

    def match(self, pattern):
        row, = [m for s in self.lines if (m := re.fullmatch(pattern, s))]
        return int(row[1])

    def station(self, mixed):
        for marker in ("PASS PG 21 member logins, 20 distinct exchanges, 19 live after revoking A",
                       "PASS same workspace generations and credentials through all live assistant turns",
                       "RF catalog batched schema checks and pipeline enabled", "RF parallel execution metering enabled",
                       "RF shared API outstanding blocking calls 0", "PG shutdown runner=0 database=0 files=0",
                       "PASS PG container exited cleanly with reconciled ticket counts",
                       "PASS initial residents released, guards stopped, mounts detached"):
            self.check(self.lines.count(marker) == 1, marker)
        self.check(self.lines[-1] == "PASS removed the test mounts, containers, private files and temporary databases",
                   "shutdown")
        self.check(self.one("20 PASS assistant signed in and isolated") ==
                   dict(logins=21, tickets=20, exchanges=20, shared=0), "login counts")
        login = self.one("20 login ms")
        self.check(login["loginCommonOverlap"] > 0 and
                   all(login[k]["n"] == 20 for k in ("logins", "tickets", "exchanges", "prepared")), "logins")
        self.result["prepared_p95_ms"] = login["prepared"]["p95"]
        groups = self.rows("PG/API/RF cgroup")
        self.check(len(groups) >= (1 if mixed else 2) and all(g["oom_kill"] == 0 for g in groups), "cgroup")
        peak = self.match(r"PASS PG connections sampled_peak (\d+) max_connections 160 reserved 3")
        self.check(0 < peak < 157, "PG peak")
        self.result["pg_peak"] = peak
        for name, limit in (("app", 24), ("auth", 8), ("service", 8)):
            pool = self.one("PASS PG pool "+name)
            self.check(pool["pool_max"] == limit and pool["requests_errors"] == pool["requests_waiting"] == 0,
                       name+" pool")
        rf = self.one("Tg RF")
        self.check(rf["workers"] == 8 and rf["waiting_capacity"] == 12, "RF limits")

    def waves(self, names):
        rows = self.rows("Mixed normal")
        self.check([r["wave"] for r in rows] == names, "wave order")
        offset = 0
        phases = self.rows("PASS RF phases")
        self.check(len(phases) == 2*len(names), "RF phase count")
        for name, row in zip(names, rows, strict=True):
            normal = name == "normal"
            samples = row["samples"]
            portal = [r for r in samples if r["channel"] == "portal"]
            assistant = [r for r in samples if r["channel"] == "assistant"]
            self.check(row["verified"] == row["foreign404"] == len(samples) == (20 if normal else 40)
                       and sorted(r["index"] for r in portal) == list(range(6, 20) if normal else OWNERS)
                       and sorted(r["index"] for r in assistant) == list(range(6) if normal else OWNERS),
                       name+" owners")
            http = stats([r["http_ms"] for r in portal], 5000)
            first = stats([r["first_visible_ms"] for r in assistant], 45000)
            complete = stats([r["visible_answer_ms"] for r in assistant], 60000)
            self.check(http["p95"] <= 5000, name+" portal P95")
            self.check(first["p95"] <= 45000 and complete["p95"] <= 60000 and complete["max"] <= 120000
                       and all(r["first_visible_ms"] <= r["visible_answer_ms"] for r in assistant),
                       name+" assistant latency")
            summary = dict(wave=name, portal_ms=http, first_ms=first, complete_ms=complete)
            self.result["waves"].append(summary)
            if not normal:
                overlap = row["same_owner_browser_inflight"]
                self.check(overlap["observed"] == overlap["owners"] == overlap["peak_owners"]
                           == len(overlap["overlap_ms"]) == 20
                           and all(timing(t) and t > 0 for t in overlap["overlap_ms"]), name+" overlap")
                summary["peak_owners"] = overlap["peak_owners"]
            for lane, count in (("portal", len(portal)), ("assistant", len(assistant))):
                phase, = [p for p in phases if p["offset"] == offset and p["lane"] == lane]
                keys = ("submitted_dispatched", "dispatched_started", "started_feature",
                        "feature_computed", "computed_ended")
                self.check(phase["count"] == count and set(keys) <= phase["ms"].keys()
                           and all(v["n"] == count and timing(v["p95"]) for v in phase["ms"].values()),
                           name+" "+lane+" phases")
                if lane == "portal":
                    summary["portal_phase_p95_ms"] = {k: v["p95"] for k, v in phase["ms"].items()}
            offset += len(samples)
        plain = self.one("PASS RF unpaced")
        self.check(plain["count"] == offset and 1 <= plain["peak"] <= 8, "unpaced RF")
        self.result["unpaced_forest_peak"] = plain["peak"]
        wait = self.one("RF same owner wait")
        self.check(0 <= wait["count"] <= len(names)*20 and timing(wait["max_ms"]), "same owner wait")
        self.result["same_owner_wait"] = wait

    def controlled(self):
        full = self.one("PASS RF eight actual workers")
        self.check(full["workers"] == 8 and full["waiting"] == 12 and full["owners"] == 20
                   and full["common_us"] > 0 and full["min_cpu_us"] > 0 and full["min_trees"] > 0
                   and self.lines.count("PASS RF live dispatch 8 queued 12 distinct owners 20") == 1,
                   "controlled RF saturation")
        row, stop = self.one("Mixed controlled"), self.one("Assistant stop")
        self.check(row["verified"] == 16 and row["held"] == 8 and row["waiting"] == 12
                   and row["foreign_queue_denied"] == row["portal_cancelled"] == 2
                   and row["assistant_cancelled"] == row["revoked"] == 1 and row["measured_latency"] is False
                   and timing(row["queued_ms"]) and timing(row["running_ms"])
                   and self.lines.count("PASS RF interrupted trees 400 of 500") == 1, "controlled cancellations")
        self.check(stop["abort_http"] == 200 and stop["aborted"] is True and stop["stopped"] is False
                   and timing(stop["drain_ms"]), "assistant stop")
        self.result.update(revoke_ms=row["revoke_ms"], common_us=full["common_us"], drain_ms=stop["drain_ms"],
                           queued_ms=row["queued_ms"], running_ms=row["running_ms"])

    def business(self, smoke, predictions, *, nine=False):
        minutes = 1 if smoke else 30
        regular, extra = minutes*400, len(range(0, minutes, 5))*60
        self.check(self.one("Business plan") == dict(smoke=smoke, planned=regular, extra=extra, tg=predictions),
                   "business plan")
        chats = self.rows("Soak conversation")
        self.check([c["round"] for c in chats] == [1, 2, 3], "conversation rounds")
        for chat in chats:
            first, complete = chat["first_visible_ms"], chat["visible_answer_ms"]
            self.check(chat["verified"] == chat["foreign404"] == first["observed"] == complete["observed"] == 20
                       and 0 <= first["p95"] <= 30000 and 0 <= complete["p95"] <= 60000
                       and complete["p95"] <= complete["max"] <= 120000, "conversation timing")
        self.result["chats"] = [dict(round=c["round"], first_p95_ms=c["first_visible_ms"]["p95"],
                                     complete_p95_ms=c["visible_answer_ms"]["p95"],
                                     complete_max_ms=c["visible_answer_ms"]["max"]) for c in chats]
        verified = self.one("Soak verified")
        self.check(verified["turns"] == 60 and verified["predictions"] == predictions, "soak counts")
        self.result["revoke_ms"] = verified["revoke_to_verified_ms"]

        def summary(row, count, denied=0):
            over = row["over_2s_or_failed"]
            self.check(row["smoke"] is smoke and row["verified"] == row["planned"] == count
                       and row["expected404"] == denied and row["success"] == count-denied
                       and all(row[k] == 0 for k in ("missed", "missing", "errors", "timeouts", "foreign",
                                                      "http429", "http5xx"))
                       and len(over) == 20 and all(type(n) is int and n >= 0 for n in over) and sum(over) <= count
                       and 0 <= row["p95_ms"] <= row["max_ms"]
                       and (row["p95_ms"] == 2000 or (row["p95_ms"] < 2000) == (sum(over) <= count//20)),
                       "business "+row.get("route", "summary"))
            return dict(n=count, p95_ms=row["p95_ms"], max_ms=row["max_ms"], over_2s=sum(over))

        for group, expected in (("initial", ["session", "create", "detail"]),
                                ("final", ["detail", "operations", "usage_records"])):
            rows = self.rows("Business "+group)
            self.check([r["route"] for r in rows] == expected, group+" checks")
            for row in rows:
                summary(row, 20)
        # The two regular slots swapped at burst boundaries stay within the
        # same minute, so the cyclic schedule gives the exact route counts.
        counts = Counter()
        per_minute = {}
        for minute in range(minutes):
            scheduled = Counter(ROUTES[(t+i) % len(ROUTES)] for t in range(20*minute, 20*minute+20) for i in OWNERS)
            counts.update(scheduled)
            per_minute[minute+1] = scheduled["foreign"]
        rows = self.rows("Business minute")
        self.check(sorted(r["minute"] for r in rows) == list(per_minute), "minute coverage")
        for row in rows:
            summary(row, 460 if row["minute"] % 5 == 1 else 400, per_minute[row["minute"]])
        bursts = self.rows("Business burst")
        self.check(sorted((b["minute"], b["route"]) for b in bursts) ==
                   sorted((m, r) for m in range(0, minutes, 5) for r in EXTRA), "burst coverage")
        self.result["bursts"] = [dict(minute=b["minute"], route=b["route"], **summary(b, 20)) for b in bursts]
        routes = self.rows("Business route")
        self.check(Counter(r["route"] for r in routes) == Counter(ROUTES), "route coverage")
        self.result["routes"] = {}
        for row in routes:
            route = row["route"]
            n = counts[route]
            added = [b for b in bursts if b["route"] == route]
            combined = summary(row, n+20*len(added), n if route == "foreign" else 0)
            slow = [v - sum(b["over_2s_or_failed"][i] for b in added)
                    for i, v in enumerate(row["over_2s_or_failed"])]
            passed = min(slow) >= 0 and sum(slow) <= n//20
            self.check(passed, route+" regular P95")
            self.result["routes"][route] = dict(regular_n=n, regular_over_2s=sum(slow),
                                                  regular_p95_le_2s=passed, combined=combined)
            # Older logs only have the exact count over 2 s. A displayed
            # 2000.0 can lie on either side of the unrounded threshold.
            if any("regular_p95_ms" in r or "regular_max_ms" in r for r in routes):
                p95, peak = row["regular_p95_ms"], row["regular_max_ms"]
                self.check(timing(p95) and timing(peak) and p95 <= peak <= combined["max_ms"]
                           and (p95 == 2000 or (p95 < 2000) == passed)
                           and (added or (p95, peak) == (combined["p95_ms"], combined["max_ms"])),
                           route+" regular timing")
                self.result["routes"][route].update(regular_p95_ms=p95, regular_max_ms=peak)
        total = self.one("Business total")
        self.check(total["wall_ms"] >= minutes*60000 and total["bursts"] == predictions//40, "duration or bursts")
        self.result["total"] = summary(total, regular+extra, counts["foreign"])
        base, added = self.one("Business regular"), self.one("Business extra")
        self.result["regular"] = summary(base, regular, counts["foreign"])
        self.result["extra"] = summary(added, extra)
        self.check(sum(base["over_2s_or_failed"]) <= regular//20, "regular P95")
        for group, aggregate in ((rows, total), (routes, total), (bursts, added), ([base, added], total)):
            self.check([sum(r["over_2s_or_failed"][i] for r in group) for i in OWNERS]
                       == aggregate["over_2s_or_failed"], "business slow counts")
        # The plan counts the dual Tg bursts. The database includes every
        # successful prediction, including the three extra portal waves.
        audit = self.one("PASS Business")
        settlements = predictions + (60 if nine else 0)
        self.check(audit["owners"] == audit["structures"] == 20 and audit["rls_checked"] == 21
                   and audit["knowledge_documents"] == 2000 and audit["prediction_settlements"] == settlements
                   and audit["renames"] == counts["rename"]+extra//3
                   and audit["requests_matched"] == audit["standardizations"] == counts["standardize"],
                   "business PG")

    def reconcile(self, mixed, predictions):
        final, pg = self.one("RF final"), self.one("RF PG")
        states, statuses = {"succeeded": predictions}, {"200": predictions}
        operations = states.copy()
        attempts = {"task/completed": predictions, "execution/completed": predictions}
        checkpoints = []
        if mixed:
            states.update(cancelled=3, revoked=1)
            statuses.update({"409": 3, "403": 1})
            operations.update(released=1)
            attempts.update({"execution/interrupted": 1, "task/rejected": 1})
            checkpoints = ["four", "eight", "full", "release", "partial"]
        self.check(final["states"] == states and final["statuses"] == statuses and final["checkpoints"] == checkpoints
                   and final["forests"] == predictions+int(mixed), "RF outcomes")
        self.check(pg["operations"] == operations and pg["attempts"] == attempts
                   and pg["observations"] == sum(attempts.values()), "RF settlements")
        self.result["settled"] = predictions
        self.assistant(mixed, predictions)

    def assistant(self, mixed, predictions):
        turns = 32 if mixed else 60+predictions//2
        model = self.one("PASS Assistant")
        interrupted = self.match(r"M4 provider interrupted before EOS (\d+)")
        prefill = self.match(r"M4 provider prefill (\d+) public prefix hits \d+ max batch \d+")
        self.check(model["model_turns"] == turns and model["predictions"] == predictions and model["owners"] == 20
                   and model["never_started"] == (3 if mixed else 0) and model["released"] == int(mixed)
                   and model["provider_matched"] == prefill >= turns and (mixed or interrupted == 0), "model audit")
        self.result.update(provider_matched=model["provider_matched"], interrupted=interrupted)
        tools = self.rows("Assistant Tg")
        expected = Counter(OWNERS) + Counter(range(6)) + Counter(range(2, 6)) if mixed else Counter(
            {i: predictions//40 for i in OWNERS})
        self.check(Counter(r["index"] for r in tools) == expected
                   and all(r["calls"] == r["properties"] == 1 and r["tg"] is True and r["smiles"] is True
                           and r["tool"] == "predict_polymer_properties" and r["status"] == "completed"
                           and r["args"] == 2 and r["celsius"] is True and math.isfinite(r["native_c"])
                           and r["saved"]["location"] == r["rendered"]["location"] == "ok"
                           and r["finish"] == "stop" for r in tools), "assistant tools")


def evaluate(lines, mode):
    gate = Gate(lines, mode)
    try:
        mixed = mode == "mixed"
        predictions = {"mixed": 76, "smoke": 40, "business": 120}[mode]
        gate.station(mixed)
        gate.waves(["normal", "dual"] if mixed else [f"burst-{i+1}" for i in range(predictions//40)])
        if mixed:
            gate.controlled()
        else:
            gate.business(mode == "smoke", predictions)
        gate.check(0 <= gate.result["revoke_ms"] <= 30000, "revoke")
        gate.reconcile(mixed, predictions)
    except (KeyError, ValueError, TypeError, IndexError, OverflowError, AttributeError):
        gate.errors.append("missing or malformed evidence")
    return gate.result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", required=True, choices=("mixed", "smoke", "business"))
    parser.add_argument("log", type=Path)
    args = parser.parse_args()
    result = evaluate(args.log.read_text().splitlines(), args.mode)
    print(json.dumps(result))
    raise SystemExit(int(bool(result["errors"])))
