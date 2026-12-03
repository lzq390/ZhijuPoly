"""Ordinary model chat must not enter a native tool or reserve any quota."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ci"))
from openscience_m4_ledger import check_plain_tool_activity


class OrdinaryChatLedgerTests(unittest.TestCase):
    def setUp(self):
        self.prior = dict(session_tool_operations=0, tool_operations=47, prediction_quota_operations=39, quota_reservations=49)

    def test_prior_settled_or_released_calls_do_not_contaminate_the_window(self):
        self.assertEqual(check_plain_tool_activity(self.prior, self.prior), dict.fromkeys(self.prior, 0))

    def test_each_native_trace_independently_fails_the_window(self):
        for key in self.prior:
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "ordinary chat"):
                check_plain_tool_activity(self.prior, {**self.prior, key: self.prior[key] + 1})
