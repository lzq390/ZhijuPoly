"""Recovery of a tool answer never promotes estimated token usage to actual usage."""
import sqlite3
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ci"))
from openscience_m4_tools_ledger import prediction_model_usage


class RecoveredUsageTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        receipts = self.root / "m4-model-receipts"
        receipts.mkdir()
        self.db = sqlite3.connect(receipts / "receipts.sqlite")
        self.addCleanup(self.db.close)
        self.model = "deepseek-v4-flash-agent"
        self.db.executescript("""
            CREATE TABLE receipts(request_id PRIMARY KEY, input_tokens, output_tokens);
            CREATE TABLE deepseek_provider_receipts(request_id PRIMARY KEY, upstream_request_id, model);
            INSERT INTO receipts VALUES('first',103,21);
        """)
        with self.db:
            self.db.execute("INSERT INTO deepseek_provider_receipts VALUES('first','remote',?)", (self.model,))
        self.call = dict(owner="owner", login="login", session="session", turn="turn", recovered_model_request="last")
        self.actual = dict(owner_id="owner", workspace_user_id="workspace", login_id="login", workspace_session="session",
                           turn_id="turn", model=self.model, request_id="first", settlement="actual", input_tokens=103, output_tokens=21)
        self.estimate = dict(self.actual, request_id="last", settlement="estimated", input_tokens=None, output_tokens=None,
                             reason="upstream_unavailable", estimated_tokens=46715, reserved_tokens=46715)

    def usage(self, call, pending):
        return prediction_model_usage(self.root, [self.actual, pending], call, self.model, "workspace")

    def test_exact_failure_identity_and_usage_are_separate(self):
        summary = self.usage(self.call, self.estimate)
        self.assertEqual((summary["model_receipts"], summary["model_input_tokens"], summary["model_output_tokens"]), (1, 103, 21))
        self.assertEqual((summary["model_estimates"], summary["model_estimated_tokens"]), (1, 46715))
        self.assertEqual(summary["upstream_request_ids"], {"first": "remote"})

    def test_estimate_requires_the_same_recovered_request_and_owner(self):
        for change in ({"request_id": "another"}, {"owner_id": "another"}, {"workspace_session": "another"},
                       {"turn_id": "another"}, {"reason": "missing_usage"}, {"estimated_tokens": 1}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.usage(self.call, dict(self.estimate, **change))
        with self.assertRaises(ValueError):
            self.usage(dict(self.call, recovered_model_request=None), self.estimate)

    def test_existing_supplier_receipt_must_be_reconciled(self):
        with self.db:
            self.db.execute("INSERT INTO deepseek_provider_receipts VALUES('last','another',?)", (self.model,))
        with self.assertRaisesRegex(ValueError, "supplier receipt"):
            self.usage(self.call, self.estimate)
