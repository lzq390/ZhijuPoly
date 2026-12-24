"""Offline station-log tests for the sustained business and nine-property gate."""
import json

import pytest

from scripts.ci.dev9001_chain import business_nine_gate, dual_gate
from scripts.tests.test_dev9001_dual_gate import fixture


def change(lines, prefix, edit):
    rows = lines.copy()
    n = next(i for i, row in enumerate(rows) if row.startswith(prefix+" "))
    fields = json.loads(rows[n][len(prefix)+1:])
    edit(fields)
    rows[n] = prefix+" "+json.dumps(fields)
    return rows


def combined():
    lines = fixture("business")
    lines = change(lines, "PASS Business", lambda row: row.update(prediction_settlements=180))
    lines = change(lines, "RF final", lambda row: row.update(states={"succeeded": 180}, statuses={"200": 180},
                                                             forests=840))
    lines = change(lines, "RF PG", lambda row: row.update(operations={"succeeded": 180}, observations=360,
                                                          attempts={"task/completed": 180, "execution/completed": 660}))
    last = lines.pop()

    def put(prefix, **fields):
        lines.append(prefix+" "+json.dumps(fields))

    def summary(ms):
        return dict(observed=20, p50=ms, p95=ms, p99=ms, max=ms)

    def metric(ms):
        return dict(n=20, p50=ms, p95=ms, max=ms)

    waves = []
    for i, minute in enumerate((3, 13, 23)):
        put("Nine wave", round=2, wave_in_round=i+1, wave=i+4, verified=20, planned=20, properties=9,
            values=180, peak_browser_inflight=20, http_ms=summary(8000), query_ms=summary(900),
            target_ms=8000, over_target_or_failed=1,
            samples=[dict(index=j, http_ms=8000, query_ms=900) for j in range(20)])
        start = minute*60000
        put("Business joint", round=i+1, minute=minute, wave=i+4, scheduled_ms=start, start_ms=start+1,
            common_http_ms=500, overlap_owners=19,
            samples=[dict(index=j, click_ms=start+20, headers_ms=start+1000+100*j, leave_ms=start+1500+100*j,
                          sent_ms=start+500, received_ms=start+(1000 if j == 0 else 1300), stream_overlap=j != 0)
                     for j in range(20)])
        waves.append(dict(properties=9, wave=i+1, worker_peak=8, browser_ms=metric(8000), query_ms=metric(900),
                          pool=dict(requests=20, features=20, forests=180, peak=8, workers=8)))
    put("Nine verified", rounds=1, waves=3, requests=60, single_tg=0, all_nine=60, values=540,
        portal_catalog_units=9)
    units = {f"P{i}": "%" for i in range(8)}
    units["Glass transition temperature"] = "°C"
    put("PASS Nine", waves=waves, units=units, metering=dict(tasks=180, executions=660, usage_events=1680),
        settlement=dict(operations=180, observations=360, reservations=180, settled=180, released=0),
        quota=dict(charged=180, held=0, unbound_charged=0, per_owner_limit=10, per_owner_remaining=1),
        pool=dict(requests=180, features=180, forests=660, peak=8, workers=8,
                  per_property_ms={k: dict(n=180 if unit == "°C" else 60) for k, unit in units.items()}))
    return lines + [last]


def test_standalone_and_combined_have_distinct_totals():
    business = fixture("business")
    assert dual_gate.evaluate(business, "business")["errors"] == []
    assert business_nine_gate.evaluate(business)["errors"]
    lines = combined()
    assert dual_gate.evaluate(lines, "business")["errors"]
    report = business_nine_gate.evaluate(lines)
    assert report["errors"] == []
    assert report["regular"]["n"] == 12000 and report["extra"]["n"] == 360
    assert report["settled"] == 180 and report["executions"] == 660
    assert len(report["nine_waves"]) == len(report["waves"]) == len(report["chats"]) == 3
    for wave in report["nine_waves"]:
        assert wave["overlap_owners"] == 19 and wave["own_overlap_owners"] == 2


@pytest.mark.parametrize("prefix,edit", [
    ("PASS Business", lambda row: row.update(prediction_settlements=120)),
    ("Business regular", lambda row: row.update(errors=1)),
    ("Business total", lambda row: row.update(wall_ms=1799999)),
    ("Mixed normal", lambda row: row["samples"][1].update(http_ms=5001)),
    ("Soak conversation", lambda row: row["first_visible_ms"].update(p95=30001)),
    ("Soak verified", lambda row: row.update(revoke_to_verified_ms=30001)),
    ("Assistant Tg", lambda row: row.update(status="error")),
    ("PASS Assistant", lambda row: row.update(model_turns=119)),
    ("RF final", lambda row: row.update(forests=660)),
    ("RF PG", lambda row: row["attempts"].update({"execution/completed": 180})),
    ("PASS Nine", lambda row: row["quota"].update(held=1)),
    ("PASS Nine", lambda row: row["metering"].update(usage_events=1679)),
    ("PASS Nine", lambda row: row["waves"][0]["browser_ms"].update(p95=7999)),
    ("PASS Nine", lambda row: row["pool"].update(workers=9)),
    ("Nine verified", lambda row: row.update(values=539)),
    ("Nine wave", lambda row: row["samples"][0].update(index=1)),
    ("Nine wave", lambda row: row.update(over_target_or_failed=2)),
    ("Business joint", lambda row: row.update(start_ms=179999)),
    ("Business joint", lambda row: row.update(common_http_ms=501)),
    ("Business joint", lambda row: row["samples"][0].update(stream_overlap=True)),
    ("Business joint", lambda row: row["samples"][1].update(index=0)),
    ("Business joint", lambda row: row["samples"][1].update(received_ms=190000)),
])
def test_reject_inconsistent_evidence(prefix, edit):
    assert business_nine_gate.evaluate(change(combined(), prefix, edit))["errors"]


def test_same_timestamp_contact_is_neither_overlap_nor_a_shared_http_window():
    def two_misses(row):
        row["overlap_owners"] = 18
        row["samples"][1].update(received_ms=181000, stream_overlap=False)

    def no_common_window(row):
        row["common_http_ms"] = 0
        row["samples"][1].update(sent_ms=181000)

    for update, error in [(two_misses, "foreground overlap"), (no_common_window, "simultaneous HTTP")]:
        assert business_nine_gate.evaluate(change(combined(), "Business joint", update))["errors"] == [
            "minute 3 "+error]


def test_incomplete_or_failed_station_is_not_an_acceptance_run():
    lines = combined()
    for log in ([], lines[:-1], lines + ["failure"], lines + ["Business joint {"],
                [s for s in lines if not s.startswith("Nine verified ")],
                [s for s in lines if not s.startswith("PASS initial residents ")]):
        assert business_nine_gate.evaluate(log)["errors"]
