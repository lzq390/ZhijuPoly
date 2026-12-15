"""Configuration tests for the private DeepSeek relay. No network access."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from openscience_m4_deepseek_egress import proxy_for_egress


class DeepSeekProxyTest(unittest.TestCase):
    def test_dedicated_proxy_has_priority_and_no_proxy_is_optional(self):
        self.assertIsNone(proxy_for_egress({}))
        env = {"http_proxy": "http://localhost:3128/"}
        self.assertEqual(proxy_for_egress(env).hostname, "localhost")
        env["HTTP_PROXY"] = "http://[::1]:8080"
        self.assertEqual(proxy_for_egress(env).hostname, "::1")
        env["OPENSCIENCE_M4_DEEPSEEK_PROXY"] = "http://127.0.0.1:1080"
        proxy = proxy_for_egress(env)
        self.assertEqual((proxy.hostname, proxy.port), ("127.0.0.1", 1080))

    def test_bad_proxy_never_falls_back_to_a_direct_connection_or_another_proxy(self):
        for value in ("", "127.0.0.1:3128", "http:///localhost:3128", "https://localhost:3128",
                      "http://example.com:3128", "http://user:pass@localhost:3128",
                      "http://localhost:3128/api", "http://localhost:3128?a", "http://localhost:3128#b",
                      "http://localhost", "http://localhost:0", "http://localhost:65536"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "loopback HTTP"):
                proxy_for_egress({"OPENSCIENCE_M4_DEEPSEEK_PROXY": value, "HTTP_PROXY": "http://localhost:8080"})
        with self.assertRaisesRegex(ValueError, "loopback HTTP"):
            proxy_for_egress({"HTTP_PROXY": "localhost:8080"})


if __name__ == "__main__":
    unittest.main()
