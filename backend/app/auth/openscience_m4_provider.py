"""Offline Qwen worker served exclusively on the private development gateway socket."""

from __future__ import annotations

import asyncio
from copy import deepcopy
import hashlib
import json
import logging
import os
import sqlite3
import stat
from contextlib import closing
from uuid import UUID
from pathlib import Path
import threading
import time

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from app.auth.openscience_m4_batch import GenerationRow, MicrobatchScheduler, generate_batch
from app.auth.openscience_m4_instruct_release import (
    INSTRUCT_MANIFEST_SHA256, INSTRUCT_MAX_OUTPUT, INSTRUCT_MAX_TOOL_OUTPUT, INSTRUCT_MODEL,
)
from app.auth.openscience_m4_tools import TOOL_CLOSE, TOOL_OPEN, TOOL_PREFIX, prediction_call

MODEL = "qwen2.5-7b"
DEEPSEEK_MODEL = "deepseek-v4-flash-agent"
DEEPSEEK_INPUT_CEILING = 65536
DEEPSEEK_MAX_OUTPUT = 1024
MANIFEST = "2cdb0c3afafb408c85ae429636bfb4e19f2f0342fbd8d6fa0491b6db92f8d04a"
PUBLIC_RESEARCH_PROMPT_SHA256 = "b205871ffcda34bff41a932aa4958dd386a52d93e294b3615d279829a71d2ec6"
CONTEXT = 16384
MAX_OUTPUT = 12
MAX_TOOL_OUTPUT = 128


class Prompt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prompt: str | None = Field(default=None, min_length=1, max_length=384000)
    messages: list[dict] | None = None
    tools: list[dict] = Field(default_factory=list)
    force_function: bool = False
    max_output: int = Field(ge=1, le=max(INSTRUCT_MAX_OUTPUT, MAX_TOOL_OUTPUT), strict=True)


class Generate(Prompt):
    request_id: UUID
    turn_expires_ms: int = Field(gt=0, le=2**53 - 1, strict=True)


class ReceiptQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    requests: list[UUID] = Field(min_length=1, max_length=32)


def verified_weights(directory, model_id=MODEL):
    manifest = (directory / "asset_manifest.json").read_bytes()
    expected_manifest = {MODEL: MANIFEST, INSTRUCT_MODEL: INSTRUCT_MANIFEST_SHA256}[model_id]
    if hashlib.sha256(manifest).hexdigest() != expected_manifest:
        raise ValueError("Unexpected Qwen development release manifest")
    release = json.loads(manifest)
    names = (*release["expected_files_sha256"], "generation_config.json", "merges.txt", "vocab.json")
    if model_id == INSTRUCT_MODEL:
        names = tuple(release["local_files"])
        if {p.name for p in directory.iterdir()} != {*names, "asset_manifest.json"} or any(
            (directory / name).is_symlink() or not (directory / name).is_file() for name in names
        ):
            raise ValueError("Unexpected contents of the pinned Instruct release")
    for name in names:
        expected = release["local_files"][name]["sha256"]
        with (directory / name).open("rb") as source:
            if hashlib.file_digest(source, "sha256").hexdigest() != expected:
                raise ValueError("Unexpected Qwen development asset: " + name)


