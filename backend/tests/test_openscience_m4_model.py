"""Owner accounting and provider failure cases in an isolated, ephemeral PostgreSQL database."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import time
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request
import httpx
import psycopg
from psycopg.rows import dict_row
import pytest

from app.auth.openscience_m4_model import BASE, ModelLedger, deepseek_streams, install_model, prepare_model_request, provider_input
from app.auth.openscience_m4_instruct_release import INSTRUCT_MAX_OUTPUT, INSTRUCT_MAX_TOOL_OUTPUT, INSTRUCT_MODEL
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

        if not conn.execute(
            "SELECT 1 FROM pg_constraint WHERE conrelid='openscience_m4.model_requests'::regclass "
            "AND conname='model_requests_usage_check'"
        ).fetchone():
            migration = Path(__file__).resolve().parents[1] / "migrations/openscience-dev/0012_m4_external_input.sql"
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


def test_private_capacity_source_rejects_invalid_values_and_symlinks(tmp_path):
    path = tmp_path / "streams"
    path.write_text("3")
    path.chmod(0o600)
    link = tmp_path / "link"
    link.symlink_to(path)
    with pytest.raises(HTTPException) as exc:
        deepseek_streams(link)
    assert exc.value.status_code == 503
    path.chmod(0o644)
    with pytest.raises(HTTPException):
        deepseek_streams(path)
    path.chmod(0o600)
    for value in ("", "3\n\n", "4", "31", "20 "):
        path.write_text(value)
        with pytest.raises(HTTPException):
            deepseek_streams(path)


def test_deepseek_dynamic_capacity_enforced_at_ledger_for_each_tier(ledger, tmp_path):
    from app.auth.openscience_m4_provider import DEEPSEEK_MODEL
    path = tmp_path / "streams"
    path.write_text("3")
    path.chmod(0o600)
    trial = ModelLedger(ledger.connect, capacity_file=path)

    def reserve(row):
        trial.reserve({**row, "model": DEEPSEEK_MODEL}, "chat.completions", 30, 20, os.urandom(32))

    for count in (3, 5, 10, 20, 30):
        updated = tmp_path / "next"
        updated.write_text(f"{count}\n")
        updated.chmod(0o600)
        updated.replace(path)
        owners = [uuid4() for _ in range(20)]
        rows = [actor(owners[i % 20]) for i in range(count)]
        for row in rows:
            reserve(row)
        assert trial.global_streams == count
        with pytest.raises(HTTPException) as exc:
            reserve(actor(owners[-1]))
        assert exc.value.status_code == 429
        for row in rows:
            trial.settle(row["request_id"], {"input_tokens": 12, "output_tokens": 7}, None)
        assert trial.summary(owners[0])["used_tokens"] == (38 if count > 20 else 19)


def test_deepseek_capacity_change_applies_while_streams_are_reserved(ledger, tmp_path):
    from app.auth.openscience_m4_provider import DEEPSEEK_MODEL
    path = tmp_path / "streams"
    path.write_text("3")
    path.chmod(0o600)
    trial = ModelLedger(ledger.connect, capacity_file=path)

    def reserve(row):
        trial.reserve({**row, "model": DEEPSEEK_MODEL}, "chat.completions", 30, 20, os.urandom(32))
        return row

    def refused():
        with pytest.raises(HTTPException) as exc:
            reserve(actor())
        return exc.value.status_code

    def settle(row):
        trial.settle(row["request_id"], {"input_tokens": 12, "output_tokens": 7}, None)

    first = [reserve(actor()) for _ in range(3)]
    assert refused() == 429
    # A higher tier admits new streams at once, without waiting for a drain.
    path.write_text("5")
    later = [reserve(actor()) for _ in range(2)]
    assert trial.global_streams == 5
    assert refused() == 429
    # A lower tier never interrupts admitted streams. It admits a new one only
    # once fewer than the new limit are reserved.
    path.write_text("3")
    settle(first[0])
    settle(first[1])
    assert refused() == 429
    assert trial.global_streams == 3
    settle(first[2])
    settle(reserve(actor()))
    # An unreadable tier refuses new admissions but never blocks settlement.
    path.write_text("4")
    with pytest.raises(HTTPException) as exc:
        reserve(actor())
    assert exc.value.status_code == 503
    settle(later[0])
    path.write_text("3")
    settle(reserve(actor()))
    settle(later[1])


def test_deepseek_trial_budget_requires_twenty(ledger, monkeypatch, tmp_path):
    from app.auth.openscience_m4_provider import DEEPSEEK_MODEL

    path = tmp_path / "streams"
    path.write_text("3")
    path.chmod(0o600)
    monkeypatch.setenv("M4_DEEPSEEK_CAPACITY_FILE", str(path))
    monkeypatch.setenv("M4_DEEPSEEK_DAILY_BUDGET", "262144")
    monkeypatch.setenv("M4_EXTERNAL_MODEL", DEEPSEEK_MODEL)
    monkeypatch.delenv("OPENSCIENCE_M6_CAPACITY_TWENTY", raising=False)
    current = {**actor(), "environment": "deploy-m6", "scope": "model.usage"}

    def principal(request: Request):
        return current

    app = FastAPI()
    app.state.auth = SimpleNamespace(connection=ledger.connect)
    with pytest.raises(ValueError, match="capacity trial"):
        install_model(app, principal, request_key=b"test", environment="deploy-m6")
    monkeypatch.setenv("OPENSCIENCE_M6_CAPACITY_TWENTY", "1")
    install_model(app, principal, request_key=b"test", environment="deploy-m6")

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            usage = (await client.get(BASE + "/usage")).json()
            assert usage["budget_tokens"] == 262144

    asyncio.run(exercise())


def test_deepseek_trial_rechecks_after_a_429(ledger, monkeypatch, tmp_path):
    from app.auth.openscience_m4_provider import DEEPSEEK_MODEL

    path = tmp_path / "streams"
    path.write_text("3")
    path.chmod(0o600)
    monkeypatch.setenv("M4_EXTERNAL_MODEL", DEEPSEEK_MODEL)
    current = actor()
    checks, attempts = [], []

    def principal(request: Request):
        checks.append(current["scope"])
        return current

    def worker(req):
        if req.url.path == "/tokenize":
            return httpx.Response(200, json={"input_tokens": 500})
        if req.url.path == "/receipts":
            return httpx.Response(200, json={})
        attempts.append(json.loads(req.content)["request_id"])
        if len(attempts) == 1:
            return httpx.Response(429)
        return httpx.Response(200, text='{"text":"OK"}\n{"usage":{"input_tokens":12,"output_tokens":2},"finish":"stop"}\n')

    app = FastAPI()
    trial = ModelLedger(ledger.connect, capacity_file=path)
    install_model(app, principal, request_key=b"test", ledger=trial, transport=httpx.MockTransport(worker))

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            body = {"model": DEEPSEEK_MODEL, "input": "Question?"}
            for code in (429, 200):
                assert (await client.post(BASE + "/v1/responses", json=body)).status_code == code
            assert attempts == [current["request_id"]] * 2
            assert checks == ["model.invoke"] * 4
            current["scope"] = "model.usage"
            usage = (await client.get(BASE + "/usage")).json()
            assert usage["budget_tokens"] == 131072 and usage["used_tokens"] == 14
            assert usage["reserved_tokens"] == usage["estimated_tokens"] == 0
            assert len(usage["records"]) == 1

    asyncio.run(exercise())


def test_ledger_names_each_limit_and_marks_only_shared_capacity(ledger, tmp_path):
    from app.auth.openscience_m4_model import GLOBAL_CAPACITY_HEADER
    from app.auth.openscience_m4_provider import DEEPSEEK_MODEL
    path = tmp_path / "streams"
    path.write_text("3")
    path.chmod(0o600)
    trial = ModelLedger(ledger.connect, budget=1000, capacity_file=path)

    def reserve(row, tokens=30):
        trial.reserve({**row, "model": DEEPSEEK_MODEL}, "chat.completions", tokens, 20, os.urandom(32))
        return row

    def refusal(row, tokens=30):
        with pytest.raises(HTTPException) as exc:
            reserve(row, tokens)
        return exc.value.status_code, exc.value.detail, (exc.value.headers or {}).get(GLOBAL_CAPACITY_HEADER)

    owner = uuid4()
    rows = [reserve(actor(owner)) for _ in range(2)]
    assert refusal(actor(owner)) == (429, "Owner concurrent stream limit reached", None)
    assert refusal(actor(), tokens=1000) == (429, "Model token budget reached", None)
    rows.append(reserve(actor()))
    assert refusal(actor()) == (429, "Global concurrent stream limit reached", "global")
    # An owner at its own limit is never told to queue again, even when all streams are busy.
    assert refusal(actor(owner))[2] is None
    for row in rows:
        trial.settle(row["request_id"], {"input_tokens": 12, "output_tokens": 7}, None)


def test_global_capacity_refusal_reserves_and_sends_nothing_until_the_same_request_fits(ledger, monkeypatch, tmp_path):
    from app.auth.openscience_m4_model import GLOBAL_CAPACITY_HEADER
    from app.auth.openscience_m4_provider import DEEPSEEK_MODEL

    path = tmp_path / "streams"
    path.write_text("3")
    path.chmod(0o600)
    monkeypatch.setenv("M4_EXTERNAL_MODEL", DEEPSEEK_MODEL)
    current = actor()
    attempts = []

    def principal(request: Request):
        return current

    def worker(req):
        if req.url.path == "/tokenize":
            return httpx.Response(200, json={"input_tokens": 500})
        if req.url.path == "/receipts":
            return httpx.Response(200, json={})
        attempts.append(json.loads(req.content)["request_id"])
        return httpx.Response(200, text='{"text":"OK"}\n{"usage":{"input_tokens":12,"output_tokens":2},"finish":"stop"}\n')

    app = FastAPI()
    trial = ModelLedger(ledger.connect, capacity_file=path)
    install_model(app, principal, request_key=b"test", ledger=trial, transport=httpx.MockTransport(worker))
    busy = [actor() for _ in range(3)]
    for row in busy:
        trial.reserve({**row, "model": DEEPSEEK_MODEL}, "chat.completions", 30, 20, os.urandom(32))

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            body = {"model": DEEPSEEK_MODEL, "input": "Question?"}
            refused = await client.post(BASE + "/v1/responses", json=body)
            assert refused.status_code == 429
            assert refused.headers[GLOBAL_CAPACITY_HEADER] == "global"
            assert attempts == []
            with ledger.connect() as conn:
                assert not conn.execute(
                    "SELECT 1 FROM openscience_m4.model_requests WHERE request_id=%s", (current["request_id"],)
                ).fetchone()
            trial.settle(busy[0]["request_id"], {"input_tokens": 12, "output_tokens": 7}, None)
            accepted = await client.post(BASE + "/v1/responses", json=body)
            assert accepted.status_code == 200
            assert GLOBAL_CAPACITY_HEADER not in accepted.headers
            assert attempts == [current["request_id"]]
            current["scope"] = "model.usage"
            usage = (await client.get(BASE + "/usage")).json()
            assert usage["used_tokens"] == 14 and len(usage["records"]) == 1

    asyncio.run(exercise())
    for row in busy[1:]:
        trial.settle(row["request_id"], {"input_tokens": 12, "output_tokens": 7}, None)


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


@pytest.mark.parametrize("protocol", ["chat/completions", "responses"])
@pytest.mark.parametrize("ended_with_eos", [False, True])
@pytest.mark.parametrize("model", ["qwen2.5-7b", INSTRUCT_MODEL])
def test_full_output_budget_reports_the_observed_last_token(ledger, monkeypatch, protocol, ended_with_eos, model):
    monkeypatch.setenv("M4_LOCAL_MODEL", model)
    ident = actor()

    def principal(request: Request):
        return ident

    def worker(request):
        if request.url.path == "/tokenize":
            return httpx.Response(200, json={"input_tokens": 8})
        receipt = {"usage": {"input_tokens": 8, "output_tokens": 4}, "ended_with_eos": ended_with_eos}
        return httpx.Response(200, text='{"text":"Hello"}\n' + json.dumps(receipt) + "\n")

    app = FastAPI()
    install_model(app, principal, request_key=b"terminal-test", transport=httpx.MockTransport(worker), ledger=ledger)

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            body = {"model": model, "max_output_tokens": 4}
            if protocol == "responses":
                body["input"] = "Hello"
            else:
                body["messages"] = [{"role": "user", "content": "Hello"}]
            response = await client.post(BASE + "/v1/" + protocol, json=body)
            assert response.status_code == 200
            if protocol == "responses":
                assert response.json()["status"] == ("completed" if ended_with_eos else "incomplete")
            else:
                assert response.json()["choices"][0]["finish_reason"] == ("stop" if ended_with_eos else "length")
            usage = ledger.summary(ident["user_id"])
            assert usage["used_tokens"] == 12 and usage["records"][0]["model"] == model

    asyncio.run(check())


def test_model_does_not_accept_user_selected_provider():
    with pytest.raises(HTTPException):
        provider_input(
            {"model": "unrecognized", "messages": [{"role": "user", "content": "x"}]}, "chat.completions"
        )
    work = provider_input({"model": "qwen2.5-7b", "input": "hello", "max_output_tokens": 999}, "responses")
    assert work["max_output"] == 12 and "hello" in work["prompt"]


@pytest.mark.parametrize("protocol,key", [("responses", "input"), ("chat.completions", "messages")])
def test_local_instruct_uses_its_chat_template_and_reserves_the_requested_output(protocol, key):
    body = {"model": INSTRUCT_MODEL, key: [{"role": "user", "content": "Explain entropy briefly."}]}
    for requested, expected in [(11, 11), (999, INSTRUCT_MAX_OUTPUT)]:
        work, scope = prepare_model_request({**body, "max_tokens": requested}, protocol, INSTRUCT_MODEL)
        assert work == {"messages": body[key], "tools": [], "force_function": False, "max_output": expected}
        assert scope is None
    signature = {"name": PREDICT, "parameters": {"type": "object"}}
    choice = {"name": PREDICT}
    if protocol == "chat.completions":
        signature, choice = {"function": signature}, {"function": choice}
    work, _ = prepare_model_request({
        **body, "tools": [{"type": "function", **signature}], "tool_choice": {"type": "function", **choice},
    }, protocol, INSTRUCT_MODEL)
    assert work["force_function"] and work["max_output"] == INSTRUCT_MAX_TOOL_OUTPUT
    with pytest.raises(HTTPException, match="Unknown development model"):
        prepare_model_request(body, protocol)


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


@pytest.mark.parametrize("status", [200, 429, 502])
def test_external_timing_has_no_prompt_key_or_raw_identifiers(monkeypatch, tmp_path, caplog, status):
    from app.auth.openscience_m4_provider import DEEPSEEK_MODEL
    from app.auth.openscience_m4_provider_deepseek import create_app

    key = tmp_path / "credential"
    key.write_text("private-test-credential")
    monkeypatch.setenv("M4_DEEPSEEK_KEY_FILE", str(key))
    monkeypatch.setenv("M4_MODEL_RECEIPTS", str(tmp_path / "provider.sqlite"))
    monkeypatch.setenv("M4_DEEPSEEK_TIMING", "1")
    caplog.set_level("INFO", logger="uvicorn.error")
    rid = str(uuid4())
    upstream_id = "chatcmpl-" + uuid4().hex

    def upstream(req):
        if status != 200:
            return httpx.Response(status, text="private-error-body")
        frame = {"id": upstream_id, "model": DEEPSEEK_MODEL}
        packets = [
            {**frame, "choices": [{"index": 0, "delta": {"content": " ", "reasoning_content": "private-reasoning"}}]},
            {**frame, "choices": [{"index": 0, "delta": {"content": "private-output"}, "finish_reason": "stop"}]},
            {**frame, "choices": [], "usage": {"prompt_tokens": 9, "completion_tokens": 4}},
        ]
        return httpx.Response(status, text="".join("data: " + json.dumps(p) + "\n\n" for p in packets) + "data: [DONE]\n\n")

    async def exercise():
        app = create_app(transport=httpx.MockTransport(upstream))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://worker") as client:
            res = await client.post("/generate", json={
                "request_id":rid, "turn_expires_ms":time.time_ns() // 1_000_000 + 30000,
                "messages":[{"role":"user", "content":"private-prompt"}],
                "tools":[], "force_function":False, "max_output":32,
            })
            assert res.status_code == status
    asyncio.run(exercise())
    assert all(secret not in caplog.text for secret in ("private-", upstream_id, rid))
    events = [json.loads(r.message) for r in caplog.records if r.name == "uvicorn.error"]
    assert all(e["request"] == hashlib.sha256(rid.encode()).hexdigest()[:16] for e in events)
    names = ["start", "first_text", "end"] if status == 200 else ["start", "end"]
    assert [e["event"] for e in events] == ["deepseek_upstream_" + name for name in names]
    end = events[-1]
    assert end["status"] == status and end["receipt"] == end["done"] == (status == 200)
    assert end["error"] == {200:None, 429:"rate_limit", 502:"rejected"}[status]
    if status == 200:
        assert end["upstream_fingerprint"] == hashlib.sha256(upstream_id.encode()).hexdigest()[:16]
        assert 0 <= end["first_text_ms"] <= end["elapsed_ms"] and end["finish"] == "stop"
    else:
        assert end["first_text_ms"] is None and end["upstream_fingerprint"] is None


@pytest.mark.parametrize("protocol", ["chat.completions", "responses"])
def test_external_provider_stream_ownership_tool_scope_and_receipt(ledger, monkeypatch, tmp_path, protocol):
    import sqlite3
    from contextlib import closing
    from app.auth.openscience_m4_provider import DEEPSEEK_MODEL
    from app.auth.openscience_m4_provider_deepseek import create_app

    key = tmp_path / "credential"
    key.write_text("test-provider-cred")
    database = tmp_path / "receipts.sqlite"
    monkeypatch.setenv("M4_EXTERNAL_MODEL", DEEPSEEK_MODEL)
    monkeypatch.setenv("M4_MODEL_RECEIPTS", str(database))
    monkeypatch.setenv("M4_DEEPSEEK_KEY_FILE", str(key))
    separate_ledger = ModelLedger(ledger.connect)
    current = actor()
    upstream_id = "chatcmpl-" + uuid4().hex
    target = "*CCC*"

    def upstream(req):
        data = json.loads(req.content)
        assert req.url.path == "/v1/chat/completions" and data["model"] == DEEPSEEK_MODEL
        assert req.headers["Authorization"] == "Bearer test-provider-cred"
        args = {"smiles": target, "properties": ["Glass transition temperature"]}
        delta = {"tool_calls": [{"index": 0, "function": {"name": PREDICT, "arguments": json.dumps(args)}}]}
        frame = {"id": upstream_id, "model": DEEPSEEK_MODEL}
        packets = [
            {**frame, "choices": [{"index": 0, "delta": delta, "finish_reason": "tool_calls"}]},
            {**frame, "choices": [{"index": 0, "delta": {}, "finish_reason": None}],
             "usage": {"prompt_tokens": 10, "completion_tokens": 20}},
        ]
        return httpx.Response(200, text="".join("data: " + json.dumps(p) + "\n\n" for p in packets) + "data: [DONE]\n\n")

    # Seed the actual historical worker format, then exercise its exact old INSERT
    # again after the DeepSeek initialization, as on a rollback.
    before, after = str(uuid4()), str(uuid4())
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("CREATE TABLE receipts(request_id TEXT PRIMARY KEY,input_tokens INTEGER NOT NULL,output_tokens INTEGER NOT NULL)")
        db.execute("INSERT INTO receipts VALUES (?,?,?)", (before, 7, 2))
    gateway = FastAPI()

    def principal(request: Request):
        return current

    worker = create_app(transport=httpx.MockTransport(upstream))
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("INSERT INTO receipts VALUES (?,?,?)", (after, 8, 3))
    install_model(gateway, principal, request_key=b"test", transport=httpx.ASGITransport(app=worker), ledger=separate_ledger)
    definition = {"name": PREDICT, "parameters": {"type": "object"}}
    messages = [{"role": "user", "content": "Predict the glass transition temperature for *CCC*."}]
    responses = protocol == "responses"
    body = {"model": DEEPSEEK_MODEL, "input" if responses else "messages": messages,
            "tools": [{"type": "function", **(definition if responses else {"function": definition})}]}

    async def exercise():
        nonlocal target, upstream_id
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway), base_url="http://test") as client:
            for matches in (True, False):
                current["turn_id"] = "msg_" + uuid4().hex
                current["request_id"] = str(uuid4())
                upstream_id = "chatcmpl-" + uuid4().hex
                target = "*CCC*" if matches else "*CO*"
                result = await client.post(BASE + ("/v1/responses" if responses else "/v1/chat/completions"), json=body)
                assert result.status_code == 200
                answer = result.json()
                assert answer["model"] == DEEPSEEK_MODEL
                if responses:
                    assert answer["output"][0]["type"] == ("function_call" if matches else "message")
                else:
                    assert answer["choices"][0]["finish_reason"] == ("tool_calls" if matches else "stop")
                with closing(sqlite3.connect(database)) as db:
                    assert db.execute("SELECT upstream_request_id,model,input_tokens,output_tokens FROM receipts JOIN deepseek_provider_receipts USING(request_id) WHERE request_id=?",
                                      (current["request_id"],)).fetchone() == (upstream_id, DEEPSEEK_MODEL, 10, 20)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=worker), base_url="http://worker") as client:
            history = (await client.post("/receipts", json={"requests": [before, after]})).json()
            assert history == {before: {"input_tokens": 7, "output_tokens": 2}, after: {"input_tokens": 8, "output_tokens": 3}}
        own = separate_ledger.summary(current["user_id"])
        assert own["used_tokens"] == 60 and own["estimated_tokens"] == own["reserved_tokens"] == 0
        assert all(row["model"] == DEEPSEEK_MODEL and row["reserved_tokens"] > 30 for row in own["records"])
        assert not separate_ledger.summary(actor()["user_id"])["records"]

    asyncio.run(exercise())


def test_external_post_tool_request_keeps_wire_ids():
    from app.auth.openscience_m4_provider import DEEPSEEK_MODEL
    definition = {"name": PREDICT, "parameters": {"type": "object"}}
    call = {"type": "function_call", "name": PREDICT, "arguments": '{"smiles":"CO"}', "call_id": "call_123"}
    result = {"type": "function_call_output", "call_id": "call_123", "output": "done"}
    work, _ = prepare_model_request({
        "model": DEEPSEEK_MODEL, "input": [{"role": "user", "content": "predict CO Tg"}, call, result],
        "tools": [{"type": "function", **definition}],
    }, "responses", DEEPSEEK_MODEL)
    assert not work["tools"]
    assert work["messages"][1]["tool_calls"][0]["id"] == work["messages"][2]["tool_call_id"] == "call_123"
    assert work["messages"][1]["tool_calls"][0]["function"]["arguments"] == '{"smiles":"CO"}'


@pytest.mark.parametrize("bad_receipt", ["missing", "different_model", "different_id", "bad_total", "late_content", "late_call", "second_finish", "second_choice"])
def test_external_unverifiable_upstream_cannot_issue_a_tool(tmp_path, monkeypatch, bad_receipt):
    from app.auth.openscience_m4_provider import DEEPSEEK_MODEL
    from app.auth.openscience_m4_provider_deepseek import create_app
    key = tmp_path / "credential"
    key.write_text("test-provider-cred")
    database = tmp_path / "provider.sqlite"
    monkeypatch.setenv("M4_DEEPSEEK_KEY_FILE", str(key))
    monkeypatch.setenv("M4_MODEL_RECEIPTS", str(database))

    def upstream(req):
        ident = {"model": DEEPSEEK_MODEL, "id": "upstream-id"}
        fragment = {"index": 0, "function": {"name": PREDICT, "arguments": '{"smiles":"CC","properties":["Tg"]}'}}
        first = {**ident, "choices": [{"index": 0, "finish_reason": "tool_calls", "delta": {"tool_calls": [fragment]}}]}
        last = {**ident, "choices": [], "usage": {"prompt_tokens": 13, "completion_tokens": 12, "total_tokens": 25}}
        if bad_receipt == "different_model":
            last["model"] = "other"
        if bad_receipt == "different_id":
            last["id"] = "other"
        if bad_receipt == "bad_total":
            last["usage"]["total_tokens"] = 555
        if bad_receipt in {"late_content", "late_call", "second_finish", "second_choice"}:
            tail = {"index": 0, "delta": {}, "finish_reason": None}
            last["choices"] = [tail]
            if bad_receipt == "late_content":
                tail["delta"] = {"content": "late"}
            elif bad_receipt == "late_call":
                tail["delta"] = {"tool_calls": [fragment]}
            elif bad_receipt == "second_finish":
                tail["finish_reason"] = "stop"
            else:
                last["choices"].append({"index": 1, "delta": {}})
        packets = [first] if bad_receipt == "missing" else [first, last]
        return httpx.Response(200, text="".join("data: " + json.dumps(p) + "\n\n" for p in packets) + "data: [DONE]\n\n")

    app = create_app(transport=httpx.MockTransport(upstream))
    body = {"request_id": str(uuid4()), "turn_expires_ms": time.time_ns() // 1_000_000 + 30000,
            "messages": [{"role": "user", "content": "Predict Tg for CC"}], "max_output": 100,
            "force_function": False, "tools": [{"type": "function", "function": {"name": PREDICT}}]}

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://worker") as client:
            with pytest.raises((ValueError, BaseExceptionGroup)):
                await client.post("/generate", json=body)
            assert (await client.post("/receipts", json={"requests": [body["request_id"]]})).json() == {}
    asyncio.run(exercise())


def test_external_ambiguous_dispatch_cannot_retry_even_with_fresh_id(ledger, monkeypatch):
    from app.auth.openscience_m4_provider import DEEPSEEK_MODEL
    monkeypatch.setenv("M4_EXTERNAL_MODEL", DEEPSEEK_MODEL)
    current = actor()
    opened = []
    own = ModelLedger(ledger.connect, budget=3000)

    def worker(req):
        if req.url.path == "/tokenize":
            return httpx.Response(200, json={"input_tokens": 120})
        data = json.loads(req.content)
        opened.append(data["request_id"])
        if len(opened) == 1:
            raise httpx.RemoteProtocolError("Response headers were lost after dispatch")
        return httpx.Response(200, text='{"text":"OK"}\n{"usage":{"input_tokens":12,"output_tokens":2},"finish":"stop"}\n')

    def principal(request: Request):
        return current

    gateway = FastAPI()
    install_model(gateway, principal, request_key=b"test-secret", transport=httpx.MockTransport(worker), ledger=own)
    body = {"model": DEEPSEEK_MODEL, "max_tokens": 18, "input": "What colour is grass?"}

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway), base_url="http://test") as client:
            call = lambda b: client.post(BASE + "/v1/responses", json=b)
            first = current["request_id"]
            failed = await call(body)
            assert failed.status_code == 422
            assert failed.headers["x-nexpoly-unconfirmed-model-request"] == first
            current.update(request_id=str(uuid4()), turn_expires_ms=current["turn_expires_ms"]+10000)
            duplicate = await call(body)
            assert duplicate.status_code == 422
            assert "x-nexpoly-unconfirmed-model-request" not in duplicate.headers
            assert opened == [first]
            # Different auxiliary work and a new, explicit user message remain admissible.
            current["request_id"] = str(uuid4())
            assert (await call({**body, "input": "Title for this conversation?"})).status_code == 200
            current.update(request_id=str(uuid4()), turn_id="msg_next")
            assert (await call(body)).status_code == 200
            current["request_id"] = str(uuid4())
            assert (await call(body)).status_code == 422  # prior request succeeded, its reply can also be lost
            summary = own.summary(current["user_id"])
            assert sorted(r["state"] for r in summary["records"]) == ["actual","actual","estimated"]
            assert len(opened) == 3 and summary["estimated_tokens"] == 138 and summary["used_tokens"] == 28
    asyncio.run(exercise())


def test_deepseek_tg_explanation_uses_only_bound_result(monkeypatch):
    from app.auth.openscience_m4_provider import DEEPSEEK_MODEL

    tg = "Glass transition temperature"
    call = {"type": "function_call", "name": PREDICT, "arguments": {"properties": [tg]}, "call_id": "one"}
    tool = {"type": "function_call_output", "call_id": "one",
            "output": json.dumps({"predictions": {tg: -10.125}, "units": {tg: "°C"}, "extra": "untrusted"})}
    body = {"model": DEEPSEEK_MODEL, "input": [{"role": "user", "content": "Tg?"}, call, tool]}
    def messages():
        return prepare_model_request(body, "responses", DEEPSEEK_MODEL)[0]["messages"]

    monkeypatch.delenv("M4_DEEPSEEK_CAPACITY_FILE", raising=False)
    assert messages()[0]["role"] == "user"
    monkeypatch.setenv("M4_DEEPSEEK_CAPACITY_FILE", "enabled")
    system = messages()[0]
    assert system["role"] == "system" and "Tg: -10.13 °C" in system["content"]
    assert "untrusted" not in system["content"]
    tool["call_id"] = "other"
    assert messages()[0]["role"] == "user"
    tool["call_id"] = "one"
    tool["output"] = tool["output"].replace("C", "F")
    assert messages()[0]["role"] == "user"


@pytest.mark.parametrize("outcome", ["lost_response", "unavailable", "rate_limited"])
def test_deepseek_private_probe_retries_only_before_inference(monkeypatch, tmp_path, outcome):
    from app.auth.openscience_m4_provider_deepseek import create_app

    key = tmp_path / "credential"
    key.write_text("test-worker-only")
    monkeypatch.setenv("M4_DEEPSEEK_KEY_FILE", str(key))
    monkeypatch.setenv("M4_MODEL_RECEIPTS", str(tmp_path / "provider.sqlite"))
    monkeypatch.setenv("M4_DEEPSEEK_PREPARE", "1")
    calls = []

    def upstream(req):
        calls.append(req.method)
        if req.method == "HEAD":
            assert req.url.path == "/v1/models" and not req.content
            assert "authorization" not in req.headers
            if outcome == "rate_limited":
                return httpx.Response(429)
            if outcome == "unavailable" or len(calls) == 1:
                raise httpx.ReadTimeout("gateway not ready")
            return httpx.Response(405, headers={"Set-Cookie": "never=relay"})
        assert req.url.path == "/v1/chat/completions" and req.headers["authorization"] == "Bearer test-worker-only"
        assert "cookie" not in req.headers
        raise httpx.RemoteProtocolError("lost response")

    async def exercise():
        app = create_app(transport=httpx.MockTransport(upstream))
        rid = str(uuid4())
        work = {"request_id": rid, "turn_expires_ms": time.time_ns() // 1_000_000 + 30000,
                "messages": [{"role": "user", "content": "private"}], "tools": [], "force_function": False, "max_output": 20}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://worker") as client:
            assert (await client.post("/generate", json=work)).status_code == 412
            prepared = await client.post("/prepare", json={"request_id": rid})
            if outcome == "lost_response":
                assert prepared.status_code == 204
                assert (await client.post("/generate", json={**work, "request_id": str(uuid4())})).status_code == 412
                with pytest.raises(httpx.RemoteProtocolError):
                    await client.post("/generate", json=work)
                assert calls == ["HEAD", "HEAD", "POST"]
            else:
                assert prepared.status_code == 503
                assert calls == ["HEAD"] * (1 if outcome == "rate_limited" else 2)
            assert (await client.post("/generate", json=work)).status_code == 412
    asyncio.run(exercise())


@pytest.mark.parametrize("failure", ["revoked", "unavailable"])
def test_gateway_preparation_does_not_bypass_final_authorization_or_hold_budget(monkeypatch, tmp_path, failure):
    from app.auth.openscience_m4_provider import DEEPSEEK_MODEL

    capacity = tmp_path / "streams"
    capacity.write_text("30")
    capacity.chmod(0o600)
    for k, v in {"M4_EXTERNAL_MODEL": DEEPSEEK_MODEL, "M4_DEEPSEEK_CAPACITY_FILE": str(capacity),
                 "OPENSCIENCE_M6_CAPACITY_TWENTY": "1", "M4_DEEPSEEK_PREPARE": "1"}.items():
        monkeypatch.setenv(k, v)
    who = {**actor(), "environment": "deploy-m6"}
    events = []

    def principal(request: Request):
        events.append(who["scope"])
        if failure == "revoked" and "/prepare" in events and who["scope"] == "model.invoke":
            raise HTTPException(401, "Revoked")
        return who

    def worker(req):
        if req.url.path == "/receipts":
            return httpx.Response(200, json={})
        events.append(req.url.path)
        if req.url.path == "/tokenize":
            return httpx.Response(200, json={"input_tokens": 500})
        assert req.url.path == "/prepare" and json.loads(req.content) == {"request_id": who["request_id"]}
        return httpx.Response(503 if failure == "unavailable" else 204)

    app = FastAPI()
    # The ephemeral SQL fixture admits dev-m1 only. Exercise this deploy-m6
    # routing branch through the ledger interface without changing its schema.
    app.state.auth = SimpleNamespace(connection=None)
    def reserve(self, admitted, *_):
        assert admitted["request_id"] == who["request_id"]
        events.append("reserve")

    def release(self, request_id, reason):
        assert request_id == who["request_id"] and reason == "admission_cancelled"
        events.append("release")

    monkeypatch.setattr(ModelLedger, "reserve", reserve)
    monkeypatch.setattr(ModelLedger, "release", release)
    install_model(app, principal, request_key=b"test", environment="deploy-m6", transport=httpx.MockTransport(worker))

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            res = await client.post(BASE + "/v1/responses", json={"model": DEEPSEEK_MODEL, "input": "Question?"})
            assert res.status_code == (401 if failure == "revoked" else 503)
            checks = ["model.invoke"] if failure == "revoked" else []
            assert events == ["model.invoke", "/tokenize", "reserve", "/prepare", *checks, "release"]
    asyncio.run(exercise())
