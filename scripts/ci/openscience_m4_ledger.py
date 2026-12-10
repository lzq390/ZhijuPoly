"""Match the two browser uploads, citations and actual model calls to their private dev PostgreSQL rows."""

import json
import hashlib
from contextlib import closing
from pathlib import Path
import sqlite3
import sys

from openscience_m3_ledger import OWNERS, pg_target, query, require

TABLES = {
    "collections": "openscience_m4_knowledge.collections",
    "documents": "openscience_m4_knowledge.documents",
    "chunks": "openscience_m4_knowledge.chunks",
    "model": "openscience_m4.model_requests",
}


def snapshot(pg, database="nexpoly_m2_dev"):
    # Count the entire dedicated catalog, including service accounts and owners outside this test.
    counts = " UNION ALL ".join(
        f"SELECT '{name}' kind, owner_id::text owner, count(*) n FROM {table} GROUP BY owner_id"
        for name, table in TABLES.items()
    )
    statement = f"SELECT coalesce(jsonb_agg(to_jsonb(s)),'[]') FROM ({counts}) s;"
    (rows,) = query(pg, statement, {}, database)
    return {name: {r["owner"]: r["n"] for r in rows if r["kind"] == name} for name in TABLES}


KNOWLEDGE = """
WITH s AS (SELECT :'spec'::jsonb v)
SELECT coalesce(jsonb_agg(jsonb_build_object(
    'owner', k.owner_id, 'doc_owner', d.owner_id, 'chunk_owner', c.owner_id, 'kb',k.kb_id,
    'doc',d.doc_id,'chunk',c.chunk_id,'name',d.filename,'content_sha256',encode(sha256(d.original),'hex'),
    'chunk_sha256',encode(sha256(convert_to(c.body,'UTF8')),'hex')
)), '[]') FROM openscience_m4_knowledge.collections k JOIN openscience_m4_knowledge.documents d USING(kb_id)
JOIN openscience_m4_knowledge.chunks c USING(kb_id,doc_id), s WHERE d.filename=v->>'filename';
SELECT coalesce(jsonb_agg(c.relname ORDER BY c.relname),'[]') FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON c.relnamespace=n.oid WHERE n.nspname='openscience_m4_knowledge'
AND c.relname IN ('collections','documents','chunks') AND c.relrowsecurity AND c.relforcerowsecurity;
"""

MODEL = """
WITH s AS (SELECT :'spec'::jsonb v)
SELECT coalesce(jsonb_agg(jsonb_build_object(
    'request_id',r.request_id,'owner_id',r.owner_id,'login_id',r.login_id,'workspace_session',r.workspace_session,
    'turn_id',r.turn_id,'workspace_user_id',r.workspace_user_id,'workspace_generation_fingerprint',r.workspace_generation_fingerprint,
    'model',r.model,'protocol',r.protocol,'settlement',r.state,
    'input_tokens',r.input_tokens,'output_tokens',r.output_tokens,
    'reason',r.reason,'estimated_tokens',r.estimated_tokens,'reserved_tokens',r.reserved_tokens
)), '[]') FROM openscience_m4.model_requests r, s WHERE r.workspace_session=v->>'workspace_session';
"""


# The isolated M4 exercise submits only model and knowledge requests. Native reservations
# survive as released rows on a 422, even if the workspace later hides the tool part.
def plain_tool_activity(pg, database, sessions=()):
    (activity,) = query(pg, """
        SELECT jsonb_build_object(
            'session_tool_operations', (SELECT count(*) FROM openscience_m3.operations
                WHERE workspace_session IN (SELECT jsonb_array_elements_text(:'spec'::jsonb->'sessions'))),
            'tool_operations', (SELECT count(*) FROM openscience_m3.operations),
            'prediction_quota_operations', (SELECT count(*) FROM usage_entitlements.operations WHERE module='predict'),
            'quota_reservations', (SELECT count(*) FROM usage_entitlements.operation_events WHERE action='reserve')
        );
    """, {"sessions": list(sessions)}, database)
    return activity


