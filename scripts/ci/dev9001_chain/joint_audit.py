"""Bind the combined browser run to its disposable M2, M3 and M4 ledgers."""
from collections import Counter
import json
import math
import os
import re
from uuid import UUID

from mixed_audit import digest, verify_models
from tg import ASSISTANT_TG_C, PROPERTY, check_fixture, require


def _streams(conn, owners, streams, expected, provider_count):
    # The browser observes only opaque IDs. Titles and the previous history
    # still appear in the model ledger and in the provider reconciliation.
    rows = conn.execute("""
        SELECT request_id,owner_id,workspace_session,turn_id
        FROM openscience_m4.model_requests
        WHERE environment='dev-9001' AND workspace_user_id=owner_id::text
    """).fetchall()
    requests = {digest(str(key))[:16]: (owner, session, turn) for key, owner, session, turn in rows}
    assert len(requests) == len(rows) == provider_count and len(streams) == sum(expected.values())
    actual = Counter()
    for stream in streams:
        assert set(stream) == {"index", "request", "start", "end"}
        index, start, end = stream["index"], stream["start"], stream["end"]
        assert type(index) is int and 0 <= index < len(owners)
        assert all(type(x) in (float, int) and math.isfinite(x) for x in (start, end)) and 0 < start < end
        key = stream["request"]
        assert key in requests
        identity = requests.pop(key)
        assert identity[0] == owners[index]
        actual[identity] += 1
    assert actual == expected


def _tools(conn, owners, chats, actors):
    rows = conn.execute("""
        SELECT o.operation_id,o.owner_id,o.login_id,o.handoff_id,o.workspace_generation,
               o.workspace_session,o.turn_id,o.call_id,o.arguments_sha256,
               d.usage_request_id,d.usage_operation_id
        FROM openscience_m3.operations o
        JOIN openscience_m3.delegations d USING(operation_id)
        WHERE o.environment='dev-9001' AND o.workspace_user_id=o.owner_id::text
          AND o.tool='predict_polymer_properties' AND d.audience='nexpoly-native'
          AND d.used_at < d.expires_at AND d.response_status=200
          AND EXISTS(SELECT FROM openscience_m3.delegations g WHERE g.operation_id=o.operation_id
                     AND g.audience='capability-gateway')
    """).fetchall()
    assert conn.execute("""
        SELECT (SELECT count(*) FROM openscience_m3.operations),
               (SELECT count(*) FROM openscience_m3.delegations)
    """).fetchone() == (20, 40)
    assert len(rows) == 20 and {r[1] for r in rows} == set(owners)
    by_owner = {r[1]: r for r in rows}
    tools = {}
    for index, (owner, chat) in enumerate(zip(owners, chats, strict=True)):
        oid, _, login, ticket, generation, session, turn, call, arguments, request, operation = by_owner[owner]
        assert (login, digest(generation)) == actors[owner] and str(ticket) == chat["handoff"]
        result = chat["turns"][1]
        assert call and (session, turn, call) == (result["session"], result["turn"], result["call"])
        smiles = "*" + "C" * (index + 2) + "*"
        args = {"properties": [PROPERTY], "smiles": smiles}
        assert arguments == digest(json.dumps(args, separators=(",", ":")))
        value = ASSISTANT_TG_C[index]
        assert result["tg_sha256"] == digest(f"{value:.6f}")
        assert all(isinstance(x, UUID) for x in (oid, operation, request))
        tools[str(oid)] = dict(owner=owner, operation=operation, request=request, smiles=smiles,
                               properties=(PROPERTY,), predictions={PROPERTY: value}, lane="assistant")
    identities = {UUID(key) for key in tools}
    identities.update(row[part] for row in tools.values() for part in ("operation", "request"))
    assert len(identities) == 60
    return tools


def verify_joint(conn, owners, proof, generations):
    """Match each tool and model turn to the primary login and each entry to its own ticket."""
    require(__debug__ and os.getenv("DEV9001_DISPOSABLE_CI") == "1", "Expected the offline PG harness")
    check_fixture(conn, owners)
    members = owners[:20]
    assert len(owners) == 21 and set(proof) == {"chats", "streams"}
    assert len(proof["chats"]) == 20 and set(generations) == set(map(str, members))
    assert len(set(generations.values())) == 20 and all(re.fullmatch("[a-f0-9]{64}", g) for g in generations.values())
    entries = ("first", "instant", "extra") if os.getenv("DEV9001_CHAIN_EXTRA") == "1" else ("first", "instant")
    grants = conn.execute("""
        SELECT owner_id,login_id,handoff_id FROM openscience_m2.handoffs
        WHERE environment='dev-9001' AND workspace_user_id=owner_id::text
          AND redeemed_at IS NOT NULL AND revoked_at IS NOT NULL
    """).fetchall()
    assert len(grants) == 20 * (1 + len(entries))
    assert len({r[1] for r in grants}) == len({r[2] for r in grants}) == len(grants)
    tickets, actors, sessions, turns, expected = set(), {}, {}, {}, Counter()
    for owner, chat in zip(members, proof["chats"], strict=True):
        assert set(chat) == {"login", "handoff", "turns", *entries}
        login = UUID(chat["login"])
        tickets.add((owner, login, UUID(chat["handoff"])))
        actors[owner] = (login, generations[str(owner)])
        for name in entries:
            other_login, ticket = chat[name]
            tickets.add((owner, UUID(other_login), UUID(ticket)))
        assert len(chat["turns"]) == 2 + len(entries)
        for wave, row in enumerate(chat["turns"]):
            assert set(row) == ({"session", "turn", "call", "tg_sha256"} if wave == 1 else {"session", "turn"})
            session, turn = row["session"], row["turn"]
            assert re.fullmatch(r"ses_[\w-]{1,120}", session, re.ASCII)
            assert re.fullmatch(r"msg_[\w-]{1,120}", turn, re.ASCII)
            assert sessions.setdefault(session, owner) == owner and (session, turn) not in turns
            turns[session, turn] = owner
            if wave:
                expected[owner, session, turn] = 2 if wave == 1 else 1
    assert tickets == set(grants)
    models = verify_models(conn, turns, actors)
    _streams(conn, members, proof["streams"], expected, models["provider_matched"])
    tools = _tools(conn, members, proof["chats"], actors)
    models.update(foreground_streams=len(proof["streams"]), handoffs=len(grants), delegated_predictions=len(tools))
    return models, tools


def numeric_overlap(rows, streams):
    """Cross-check the portal workers against admitted M4 streams on this host."""
    from time import monotonic_ns, time_ns
    offset = time_ns() - monotonic_ns()
    periods = [(round(s["start"]*1e6)-offset, round(s["end"]*1e6)-offset) for s in streams]
    delegated = [(r["start_ns"], r["end_ns"]) for r in rows if r["lane"] == "assistant"]
    portal = [r for r in rows if r["lane"] == "portal"]

    def hits(windows):
        # Require a whole millisecond of simultaneous activity, excluding
        # alignment jitter between the host monotonic and Unix clocks.
        return len({r["key"] for r in portal
                    if any(min(r["end_ns"], b) - max(r["start_ns"], a) >= 1_000_000
                           for a, b in windows)})

    return dict(portal_requests=len({r["key"] for r in portal}),
                with_foreground_stream=hits(periods), with_delegated_worker=hits(delegated))
