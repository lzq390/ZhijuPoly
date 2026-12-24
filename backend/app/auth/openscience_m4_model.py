"""Development-only owner-bound budget and OpenAI-compatible gateway to a pinned model worker."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hmac
import json
import os
import stat
import time
from uuid import UUID

import anyio
from fastapi import Depends, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, StreamingResponse
import httpx
from psycopg import OperationalError

from app.auth.openscience_m4_instruct_release import INSTRUCT_MAX_OUTPUT, INSTRUCT_MAX_TOOL_OUTPUT, INSTRUCT_MODEL
from app.auth.openscience_m4_provider import DEEPSEEK_INPUT_CEILING, DEEPSEEK_MAX_OUTPUT, DEEPSEEK_MODEL, MAX_OUTPUT, MAX_TOOL_OUTPUT, MODEL
from app.auth.openscience_m4_tg_prompt import compress_research, direct_tg_scope, optimize_tg_dispatch, tg_decimal_places
from app.auth.openscience_m4_tools import PREDICT, PREDICTION_GUIDANCE, TOOL_OPEN, TOOL_PREFIX, auto_prediction_scope, messages_for_model, prediction_call, prediction_offer

BASE = "/internal/openscience/m4/model"
TABLE = "openscience_m4.model_requests"
PRIVATE = {"Cache-Control": "private, no-store"}
REQUEST_BINDING = (
    "environment",
    "user_id",
    "session_id",
    "workspace_user_id",
    "workspace_generation_fingerprint",
    "workspace_session",
    "turn_id",
    "turn_expires_ms",
    "request_id",
)


# Set only when a reservation was refused for shared stream capacity alone.
GLOBAL_CAPACITY_HEADER = "x-nexpoly-model-capacity"


def deepseek_streams(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            if (stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                    and stat.S_IMODE(info.st_mode) == 0o600 and 0 < info.st_size <= 3):
                value = os.read(fd, 4).removesuffix(b"\n")
                if value in (b"3", b"5", b"10", b"20", b"30"):
                    return int(value)
        finally:
            os.close(fd)
    except OSError:
        pass
    raise HTTPException(503, "DeepSeek stream capacity unavailable")


class ModelLedger:
    def __init__(self, connect, *, budget=131072, per_owner_streams=2, global_streams=3, capacity_file=None):
        self.connect = connect
        self.budget = budget
        self.per_owner_streams = per_owner_streams
        self.capacity_file = capacity_file
        self.global_streams = deepseek_streams(capacity_file) if capacity_file else global_streams

    @staticmethod
    def expire(conn):
        # Also account for a process that exited after admission and before finalization.
        # The gateway imposes a 285s upper bound on the live provider stream.
        conn.execute(f"""
            UPDATE {TABLE} SET state='estimated', estimated_tokens=reserved_tokens,
                   settled_at=clock_timestamp(), reason='reservation_timeout'
             WHERE state='reserved' AND created_at < clock_timestamp()-interval '6 minutes'
        """)

    @staticmethod
    def totals(conn, owner):
        return conn.execute(
            f"""
            SELECT coalesce(sum(reserved_tokens) FILTER (WHERE state='reserved'),0) AS reserved_tokens,
                   coalesce(sum(input_tokens+output_tokens) FILTER (WHERE state='actual'),0) AS used_tokens,
                   coalesce(sum(estimated_tokens),0) AS estimated_tokens
              FROM {TABLE} WHERE owner_id=%s AND budget_date=timezone('UTC',CURRENT_TIMESTAMP)::date
        """,
            (owner,),
        ).fetchone()

    def reserve(self, actor, protocol, input_tokens, max_output, request_tag=None):
        with self.connect() as conn:
            # All admissions in this deployment take this short transaction lock. No inference holds it.
            conn.execute("SELECT pg_advisory_xact_lock(hashtext('dev-m1-open-science-model-budget'))")
            self.expire(conn)
            existing = conn.execute(
                f"SELECT state,reason,request_tag,workspace_generation_fingerprint FROM {TABLE} WHERE request_id=%s",
                (actor["request_id"],),
            ).fetchone()
            if existing and not (
                existing["state"] == "released"
                and existing["reason"] in ("worker_busy", "worker_not_connected")
                and existing["workspace_generation_fingerprint"] == actor["workspace_generation_fingerprint"]
                and request_tag
                and existing["request_tag"]
                and hmac.compare_digest(request_tag, existing["request_tag"])
            ):
                raise HTTPException(409, "Model request already admitted")
            owner = actor["user_id"]
            if actor.get("model") == DEEPSEEK_MODEL:
                # The workspace may recreate a processor after an ambiguous provider
                # failure. Its new UUID cannot authorize another paid request for
                # identical work in the same authenticated turn.
                duplicate = conn.execute(
                    f"""SELECT 1 FROM {TABLE} WHERE owner_id=%s AND login_id=%s
                            AND workspace_session=%s AND turn_id=%s AND protocol=%s AND model=%s
                            AND request_tag=%s AND request_id<>%s
                            AND state IN ('reserved','estimated','actual') LIMIT 1""",
                    (owner, actor["session_id"], actor["workspace_session"], actor["turn_id"],
                     protocol, DEEPSEEK_MODEL, request_tag, actor["request_id"]),
                ).fetchone()
                if duplicate:
                    raise HTTPException(422, "This model request was already dispatched")
            limits = conn.execute(
                f"""
                SELECT count(*) AS active, count(*) FILTER (WHERE owner_id=%s) AS owner_active
                  FROM {TABLE} WHERE state='reserved'
            """,
                (owner,),
            ).fetchone()
            if self.capacity_file:
                # A new tier applies at once under the same transaction lock. After a
                # lower one, admitted streams finish and the count below admits no
                # new stream until fewer than the new limit are reserved.
                self.global_streams = deepseek_streams(self.capacity_file)
            used = self.totals(conn, owner)
            if sum(used.values()) + input_tokens + max_output > self.budget:
                raise HTTPException(429, "Model token budget reached", headers={"Retry-After": "5"})
            if limits["owner_active"] >= self.per_owner_streams:
                raise HTTPException(429, "Owner concurrent stream limit reached", headers={"Retry-After": "5"})
            if limits["active"] >= self.global_streams:
                # Nothing was reserved or sent, and only shared capacity is short.
                # The station router may queue this exact request again.
                raise HTTPException(
                    429, "Global concurrent stream limit reached",
                    headers={"Retry-After": "5", GLOBAL_CAPACITY_HEADER: "global"},
                )
            if existing:
                # This particular request was never started by the worker.
                # Re-reserve against today's capacity and restart the six-minute lease clock.
                conn.execute(
                    f"""UPDATE {TABLE} SET state='reserved',reason=NULL,settled_at=NULL,
                           created_at=clock_timestamp(),budget_date=timezone('UTC',CURRENT_TIMESTAMP)::date
                         WHERE request_id=%s""",
                    (actor["request_id"],),
                )
                return
            conn.execute(
                f"""
                INSERT INTO {TABLE}(request_id,environment,owner_id,login_id,workspace_user_id,
                           workspace_generation_fingerprint,workspace_session,turn_id,model,protocol,
                           reserved_input,max_output,request_tag)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            """,
                (
                    actor["request_id"],
                    actor["environment"],
                    owner,
                    actor["session_id"],
                    actor["workspace_user_id"],
                    actor["workspace_generation_fingerprint"],
                    actor["workspace_session"],
                    actor["turn_id"],
                    actor.get("model", MODEL),
                    protocol,
                    input_tokens,
                    max_output,
                    request_tag,
                ),
            )

    def release(self, request_id, reason="worker_busy"):
        # Used only while the gateway can prove that inference never started.
        with self.connect() as conn:
            conn.execute(
                f"""UPDATE {TABLE} SET state='released',reason=%s,settled_at=clock_timestamp()
                            WHERE request_id=%s AND state='reserved'""",
                (reason, request_id),
            )

    def settle(self, request_id, usage, reason):
        with self.connect() as conn:
            if usage is None:
                conn.execute(
                    f"""
                    UPDATE {TABLE} SET state='estimated', estimated_tokens=reserved_tokens,
                           reason=%s, settled_at=clock_timestamp()
                     WHERE request_id=%s AND state='reserved'
                """,
                    (reason, request_id),
                )
                return
            # Late verified receipts replace an estimate; an already-actual row remains immutable.
            result = conn.execute(
                f"""
                UPDATE {TABLE} SET state='actual', input_tokens=%s, output_tokens=%s,
                       estimated_tokens=NULL,reason=NULL,settled_at=clock_timestamp()
                 WHERE request_id=%s AND state IN ('reserved','estimated')
                   AND (reserved_input=%s OR (model=%s AND %s BETWEEN 1 AND reserved_input))
                   AND max_output>=%s
            """,
                (
                    usage["input_tokens"],
                    usage["output_tokens"],
                    request_id,
                    usage["input_tokens"],
                    DEEPSEEK_MODEL,
                    usage["input_tokens"],
                    usage["output_tokens"],
                ),
            )
            if not result.rowcount:
                row = conn.execute(
                    f"SELECT state,input_tokens,output_tokens FROM {TABLE} WHERE request_id=%s", (request_id,)
                ).fetchone()
                if not row or row != {"state": "actual", **usage}:
                    raise ValueError("Inconsistent model provider receipt")

    def pending(self, owner, after):
        with self.connect() as conn:
            self.expire(conn)
            return [
                str(row["request_id"])
                for row in conn.execute(
                    f"""
                SELECT request_id FROM {TABLE} WHERE state='estimated'
                 AND (%s::uuid IS NULL OR owner_id=%s) AND request_id>%s
                 ORDER BY request_id LIMIT 32
            """,
                    (owner, owner, after),
                ).fetchall()
            ]

    def summary(self, owner):
        with self.connect() as conn:
            self.expire(conn)
            totals = self.totals(conn, owner)
            rows = conn.execute(
                f"""
                SELECT request_id,environment,owner_id,login_id,workspace_user_id,workspace_generation_fingerprint,
                       workspace_session,turn_id,model,protocol,state,input_tokens,output_tokens,estimated_tokens,
                       reserved_tokens,reason,budget_date,created_at,settled_at
                  FROM {TABLE} WHERE owner_id=%s ORDER BY created_at DESC LIMIT 200
            """,
                (owner,),
            ).fetchall()
        return {"records": rows, "budget_tokens": self.budget, **totals}


def provider_input(body, protocol):
    return prepare_model_request(body, protocol)[0]


def guide_tg_explanation(messages, last_user):
    """Guide only the current, matched single-property RF continuation."""
    tg = "Glass transition temperature"
    if last_user < 0 or len(messages) < last_user + 3 or messages[-1]["role"] != "tool":
        return
    calls = messages[-2].get("tool_calls", [])
    if len(calls) != 1 or calls[0]["id"] != messages[-1]["tool_call_id"]:
        return
    func = calls[0]["function"]
    if func["name"] != PREDICT or json.loads(func["arguments"]).get("properties") != [tg]:
        return
    try:
        result = json.loads(messages[-1]["content"])
        number = result["predictions"][tg]
        if type(number) not in (float, int) or result["units"][tg] != "°C":
            return
        direct = last_user == len(messages) - 3 and direct_tg_scope(messages[:last_user + 1]) is not None
        places = tg_decimal_places(messages[last_user]["content"]) if direct else 2
        value = Decimal(str(number))
        if not value.is_finite():
            return
        if places is not None:
            value = value.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
    except (ValueError, KeyError, TypeError, InvalidOperation):
        return
    # Keep the tool result on the original wire. The only material inserted
    # into a system instruction is the checked decimal.
    if direct:
        compress_research(messages)
    guidance = (
        "The RF prediction is complete. Report the reading exactly once, as the first line "
        "of your answer. Use this exact plain-text line, including its precision:\n"
        f"Tg: {value} °C\n\n"
        "Leave a blank line. Then give a brief qualitative explanation in the user's language. "
        "Begin with 'Below this transition' or its translation. Describe chain mobility below "
        "and above the transition and how it affects stiffness. Refer to it only as 'this transition'. "
        "Use words only in the explanation. No digits, units, rounded approximations, repeated "
        "readings, material identifiers, headings or tool details. Respect explicit requests "
        "for a different format, precision, units or no explanation."
    )
    if messages[0]["role"] == "system":
        messages[0]["content"] += "\n\n" + guidance
    else:
        messages.insert(0, {"role": "system", "content": guidance})


def prepare_model_request(body, protocol, model=MODEL, *, current_structure=False):
    if not isinstance(body, dict) or body.get("model") != model:
        raise HTTPException(422, "Unknown development model")
    offered, forced = prediction_offer(body, protocol)
    if current_structure and (model != INSTRUCT_MODEL or forced):
        raise HTTPException(422, "Expected local automatic tool selection")
    workspace_catalog = bool(offered)
    messages = body.get("messages") if protocol == "chat.completions" else body.get("input")
    if isinstance(messages, str) and protocol == "responses":
        messages = [{"role": "user", "content": messages}]
    if not isinstance(messages, list) or not messages:
        raise HTTPException(422, "Text model input required")
    if isinstance(body.get("instructions"), str):
        messages = [{"role": "system", "content": body["instructions"]}, *messages]
    original = messages
    messages = messages_for_model(messages, protocol)
    # The post-tool continuation can describe the result. A new user turn can
    # request another prediction, even in a conversation with tool history.
    has_history = any("tool_calls" in row or row["role"] == "tool" for row in messages)
    last_user = next((i for i in range(len(messages) - 1, -1, -1) if messages[i]["role"] == "user"), -1)
    answered_prediction = any(
        c["function"]["name"] == PREDICT
        for row in messages[last_user + 1:] for c in row.get("tool_calls", [])
    )
    if answered_prediction:
        offered, forced = [], False
    scope = None
    if offered and not forced:
        scope = auto_prediction_scope(messages)
        if scope is None:
            offered = []
    # A result with a decimal, unit and property name needs more than 12 tokens.
    cap = MAX_TOOL_OUTPUT if offered else (48 if answered_prediction or workspace_catalog else MAX_OUTPUT)
    if model == DEEPSEEK_MODEL:
        cap = DEEPSEEK_MAX_OUTPUT
    elif model == INSTRUCT_MODEL:
        cap = INSTRUCT_MAX_TOOL_OUTPUT if offered else INSTRUCT_MAX_OUTPUT
    max_out = body.get("max_output_tokens", body.get("max_completion_tokens", body.get("max_tokens", cap)))
    if type(max_out) is not int or max_out < 1:
        raise HTTPException(422, "Invalid output token limit")
    if model == DEEPSEEK_MODEL:
        # Preserve the API's call IDs across an assistant call and its tool result.
        for row, wire in zip(messages, original, strict=True):
            if row["role"] == "developer":
                row["role"] = "system"
            if row["role"] == "tool":
                row["tool_call_id"] = wire.get("call_id") or wire.get("tool_call_id")
                if not isinstance(row["tool_call_id"], str) or not row["tool_call_id"]:
                    raise HTTPException(422, "Missing historical tool call ID")
            if row.get("tool_calls"):
                calls = [wire] if wire.get("type") == "function_call" else wire["tool_calls"]
                for call, source in zip(row["tool_calls"], calls, strict=True):
                    call["id"] = source.get("call_id") or source.get("id")
                    if not isinstance(call["id"], str) or not call["id"]:
                        raise HTTPException(422, "Missing historical function ID")
                    call["type"] = "function"
                    func = call["function"]
                    func["arguments"] = json.dumps(func["arguments"], ensure_ascii=False, separators=(",", ":"))
        if os.environ.get("M4_DEEPSEEK_CAPACITY_FILE"):
            if answered_prediction:
                guide_tg_explanation(messages, last_user)
            elif offered and scope is not None and optimize_tg_dispatch(messages, scope, offered):
                # Keep the original scope through prediction_call() even for
                # a narrowed catalog. A forced choice never grants permission.
                forced = True
        return {"messages": messages, "tools": offered, "force_function": forced, "max_output": min(max_out, cap)}, scope
    if workspace_catalog or has_history or model == INSTRUCT_MODEL:
        # The pinned tokenizer knows Qwen's function signatures, assistant call and
        # tool response delimiters. Render at the worker, where the assets live.
        for row in messages:
            if row["role"] == "developer":
                row["role"] = "system"
        guidance = PREDICTION_GUIDANCE if offered else None
        if current_structure and offered:
            from .openscience_m4_tools import current_structure_tool
            offered, guidance = current_structure_tool(messages, scope)
        if answered_prediction:
            guidance = ("Answer in plain language with the observed property, value and unit. "
                        "Use the native value or round to two decimal places. Omit tool calls and JSON.")
            if current_structure:
                guidance += " Report only the property, numeric result and unit. Do not repeat the SMILES."
        if guidance:
            if messages[0]["role"] == "system":
                messages[0]["content"] += "\n\n" + guidance
            else:
                messages.insert(0, {"role": "system", "content": guidance})
        return {"messages": messages, "tools": offered, "force_function": forced, "max_output": min(max_out, cap)}, scope
    prompt = "".join(f"<|im_start|>{r['role']}\n{r['content']}<|im_end|>\n" for r in messages) + "<|im_start|>assistant\n"
    if len(prompt) > 384000:
        raise HTTPException(413, "Model prompt size exceeded")
    return {"prompt": prompt, "max_output": min(max_out, MAX_OUTPUT)}, None


def sse(data, event=None):
    prefix = ("event: " + event + "\n") if event else ""
    return (prefix + "data: " + json.dumps(data, ensure_ascii=False) + "\n\n").encode()


class Output:
    def __init__(self, protocol, request_id, model=MODEL):
        self.model = model
        self.chat = protocol == "chat.completions"
        self.id = ("chatcmpl-" if self.chat else "resp_") + UUID(str(request_id)).hex
        self.item = "msg_" + UUID(str(request_id)).hex
        self.created = int(time.time())
        self.text = ""
        self.seq = 0
        self.function = None
        self.call_id = "call_" + UUID(str(request_id)).hex

    def chunk(self, delta, finish=None):
        return {
            "id": self.id,
            "model": self.model,
            "created": self.created,
            "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }

    def event(self, event_type, **fields):
        event = sse({"type": event_type, "sequence_number": self.seq, **fields}, event_type)
        self.seq += 1
        return event

    def part(self):
        return {"type": "output_text", "text": self.text, "annotations": []}

    def message(self, status):
        if self.function:
            return {"type": "function_call", "id": "fc_" + self.call_id[5:], "call_id": self.call_id,
                    "name": self.function["name"], "arguments": self.function["arguments"] if status != "in_progress" else "",
                    "status": status}
        return {
            "id": self.item,
            "type": "message",
            "role": "assistant",
            "status": status,
            "content": [self.part()] if status != "in_progress" else [],
        }

    def result(self, usage, finish="stop"):
        counts = (
            {
                "input_tokens": usage["input_tokens"],
                "output_tokens": usage["output_tokens"],
                "total_tokens": sum(usage.values()),
            }
            if usage is not None
            else None
        )
        if self.chat:
            message = {"role": "assistant", "content": self.text}
            if self.function:
                message = {"role": "assistant", "content": None, "tool_calls": [
                    {"id": self.call_id, "type": "function", "function": self.function}
                ]}
            return {
                "id": self.id,
                "created": self.created,
                "model": self.model,
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "message": message,
                        "finish_reason": finish,
                    }
                ],
                "usage": {
                    "prompt_tokens": counts["input_tokens"],
                    "completion_tokens": counts["output_tokens"],
                    "total_tokens": counts["total_tokens"],
                }
                if counts
                else None,
            }
        status = "incomplete" if finish == "length" else "completed"
        return {
            "id": self.id,
            "object": "response",
            "created_at": self.created,
            "model": self.model,
            "status": status,
            "incomplete_details": {"reason": "max_output_tokens"} if status == "incomplete" else None,
            "output": [self.message(status)],
            "usage": counts,
        }

    def start(self, defer_item=False):
        if self.chat:
            return [sse(self.chunk({"role": "assistant", "content": ""}))]
        response = {**self.result(None), "status": "in_progress", "output": []}
        packets = [self.event("response.created", response=response)]
        return packets if defer_item else packets + self.open_item()

    def open_item(self):
        if self.chat:
            if not self.function:
                return []
            return [sse(self.chunk({"tool_calls": [
                {"index": 0, "id": self.call_id, "type": "function", "function": self.function}
            ]}))]
        item = self.message("in_progress")
        added = self.event("response.output_item.added", output_index=0, item=item)
        if self.function:
            return [added, self.event("response.function_call_arguments.delta", output_index=0,
                                      item_id=item["id"], delta=self.function["arguments"])]
        return [added, self.event("response.content_part.added", output_index=0, content_index=0,
                                  item_id=self.item, part=self.part())]

    def delta(self, text):
        self.text += text
        if self.chat:
            return sse(self.chunk({"content": text}))
        return self.event(
            "response.output_text.delta", output_index=0, content_index=0, item_id=self.item, delta=text
        )

    def finish(self, usage, reason):
        result = self.result(usage, reason)
        if self.chat:
            return [
                sse(self.chunk({}, reason)),
                sse({**self.chunk({}), "choices": [], "usage": result["usage"]}),
                b"data: [DONE]\n\n",
            ]
        if self.function:
            item = result["output"][0]
            return [
                self.event("response.function_call_arguments.done", output_index=0, item_id=item["id"],
                           name=item["name"], arguments=item["arguments"]),
                self.event("response.output_item.done", output_index=0, item=item),
                self.event("response.completed", response=result),
            ]
        return [
            self.event(
                "response.output_text.done",
                output_index=0,
                content_index=0,
                item_id=self.item,
                text=self.text,
            ),
            self.event(
                "response.content_part.done",
                output_index=0,
                content_index=0,
                item_id=self.item,
                part=self.part(),
            ),
            self.event("response.output_item.done", output_index=0, item=result["output"][0]),
            self.event("response." + result["status"], response=result),
        ]


def install_model(app, principal, *, request_key, transport=None, ledger=None, environment="dev-m1"):
    remote_model = os.environ.get("M4_EXTERNAL_MODEL")
    local_model = os.environ.get("M4_LOCAL_MODEL")
    if remote_model and (local_model or remote_model != DEEPSEEK_MODEL):
        raise ValueError("Unknown or conflicting fixed external M4 model")
    if local_model and local_model not in {MODEL, INSTRUCT_MODEL}:
        raise ValueError("Unknown fixed local M4 model")
    model = remote_model or local_model or MODEL
    external = model == DEEPSEEK_MODEL
    input_limit = DEEPSEEK_INPUT_CEILING if external else 16384
    capacity_file = os.environ.get("M4_DEEPSEEK_CAPACITY_FILE")
    budget = os.environ.get("M4_DEEPSEEK_DAILY_BUDGET")
    if capacity_file is not None or budget is not None:
        if (not capacity_file or not external or environment != "deploy-m6" or ledger is not None
                or os.environ.get("OPENSCIENCE_M6_CAPACITY_TWENTY") != "1"
                or budget not in (None, "131072", "262144", "524288")):
            raise ValueError("Invalid dedicated DeepSeek capacity trial")
        ledger = ModelLedger(app.state.auth.connection, capacity_file=capacity_file, budget=int(budget or 131072))
    ledger = ledger or ModelLedger(app.state.auth.connection)
    # Admission is globally serialized by PostgreSQL. In the pooled station,
    # keep the waiters off worker threads and out of the auth connection pool.
    # The advisory lock remains authoritative across processes.
    reservation_slot = anyio.CapacityLimiter(1) if capacity_file else None
    socket_path = os.environ.get("M4_MODEL_SOCKET", "/m4provider/model.sock")

    def scope(actor, expected):
        if actor.get("scope") != expected or actor.get("environment") != environment:
            raise HTTPException(403, "Model authorization scope mismatch")

    async def reconcile(owner=None, after="00000000-0000-0000-0000-000000000000"):
        pending = await anyio.to_thread.run_sync(ledger.pending, owner, after)
        if not pending:
            return None
        async with httpx.AsyncClient(
            base_url="http://local-worker",
            transport=transport or httpx.AsyncHTTPTransport(uds=socket_path),
            timeout=3,
            trust_env=False,
        ) as peer:
            response = await peer.post("/receipts", json={"requests": pending})
            response.raise_for_status()
            found = response.json()
            if not isinstance(found, dict):
                raise ValueError("Invalid provider receipt batch")
            for rid in pending:
                if rid in found:
                    receipt = found[rid]
                    if (
                        not isinstance(receipt, dict)
                        or set(receipt) != {"input_tokens", "output_tokens"}
                        or any(
                            type(value) is not int or not 0 <= value <= input_limit for value in receipt.values()
                        )
                    ):
                        raise ValueError("Invalid provider token count")
                    await anyio.to_thread.run_sync(ledger.settle, rid, receipt, None)
        return pending[-1] if len(pending) == 32 else None

    async def reconcile_loop():
        after = None
        while True:
            await asyncio.sleep(15)
            try:
                after = await reconcile(after=after or "00000000-0000-0000-0000-000000000000")
            except (HTTPException, httpx.HTTPError, OperationalError, ValueError):
                # Keep the bounded estimate and retry when the development worker recovers.
                pass

    async def start():
        app.state.model_reconciler = asyncio.create_task(reconcile_loop())

    async def stop():
        task = app.state.model_reconciler
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        if environment == "dev-9001":
            # The private worker can finish its active forward pass after the
            # browser cancels. Reconcile any late usage before the CI audit.
            await reconcile()

    app.add_event_handler("startup", start)
    app.add_event_handler("shutdown", stop)

    @app.get(BASE + "/usage")
    async def usage(actor=Depends(principal)):
        scope(actor, "model.usage")
        with suppress(httpx.HTTPError, ValueError):
            await reconcile(actor["user_id"])
        summary = await anyio.to_thread.run_sync(ledger.summary, actor["user_id"])
        return JSONResponse(jsonable_encoder(summary), headers=PRIVATE)

    async def invoke(request, actor, protocol):
        scope(actor, "model.invoke")
        if actor["turn_expires_ms"] <= time.time_ns() // 1_000_000:
            raise HTTPException(401, "Workspace model turn expired")
        if request.query_params:
            raise HTTPException(422, "Unsupported model query parameters")
        raw = await request.body()
        if len(raw) > 1024 * 1024:
            raise HTTPException(413, "Model request too large")
        try:
            body = json.loads(raw)
        except ValueError:
            raise HTTPException(422, "Invalid model JSON") from None
        work, prediction_scope = prepare_model_request(
            body, protocol, model, current_structure=environment == "dev-9001"
        )
        actor = {**actor, "model": model}
        request_id = actor["request_id"]
        output = Output(protocol, request_id, model)
        client = httpx.AsyncClient(
            base_url="http://local-worker",
            timeout=httpx.Timeout(275, connect=3),
            transport=transport or httpx.AsyncHTTPTransport(uds=socket_path),
            trust_env=False,
        )
        # Qwen counts with its tokenizer. DeepSeek reserves a conservative upper
        # bound until the upstream reports its actual usage.
        try:
            tokenized = await client.post("/tokenize", json=work)
            if tokenized.status_code == 413:
                raise HTTPException(413, "Development model context exceeded")
            tokenized.raise_for_status()
            inputs = tokenized.json()["input_tokens"]
            if type(inputs) is not int or not 0 < inputs <= input_limit:
                raise ValueError("Invalid token count")
            # Bind an unstarted retry to its verified actor, generation, turn, and exact inference input
            # without keeping a copy of the prompt or a publicly guessable hash.
            fields = REQUEST_BINDING
            if external:
                # Stay stable across transport retries. Request UUID and lease expiry
                # can change while the owner, workspace generation, turn and work do not.
                fields = [field for field in fields if field not in ("request_id", "turn_expires_ms")]
            binding = [actor[field] for field in fields]
            message = json.dumps(
                [binding, model, protocol, inputs, work], sort_keys=external,
                separators=(",", ":"), ensure_ascii=False,
            )
            tag = hmac.digest(request_key, message.encode("utf-8"), "sha256")
            await anyio.to_thread.run_sync(ledger.reserve, actor, protocol, inputs, work["max_output"], tag,
                                         limiter=reservation_slot)
        except HTTPException:
            await client.aclose()
            raise
        except (httpx.HTTPError, ValueError, KeyError):
            await client.aclose()
            raise HTTPException(503, "Local model admission unavailable") from None

        # Tokenization and budget admission can both wait. Check the original
        # handoff and generation again before handing new work to the worker.
        try:
            # No prompt or credential crosses the gateway during preparation.
            # Wait here, before the last rights check, never retry /generate.
            if capacity_file and os.environ.get("M4_DEEPSEEK_PREPARE") == "1":
                try:
                    prepared = await client.post("/prepare", json={"request_id": str(request_id)}, timeout=8)
                    if prepared.status_code != 204:
                        raise HTTPException(503, "Model connection preparation failed")
                except httpx.HTTPError:
                    raise HTTPException(503, "Model connection preparation unavailable") from None
            current = await anyio.to_thread.run_sync(principal, request)
            scope(current, "model.invoke")
            if (
                any(current[field] != actor[field] for field in REQUEST_BINDING)
                or await request.is_disconnected()
                or actor["turn_expires_ms"] <= time.time_ns() // 1_000_000
            ):
                raise HTTPException(401, "Workspace model request expired")
        except BaseException:
            with anyio.CancelScope(shield=True):
                try:
                    await anyio.to_thread.run_sync(ledger.release, request_id, "admission_cancelled")
                finally:
                    await client.aclose()
            raise

        try:
            dispatch = {**work, "request_id": str(request_id), "turn_expires_ms": actor["turn_expires_ms"]}
            upstream = await client.send(client.build_request("POST", "/generate", json=dispatch), stream=True)
            upstream.raise_for_status()
        except BaseException as exc:
            status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
            code = 503
            with anyio.CancelScope(shield=True):
                try:
                    if status == 429:
                        code = 429
                        await anyio.to_thread.run_sync(ledger.release, request_id)
                    elif status == 412:
                        code = 401
                        await anyio.to_thread.run_sync(ledger.release, request_id, "turn_expired")
                    elif isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)):
                        await anyio.to_thread.run_sync(ledger.release, request_id, "worker_not_connected")
                    else:
                        # A remote worker may have sent the prompt before the HTTP
                        # response was lost. Preserve the estimate and prevent the
                        # workspace or provider SDK from starting an automatic retry.
                        if external:
                            code = 422
                        await anyio.to_thread.run_sync(ledger.settle, request_id, None, "upstream_unavailable")
                finally:
                    await client.aclose()
            if not isinstance(exc, Exception):
                raise
            if code == 401:
                raise HTTPException(401, "Workspace model turn expired") from None
            if code == 422:
                raise HTTPException(
                    422,
                    "Provider dispatch is unconfirmed; automatic retry is disabled",
                    headers={"x-nexpoly-unconfirmed-model-request": str(request_id)},
                ) from None
            raise HTTPException(code, "Local model worker unavailable") from None

        actual = None
        finish_reason = "stop"
        settled = False

        async def events():
            nonlocal actual, finish_reason, settled
            uncertainty = "missing_usage"
            try:
                deadline = anyio.current_time() + 285
                deferred = bool(work.get("tools"))
                generated = TOOL_PREFIX if work.get("force_function") and not external else ""
                native_call = None
                for packet in output.start(defer_item=deferred):
                    yield packet
                lines = upstream.aiter_lines()
                next_check = 0
                while True:
                    with anyio.fail_after(max(0, deadline - anyio.current_time())):
                        line = await anext(lines, None)
                    if line is None:
                        break
                    item = json.loads(line)
                    if actual is not None or not isinstance(item, dict):
                        raise ValueError("Unexpected worker event")
                    if environment == "dev-9001" and ("usage" in item or time.monotonic() >= next_check):
                        # Recheck before first output, periodically while streaming
                        # and immediately before releasing a completed tool call.
                        current = await anyio.to_thread.run_sync(principal, request)
                        if (any(current[k] != actor[k] for k in REQUEST_BINDING)
                                or actor["turn_expires_ms"] <= time.time_ns() // 1_000_000):
                            raise HTTPException(401, "Workspace model request expired")
                        next_check = time.monotonic() + .5
                    if external and set(item) == {"function"}:
                        if not deferred or native_call is not None or not isinstance(item["function"], dict):
                            raise ValueError("Unexpected provider function")
                        native_call = item["function"]
                        continue
                    if set(item) == {"text"} and isinstance(item["text"], str):
                        if deferred and external:
                            generated += item["text"]
                            continue
                        if deferred:
                            generated += item["text"]
                            prefix = generated.lstrip()
                            if TOOL_OPEN.startswith(prefix) or prefix.startswith((TOOL_OPEN, "{")):
                                continue
                            deferred = False
                            for packet in output.open_item():
                                yield packet
                            yield output.delta(generated)
                        else:
                            yield output.delta(item["text"])
                        continue
                    usage = item.get("usage")
                    if (
                        not isinstance(usage, dict)
                        or set(usage) != {"input_tokens", "output_tokens"}
                        or type(usage["input_tokens"]) is not int
                        or not 0 < usage["input_tokens"] <= inputs
                        or (not external and usage["input_tokens"] != inputs)
                        or type(usage["output_tokens"]) is not int
                        or not 0 <= usage["output_tokens"] <= work["max_output"]
                    ):
                        raise ValueError("Invalid worker receipt")
                    # An actual EOS can be the final allowed token. Older workers omitted this bit.
                    at_cap = usage["output_tokens"] == work["max_output"]
                    finish_reason = "length" if at_cap and item.get("ended_with_eos") is not True else "stop"
                    if external:
                        finish_reason = item.get("finish")
                        if finish_reason not in {"stop", "length", "tool_calls"} or ((native_call is not None) != (finish_reason == "tool_calls")):
                            raise ValueError("Invalid provider completion")
                    if item.get("text_limit") is True:
                        finish_reason = "length"
                    actual = usage
                # Commit the provider receipt before reporting completion to the caller.
                await anyio.to_thread.run_sync(ledger.settle, request_id, actual, uncertainty)
                settled = True
                if deferred:
                    # Never dispatch a truncated, unreceipted or out-of-catalog function.
                    if external:
                        if actual and native_call:
                            output.function = prediction_call(json.dumps(native_call), scope=prediction_scope)
                            if output.function is None:
                                generated = "No prediction was run. The proposed tool inputs did not match your request."
                                finish_reason = "stop"
                    elif actual:
                        output.function = prediction_call(
                            generated, forced=work["force_function"], scope=prediction_scope,
                            current_structure=environment == "dev-9001",
                        )
                        if prediction_scope and output.function is None and prediction_call(generated) is not None:
                            generated = ("No prediction was run. The proposed structure or properties "
                                         "did not match your request.")
                    for packet in output.open_item():
                        yield packet
                    if output.function:
                        finish_reason = "tool_calls"
                    elif generated:
                        yield output.delta(generated)
                for packet in output.finish(actual, finish_reason):
                    yield packet
            except BaseException:
                uncertainty = "stream_interrupted"
                raise
            finally:
                with anyio.CancelScope(shield=True):
                    try:
                        if not settled:
                            await anyio.to_thread.run_sync(ledger.settle, request_id, actual, uncertainty)
                    finally:
                        await upstream.aclose()
                        await client.aclose()

        headers = {**PRIVATE, "X-Model-Request-Id": str(request_id)}
        if body.get("stream") is True:
            return StreamingResponse(events(), media_type="text/event-stream", headers=headers)
        async for _ in events():
            pass
        return JSONResponse(output.result(actual, finish_reason), headers=headers)

    @app.post(BASE + "/v1/chat/completions")
    async def chat(request: Request, actor=Depends(principal)):
        return await invoke(request, actor, "chat.completions")

    @app.post(BASE + "/v1/responses")
    async def responses(request: Request, actor=Depends(principal)):
        return await invoke(request, actor, "responses")