def check_plain_tool_activity(before, after):
    require(after["session_tool_operations"] == 0, "An ordinary chat created an M3 tool operation")
    keys = ("tool_operations", "prediction_quota_operations", "quota_reservations")
    deltas = {key: after[key] - before[key] for key in keys}
    require(not any(deltas.values()), "Unexpected native tool or quota activity during ordinary chat: " + str(deltas))
    return {"session_tool_operations": 0, **deltas}


def match_provider_receipts(state_dir, rows, *, upstream_ids=None, unconfirmed=()):
    db = (Path(state_dir) / "m4-model-receipts" / "receipts.sqlite").resolve(strict=True)
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("BEGIN")
        for row in unconfirmed:
            request = (row["request_id"],)
            require(conn.execute("SELECT 1 FROM receipts WHERE request_id=?", request).fetchone() is None,
                    "An estimated request has a worker receipt and needs reconciliation")
            if row["model"] == "deepseek-v4-flash-agent":
                require(conn.execute("SELECT 1 FROM deepseek_provider_receipts WHERE request_id=?", request).fetchone() is None,
                        "An estimated request has a supplier receipt and needs reconciliation")
        for row in rows:
            observed = conn.execute(
                "SELECT input_tokens,output_tokens FROM receipts WHERE request_id=?",
                (row["request_id"],),
            ).fetchall()
            require(
                observed == [(row["input_tokens"], row["output_tokens"])],
                "The model worker's durable token receipt differs from the same request in PostgreSQL",
            )
            if row.get("model") == "deepseek-v4-flash-agent":
                upstream = conn.execute(
                    """SELECT p.upstream_request_id, p.model,
                              (SELECT count(*) FROM deepseek_provider_receipts s WHERE s.upstream_request_id=p.upstream_request_id)
                       FROM receipts r JOIN deepseek_provider_receipts p USING(request_id) WHERE r.request_id=?""",
                    (row["request_id"],),
                ).fetchall()
                require(len(upstream) == 1, "Missing or duplicated DeepSeek receipt for this model request")
                upstream_id, model, references = upstream[0]
                require(
                    model == row["model"] and isinstance(upstream_id, str) and bool(upstream_id.strip())
                    and references == 1,
                    "Missing, reused or mismatched DeepSeek upstream receipt",
                )
                if upstream_ids is not None:
                    upstream_ids[row["request_id"]] = upstream_id
    return len(rows)


