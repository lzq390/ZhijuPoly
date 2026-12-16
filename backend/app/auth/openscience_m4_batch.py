"""Microbatch independent local generations on the single dedicated CUDA worker."""

import asyncio
import time
from dataclasses import dataclass
from typing import Callable
from uuid import uuid4


@dataclass(eq=False)
class GenerationRow:
    ids: object
    prefix_length: int
    batchable: bool
    cap: int
    eos: tuple
    stopped: object
    expires_ms: int
    stream: object
    single: Callable
    prefill: Callable
    finish: Callable
    release: Callable
    admitted: asyncio.Future

    def compatible(self, other):
        return (self.batchable and other.batchable and self.prefix_length == other.prefix_length
                and self.eos == other.eos and abs(self.ids.shape[1] - other.ids.shape[1]) <= 512)


class MicrobatchScheduler:
    """One loop owns the device, including tool and incompatible single-row requests."""

    def __init__(self, size, run_batch, window=0.035):
        self.size = size
        self.run_batch = run_batch
        self.window = window
        self.pending = []
        self.changed = asyncio.Event()
        self.task = None

    def submit(self, row):
        self.pending.append(row)
        self.changed.set()
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._drain())

    def group(self):
        head = self.pending[0]
        return [head, *(r for r in self.pending[1:] if head.compatible(r))][:self.size]

    async def _drain(self):
        while self.pending:
            deadline = asyncio.get_running_loop().time() + self.window
            group = self.group()
            while group[0].batchable and len(group) < self.size and len(self.pending) < self.size:
                self.changed.clear()
                try:
                    async with asyncio.timeout_at(deadline):
                        await self.changed.wait()
                except TimeoutError:
                    break
                group = self.group()
            active = []
            for row in group:
                self.pending.remove(row)
                valid = not row.stopped.is_set() and row.expires_ms > time.time_ns() // 1_000_000
                row.admitted.set_result(valid)
                if valid:
                    active.append(row)
                else:
                    row.release()
            if len(active) == 1:
                await asyncio.to_thread(active[0].single)
            elif active:
                await asyncio.to_thread(self.run_batch, active)


def generate_batch(model, public_prefix, device, pad, rows):
    import torch
    from transformers import StoppingCriteria, StoppingCriteriaList

    complete = [False] * len(rows)
    starts = [time.monotonic()] * len(rows)
    batch_id = uuid4().hex[:12]
    try:
        with torch.inference_mode():
            prefix = rows[0].prefix_length
            width = max(row.ids.shape[1] for row in rows)
            inputs = torch.full((len(rows), width), pad, dtype=rows[0].ids.dtype, device=device)
            masks = torch.zeros_like(inputs)
            for i, row in enumerate(rows):
                row.prefill(prefix, batch_id, len(rows))
                ids = row.ids[0].to(device)
                # Left-pad only the private suffix. Cache positions are physical columns,
                # rotary positions derive from the per-row attention mask.
                suffix = len(ids) - prefix
                inputs[i, :prefix] = ids[:prefix]
                inputs[i, -suffix:] = ids[prefix:]
                masks[i, :prefix] = 1
                masks[i, -suffix:] = 1
            cache = public_prefix.for_request(rows[0].ids.to(device)) if prefix else {}
            if prefix:
                cache["past_key_values"].batch_repeat_interleave(len(rows))

            class Stream:
                prompt = True

                def put(self, tokens):
                    if self.prompt:
                        self.prompt = False
                        return
                    for i, (row, token) in enumerate(zip(rows, tokens.tolist(), strict=True)):
                        if complete[i]:
                            continue
                        row.stream.append([token])
                        eos = token in row.eos
                        if eos or len(row.stream.ids) >= row.cap or row.stopped.is_set():
                            complete[i] = True
                            row.finish(starts[i], len(row.stream.ids), eos)

                def end(self):
                    pass

            class Stop(StoppingCriteria):
                def __call__(self, input_ids, scores, **kwargs):
                    return torch.tensor(complete, device=input_ids.device, dtype=torch.bool)

            model.generate(inputs, attention_mask=masks, max_new_tokens=max(row.cap for row in rows),
                           do_sample=False, pad_token_id=pad, eos_token_id=list(rows[0].eos),
                           streamer=Stream(), stopping_criteria=StoppingCriteriaList([Stop()]), **cache)
    finally:
        # Rows that already reached EOS keep their real receipt if a sibling fails.
        for i, row in enumerate(rows):
            if not complete[i]:
                row.finish(starts[i], None, None)