class PublicResearchPrefix:
    """The cached tensors originate solely from the release file, never from an admitted request."""

    def __init__(self, model, tokenizer, path, *, reuse=True, device="cpu"):
        template = path.read_bytes()
        if hashlib.sha256(template).hexdigest() != PUBLIC_RESEARCH_PROMPT_SHA256:
            raise ValueError("Unexpected public workspace research template")
        tokens = tokenizer.encode("<|im_start|>system\n" + template.decode("utf-8").rstrip(),
                                  add_special_tokens=False, return_tensors="pt")
        # The final BPE token can join suffix punctuation. Exact token comparison still gates every reuse.
        self.tokens = tokens[:, :((tokens.shape[1] - 1) // 512) * 512].to(device)
        self.cpu_tokens = self.tokens.cpu()
        self.model = model
        self.cache = self.prefill() if reuse else None

    def prefill(self):
        import torch

        with torch.inference_mode():
            return self.model.model(input_ids=self.tokens, use_cache=True).past_key_values

    def matches(self, ids):
        length = self.cpu_tokens.shape[1]
        return ids.shape[1] > length and ids[:, :length].equal(self.cpu_tokens)

    def for_request(self, ids):
        import torch

        length = self.tokens.shape[1]
        if ids.shape[1] <= length or not torch.equal(ids[:, :length], self.tokens):
            return {}
        # Hugging Face mutates cache objects during generation. Every caller owns its layers and tensors.
        return {"past_key_values": deepcopy(self.cache) if self.cache is not None else self.prefill()}


def validate_runtime_worker():
    """Check the dedicated development worker before importing CUDA or reading model assets."""
    env = os.environ
    if env.get("NEXPOLY_DEV9001_RUNTIME", "0") == "0":
        return
    required = {
        "NEXPOLY_DEV9001_RUNTIME": "1",
        "M4_LOCAL_MODEL": INSTRUCT_MODEL,
        "M4_LOCAL_MODEL_QUEUE": "1",
        "M4_LOCAL_BATCH_SIZE": "2",
        "M4_PUBLIC_RESEARCH_PREFIX": "1",
        "M4_MODEL_RECEIPTS": "/m4receipts/receipts.sqlite",
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "CUDA_VISIBLE_DEVICES": "0",
    }
    if (any(env.get(k) != v for k, v in required.items())
            or any(v and k.startswith(("DEV9001_", "OPENSCIENCE_", "M3_", "M4_", "NEXPOLY_CAPACITY20_"))
                   and k not in required for k, v in env.items())):
        raise ValueError("Invalid 9001 offline model profile")
    interfaces = Path("/proc/net/dev").read_text().splitlines()[2:]
    if os.geteuid() == 0 or [line.partition(":")[0].strip() for line in interfaces] != ["lo"]:
        raise ValueError("Expected a private non-root 9001 offline model worker")
    for directory in (Path("/m4provider"), Path("/m4receipts")):
        info = directory.lstat()
        if info.st_mode != stat.S_IFDIR | 0o700 or info.st_uid != os.geteuid():
            raise ValueError("Expected private 9001 model directories")
    receipts = Path(required["M4_MODEL_RECEIPTS"])
    if receipts.is_symlink() or (receipts.exists() and
            (not receipts.is_file() or receipts.stat().st_nlink != 1 or receipts.stat().st_uid != os.geteuid())):
        raise ValueError("Expected private 9001 model receipts")


def create_app():
    validate_runtime_worker()
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer, StoppingCriteria, StoppingCriteriaList
    from transformers.generation.streamers import BaseStreamer

    directory = Path("/model")
    model_id = os.environ.get("M4_LOCAL_MODEL", MODEL)
    instruct = model_id == INSTRUCT_MODEL
    if model_id not in {MODEL, INSTRUCT_MODEL}:
        raise ValueError("Unknown local model")
    device = "cuda:0" if instruct else "cpu"
    if instruct and (not torch.cuda.is_available() or torch.cuda.device_count() != 1 or not torch.cuda.is_bf16_supported()):
        raise RuntimeError("The Instruct worker requires one visible BF16-capable CUDA device")
    verified_weights(directory, model_id)
    tokenizer = AutoTokenizer.from_pretrained(directory, local_files_only=True, trust_remote_code=False)
    model = AutoModelForCausalLM.from_pretrained(
        directory, dtype=torch.bfloat16, local_files_only=True, trust_remote_code=False
    ).eval()
    if instruct:
        model.to(device)
    public_prefix = None
    if os.environ.get("M4_PUBLIC_RESEARCH_PREFIX") == "1":
        public_prefix = PublicResearchPrefix(model, tokenizer, Path("/m4-public-research.txt"), device=device)
    queued = instruct or os.environ.get("M4_LOCAL_MODEL_QUEUE") == "1" or public_prefix is not None
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    # A cancelled request may still be finishing its current forward pass.
    batch_size = int(os.environ.get("M4_LOCAL_BATCH_SIZE", "1"))
    if batch_size not in {1, 2, 3} or (batch_size > 1 and not instruct):
        raise ValueError("Local microbatching requires the dedicated Instruct worker and at most three rows")
    slots = threading.BoundedSemaphore(batch_size if queued else 3)

    def run_batch(rows):
        try:
            generate_batch(model, public_prefix, device, tokenizer.eos_token_id, rows)
        except Exception as error:
            logging.getLogger("uvicorn.error").error("local_model_batch_failed type=%s", type(error).__name__)

    scheduler = MicrobatchScheduler(batch_size, run_batch) if batch_size > 1 else None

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
        output_ceiling = MAX_TOOL_OUTPUT
        if instruct:
            output_ceiling = INSTRUCT_MAX_TOOL_OUTPUT if body.tools else INSTRUCT_MAX_OUTPUT
        if body.max_output > output_ceiling:
            raise HTTPException(422, "Maximum output exceeds this local deployment's limit")
        if body.messages:
            if body.prompt is not None:
                raise HTTPException(422, "Ambiguous model input")
            prompt = tokenizer.apply_chat_template(body.messages, tools=body.tools, tokenize=False,
                                                   add_generation_prompt=True)
            if body.force_function:
                prompt += TOOL_PREFIX
        elif instruct and body.prompt:
            prompt = tokenizer.apply_chat_template([{"role": "user", "content": body.prompt}], tokenize=False,
                                                   add_generation_prompt=True)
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
    async def generate(body: Generate, request: Request):
        ids = encode(body)
        eos_ids = [tokenizer.eos_token_id]
        if body.messages:
            eos_ids.append(tokenizer.convert_tokens_to_ids("<|im_end|>"))
        if instruct:
            configured_eos = model.generation_config.eos_token_id
            if isinstance(configured_eos, int):
                configured_eos = [configured_eos]
            eos_ids = list(dict.fromkeys([*eos_ids, *(configured_eos or [])]))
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
                self.first_text_at = None

            def put(self, value):
                if self.prompt:
                    self.prompt = False
                    return
                self.append(value.view(-1).tolist())

            def append(self, tokens):
                self.ids.extend(tokens)
                text = tokenizer.decode(
                    self.ids, skip_special_tokens=True, clean_up_tokenization_spaces=False
                )
                if text.startswith(self.text) and not text.endswith("\ufffd") and len(text) > len(self.text):
                    delta = text[len(self.text):]
                    if self.first_text_at is None and delta.replace("\ufffd", "").strip():
                        self.first_text_at = time.monotonic()
                    emit({"text": delta})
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
                self.text_limit = len(stream.ids) >= (INSTRUCT_MAX_OUTPUT if instruct else MAX_OUTPUT) and not TOOL_OPEN.startswith(prefix)
                return self.text_limit

        stop = Stop()

        fingerprint = hashlib.sha256(str(body.request_id).encode()).hexdigest()[:16]
        inputs = ids.shape[1]

        def prefill(prefix_length, batch_id, size):
            if queued:
                logging.getLogger("uvicorn.error").info(
                    "local_model_prefill request=%s input=%d public_prefix=%d batch=%s size=%d",
                    fingerprint, inputs, prefix_length, batch_id, size,
                )

        def finish(started, outputs, ended_with_eos):
            try:
                if outputs is None:
                    emit({"error": "inference_failed"})
                else:
                    with closing(sqlite3.connect(receipt_file)) as db, db:
                        db.execute("INSERT INTO receipts VALUES (?,?,?)", (str(body.request_id), inputs, outputs))
                    emit({"usage": {"input_tokens": inputs, "output_tokens": outputs},
                          "ended_with_eos": ended_with_eos, "text_limit": stop.text_limit and not ended_with_eos})
            except Exception:
                emit({"error": "inference_failed"})
            finally:
                if queued:
                    logging.getLogger("uvicorn.error").info(
                        "local_model_finished request=%s cancelled=%s elapsed_ms=%d eos=%s first_text_ms=%s",
                        fingerprint, stopped.is_set(), (time.monotonic() - started) * 1000, ended_with_eos,
                        int((stream.first_text_at - started) * 1000) if stream.first_text_at is not None else None,
                    )
                slots.release()
                emit(None)

        def infer():
            started = time.monotonic()
            try:
                with torch.inference_mode():
                    input_ids = ids.to(device)
                    cached = public_prefix.for_request(input_ids) if public_prefix else {}
                    prefill(public_prefix.tokens.shape[1] if cached else 0, fingerprint, 1)
                    generated = model.generate(
                        input_ids,
                        attention_mask=torch.ones_like(input_ids),
                        max_new_tokens=body.max_output,
                        do_sample=False,
                        pad_token_id=tokenizer.eos_token_id,
                        streamer=stream,
                        **cached,
                        eos_token_id=eos_ids,
                        stopping_criteria=StoppingCriteriaList([stop]),
                    )
                outputs = generated.shape[1] - inputs
                eos = outputs > 0 and generated[0, -1].item() in eos_ids
            except Exception:
                outputs, eos = None, None
            finish(started, outputs, eos)

        async def events():
            try:
                while (item := await queue.get()) is not None:
                    yield (json.dumps(item, ensure_ascii=False) + "\n").encode()
            finally:
                stopped.set()

        # Encoding on this CPU worker may itself outlast a turn that was valid at dispatch.
        if body.turn_expires_ms <= time.time_ns() // 1_000_000:
            raise HTTPException(412, "Model turn expired before worker admission")
        while not slots.acquire(blocking=False):
            if not queued:
                raise HTTPException(429, "Local model concurrency reached")
            # After cancellation the preceding forward pass can still own the physical slot.
            # Only the router's next already-authorized request waits here.
            if await request.is_disconnected() or body.turn_expires_ms <= time.time_ns() // 1_000_000:
                raise HTTPException(412, "Model turn expired before worker admission")
            await asyncio.sleep(0.1)
        try:
            if (queued and await request.is_disconnected()) or body.turn_expires_ms <= time.time_ns() // 1_000_000:
                raise HTTPException(412, "Model turn expired before worker admission")
            if scheduler:
                admitted = loop.create_future()
                prefix = public_prefix.cpu_tokens.shape[1] if public_prefix and public_prefix.matches(ids) else 0
                row = GenerationRow(ids, prefix, not body.tools, body.max_output, tuple(eos_ids), stopped,
                                    body.turn_expires_ms, stream, infer, prefill, finish, slots.release, admitted)
                scheduler.submit(row)
            else:
                threading.Thread(target=infer, daemon=True).start()
        except BaseException:
            slots.release()
            raise
        if scheduler:
            # The scheduler now owns the slot, including cancellation before the first forward.
            try:
                while not admitted.done():
                    await asyncio.wait([admitted], timeout=0.1)
                    if not admitted.done() and await request.is_disconnected():
                        stopped.set()
                if not admitted.result():
                    raise HTTPException(412, "Model turn expired before worker admission")
            except BaseException:
                stopped.set()
                raise
        return StreamingResponse(events(), media_type="application/x-ndjson")

    return app
