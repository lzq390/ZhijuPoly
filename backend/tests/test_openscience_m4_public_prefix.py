"""The offline worker may clone only an exact, pinned public system prefix."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from app.auth import openscience_m4_provider as provider

try:
    import torch
except ImportError:
    torch = None


class ByteTokenizer:
    @staticmethod
    def encode(text, *, add_special_tokens, return_tensors):
        assert not add_special_tokens and return_tensors == "pt"
        return torch.tensor([list(text.encode())])


class CountingModel:
    def __init__(self):
        self.calls = 0

    def model(self, *, input_ids, use_cache):
        assert use_cache
        self.calls += 1
        layer = {"keys": input_ids.clone(), "values": input_ids.clone()}
        return SimpleNamespace(past_key_values=[layer])


@unittest.skipUnless(torch is not None, "Requires the offline CPU worker's PyTorch runtime")
class PublicResearchPrefixTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "public.txt"
        template = b"Public research directions. " * 60
        self.path.write_bytes(template)
        self.model = CountingModel()
        self.tokenizer = ByteTokenizer()
        pin = patch.object(provider, "PUBLIC_RESEARCH_PROMPT_SHA256", hashlib.sha256(template).hexdigest())
        pin.start()
        self.addCleanup(pin.stop)

    def build(self, reuse=True):
        return provider.PublicResearchPrefix(self.model, self.tokenizer, self.path, reuse=reuse)

    def test_changed_release_fails_before_prefill(self):
        self.path.write_bytes(self.path.read_bytes() + b"Altered")
        with self.assertRaisesRegex(ValueError, "Unexpected public"):
            self.build()
        self.assertEqual(self.model.calls, 0)

    def test_length_and_every_public_token_must_match(self):
        prefix = self.build()
        extend = torch.cat([prefix.tokens, torch.tensor([[1, 3]])], dim=1)
        self.assertGreater(prefix.tokens.shape[1], 512)
        self.assertEqual(prefix.tokens.shape[1] % 512, 0)
        self.assertTrue(prefix.for_request(extend))
        for short in (prefix.tokens, prefix.tokens[:, :-1]):
            self.assertEqual(prefix.for_request(short), {})
        for pos in (0, 511, prefix.tokens.shape[1] - 1):
            changed = extend.clone()
            changed[:, pos] += 1
            self.assertEqual(prefix.for_request(changed), {})
        self.assertEqual(self.model.calls, 1)

    def test_concurrent_private_mutations_do_not_reach_the_shared_template(self):
        prefix = self.build()
        original = prefix.cache[0]["keys"].clone()

        def mutate(suffix):
            with torch.inference_mode():
                ids = torch.cat([prefix.tokens, torch.tensor([[suffix]])], dim=1)
                layer = prefix.for_request(ids)["past_key_values"][0]
                layer["keys"].add_(suffix)
                layer["values"].add_(suffix)
                return layer

        with ThreadPoolExecutor(2) as threads:
            left, right = list(threads.map(mutate, [5, 9]))
        for field in ("keys", "values"):
            self.assertTrue(torch.equal(prefix.cache[0][field], original))
            self.assertTrue(torch.equal(left[field], original + 5))
            self.assertTrue(torch.equal(right[field], original + 9))
            self.assertEqual(len({x[field].data_ptr() for x in (left, right, prefix.cache[0])}), 3)
        self.assertEqual(self.model.calls, 1)

    def test_cold_reference_recomputes_only_matching_public_tokens(self):
        cold = self.build(reuse=False)
        self.assertIsNone(cold.cache)
        self.assertEqual(self.model.calls, 0)
        self.assertEqual(cold.for_request(cold.tokens[:, :-1]), {})
        hot = self.build()
        for suffix in (123, 88):
            ids = torch.cat([cold.tokens, torch.tensor([[suffix]])], dim=1)
            left = cold.for_request(ids)["past_key_values"][0]
            right = hot.for_request(ids)["past_key_values"][0]
            self.assertTrue(torch.equal(left["keys"], right["keys"]))
        self.assertEqual(self.model.calls, 3)
