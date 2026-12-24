"""Independently check one complete 30-minute business run with nine-property waves."""
import argparse
import json
from pathlib import Path

if __package__:
    from . import dual_gate, joint_gate
else:
    import dual_gate
    import joint_gate


MINUTES = (3, 13, 23)
TG = "Glass transition temperature"
DUAL = 3 * 40
NINE = len(MINUTES) * 20
REQUESTS = DUAL + NINE
FORESTS = DUAL + 9 * NINE


def overlap(window, wave, index, wall_ms):
    """Rebuild half-open intervals from the browser and the foreground stream observer."""
    rows = window["samples"]
    minute = MINUTES[index]
    start = window["start_ms"]
    if not (joint_gate._members(rows) and window["round"] == index+1 and window["wave"] == index+4
            and window["minute"] == minute and window["scheduled_ms"] == minute*60000
            and minute*60000 <= start < (minute+1)*60000):
        raise ValueError("missing joint wave or timing")
    durations = {s["index"]: s["http_ms"] for s in wave["samples"]}
    for row in rows:
        click, headers, leave, sent, received = (
            row[k+"_ms"] for k in ("click", "headers", "leave", "sent", "received"))
        # Click is sampled using Date.now(). All other times are sub-ms;
        # the fetch duration includes network time and response parsing.
        if not (start-1 <= click <= headers+1 and start <= headers < leave <= wall_ms
                and start <= sent < received <= wall_ms and received-sent <= durations[row["index"]]+1.01):
            raise ValueError("invalid request or stream clock")
    common = min(r["received_ms"] for r in rows)-max(r["sent_ms"] for r in rows)
    hits = own = 0
    for row in rows:
        def intersects(stream):
            return stream["headers_ms"] < row["received_ms"] and row["sent_ms"] < stream["leave_ms"]

        live = any(map(intersects, rows))
        if row["stream_overlap"] is not live:
            raise ValueError("incorrect stream overlap")
        hits += live
        own += intersects(row)
    if (not dual_gate.timing(window["common_http_ms"]) or abs(common-window["common_http_ms"]) > .002
            or window["overlap_owners"] != hits):
        raise ValueError("incorrect overlap summary")
    return dict(minute=minute, common_http_ms=round(common, 3), overlap_owners=hits, own_overlap_owners=own)


def nine(gate, audit):
    gate.check(gate.one("Nine verified") == dict(rounds=1, waves=3, requests=NINE, single_tg=0,
               all_nine=NINE, values=9*NINE, portal_catalog_units=9), "nine-property counts")
    wall_ms = gate.one("Business total")["wall_ms"]
    waves = gate.rows("Nine wave")
    windows = gate.rows("Business joint")
    summary = gate.result["nine_waves"] = []
    for i, (minute, wave, pg, window) in enumerate(zip(MINUTES, waves, audit["waves"], windows, strict=True)):
        label = f"minute {minute}"
        gate.check(wave["wave"] == i+4 and wave["verified"] == wave["peak_browser_inflight"] == 20
                   and wave["values"] == 180 and wave["http_ms"]["p95"] <= 8000
                   and joint_gate._prediction(wave, pg, 2, i), label+" nine-property samples")
        timing = overlap(window, wave, i, wall_ms)
        gate.check(timing["common_http_ms"] > 0, label+" simultaneous HTTP")
        gate.check(timing["overlap_owners"] >= 19, label+" foreground overlap")
        summary.append(dict(**timing, http_p95_ms=wave["http_ms"]["p95"],
                            over_8s=wave["over_target_or_failed"], worker_peak=pg["worker_peak"]))


def reconcile(gate, audit):
    """Every RF request incurs one task, one settlement and one execution per property."""
    states = {"succeeded": REQUESTS}
    final, pg = gate.one("RF final"), gate.one("RF PG")
    # RF final counts all probe calls, including one feature pass per request.
    gate.check(final["states"] == states and final["statuses"] == {"200": REQUESTS}
               and final["checkpoints"] == [] and final["forests"] == REQUESTS+FORESTS, "RF outcomes")
    gate.check(pg["operations"] == states and pg["observations"] == 2*REQUESTS
               and pg["attempts"] == {"task/completed": REQUESTS, "execution/completed": FORESTS},
               "RF settlements")
    pool, units = audit["pool"], audit["units"]
    gate.check(pool["requests"] == pool["features"] == REQUESTS and pool["forests"] == FORESTS
               and 1 <= pool["peak"] <= pool["workers"] == 8 and len(units) == 9 and units[TG] == "°C"
               and set(pool["per_property_ms"]) == set(units)
               and all(stats["n"] == (REQUESTS if name == TG else NINE)
                       for name, stats in pool["per_property_ms"].items()), "RF pool")
    gate.check(audit["metering"] == dict(tasks=REQUESTS, executions=FORESTS, usage_events=2*(REQUESTS+FORESTS))
               and audit["settlement"] == dict(operations=REQUESTS, reservations=REQUESTS,
                                               observations=2*REQUESTS, settled=REQUESTS, released=0),
               "RF metering and reservations")
    quota = audit["quota"]
    gate.check(quota["charged"] == REQUESTS and quota["held"] == quota["unbound_charged"] == 0
               and 0 <= quota["per_owner_remaining"] == quota["per_owner_limit"]-REQUESTS//20, "RF quota")
    gate.result.update(settled=audit["settlement"]["settled"], executions=audit["metering"]["executions"])


def evaluate(lines):
    gate = dual_gate.Gate(lines, "business-nine")
    try:
        gate.station(False)
        gate.check(dual_gate.timing(gate.result["prepared_p95_ms"]) and gate.result["prepared_p95_ms"] <= 30000,
                   "cold login P95")
        gate.waves(["burst-1", "burst-2", "burst-3"])
        gate.business(False, DUAL, nine=True)
        gate.check(dual_gate.timing(gate.result["revoke_ms"]) and gate.result["revoke_ms"] <= 30000, "revoke")
        gate.assistant(False, DUAL)
        audit = gate.one("PASS Nine")
        nine(gate, audit)
        reconcile(gate, audit)
    except (KeyError, ValueError, TypeError, IndexError, OverflowError, AttributeError):
        gate.errors.append("missing or malformed evidence")
    return gate.result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", type=Path)
    result = evaluate(parser.parse_args().log.read_text().splitlines())
    print(json.dumps(result))
    raise SystemExit(int(bool(result["errors"])))
