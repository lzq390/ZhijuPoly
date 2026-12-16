"""Ordinary model chat must not enter a native tool or reserve any quota."""
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ci"))
from openscience_m4_ledger import check_plain_tool_activity, match_provider_receipts


class OrdinaryChatLedgerTests(unittest.TestCase):
    def setUp(self):
        self.prior = dict(session_tool_operations=0, tool_operations=47, prediction_quota_operations=39, quota_reservations=49)

    def test_prior_settled_or_released_calls_do_not_contaminate_the_window(self):
        self.assertEqual(check_plain_tool_activity(self.prior, self.prior), dict.fromkeys(self.prior, 0))

    def test_each_native_trace_independently_fails_the_window(self):
        for key in self.prior:
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "ordinary chat"):
                check_plain_tool_activity(self.prior, {**self.prior, key: self.prior[key] + 1})

    def test_remote_receipt_binds_one_provider_completion_to_one_local_request(self):
        model = "deepseek-v4-flash-agent"
        rows = [dict(request_id="request-a", model=model, input_tokens=103, output_tokens=21)]
        with TemporaryDirectory() as directory:
            receipts = Path(directory) / "m4-model-receipts"
            receipts.mkdir()
            connection = sqlite3.connect(receipts / "receipts.sqlite")
            self.addCleanup(connection.close)
            with connection:
                connection.execute("CREATE TABLE receipts(request_id PRIMARY KEY, input_tokens, output_tokens)")
                connection.execute("CREATE TABLE deepseek_provider_receipts(request_id PRIMARY KEY, upstream_request_id, model)")
                connection.execute("INSERT INTO receipts VALUES('request-a', 103, 21)")
            with self.assertRaisesRegex(ValueError, "Missing"):
                match_provider_receipts(directory, rows)
            with connection:
                connection.execute("INSERT INTO deepseek_provider_receipts VALUES('request-a', 'remote-a', ?)", (model,))
            seen = {}
            self.assertEqual(match_provider_receipts(directory, rows, upstream_ids=seen), 1)
            self.assertEqual(seen, {"request-a": "remote-a"})
            for table, column, value in [
                ("deepseek_provider_receipts", "upstream_request_id", None),
                ("deepseek_provider_receipts", "model", "qwen2.5-7b"),
                ("receipts", "output_tokens", 20),
            ]:
                with self.subTest(column=column):
                    original = connection.execute(f"SELECT {column} FROM {table}").fetchone()[0]
                    with connection:
                        connection.execute(f"UPDATE {table} SET {column}=?", (value,))
                    with self.assertRaises(ValueError):
                        match_provider_receipts(directory, rows)
                    with connection:
                        connection.execute(f"UPDATE {table} SET {column}=?", (original,))
            with connection:
                connection.execute("INSERT INTO receipts VALUES('request-b', 111, 19)")
                connection.execute("INSERT INTO deepseek_provider_receipts VALUES('request-b', 'remote-a', ?)", (model,))
            with self.assertRaisesRegex(ValueError, "reused"):
                match_provider_receipts(directory, rows)
