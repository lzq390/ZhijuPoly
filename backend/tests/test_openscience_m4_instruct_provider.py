"""The local Instruct release must use its native chat protocol and physical GPU slot."""

from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from fastapi.testclient import TestClient

from app.auth import openscience_m4_provider as provider

try:
    import torch
    import transformers
except ImportError:
    torch = None


class InstructAssetsTest(unittest.TestCase):
    def test_runtime_rejects_trial_settings_and_exposed_worker_before_cuda(self):
        env = {"NEXPOLY_DEV9001_RUNTIME": "1", "M4_LOCAL_MODEL": provider.INSTRUCT_MODEL,
               "M4_LOCAL_MODEL_QUEUE": "1", "M4_LOCAL_BATCH_SIZE": "2", "M4_PUBLIC_RESEARCH_PREFIX": "1",
               "M4_MODEL_RECEIPTS": "/m4receipts/receipts.sqlite", "HF_HUB_OFFLINE": "1",
               "TRANSFORMERS_OFFLINE": "1", "CUDA_VISIBLE_DEVICES": "0"}
        with patch.dict(provider.os.environ, env, clear=True):
            for key in [*env, "DEV9001_CHAIN_PROFILE", "M4_EXTERNAL_URL", "OPENSCIENCE_M3_OVERLAY"]:
                with self.subTest(key=key), patch.dict(provider.os.environ, {key: "unexpected"}):
                    with self.assertRaisesRegex(ValueError, "offline model profile"):
                        provider.create_app()
            net = Mock()
            net.read_text.return_value = "header\nheader\n lo: 0\n eth0: 0\n"
            private = Mock()
            private.lstat.return_value = SimpleNamespace(st_uid=1234, st_mode=0o40700)
            receipts = Mock()
            receipts.is_symlink.return_value = receipts.exists.return_value = False
            paths = {"/proc/net/dev": net, "/m4provider": private, "/m4receipts": private,
                     env["M4_MODEL_RECEIPTS"]: receipts}
            with patch.object(provider.os, "geteuid", return_value=1234), patch.object(provider, "Path", paths.__getitem__):
                with self.assertRaisesRegex(ValueError, "non-root"):
                    provider.create_app()
                net.read_text.return_value = "header\nheader\n lo: 0\n"
                provider.validate_runtime_worker()
                receipts.is_symlink.return_value = True
                with self.assertRaisesRegex(ValueError, "receipts"):
                    provider.create_app()
                private.lstat.return_value.st_mode = 0o40755
                with self.assertRaisesRegex(ValueError, "private"):
                    provider.create_app()

    def test_verifies_every_asset_and_disallows_unpinned_tokenizer_overrides(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "tokenizer_config.json"
            config.write_text("fixture")
            manifest = json.dumps({"expected_files_sha256": {}, "local_files": {
                config.name: {"sha256": hashlib.sha256(config.read_bytes()).hexdigest()}
            }}).encode()
            (root / "asset_manifest.json").write_bytes(manifest)
            with patch.object(provider, "INSTRUCT_MANIFEST_SHA256", hashlib.sha256(manifest).hexdigest()):
                provider.verified_weights(root, provider.INSTRUCT_MODEL)
                with self.assertRaisesRegex(ValueError, "manifest"):
                    provider.verified_weights(root, provider.MODEL)
                extra = root / "chat_template.jinja"
                extra.touch()
                with self.assertRaisesRegex(ValueError, "contents"):
                    provider.verified_weights(root, provider.INSTRUCT_MODEL)
                extra.unlink()
                config.write_text("changed")
                with self.assertRaisesRegex(ValueError, "asset"):
                    provider.verified_weights(root, provider.INSTRUCT_MODEL)


@unittest.skipUnless(torch is not None, "Needs the offline model worker image")
class InstructWorkerTest(unittest.TestCase):
    def setUp(self):
        self.mocks = self.enterContext(ExitStack())
        self.root = Path(self.mocks.enter_context(TemporaryDirectory()))
        self.env = {"M4_LOCAL_MODEL": provider.INSTRUCT_MODEL, "M4_PUBLIC_RESEARCH_PREFIX": "0",
                    "M4_MODEL_RECEIPTS": str(self.root / "receipts.sqlite")}
        self.mocks.enter_context(patch.dict(provider.os.environ, self.env))
        self.verified = self.mocks.enter_context(patch.object(provider, "verified_weights"))
        self.mocks.enter_context(patch.object(torch.cuda, "is_available", return_value=True))
        self.count = self.mocks.enter_context(patch.object(torch.cuda, "device_count", return_value=1))
        self.bf16 = self.mocks.enter_context(patch.object(torch.cuda, "is_bf16_supported", return_value=True))
        self.tokenizer = Mock(eos_token_id=2)
        self.tokenizer.apply_chat_template.return_value = "native chat"
        self.tokenizer.encode.return_value = torch.tensor([[10, 11]])
        self.tokenizer.convert_tokens_to_ids.return_value = 3
        self.tokenizer.decode.side_effect = lambda ids, **_: "Hello" if 7 in ids else ""
        self.model = Mock(generation_config=SimpleNamespace(eos_token_id=[2, 3]))
        self.model.eval.return_value = self.model
        for factory, result in ((transformers.AutoTokenizer, self.tokenizer),
                                (transformers.AutoModelForCausalLM, self.model)):
            self.mocks.enter_context(patch.object(factory, "from_pretrained", return_value=result))

    def test_rejects_multiple_devices_or_missing_bf16_before_loading_weights(self):
        for count, bf16 in ((2, True), (1, False)):
            self.count.return_value, self.bf16.return_value = count, bf16
            with self.subTest(count=count, bf16=bf16), self.assertRaisesRegex(RuntimeError, "one visible BF16"):
                provider.create_app()
        self.verified.assert_not_called()

    def test_chat_template_token_limits_early_expiry_and_real_generated_receipt(self):
        def generate(ids, *, streamer, eos_token_id, **_):
            self.assertIn(3, eos_token_id)
            streamer.put(ids)
            for token in (7, 3):
                streamer.put(torch.tensor([token]))
            return torch.cat([ids, torch.tensor([[7, 3]])], dim=1)

        self.model.generate.side_effect = generate
        with TestClient(provider.create_app()) as client:
            self.verified.assert_called_once_with(Path("/model"), provider.INSTRUCT_MODEL)
            self.model.to.assert_called_once_with("cuda:0")
            raw = {"prompt": "title", "max_output": 256}
            self.assertEqual(client.post("/tokenize", json=raw).json(), {"input_tokens": 2})
            self.tokenizer.apply_chat_template.assert_called_once_with(
                [{"role": "user", "content": "title"}], tokenize=False, add_generation_prompt=True)
            messages, tools = [{"role": "system", "content": "research"}], [{"type": "function"}]
            tool_body = {"messages": messages, "tools": tools, "max_output": 128}
            self.assertEqual(client.post("/tokenize", json=tool_body).status_code, 200)
            self.tokenizer.apply_chat_template.assert_called_with(messages, tools=tools, tokenize=False, add_generation_prompt=True)
            self.assertEqual(client.post("/tokenize", json={**tool_body, "max_output": 129}).status_code, 422)
            request = {**raw, "request_id": str(uuid4()), "turn_expires_ms": 1}
            self.assertEqual(client.post("/generate", json=request).status_code, 412)
            self.model.generate.assert_not_called()
            request["turn_expires_ms"] = time.time_ns() // 1_000_000 + 30_000
            with patch.object(torch.Tensor, "to", autospec=True, return_value=self.tokenizer.encode.return_value) as move, \
                    self.assertLogs("uvicorn.error", level="INFO") as logs:
                reply = client.post("/generate", json=request)
            move.assert_called_once_with("cuda:0")
            self.assertEqual(reply.status_code, 200)
            chunks = [json.loads(line) for line in reply.text.splitlines()]
            self.assertEqual(chunks[0], {"text": "Hello"})
            usage = {"input_tokens": 2, "output_tokens": 2}
            self.assertEqual(chunks[-1], {"usage": usage, "ended_with_eos": True, "text_limit": False})
            self.assertRegex(" ".join(logs.output), r"local_model_finished [^\n]*first_text_ms=\d+")
            self.assertEqual(client.post("/receipts", json={"requests": [request["request_id"]]}).json(),
                             {request["request_id"]: usage})

    def test_default_cpu_worker_keeps_its_plain_prompt_and_limits(self):
        provider.os.environ.pop("M4_LOCAL_MODEL")
        with TestClient(provider.create_app()) as client:
            self.verified.assert_called_once_with(Path("/model"), provider.MODEL)
            self.model.to.assert_not_called()
            self.assertEqual(client.post("/tokenize", json={"prompt": "plain", "max_output": 128}).status_code, 200)
            self.tokenizer.apply_chat_template.assert_not_called()
            self.tokenizer.encode.assert_called_with("plain", add_special_tokens=False, return_tensors="pt")
            self.assertEqual(client.post("/tokenize", json={"prompt": "plain", "max_output": 129}).status_code, 422)


@unittest.skipUnless(torch is not None, "Needs the offline model worker image")
class IndependentBatchRowsTest(unittest.TestCase):
    def test_unequal_private_suffixes_stop_and_account_independently(self):
        from app.auth.openscience_m4_batch import generate_batch
        from threading import Event

        rows = []
        for ids, cap in [([1, 2, 3], 5), ([1, 2, 7, 8], 2), ([1, 2, 5, 6, 9], 5)]:
            stream = SimpleNamespace(ids=[])
            stream.append = stream.ids.extend
            rows.append(SimpleNamespace(ids=torch.tensor([ids]), prefix_length=2, cap=cap, eos=(99,),
                                        stream=stream, prefill=Mock(), stopped=Event(), finish=Mock()))
        cache = Mock()
        prefix = Mock()
        prefix.for_request.return_value = {"past_key_values": cache}

        def generate(ids, *, attention_mask, stopping_criteria, streamer, **kwargs):
            self.assertEqual(ids.tolist(), [[1, 2, 0, 0, 3], [1, 2, 0, 7, 8], [1, 2, 5, 6, 9]])
            self.assertEqual(attention_mask.tolist(), [[1, 1, 0, 0, 1], [1, 1, 0, 1, 1], [1, 1, 1, 1, 1]])
            streamer.put(ids)
            rows[2].stopped.set()
            streamer.put(torch.tensor([99, 12, 33]))
            self.assertEqual(stopping_criteria(ids, None).tolist(), [True, False, True])
            streamer.put(torch.tensor([0, 13, 0]))
            self.assertTrue(stopping_criteria(ids, None).all())

        model = Mock()
        model.generate.side_effect = generate
        generate_batch(model, prefix, "cpu", 0, rows)
        cache.batch_repeat_interleave.assert_called_once_with(3)
        self.assertEqual([r.stream.ids for r in rows], [[99], [12, 13], [33]])
        for row, expected in zip(rows, [(1, True), (2, False), (1, False)], strict=True):
            self.assertEqual(row.finish.call_count, 1)
            self.assertEqual(row.finish.call_args.args[1:], expected)


class BatchAdmissionTest(unittest.IsolatedAsyncioTestCase):
    async def test_expired_and_disconnected_waiters_never_reach_the_model(self):
        import asyncio
        from threading import Event
        from app.auth.openscience_m4_batch import GenerationRow, MicrobatchScheduler

        grouped = Mock()
        scheduler = MicrobatchScheduler(3, grouped)
        loop = asyncio.get_running_loop()
        rows = []
        for expires in (time.time_ns() // 1_000_000 - 1, 2**52, 2**52):
            rows.append(GenerationRow(SimpleNamespace(shape=(1, 5)), 0, True, 8, (2,), Event(),
                                      expires, None, Mock(), Mock(), Mock(), Mock(), loop.create_future()))
        rows[1].stopped.set()
        for row in rows:
            scheduler.submit(row)
        await scheduler.task
        self.assertEqual([r.admitted.result() for r in rows], [False, False, True])
        for row in rows[:2]:
            row.release.assert_called_once_with()
            row.single.assert_not_called()
        rows[2].single.assert_called_once_with()
        grouped.assert_not_called()
