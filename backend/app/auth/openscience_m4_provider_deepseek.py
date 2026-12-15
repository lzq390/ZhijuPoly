"""Fixed DeepSeek Chat upstream for the development M4 socket. Keeps provider receipts, never prompts."""

import asyncio
from contextlib import closing
import hashlib
import json
import logging
import os
from pathlib import Path
import sqlite3
import time
from uuid import UUID

from fastapi import FastAPI, HTTPException, Response
from fastapi.responses import StreamingResponse
import httpx
from pydantic import BaseModel, ConfigDict, Field

from app.auth.openscience_m4_provider import DEEPSEEK_INPUT_CEILING, DEEPSEEK_MAX_OUTPUT, DEEPSEEK_MODEL, ReceiptQuery
from app.auth.openscience_m4_tools import PREDICT

ORIGIN = "http://183.162.245.47:11888/v1/"
SOCKET = "/m4egress/upstream.sock"
LOG = logging.getLogger("uvicorn.error")


def fingerprint(value):
    return hashlib.sha256(value.encode()).hexdigest()[:16]


class StreamTiming:
    """Bounded, content-free observations on the original worker clock."""

    def __init__(self, elapsed):
        self.elapsed = elapsed
        self.ms = {}
        self.counts = dict(raw_chunks=0, raw_bytes=0, lines=0, content=0, tool=0, reasoning=0)
        self.timer = None

    def peak(self, name, start, end):
        if end - start > self.ms.get(name + "_max", -1):
            self.ms[name + "_max"] = end - start
            self.ms[name + "_end"] = end

    def sample(self, name, at):
        self.counts["raw_chunks" if name == "raw" else name] += 1
        self.ms.setdefault(name + "_first", at)
        last = self.ms.get(name + "_last")
        if last is not None:
            self.peak(name + "_gap", last, at)
        self.ms[name + "_last"] = at

    def watch(self):
        # Reschedule from the actual wakeup so a single delay isn't counted again.
        now = self.elapsed()
        if self.timer is not None:
            self.peak("loop_lag", self.due, now)
        self.due = now + 100
        self.timer = asyncio.get_running_loop().call_later(0.1, self.watch)

    def stop(self):
        if self.timer is not None:
            self.timer.cancel()
            now = self.elapsed()
            if now >= self.due:
                self.peak("loop_lag", self.due, now)
            self.timer = None


class TimedBody(httpx.AsyncByteStream):
    """Observe HTTP body chunks before HTTPX content/SSE decoding, without read-ahead."""

    def __init__(self, stream, timing):
        self.stream = stream
        self.timing = timing

    async def __aiter__(self):
        t = self.timing
        waiting = t.elapsed()
        async for chunk in self.stream:
            at = t.elapsed()
            t.peak("raw_wait", waiting, at)
            t.sample("raw", at)
            t.counts["raw_bytes"] += len(chunk)
            yield chunk
            waiting = t.elapsed()

    async def aclose(self):
        await self.stream.aclose()


def error_kind(exc):
    if isinstance(exc, HTTPException):
        return "rate_limit" if exc.status_code == 429 else "rejected"
    if isinstance(exc, (asyncio.CancelledError, GeneratorExit)):
        return "cancelled"
    if isinstance(exc, httpx.TimeoutException):
        return "timeout"
    if isinstance(exc, httpx.ConnectError):
        return "connect"
    if isinstance(exc, httpx.HTTPError):
        return "transport"
    if isinstance(exc, sqlite3.Error):
        return "receipt_write"
    return "invalid_stream"


class ExternalPrompt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    messages: list[dict] = Field(min_length=1)
    tools: list[dict]
    force_function: bool
    max_output: int = Field(ge=1, le=DEEPSEEK_MAX_OUTPUT, strict=True)


class ExternalGenerate(ExternalPrompt):
    request_id: UUID
    turn_expires_ms: int = Field(gt=0, le=2**53 - 1, strict=True)


class PrepareConnection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: UUID


