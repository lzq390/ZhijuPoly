"""Read-only offline Qwen CPU worker. Only the private development model gateway mounts its socket."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
from contextlib import closing
from uuid import UUID
from pathlib import Path
import threading
import time

from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from app.auth.openscience_m4_tools import TOOL_CLOSE, TOOL_OPEN, TOOL_PREFIX, prediction_call

MODEL = "qwen2.5-7b"
DEEPSEEK_MODEL = "deepseek-v4-flash-agent"
DEEPSEEK_INPUT_CEILING = 65536
DEEPSEEK_MAX_OUTPUT = 1024
MANIFEST = "2cdb0c3afafb408c85ae429636bfb4e19f2f0342fbd8d6fa0491b6db92f8d04a"
CONTEXT = 16384
MAX_OUTPUT = 12
MAX_TOOL_OUTPUT = 128


class Prompt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prompt: str | None = Field(default=None, min_length=1, max_length=384000)
    messages: list[dict] | None = None
    tools: list[dict] = Field(default_factory=list)
    force_function: bool = False
    max_output: int = Field(ge=1, le=MAX_TOOL_OUTPUT, strict=True)


class Generate(Prompt):
    request_id: UUID
    turn_expires_ms: int = Field(gt=0, le=2**53 - 1, strict=True)


class ReceiptQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    requests: list[UUID] = Field(min_length=1, max_length=32)


def verified_weights(directory):
    manifest = (directory / "asset_manifest.json").read_bytes()
    if hashlib.sha256(manifest).hexdigest() != MANIFEST:
        raise ValueError("Unexpected Qwen development release manifest")
    release = json.loads(manifest)
    names = (*release["expected_files_sha256"], "generation_config.json", "merges.txt", "vocab.json")
    for name in names:
        expected = release["local_files"][name]["sha256"]
        with (directory / name).open("rb") as source:
            if hashlib.file_digest(source, "sha256").hexdigest() != expected:
                raise ValueError("Unexpected Qwen development asset: " + name)


def create_app():
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer, StoppingCriteria, StoppingCriteriaList
    from transformers.generation.streamers import BaseStreamer

    directory = Path("/model")
    verified_weights(directory)
    tokenizer = AutoTokenizer.from_pretrained(directory, local_files_only=True, trust_remote_code=False)
    model = AutoModelForCausalLM.from_pretrained(
        directory, dtype=torch.bfloat16, local_files_only=True, trust_remote_code=False
    ).eval()
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    # A cancelled request may still be finishing its current CPU forward pass.
    slots = threading.BoundedSemaphore(3)

    receipt_file = os.environ.get("M4_MODEL_RECEIPTS", "/m4provider/receipts.sqlite")
    with closing(sqlite3.connect(receipt_file)) as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS receipts(request_id TEXT PRIMARY KEY, input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL)"
        )

    @app.post("/receipts")
    def receipts(query: ReceiptQuery):
        ids = [str(request_id) for request_id in query.requests]
        query_params = ",".join("?" for _ in ids)
        with closing(sqlite3.connect(receipt_file)) as db:
            rows = db.execute(
                "SELECT request_id,input_tokens,output_tokens FROM receipts WHERE request_id IN ("
                + query_params
                + ")",
                ids,
            )
            return {rid: {"input_tokens": i, "output_tokens": o} for rid, i, o in rows}

    def encode(body):
        if body.messages:
            if body.prompt is not None:
                raise HTTPException(422, "Ambiguous model input")
            prompt = tokenizer.apply_chat_template(body.messages, tools=body.tools, tokenize=False,
                                                   add_generation_prompt=True)
            if body.force_function:
                prompt += TOOL_PREFIX
        else:
            prompt = body.prompt
        if not prompt or len(prompt) > 384000:
            raise HTTPException(413, "Development model prompt size exceeded")
        ids = tokenizer.encode(prompt, add_special_tokens=False, return_tensors="pt")
        if ids.shape[1] + body.max_output > CONTEXT:
            raise HTTPException(413, "Development model context exceeded")
        return ids

    @app.post("/tokenize")
    def tokenize(body: Prompt):
        return {"input_tokens": encode(body).shape[1]}

    @app.post("/generate")
    async def generate(body: Generate):
        ids = encode(body)
        stopped = threading.Event()
        loop = asyncio.get_running_loop()
        queue = asyncio.Queue()

        def emit(item):
            loop.call_soon_threadsafe(queue.put_nowait, item)

        class Stream(BaseStreamer):
            def __init__(self):
                self.prompt = True
                self.ids = []
                self.text = ""

            def put(self, value):
                if self.prompt:
                    self.prompt = False
                    return
                self.ids.extend(value.view(-1).tolist())
                text = tokenizer.decode(
                    self.ids, skip_special_tokens=True, clean_up_tokenization_spaces=False
                )
                if text.startswith(self.text) and not text.endswith("\ufffd") and len(text) > len(self.text):
                    emit({"text": text[len(self.text) :]})
                    self.text = text

            def end(self):
                pass

        stream = Stream()

        class Stop(StoppingCriteria):
            text_limit = False

            def __call__(self, input_ids, scores, **kwargs):
                if stopped.is_set() or not body.tools:
                    return stopped.is_set()
                prefix = (TOOL_PREFIX if body.force_function else "") + stream.text.lstrip()
                if prefix.startswith("{"):
                    return prefix.rstrip().endswith("}") and prediction_call(prefix) is not None
                if prefix.startswith(TOOL_OPEN):
                    # For an explicitly named function, the template already supplied
                    # its envelope. Stop on the complete typed object, before prose.
                    if body.force_function and prefix.rstrip().endswith("}"):
                        if prediction_call(prefix, forced=True):
                            return True
                    return TOOL_CLOSE in prefix
                # A regular answer retains the text-only output cap even though the
                # SDK advertised tools for this user turn.
                self.text_limit = len(stream.ids) >= MAX_OUTPUT and not TOOL_OPEN.startswith(prefix)
                return self.text_limit

        stop = Stop()

        def infer():
            try:
                with torch.inference_mode():
                    generated = model.generate(
                        ids,
                        attention_mask=torch.ones_like(ids),
                        max_new_tokens=body.max_output,
                        do_sample=False,
                        pad_token_id=tokenizer.eos_token_id,
                        streamer=stream,
                        eos_token_id=[tokenizer.eos_token_id, tokenizer.convert_tokens_to_ids("<|im_end|>")]
                        if body.messages else tokenizer.eos_token_id,
                        stopping_criteria=StoppingCriteriaList([stop]),
                    )
                inputs = ids.shape[1]
                outputs = generated.shape[1] - inputs
                # The upstream can produce its receipt after the gateway has lost its stream.
                # Persist counts before returning them; never write the prompt or generation.
                with closing(sqlite3.connect(receipt_file)) as db, db:
                    db.execute("INSERT INTO receipts VALUES (?,?,?)", (str(body.request_id), inputs, outputs))
                emit({"usage": {"input_tokens": inputs, "output_tokens": outputs}, "text_limit": stop.text_limit})
            except Exception:
                emit({"error": "inference_failed"})
            finally:
                slots.release()
                emit(None)

        async def events():
            try:
                while (item := await queue.get()) is not None:
                    yield (json.dumps(item, ensure_ascii=False) + "\n").encode()
            finally:
                stopped.set()

        # Encoding on this CPU worker may itself outlast a turn that was valid at dispatch.
        if body.turn_expires_ms <= time.time_ns() // 1_000_000:
            raise HTTPException(412, "Model turn expired before worker admission")
        if not slots.acquire(blocking=False):
            raise HTTPException(429, "Local model concurrency reached")
        threading.Thread(target=infer, daemon=True).start()
        return StreamingResponse(events(), media_type="application/x-ndjson")

    return app