def reconcile(spec, pg, after, owners=OWNERS, database="nexpoly_m2_dev", model_id="qwen2.5-7b"):
    users, baseline = spec["users"], spec["baseline"]
    require(
        baseline["deployment"] == spec["deployment"] and set(users) == set(owners), "Wrong candidate deployment"
    )
    no_tools = check_plain_tool_activity(
        baseline["plain_tool_activity"],
        plain_tool_activity(pg, database, [u["workspace_session"] for u in users.values()]),
    )
    docs, rls = query(pg, KNOWLEDGE, {"filename": spec["filename"]}, database)
    require(
        rls == ["chunks", "collections", "documents"], "Knowledge RLS missing on one or more private tables"
    )
    require(len(docs) == 2, "Expected exactly two single-chunk uploads under the shared filename")
    report = {"ordinary_chat_tool_deltas": no_tools, "forced_rls": rls, "users": {}, "other_account_deltas": {}}
    for name in TABLES:
        before = baseline["counts"][name]
        others = (set(before) | set(after[name])) - set(owners.values())
        require(
            all(after[name].get(uid, 0) == before.get(uid, 0) for uid in others),
            "Unrelated owner received " + name,
        )
        report["other_account_deltas"][name] = 0
    for tag, uid in owners.items():
        user = users[tag]
        require(user["id"] == uid, "Web login differs from the enrolled candidate account")
        require(user["model"] == model_id, "Web model differs from the configured candidate model")
        (doc,) = [r for r in docs if r["doc"] == user["document_id"]]
        require(
            doc
            == {
                "owner": uid,
                "doc_owner": uid,
                "chunk_owner": uid,
                "kb": user["kb_id"],
                "doc": user["document_id"],
                "chunk": user["chunk_id"],
                "name": spec["filename"],
                "content_sha256": user["content_sha256"],
                "chunk_sha256": user["citation_text_sha256"],
            },
            "Stored owner, original bytes or cited passage differs from browser evidence",
        )
        (model_rows,) = query(pg, MODEL, {"workspace_session": user["workspace_session"]}, database)
        visible = {row["request_id"]: row for row in user["requests"]}
        require(
            len(model_rows) == len(visible) == len(user["requests"]) > 0,
            "Model visibility or settlement count mismatch",
        )
        for row in model_rows:
            require(row["estimated_tokens"] is None and row["reason"] is None and
                    row["reserved_tokens"] >= row["input_tokens"] + row["output_tokens"],
                    "Ordinary chat has an invalid reservation or estimated settlement")
            require(
                {k: v for k, v in row.items() if k not in {"estimated_tokens", "reason", "reserved_tokens"}}
                == {
                    **visible[row["request_id"]],
                    "owner_id": uid,
                    "login_id": user["login_id"],
                    "workspace_user_id": uid if database == "nexpoly_deploy_m6" else "test-user-" + tag,
                    "workspace_session": user["workspace_session"],
                    "turn_id": user["turn_id"],
                    "model": user["model"],
                },
                "Provider token counts, actor or settled request differs from browser",
            )
        expected_counts = {"collections": 1, "documents": 1, "chunks": 1, "model": len(model_rows)}
        counts = {
            table: after[table].get(uid, 0) - baseline["counts"][table].get(uid, 0) for table in TABLES
        }
        require(counts == expected_counts, "Unexpected records during the browser test: " + str(counts))
        upstream_ids = {}
        matched = match_provider_receipts(spec["state_dir"], model_rows, upstream_ids=upstream_ids)
        report["users"][tag] = {
            "owner": uid if database == "nexpoly_deploy_m6" else "test-user-" + tag,
            "new_rows": counts,
            "upload_and_citation_match": True,
            "original_workspace_and_login": True,
            "model": model_id,
            "matching_provider_receipts": matched,
            "actual_input_tokens": sum(row["input_tokens"] for row in model_rows),
            "actual_output_tokens": sum(row["output_tokens"] for row in model_rows),
        }
        if upstream_ids:
            report["users"][tag]["upstream_request_ids"] = upstream_ids
    return report


def main():
    spec = json.load(sys.stdin)
    pg = pg_target(spec)
    root = Path(spec["state_dir"])
    stack = json.loads((root / "running.json").read_bytes())
    require(stack["pg"] == pg and stack["deployment"] == spec["deployment"], "Unexpected authority database")
    database, owners = "nexpoly_m2_dev", OWNERS
    if stack.get("environment") == "deploy-m6":
        pinned = json.loads((root / "candidate.json").read_bytes())
        digest = hashlib.sha256(json.dumps(stack["members"], sort_keys=True).encode()).hexdigest()
        require(pinned["environment"] == "deploy-m6" and digest == pinned["members_sha256"], "Candidate enrollment changed")
        database = "nexpoly_deploy_m6"
        # The browser exercise uses the first two enrolled users on every capacity profile.
        owners = {tag: member["user_id"] for tag, member in zip("ab", stack["members"][:2], strict=True)}
    counts = snapshot(pg, database)
    result = (
        reconcile(spec, pg, counts, owners, database, stack.get("model_id", "qwen2.5-7b"))
        if "users" in spec
        else {"deployment": spec["deployment"], "counts": counts, "plain_tool_activity": plain_tool_activity(pg, database)}
    )
    print(json.dumps(result))


if __name__ == "__main__":
    main()