def payload_and_reservation(body):
    payload = {"model": DEEPSEEK_MODEL, "messages": body.messages, "max_tokens": body.max_output,
               "stream": True, "stream_options": {"include_usage": True}}
    if body.tools:
        if len(body.tools) != 1 or body.tools[0].get("function", {}).get("name") != PREDICT:
            raise HTTPException(422, "Unknown upstream tool")
        payload["tools"] = body.tools
        if body.force_function:
            payload["tool_choice"] = {"type": "function", "function": {"name": PREDICT}}
    # Byte-level BPE cannot exceed one token per input byte. Include per-message
    # template overhead and a base margin; settle only from the upstream receipt.
    bound = len(json.dumps(payload, ensure_ascii=False).encode()) + 32 * len(body.messages) + 1024
    if bound > DEEPSEEK_INPUT_CEILING:
        raise HTTPException(413, "External model input exceeds its development reservation ceiling")
    return payload, bound


def create_app(*, transport=None):
    timed = os.environ.get("M4_DEEPSEEK_TIMING") == "1"
    prepare = os.environ.get("M4_DEEPSEEK_PREPARE") == "1"
    key = Path(os.environ["M4_DEEPSEEK_KEY_FILE"]).read_text().strip()
    if not key or any(not 33 <= ord(ch) <= 126 for ch in key):
        raise ValueError("Invalid DeepSeek worker credential")
    database = os.environ.get("M4_MODEL_RECEIPTS", "/m4receipts/receipts.sqlite")
    # A dedicated worker may use a retained receipt directory containing Qwen rows.
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS receipts(request_id TEXT PRIMARY KEY, input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL)")
        columns = {row[1] for row in db.execute("PRAGMA table_info(receipts)")}
        if columns != {"request_id", "input_tokens", "output_tokens"}:
            raise ValueError("Unexpected worker receipt schema; rollback requires the original three columns")
        # The pinned previous worker uses INSERT INTO receipts VALUES (?,?,?).
        # Its table and historical rows must remain usable after switching back.
        db.execute("""CREATE TABLE IF NOT EXISTS deepseek_provider_receipts(
            request_id TEXT PRIMARY KEY REFERENCES receipts(request_id),
            upstream_request_id TEXT NOT NULL UNIQUE, model TEXT NOT NULL)""")
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    def connection():
        return httpx.AsyncClient(
            base_url=ORIGIN, transport=transport or httpx.AsyncHTTPTransport(uds=SOCKET, retries=0),
            timeout=httpx.Timeout(265, connect=5), trust_env=False, follow_redirects=False,
        )

    # One short-lived connection per admission. No shared cookies or credentials.
    pending = {}

    def expire(rid):
        item = pending.pop(rid, None)
        if item:
            asyncio.create_task(item[0].aclose())

    if prepare:
        @app.post("/prepare")
        async def prepare_connection(body: PrepareConnection):
            rid = body.request_id
            if rid in pending or len(pending) >= 64:
                raise HTTPException(503, "Busy preparing a connection")
            for attempt in (1, 2):
                started = time.monotonic_ns()
                client = connection()
                keep = False
                status = error = None
                try:
                    # The pinned gateway returns 405 to HEAD /models and keeps
                    # HTTP/1.1 open. This tests the far side of CONNECT without
                    # an API key, inference body or chargeable operation.
                    async with asyncio.timeout(2.5):
                        response = await client.head("models")
                    status = response.status_code
                    if status not in (200, 401, 403, 405) or response.headers.get("connection", "").lower() == "close":
                        raise HTTPException(503, "Gateway unavailable before submission")
                    if rid in pending or len(pending) >= 64:
                        raise HTTPException(503, "Admission no longer available")
                    client.cookies.clear()
                    timer = asyncio.get_running_loop().call_later(4, expire, rid)
                    pending[rid] = (client, timer)
                    keep = True
                    return Response(status_code=204)
                except (TimeoutError, httpx.TransportError) as exc:
                    error = type(exc).__name__
                finally:
                    if not keep:
                        await client.aclose()
                    if timed:
                        LOG.info("%s", json.dumps(dict(event="deepseek_prepare", request=fingerprint(str(rid)),
                            attempt=attempt, status=status, error=error, ready=keep,
                            elapsed_ms=(time.monotonic_ns()-started)//1_000_000), separators=(",", ":")))
            raise HTTPException(503, "No gateway connection before submission")

    @app.post("/receipts")
    def receipts(query: ReceiptQuery):
        ids = [str(rid) for rid in query.requests]
        with closing(sqlite3.connect(database)) as db:
            rows = db.execute("SELECT request_id,input_tokens,output_tokens FROM receipts WHERE request_id IN (" +
                              ",".join("?" for _ in ids) + ")", ids)
            return {rid: {"input_tokens": i, "output_tokens": o} for rid, i, o in rows}

    @app.post("/tokenize")
    def reserve_input(body: ExternalPrompt):
        return {"input_tokens": payload_and_reservation(body)[1]}

    @app.post("/generate")
    async def generate(body: ExternalGenerate):
        payload, ceiling = payload_and_reservation(body)
        if body.turn_expires_ms <= time.time_ns() // 1_000_000:
            raise HTTPException(412, "Model turn expired before worker admission")
        if prepare:
            item = pending.pop(body.request_id, None)
            if item is None:
                raise HTTPException(412, "Connection preparation expired")
            client, timer = item
            timer.cancel()
        else:
            client = connection()
        started = time.monotonic_ns()
        request = fingerprint(str(body.request_id))
        status = first_text_ms = rid = finish = None
        done = receipt = False

        def elapsed():
            return (time.monotonic_ns() - started) // 1_000_000

        def record(event, **fields):
            if timed:
                LOG.info("%s", json.dumps({
                    "event": "deepseek_upstream_" + event, "request": request,
                    "at_ms": time.time_ns() // 1_000_000, "elapsed_ms": elapsed(), **fields,
                }, separators=(",", ":")))

        phases = {}
        timing = StreamTiming(elapsed) if timed else None

        async def trace(phase, _info):
            if phase in {"connection.connect_unix_socket.started", "http11.send_request_headers.started",
                         "http11.send_request_body.complete", "http11.receive_response_headers.complete"}:
                phases[phase] = elapsed()

        def end(error):
            if timing:
                timing.stop()
            record("end", status=status, first_text_ms=first_text_ms,
                   finish=finish if finish in ("stop", "length", "tool_calls") else None,
                   done=done, receipt=receipt, error=error,
                   **({"phases_ms": phases} if prepare else {}),
                   **({"stream_ms": timing.ms, "stream_counts": timing.counts} if timing else {}),
                   upstream_fingerprint=fingerprint(rid) if rid is not None else None)

        record("start")
        try:
            post = client.build_request("POST", "chat/completions", json=payload,
                                        headers={"Authorization": "Bearer " + key})
            if prepare and timed:
                post.extensions["trace"] = trace
            upstream = await client.send(post, stream=True)
            status = upstream.status_code
            if upstream.status_code != 200:
                await upstream.aclose()
                if upstream.status_code == 429:
                    raise HTTPException(429, "DeepSeek upstream rate limit reached")
                raise HTTPException(502, "DeepSeek upstream rejected inference")
        except BaseException as exc:
            if prepare:
                phases["failed"] = elapsed()
            end(error_kind(exc))
            await client.aclose()
            if isinstance(exc, httpx.ConnectError):
                raise HTTPException(503, "DeepSeek upstream unavailable") from None
            raise

        async def events():
            nonlocal first_text_ms, rid, finish, done, receipt
            usage = None
            error = None
            tool = {"name": "", "arguments": ""}
            size = 0
            try:
                if timing:
                    timing.watch()
                    upstream.stream = TimedBody(upstream.stream, timing)
                async for line in upstream.aiter_lines():
                    if timing:
                        at = elapsed()
                        timing.counts["lines"] += 1
                    size += len(line)
                    if size > 2 * 1024 * 1024:
                        raise ValueError("Oversize provider stream")
                    if not line.startswith("data:"):
                        continue
                    value = line[5:].strip()
                    if value == "[DONE]":
                        done = True
                        if timing:
                            timing.ms["done"] = at
                        break
                    packet = json.loads(value)
                    upstream_id = packet.get("id")
                    if (packet.get("model") != DEEPSEEK_MODEL or not isinstance(upstream_id, str)
                            or not 0 < len(upstream_id) <= 256 or (rid is not None and rid != upstream_id)):
                        raise ValueError("Unexpected model or upstream request ID")
                    rid = upstream_id
                    if packet.get("usage") is not None:
                        if usage is not None:
                            raise ValueError("Duplicate upstream receipt")
                        original = packet["usage"]
                        inputs, outputs = original["prompt_tokens"], original["completion_tokens"]
                        if type(inputs) is not int or type(outputs) is not int or not (0 < inputs <= ceiling and 0 <= outputs <= body.max_output):
                            raise ValueError("Invalid upstream receipt")
                        if original.get("total_tokens") is not None and (
                            type(original["total_tokens"]) is not int or original["total_tokens"] != inputs + outputs
                        ):
                            raise ValueError("Inconsistent upstream receipt total")
                        usage = {"input_tokens": inputs, "output_tokens": outputs}
                        if timing:
                            timing.ms["usage"] = at
                    choices = packet["choices"]
                    if not isinstance(choices, list) or len(choices) > 1:
                        raise ValueError("Unexpected completion choices")
                    for choice in choices:
                        # DeepSeek puts a final empty choice on its usage-only packet.
                        if choice.get("index") != 0:
                            raise ValueError("Unexpected completion index")
                        delta = choice.get("delta") or {}
                        if finish is not None:
                            if packet.get("usage") is None or choice.get("finish_reason") is not None or delta:
                                raise ValueError("Unexpected completion continuation")
                            continue
                        if timing and (delta.get("reasoning_content") or delta.get("reasoning")):
                            timing.sample("reasoning", at)
                        if delta.get("content"):
                            if not isinstance(delta["content"], str):
                                raise ValueError("Invalid text delta")
                            if first_text_ms is None and delta["content"].strip():
                                first_text_ms = elapsed()
                                record("first_text", first_text_ms=first_text_ms, status=status)
                            if timing:
                                timing.sample("content", at)
                                sent = elapsed()
                            try:
                                yield json.dumps({"text": delta["content"]}) + "\n"
                            finally:
                                if timing:
                                    timing.peak("yield_wait", sent, elapsed())
                        for chunk in delta.get("tool_calls") or []:
                            if chunk.get("index") != 0 or not body.tools:
                                raise ValueError("Unexpected tool call")
                            func = chunk["function"]
                            if timing:
                                timing.sample("tool", at)
                            for field in tool:
                                tool[field] += func.get(field) or ""
                        if choice.get("finish_reason") is not None:
                            finish = choice["finish_reason"]
                            if timing:
                                timing.ms["finish"] = at
                if not done or usage is None or rid is None or finish not in {"stop", "length", "tool_calls"}:
                    raise ValueError("Incomplete upstream receipt")
                # Keep the audited provider usage even when tool arguments are invalid.
                if timing:
                    timing.ms["receipt_start"] = elapsed()
                with closing(sqlite3.connect(database)) as db, db:
                    db.execute("INSERT INTO receipts(request_id,input_tokens,output_tokens) VALUES (?,?,?)",
                               (str(body.request_id), usage["input_tokens"], usage["output_tokens"]))
                    db.execute("INSERT INTO deepseek_provider_receipts(request_id,upstream_request_id,model) VALUES (?,?,?)",
                               (str(body.request_id), rid, DEEPSEEK_MODEL))
                receipt = True
                if timing:
                    timing.ms["receipt_done"] = elapsed()
                if finish == "tool_calls":
                    try:
                        args = json.loads(tool["arguments"])
                    except ValueError:
                        args = None
                    if timing:
                        sent = elapsed()
                    try:
                        yield json.dumps({"function": {"name": tool["name"], "arguments": args}}) + "\n"
                    finally:
                        if timing:
                            timing.peak("yield_wait", sent, elapsed())
                if timing:
                    sent = elapsed()
                try:
                    yield json.dumps({"usage": usage, "finish": finish}) + "\n"
                finally:
                    if timing:
                        timing.peak("yield_wait", sent, elapsed())
            except BaseException as exc:
                error = error_kind(exc)
                raise
            finally:
                end(error)
                await upstream.aclose()
                await client.aclose()
        return StreamingResponse(events(), media_type="application/x-ndjson")

    return app
