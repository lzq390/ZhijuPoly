"""Owner accounting and provider failure cases in an isolated, ephemeral PostgreSQL database."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
from pathlib import Path
import time
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request
import httpx
import psycopg
from psycopg.rows import dict_row
import pytest

from app.auth.openscience_m4_model import BASE, ModelLedger, install_model, prepare_model_request, provider_input
from app.auth.openscience_m4_tools import PREDICT, prediction_call


@pytest.fixture(scope="module")
def ledger():
    dsn = os.environ.get("OPENSCIENCE_M4_MODEL_TEST_DSN")
    if not dsn:
        pytest.skip("requires the isolated ephemeral model-accounting test database")
    # Deliberately distinct from the persistent dev-m1 deployment and normal test/prod DBs.
    if psycopg.conninfo.conninfo_to_dict(dsn).get("dbname") != "m4_model_test":
        pytest.fail("Expected a dedicated M4 model test database")
    with psycopg.connect(dsn) as conn:
        if not conn.execute("SELECT 1 FROM pg_roles WHERE rolname='nexpoly_auth'").fetchone():
            conn.execute("CREATE ROLE nexpoly_auth NOLOGIN")
        if not conn.execute("SELECT to_regclass('openscience_m4.model_requests')").fetchone()[0]:
            migration = Path(__file__).resolve().parents[1] / "migrations/openscience-dev/0006_m4_model.sql"
            conn.execute(migration.read_text())
        for column, filename in (
            ("request_tag", "0008_m4_model_retry.sql"),
            ("workspace_generation_fingerprint", "0009_m4_model_generation.sql"),
        ):
            if not conn.execute(
                "SELECT 1 FROM pg_attribute WHERE attrelid='openscience_m4.model_requests'::regclass "
                "AND attname=%s AND NOT attisdropped", (column,),
            ).fetchone():
                migration = Path(__file__).resolve().parents[1] / "migrations/openscience-dev" / filename
                conn.execute(migration.read_text())

    @contextmanager
    def connect():
        with psycopg.connect(dsn, row_factory=dict_row) as conn:
            conn.execute("SET LOCAL ROLE nexpoly_auth")
            yield conn

    return ModelLedger(connect, budget=30)


def actor(owner=None):
    return {
        "user_id": str(owner or uuid4()),
        "session_id": str(uuid4()),
        "workspace_user_id": "test-user-a",
        "workspace_generation_fingerprint": "a" * 64,
        "scope": "model.invoke",
        "environment": "dev-m1",
        "workspace_session": "ses_test",
        "turn_id": "msg_test",
        "turn_expires_ms": time.time_ns() // 1_000_000 + 900000,
        "request_id": str(uuid4()),
    }


def test_atomic_admission_retry_and_owner_budgets(ledger):
    a, b = actor(), actor()
    rows = [{**a, "request_id": str(uuid4())} for _ in range(3)]

    def admit(row):
        try:
            ledger.reserve(row, "chat.completions", 10, 5)
            return 200
        except HTTPException as e:
            return e.status_code

    with ThreadPoolExecutor(max_workers=3) as pool:
        codes = list(pool.map(admit, rows))
    assert sorted(codes) == [200, 200, 429]
    assert admit(b) == 200  # third global slot; A exhausted both its budget and its own stream limit.
    first, second = [r for r, c in zip(rows, codes) if c == 200]
    assert ledger.summary(a["user_id"])["reserved_tokens"] == 30
    ledger.settle(first["request_id"], None, "stream_interrupted")
    ledger.settle(second["request_id"], None, "missing_usage")
    assert ledger.summary(a["user_id"])["estimated_tokens"] == 30
    assert admit({**a, "request_id": str(uuid4())}) == 429  # no active A streams, still at the daily limit.
    receipt = {"input_tokens": 10, "output_tokens": 2}
    for _ in range(2):
        ledger.settle(first["request_id"], receipt, None)
    ledger.settle(first["request_id"], None, "stream_interrupted")
    assert admit(first) == 409
    summary = ledger.summary(a["user_id"])
    assert len(summary["records"]) == 2 and summary["used_tokens"] == 12
    assert summary["estimated_tokens"] == 15 and summary["reserved_tokens"] == 0
    assert b["request_id"] not in {str(r["request_id"]) for r in summary["records"]}
    ledger.release(b["request_id"])


def test_pre_generation_request_keeps_its_usage_and_unknown_generation(ledger):
    historical = actor()
    with ledger.connect() as conn:
        # Match receipts written by the earlier gateway (including during a rollback).
        conn.execute(
            """INSERT INTO openscience_m4.model_requests
                (request_id,environment,owner_id,login_id,workspace_user_id,workspace_session,turn_id,
                 model,protocol,reserved_input,max_output,request_tag)
               VALUES (%s,'dev-m1',%s,%s,'test-user-a','ses_test','msg_test','qwen2.5-7b','responses',8,4,%s)""",
            (historical["request_id"], historical["user_id"], historical["session_id"], b"t" * 32),
        )
    ledger.settle(historical["request_id"], {"input_tokens": 8, "output_tokens": 1}, None)
    usage = ledger.summary(historical["user_id"])
    assert usage["used_tokens"] == 9 and usage["records"][0]["workspace_generation_fingerprint"] is None


def test_model_protocols_missing_usage_and_interrupted_provider(ledger):
    actors = {}
    calls = []

    def principal(request: Request):
        return actors[request.headers["test-id"]]

    class BrokenStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"text":"hello"}\n'
            raise httpx.ReadError("provider stream interrupted")

    def provider(request):
        if request.url.path == "/tokenize":
            return httpx.Response(200, json={"input_tokens": 8})
        prompt = json.loads(request.content)["prompt"]
        calls.append(prompt)
        if "interrupt" in prompt:
            return httpx.Response(200, stream=BrokenStream())
        result = '{"text":"hello"}\n'
        if "omit" not in prompt:
            result += '{"usage":{"input_tokens":8,"output_tokens":2}}\n'
        return httpx.Response(200, text=result)

    app = FastAPI()
    install_model(
        app, principal, request_key=b"dev-test-key", transport=httpx.MockTransport(provider), ledger=ledger
    )

    async def exercise():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            for kind in ("chat/completions", "responses", "omit", "interrupt"):
                ident = actor()
                actors[kind] = ident
                path = "/v1/" + (kind if "/" in kind or kind == "responses" else "chat/completions")
                body = {"model": "qwen2.5-7b", "stream": True, "max_tokens": 4}
                if kind == "responses":
                    body["input"] = "normal response"
                else:
                    body["messages"] = [{"role": "user", "content": kind}]

                async def run():
                    return await client.post(BASE + path, headers={"test-id": kind}, json=body)

                if kind == "interrupt":
                    with pytest.raises((ExceptionGroup, httpx.ReadError)):
                        await run()
                else:
                    response = await run()
                    assert response.status_code == 200 and "hello" in response.text
                    if kind == "responses":
                        assert "event: response.completed" in response.text
                assert (await run()).status_code == 409
                summary = ledger.summary(ident["user_id"])
                assert len(summary["records"]) == 1 and summary["reserved_tokens"] == 0
                if kind in {"interrupt", "omit"}:
                    assert summary["estimated_tokens"] == 12 and summary["used_tokens"] == 0
                    assert summary["records"][0]["reason"] == (
                        "stream_interrupted" if kind == "interrupt" else "missing_usage"
                    )
                else:
                    assert summary["used_tokens"] == 10 and summary["estimated_tokens"] == 0

    asyncio.run(exercise())
    assert len(calls) == 4


def test_model_does_not_accept_user_selected_provider():
    with pytest.raises(HTTPException):
        provider_input(
            {"model": "unrecognized", "messages": [{"role": "user", "content": "x"}]}, "chat.completions"
        )
    work = provider_input({"model": "qwen2.5-7b", "input": "hello", "max_output_tokens": 999}, "responses")
    assert work["max_output"] == 12 and "hello" in work["prompt"]


@pytest.mark.parametrize("responses", [False, True], ids=["chat", "responses"])
@pytest.mark.parametrize("stream", [False, True], ids=["sync", "stream"])
def test_prediction_tool_protocol_and_accounting(ledger, responses, stream):
    name = "capability_gateway_predict_polymer_properties"
    args = {"smiles": "*CCC*", "properties": ["Glass transition temperature"]}
    definition = {
        "name": name,
        "parameters": {
            "type": "object",
            "properties": {
                "smiles": {"type": "string"},
                "properties": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["smiles", "properties"],
        },
    }
    current = actor()
    path = "/v1/responses" if responses else "/v1/chat/completions"
    messages = [{"role": "user", "content": "Predict the glass transition temperature for *CCC*."}]
    body = {
        "model": "qwen2.5-7b",
        "stream": stream,
        "max_output_tokens": 20,
        "input" if responses else "messages": messages,
        "tools": [{"type": "function", **(definition if responses else {"function": definition})}],
    }
    generated = "<tool_call>\n" + json.dumps({"name": name, "arguments": args}) + "\n</tool_call>"
    dispatched = []

    def worker(req):
        if req.url.path == "/tokenize":
            return httpx.Response(200, json={"input_tokens": 5})
        assert req.url.path == "/generate"
        dispatched.append(json.loads(req.content))
        events = [{"text": generated[:7]}, {"text": generated[7:]},
                  {"usage": {"input_tokens": 5, "output_tokens": 8}}]
        return httpx.Response(200, text="".join(json.dumps(e) + "\n" for e in events))

    def principal(request: Request):
        return current

    app = FastAPI()
    install_model(app, principal, request_key=b"isolated-test",
                  transport=httpx.MockTransport(worker), ledger=ledger)

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(BASE + path, json=body)
            assert response.status_code == 200
            if stream:
                events = [json.loads(line[6:]) for line in response.text.splitlines()
                          if line.startswith("data: ") and line != "data: [DONE]"]
            if responses:
                result = next(e["response"] for e in events if e["type"] == "response.completed") if stream else response.json()
                call, = result["output"]
                assert call["type"] == "function_call" and call["call_id"]
            elif stream:
                choices = [choice for event in events for choice in event["choices"]]
                assert [c["finish_reason"] for c in choices if c["finish_reason"]] == ["tool_calls"]
                deltas = [tc for c in choices for tc in c["delta"].get("tool_calls", [])]
                assert {d["index"] for d in deltas} == {0} and any(d.get("id") for d in deltas)
                call = {"name": "".join(d["function"].get("name", "") for d in deltas),
                        "arguments": "".join(d["function"].get("arguments", "") for d in deltas)}
            else:
                choice, = response.json()["choices"]
                assert choice["finish_reason"] == "tool_calls"
                tool, = choice["message"]["tool_calls"]
                assert tool["id"] and tool["type"] == "function"
                call = tool["function"]
            assert call["name"] == name and json.loads(call["arguments"]) == args
            assert (await client.post(BASE + path, json=body)).status_code == 409
    asyncio.run(exercise())
    assert len(dispatched) == 1
    usage = ledger.summary(current["user_id"])
    assert usage["used_tokens"] == 13 and len(usage["records"]) == 1


def test_prediction_offer_follows_current_turn_and_catalog():
    name = "capability_gateway_predict_polymer_properties"
    function = {"name": name, "parameters": {"type": "object"}}
    choice = {"type": "function", "function": {"name": name}}
    user = {"role": "user", "content": "Predict the property."}
    request = {
        "model": "qwen2.5-7b", "messages": [user], "tool_choice": choice,
        "tools": [{"type": "function", "function": function}],
    }
    protocol = "chat.completions"
    assert provider_input(request, protocol)["force_function"]
    with pytest.raises(HTTPException) as error:
        provider_input({**request, "tools": []}, protocol)
    assert error.value.status_code == 422
    history = [user, {"role": "assistant", "content": None, "tool_calls": [
        {"id": "call_one", "type": "function", "function": {"name": name, "arguments": "{}"}},
    ]}, {"role": "tool", "tool_call_id": "call_one", "content": "prediction result"}]
    continuation = provider_input({**request, "messages": history}, protocol)
    assert not continuation["tools"] and not continuation["force_function"]
    assert continuation["messages"][-1]["content"] == "prediction result"
    next_user = provider_input({**request, "messages": [*history, user]}, protocol)
    assert next_user["tools"] and next_user["force_function"]


@pytest.mark.parametrize("protocol", ["chat.completions", "responses"])
def test_auto_prediction_uses_only_user_material_and_requested_properties(protocol):
    definition = {"name": PREDICT, "parameters": {"type": "object"}}
    tools = [{"type": "function", **(definition if protocol == "responses" else {"function": definition})}]
    key = "input" if protocol == "responses" else "messages"

    def prepare(messages, choice="auto"):
        return prepare_model_request({"model": "qwen2.5-7b", "tools": tools, "tool_choice": choice, key: messages}, protocol)

    def user(text):
        return {"role": "user", "content": text}

    def payload(smiles, *properties):
        return json.dumps({"name": PREDICT, "arguments": {"smiles": smiles, "properties": properties}})

    tg, tm = "Glass transition temperature", "Melting temperature"
    prior = user("聚合物的 SMILES 是 [*:1]CC[*:2]。")
    example = {"role": "system", "content": "Example: predict Tg for *OCCO*."}
    for messages in [
        [example, user("Answer with a color name.")],
        [example, user("Predict its glass transition temperature.")],
        [prior, user("What color is the sky?")],
        [prior, user("Predict Tg.")],  # no reference to the earlier material
        [user("Explain the Tg of *CC*.")],
        [user("Explain the prediction value of Tg for *CC*.")],
        [user("Predict O2 permeability.")],
        [user("Predict CO2 permeability Barrer.")],
        [user("不要预测 *CC* 的玻璃化转变温度，解释这个术语。")],
        [user("Please do not predict the Tg of *CC*.")],
        [user("What is the meaning of Tg for *CC*?")],
        [user("Predict Tg for bacon.")],
        [user("The structures are *CC* and *CN*."), user("Estimate Tg for the previous structure.")],
        [user("No input."), {"role": "assistant", "content": "SMILES *OCCO*."},
         {"role": "tool", "content": "SMILES *OCCO*"}, user("Predict Tg of that polymer.")],
    ]:
        work, scope = prepare(messages)
        assert not work.get("tools") and scope is None, messages
        assert "messages" in work and work["max_output"] == 48
        assert all("Example of the wire format" not in row["content"] and "observed property" not in row["content"]
                   for row in work["messages"])

    for messages, material, properties in [
        ([example, user('Use the polymer property prediction tool exactly once for polymer SMILES "*CC*". '
                        'Request only "Glass transition temperature". Report its value.')], "*CC*", [tg]),
        ([user("请预测 [*:1]CC[*:2] 的熔点及玻璃化转变温度。")], "[*:1]CC[*:2]", [tg, tm]),
        ([user("c1ccccc1 Tg?")], "c1ccccc1", [tg]),
        ([user("Predict properties for *CC*.")], "*CC*", [tg, tm]),
        ([user("预测 *CC* 的性质。")], "*CC*", [tg, tm]),
        ([user("对于 *CO*，请预测所有支持的性质。")], "*CO*", [tg, tm]),
        ([user("SMILES: C/C=C\\C. Estimate Tg.")], "C/C=C\\C", [tg]),
        ([prior, user("请估算该聚合物的熔点。")], "[*:1]CC[*:2]", [tm]),
        ([prior, user("Estimate Tg of the previous structure.")], "[*:1]CC[*:2]", [tg]),
    ]:
        work, scope = prepare(messages)
        assert work["tools"] and not work["force_function"], messages
        assert prediction_call(payload(material, *properties), scope=scope)
        assert prediction_call(payload("*OCCO*", *properties), scope=scope) is None
        assert prediction_call(payload(material, *properties, "Density"), scope=scope) is None

    _, scope = prepare([user("SMILES: CO2; predict Tg.")])
    assert json.loads(prediction_call(payload("CO2", "tg"), scope=scope)["arguments"])["properties"] == [tg]

    forced, scope = prepare([user("Please run it.")], "required")
    assert forced["tools"] and forced["force_function"] and scope is None


@pytest.mark.parametrize("protocol", ["chat.completions", "responses"])
def test_model_cannot_dispatch_a_generated_prediction_for_another_structure(ledger, protocol):
    generated = json.dumps({"name": PREDICT, "arguments": {"smiles": "*OCCO*", "properties": ["Melting temperature"]}})
    prompts = []

    def worker(req):
        body = json.loads(req.content)
        if req.url.path == "/tokenize":
            prompts.append(body)
            return httpx.Response(200, json={"input_tokens": 5})
        assert req.url.path == "/generate"
        packets = [{"text": generated}, {"usage": {"input_tokens": 5, "output_tokens": 8}}]
        return httpx.Response(200, text="".join(json.dumps(p) + "\n" for p in packets))

    current = actor()
    app = FastAPI()
    def principal(request: Request):
        return current

    install_model(app, principal, request_key=b"isolated-test", transport=httpx.MockTransport(worker), ledger=ledger)
    definition = {"name": PREDICT, "parameters": {"type": "object"}}
    responses = protocol == "responses"
    body = {"model": "qwen2.5-7b", "max_output_tokens": 20,
            "tools": [{"type": "function", **(definition if responses else {"function": definition})}],
            "input" if responses else "messages": [{"role": "user", "content": "Predict Tg for *CC*."}]}

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(BASE + ("/v1/responses" if responses else "/v1/chat/completions"), json=body)
            assert response.status_code == 200
            data = response.json()
            if responses:
                assert [item["type"] for item in data["output"]] == ["message"]
                answer = data["output"][0]["content"][0]["text"]
            else:
                choice, = data["choices"]
                assert choice["finish_reason"] == "stop" and "tool_calls" not in choice["message"]
                answer = choice["message"]["content"]
            assert "No prediction was run." in answer and PREDICT not in answer and "*OCCO*" not in answer

    asyncio.run(exercise())
    assert len(prompts) == 1 and prompts[0]["tools"]
    usage = ledger.summary(current["user_id"])
    assert usage["used_tokens"] == 13 and len(usage["records"]) == 1


def test_only_complete_typed_predictions_are_executable():
    args = {"smiles": "*CO*", "properties": ["Density"]}
    payload = json.dumps({"name": PREDICT, "arguments": args})
    for text in [payload, "<tool_call>" + payload + "</tool_call>"]:
        call = prediction_call(text)
        assert call["name"] == PREDICT and json.loads(call["arguments"]) == args
    for text in [
        "Here is an example: " + payload,
        "<tool_call>" + payload,
        payload + payload,
        json.dumps({"name": "another_tool", "arguments": args}),
        json.dumps({"name": PREDICT, "arguments": {"smiles": "*CO*"}}),
    ]:
        assert prediction_call(text) is None


def test_missing_model_receipt_cannot_dispatch_a_prediction(ledger):
    current = actor()
    definition = {"name": PREDICT, "parameters": {"type": "object"}}
    arguments = {"smiles": "CO", "properties": ["Melting temperature"]}
    generated = json.dumps({"name": PREDICT, "arguments": arguments})

    def principal(request: Request):
        return current

    def worker(req):
        if req.url.path == "/tokenize":
            return httpx.Response(200, json={"input_tokens": 5})
        assert req.url.path == "/generate"
        return httpx.Response(200, text=json.dumps({"text": generated}) + "\n")

    app = FastAPI()
    install_model(app, principal, request_key=b"isolated-test", transport=httpx.MockTransport(worker), ledger=ledger)

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(BASE + "/v1/chat/completions", json={
                "model": "qwen2.5-7b", "max_tokens": 20,
                "messages": [{"role": "user", "content": "Predict Melting temperature for SMILES CO."}],
                "tools": [{"type": "function", "function": definition}],
            })
            assert response.status_code == 200
            assert "tool_calls" not in response.json()["choices"][0]["message"]

    asyncio.run(exercise())
    usage = ledger.summary(current["user_id"])
    assert usage["used_tokens"] == 0 and usage["estimated_tokens"] == 25


def test_downstream_disconnect_and_late_worker_receipt(ledger):
    current = actor()
    receipts = {}
    delivered = asyncio.Event()

    class SlowStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"text":"first-fragment"}\n'
            await asyncio.Event().wait()

    def provider(request):
        if request.url.path == "/tokenize":
            return httpx.Response(200, json={"input_tokens": 8})
        if request.url.path == "/receipts":
            ids = json.loads(request.content)["requests"]
            return httpx.Response(200, json={i: receipts[i] for i in ids if i in receipts})
        assert json.loads(request.content)["request_id"] == current["request_id"]
        return httpx.Response(200, stream=SlowStream())

    def principal(request: Request):
        return {**current, "scope": "model.usage" if request.method == "GET" else "model.invoke"}

    app = FastAPI()
    install_model(
        app, principal, request_key=b"dev-test-key", transport=httpx.MockTransport(provider), ledger=ledger
    )
    body = json.dumps(
        {"model": "qwen2.5-7b", "input": "hello", "stream": True, "max_output_tokens": 4}
    ).encode()

    async def check():
        body_sent = False

        async def receive():
            nonlocal body_sent
            if not body_sent:
                body_sent = True
                return {"type": "http.request", "body": body}
            await delivered.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if b"first-fragment" in message.get("body", b""):
                delivered.set()

        path = BASE + "/v1/responses"
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "root_path": "",
            "query_string": b"",
            "headers": [(b"content-type", b"application/json")],
            "server": ("local", 80),
            "client": ("127.0.0.1", 1024),
        }
        await asyncio.wait_for(app(scope, receive, send), 3)
        assert delivered.is_set()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local"
        ) as client:
            before = (await client.get(BASE + "/usage")).json()
            assert before["estimated_tokens"] == 12 and before["reserved_tokens"] == 0
            receipts[current["request_id"]] = {"input_tokens": 8, "output_tokens": 1}
            for _ in range(2):
                after = (await client.get(BASE + "/usage")).json()
                assert after["used_tokens"] == 9 and after["estimated_tokens"] == 0
                assert len(after["records"]) == 1 and after["records"][0]["state"] == "actual"

    asyncio.run(check())


def test_concurrent_gateway_streams_reserve_per_owner(ledger):
    a, b = actor(), actor()
    requests = {
        row["request_id"]: row
        for row in [a, b, {**a, "request_id": str(uuid4())}, {**a, "request_id": str(uuid4())}]
    }
    first, other, second, extra = requests
    running = {rid: asyncio.Event() for rid in (first, second)}
    release = asyncio.Event()

    class Stream(httpx.AsyncByteStream):
        def __init__(self, rid):
            self.rid = rid

        async def __aiter__(self):
            yield b'{"text":"running"}\n'
            if self.rid in running:
                running[self.rid].set()
                await release.wait()
            yield b'{"usage":{"input_tokens":10,"output_tokens":1}}\n'

    def provider(request):
        if request.url.path == "/tokenize":
            return httpx.Response(200, json={"input_tokens": 10})
        return httpx.Response(200, stream=Stream(json.loads(request.content)["request_id"]))

    def principal(request: Request):
        return requests[request.headers["test-id"]]

    app = FastAPI()
    install_model(
        app, principal, request_key=b"dev-test-key", transport=httpx.MockTransport(provider), ledger=ledger
    )
    body = {"model": "qwen2.5-7b", "input": "hi", "stream": True, "max_output_tokens": 5}

    async def check():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local"
        ) as client:

            async def call(rid):
                return await client.post(BASE + "/v1/responses", headers={"test-id": rid}, json=body)

            tasks = [asyncio.create_task(call(rid)) for rid in (first, second)]
            try:
                await asyncio.wait_for(asyncio.gather(*(event.wait() for event in running.values())), 5)
                assert ledger.summary(a["user_id"])["reserved_tokens"] == 30
                assert (await call(extra)).status_code == 429
                assert (await call(other)).status_code == 200
                assert (await call(extra)).status_code == 429
            finally:
                release.set()
                done = await asyncio.gather(*tasks)
            assert all(response.status_code == 200 for response in done)
            assert ledger.summary(a["user_id"])["used_tokens"] == 22
            assert ledger.summary(b["user_id"])["used_tokens"] == 11

    asyncio.run(check())


@pytest.mark.parametrize("change", ["logout", "expiry", "generation"])
def test_recheck_after_token_count_refuses_new_model_work(ledger, monkeypatch, change):
    owner = actor()
    called = []
    active = True
    now_ms = owner["turn_expires_ms"] - 100
    generation = owner["workspace_generation_fingerprint"]
    monkeypatch.setattr(time, "time_ns", lambda: now_ms * 1_000_000)

    def principal(request: Request):
        if not active:
            raise HTTPException(401, "Login expired")
        return {**owner, "workspace_generation_fingerprint": generation}

    def provider(req):
        nonlocal active, now_ms, generation
        called.append(req.url.path)
        if req.url.path == "/tokenize":
            if change == "logout":
                active = False
            elif change == "expiry":
                now_ms = owner["turn_expires_ms"]
            else:
                generation = "b" * 64
            return httpx.Response(200, json={"input_tokens": 8})
        return httpx.Response(200, text='{"usage":{"input_tokens":8,"output_tokens":1}}\n')

    app = FastAPI()
    install_model(
        app, principal, request_key=b"dev-test-key", transport=httpx.MockTransport(provider), ledger=ledger
    )

    async def exercise():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local"
        ) as client:
            reply = await client.post(BASE + "/v1/responses", json={"model": "qwen2.5-7b", "input": "hi"})
        assert reply.status_code == 401
        assert called == ["/tokenize"]
        usage = ledger.summary(owner["user_id"])
        assert usage["reserved_tokens"] == usage["estimated_tokens"] == usage["used_tokens"] == 0

    asyncio.run(exercise())


@pytest.mark.parametrize("failure,code,reason", [
    ("busy", 429, "worker_busy"),
    ("connect", 503, "worker_not_connected"),
    ("connect_timeout", 503, "worker_not_connected"),
])
def test_unstarted_worker_retries_only_the_same_request(ledger, failure, code, reason):
    original = actor()
    alternate = {**original, "session_id": str(uuid4())}
    foreign = {**actor(), "request_id": original["request_id"]}
    logins = {
        "original": original, "second": alternate, "foreign": foreign,
        "restarted": {**original, "workspace_generation_fingerprint": "b" * 64},
        "renewed": {**original, "turn_expires_ms": original["turn_expires_ms"] + 1000},
    }
    attempts = []

    def principal(request: Request):
        return logins[request.headers["test-login"]]

    def provider(req):
        if req.url.path == "/tokenize":
            return httpx.Response(200, json={"input_tokens": 8})
        attempts.append(json.loads(req.content)["request_id"])
        if len(attempts) == 1:
            if failure == "connect":
                raise httpx.ConnectError("Unix socket not listening", request=req)
            if failure == "connect_timeout":
                raise httpx.ConnectTimeout("worker connection timed out", request=req)
            return httpx.Response(429)
        assert json.loads(req.content)["turn_expires_ms"] == original["turn_expires_ms"]
        return httpx.Response(200, text='{"usage":{"input_tokens":8,"output_tokens":1}}\n')

    app = FastAPI()
    install_model(
        app, principal, request_key=b"dev-test-key", transport=httpx.MockTransport(provider), ledger=ledger
    )

    async def check():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local"
        ) as client:

            async def call(login="original", prompt="first"):
                return await client.post(
                    BASE + "/v1/responses",
                    headers={"test-login": login},
                    json={"model": "qwen2.5-7b", "input": prompt},
                )

            assert (await call()).status_code == code
            held = ledger.summary(original["user_id"])
            assert held["reserved_tokens"] == held["used_tokens"] == held["estimated_tokens"] == 0
            assert held["records"][0]["state"] == "released" and held["records"][0]["reason"] == reason
            for login in ("second", "foreign", "restarted", "renewed"):
                assert (await call(login)).status_code == 409
            assert (await call(prompt="other")).status_code == 409
            assert (await call()).status_code == 200
            assert (await call()).status_code == 409
            assert attempts == [original["request_id"]] * 2
            usage = ledger.summary(original["user_id"])
            assert usage["used_tokens"] == 9 and len(usage["records"]) == 1
            assert usage["records"][0]["workspace_generation_fingerprint"] == original["workspace_generation_fingerprint"]

    asyncio.run(check())


@pytest.mark.parametrize("failure,code,state", [
    ("read_error", 503, "estimated"), ("expired_in_worker", 401, "released"),
])
def test_provider_refusal_or_unknown_delivery(ledger, failure, code, state):
    owner = actor()
    attempts = []

    def principal(request: Request):
        return owner

    def provider(req):
        if req.url.path == "/tokenize":
            return httpx.Response(200, json={"input_tokens": 8})
        attempts.append(req.url.path)
        assert json.loads(req.content)["turn_expires_ms"] == owner["turn_expires_ms"]
        if failure == "read_error":
            raise httpx.ReadError("connection lost after request was sent", request=req)
        return httpx.Response(412)

    app = FastAPI()
    install_model(app, principal, request_key=b"test", ledger=ledger, transport=httpx.MockTransport(provider))

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client:
            body = {"model": "qwen2.5-7b", "input": "hi", "max_tokens": 4}
            for expected in (code, 409):
                assert (await client.post(BASE + "/v1/responses", json=body)).status_code == expected
        assert attempts == ["/generate"]
        usage = ledger.summary(owner["user_id"])
        assert usage["reserved_tokens"] == usage["used_tokens"] == 0
        assert usage["records"][0]["state"] == state
        assert usage["estimated_tokens"] == (12 if state == "estimated" else 0)

    asyncio.run(check())
