from concurrent.futures import ThreadPoolExecutor
from itertools import count
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ci"))
import verify_station_rf_wave as rf


SPLIT = dict(compute_slot_ms=4.5012, compute_queue_ms=0, authorization_ms=1, metering_ms=2)


class StationRFTest(TestCase):
    def wave(self, split, *, require=False, receipt_changes=None, predicted=23.5, receipts=1):
        """Run the real worker and reporting path with no sockets or database."""
        payload = dict(predictions={rf.PROPERTY: predicted}, query_time_ms=17, queue_wait_ms=7,
                       execution_ms=9, **split)
        actor = SimpleNamespace(owner="owner-a", index=0, headers={})

        def ledger(pg, sql, spec, database):
            self.assertEqual(database, "nexpoly_deploy_m6")
            for key in rf.SPLIT_TIMINGS:
                self.assertIn(f"->'{key}'", sql)
            receipt = dict(key_hash=spec["hashes"][0], owner_user_id=actor.owner, operation_id="op-a",
                           state="succeeded", qualified=True, settlements=1, predictions=payload["predictions"],
                           server_ms=payload["query_time_ms"], events={"settle": 100}, **split)
            receipt.update(receipt_changes or {})
            return [[receipt] * receipts]

        with (TemporaryDirectory() as folder, ThreadPoolExecutor(1) as pool,
              patch.object(rf, "StationLogin") as client, patch.object(rf, "query", ledger),
              patch.object(rf, "epoch_ms", side_effect=count(1000, 1000)), patch("builtins.print")):
            response = client.return_value.getresponse.return_value
            response.status = 200
            response.getheader.return_value = "op-a"
            response.read.return_value = json.dumps(payload).encode()
            args = SimpleNamespace(output=Path(folder), station=None, station_origin=None, require_split=require)
            passed = rf.run_wave(args, pool, [actor], None, "offline", {rf.SMILES[0]: 23.5})
            report = json.loads((args.output / "rf-offline.json").read_text())
            client.return_value.request.assert_called_once()
        row = report["rows"][0]
        self.assertNotIn("_timings", row)
        self.assertNotIn("receipt_id", row)
        self.assertEqual(passed, row["ok"])
        return row, report["summary"]

    def test_legacy_preserves_fifo_and_occupied_time(self):
        row, summary = self.wave({})
        self.assertTrue(row["ok"])
        self.assertEqual(summary["queue_wait_ms_p95"], 7)
        self.assertEqual(summary["occupied_ms_p95"], 10)
        self.assertEqual(summary["execution_ms_p95"], 9)
        self.assertEqual(summary["split_rows"], 0)
        for key in SPLIT:
            self.assertNotIn(key, row)
            self.assertIsNone(summary[key + "_p95"])

    def test_require_split_fails_without_erasing_successful_charge(self):
        row, summary = self.wave({}, require=True)
        self.assertFalse(row["ok"])
        self.assertTrue(row["charged_once"])
        self.assertEqual(summary["matched_settlements"], 1)
        self.assertEqual(summary["timing_errors"], {"missing_split_timing": 1})

    def test_split_does_not_replace_the_original_queue(self):
        for require in (True, False):
            row, summary = self.wave(SPLIT, require=require)
            self.assertTrue(row["ok"])
            self.assertEqual(summary["require_split"], require)
            self.assertEqual(summary["split_rows"], 1)
            self.assertEqual(row["queue_wait_ms"], 7)
            self.assertEqual(row["occupied_ms"], 10)
            for key, value in SPLIT.items():
                self.assertEqual(row[key], round(value, 3))
                self.assertEqual(summary[key + "_p50"], row[key])
                self.assertEqual(summary[key + "_p95"], row[key])

    def test_partial_and_malformed_split_are_rejected_even_if_optional(self):
        for key in SPLIT:
            incomplete = dict(SPLIT)
            incomplete.pop(key)
            self.assertEqual(self.wave(incomplete)[0]["timing_error"], "invalid_split_timing")
        for value in (-0.00001, False, True, "1", None, float("nan"), float("inf")):
            with self.subTest(value=value):
                row, summary = self.wave(dict(SPLIT, authorization_ms=value))
                self.assertFalse(row["ok"])
                self.assertEqual(summary["split_rows"], 0)
                self.assertEqual(row["timing_error"], "invalid_split_timing")

    def test_ledger_timings_must_match_before_rounding(self):
        row, _ = self.wave(SPLIT, receipt_changes={"compute_slot_ms": 4.5013})
        self.assertEqual(row["timing_error"], "split_timing_mismatch")
        row, _ = self.wave({}, receipt_changes=SPLIT)
        self.assertEqual(row["timing_error"], "missing_split_timing")
        row, _ = self.wave(SPLIT, receipt_changes={"server_ms": 6})
        self.assertEqual(row["timing_error"], "negative_occupied_ms")

    def test_timings_cannot_override_reference_owner_or_settlement(self):
        self.assertFalse(self.wave(SPLIT, predicted=24)[0]["ok"])
        for receipts in (0, 2):
            self.assertFalse(self.wave(SPLIT, receipts=receipts)[0]["ok"])
        for change in ({"owner_user_id": "owner-b"}, {"operation_id": "op-b"}, {"settlements": 2},
                       {"qualified": False}, {"state": "reserved"}, {"predictions": {rf.PROPERTY: 23}}):
            with self.subTest(change=change):
                row, summary = self.wave(SPLIT, require=True, receipt_changes=change)
                self.assertFalse(row["ok"])
                self.assertEqual(summary["matched_settlements"], 0)
                self.assertEqual(summary["verified_predicted_values"], 0)

    def test_percentiles_use_all_planned_attempts_and_nearest_rank(self):
        rows = [dict(ok=i <= 19, ms=i, compute_slot_ms=i * 0.5) for i in range(1, 21)]
        summary = rf.timing_summary(rows, True)
        self.assertEqual(summary["ms_p50"], 10)
        self.assertEqual(summary["compute_slot_ms_p95"], 9.5)
        rows[18]["ok"] = False
        self.assertIsNone(rf.timing_summary(rows, True)["compute_slot_ms_p95"])
