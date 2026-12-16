"""Offline byte stream fixtures. No outbound connections."""
import asyncio
import json
import logging
import time
from uuid import uuid4

import httpx
import pytest

from app.auth.openscience_m4_provider_deepseek import DEEPSEEK_MODEL, ExternalGenerate, PREDICT, StreamTiming, create_app


class Body(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            await asyncio.sleep(0.004)
            yield chunk

    async def aclose(self):
        self.closed = True


@pytest.mark.parametrize("mode", ["text", "tool", "error", "disabled"])
def test_private_stream_timing(monkeypatch, tmp_path, caplog, mode):
    key = tmp_path / "fixture"
    key.write_text("private-fixture-key")
    monkeypatch.setenv("M4_DEEPSEEK_KEY_FILE", str(key))
    monkeypatch.setenv("M4_MODEL_RECEIPTS", str(tmp_path / "db"))
    monkeypatch.setenv("M4_DEEPSEEK_TIMING", "0" if mode == "disabled" else "1")
    monkeypatch.delenv("M4_DEEPSEEK_PREPARE", raising=False)
    caplog.set_level(logging.INFO, logger="uvicorn.error")
    tool = mode == "tool"

    def frame(delta, finish=None, usage=None):
        packet = {"model": DEEPSEEK_MODEL, "id": "private-provider-id",
                  "choices": [{"index": 0, "delta": delta, "finish_reason": finish}], "usage": usage}
        return ("data: " + json.dumps(packet) + "\n\n").encode()

    reason = frame({"reasoning_content": "private-fragment"})
    end = "tool_calls" if tool else "stop"
    deltas = [{"tool_calls": [{"index": 0, "function": {"name": PREDICT, "arguments": "{}"}}]}] if tool else [
        {"content": "private-text"}, {"content": "."}]
    chunks = [reason[:12], reason[12:], b": heartbeat\n\n", *map(frame, deltas)]
    if mode != "error":
        chunks += [frame({}, end), frame({}, usage={"prompt_tokens": 9, "completion_tokens": 3}), b"data: [DONE]\n\n"]
    stream = Body(chunks)
    calls = []

    def upstream(req):
        calls.append(req.method)
        return httpx.Response(200, stream=stream)

    async def exercise():
        app = create_app(transport=httpx.MockTransport(upstream))
        route = next(r for r in app.routes if r.path == "/generate")
        work = ExternalGenerate(request_id=uuid4(), turn_expires_ms=time.time_ns() // 1_000_000 + 30000,
            messages=[{"role": "user", "content": "private-question"}],
            tools=[{"function": {"name": PREDICT}}] if tool else [], force_function=False, max_output=10)
        response = await route.endpoint(work)
        result = []
        async for packet in response.body_iterator:
            result.append(json.loads(packet))
            await asyncio.sleep(0.009)
        return result

    if mode == "error":
        with pytest.raises(ValueError, match="Incomplete upstream receipt"):
            asyncio.run(exercise())
    else:
        rows = asyncio.run(exercise())
        assert rows[-1] == {"usage": {"input_tokens": 9, "output_tokens": 3}, "finish": end}
        assert rows[:-1] == ([{"function": {"name": PREDICT, "arguments": {}}}] if tool
                              else [{"text": "private-text"}, {"text": "."}])
    assert stream.closed and calls == ["POST"]
    events = [r.getMessage() for r in caplog.records if r.name == "uvicorn.error"]
    assert "private-" not in "".join(events)
    if mode == "disabled":
        assert not events
        return
    last = json.loads(events[-1])
    assert last["event"] == "deepseek_upstream_end"
    ms, counts = last["stream_ms"], last["stream_counts"]
    assert all(type(v) is int and v >= 0 for v in [*ms.values(), *counts.values()])
    assert counts["raw_chunks"] == len(chunks) and counts["raw_bytes"] == sum(map(len, chunks))
    assert counts["reasoning"] == 1 and counts["tool"] == int(tool) and counts["content"] == (0 if tool else 2)
    assert ms["raw_first"] <= ms["reasoning_first"] <= ms["tool_first" if tool else "content_first"]
    assert ms["raw_gap_max"] >= 3 and ms["yield_wait_max"] >= 8
    if mode == "error":
        assert last["error"] == "invalid_stream" and not last["receipt"] and "receipt_done" not in ms
    else:
        assert last["receipt"] and ms["finish"] <= ms["usage"] <= ms["done"] <= ms["receipt_start"] <= ms["receipt_done"]


def test_stream_peak_intervals_and_cancellation():
    async def exercise():
        now = 0
        probe = StreamTiming(lambda: now)
        probe.watch()
        probe.sample("raw", 0)
        probe.sample("content", 0)
        for at in (50, 90, 130, 175):
            probe.sample("raw", at)
        probe.sample("content", 175)
        assert probe.ms["raw_gap_max"] == 50
        assert probe.ms["content_gap_max"] == 175
        assert probe.ms["content_gap_end"] == 175
        probe.peak("yield_wait", 50, 60)
        probe.peak("yield_wait", 71, 115)
        probe.peak("yield_wait", 135, 141)
        assert probe.ms["yield_wait_max"] == 44
        assert probe.ms["yield_wait_end"] == 115
        timer = probe.timer
        now = 175
        probe.stop()
        assert timer.cancelled() and probe.timer is None
        assert probe.ms["loop_lag_max"] == 75 and probe.ms["loop_lag_end"] == 175

    asyncio.run(exercise())
