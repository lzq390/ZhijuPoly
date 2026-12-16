import sys
from pathlib import Path
from unittest import TestCase

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ci"))
from benchmark_station_soak import summary


class StationSoakMetricsTest(TestCase):
    def test_deadline_ranks_failures_after_all_valid_outcomes(self):
        rows = [{"scheduled_ms": float(i), "ms": float(i), "queue_ms": 0, "status": 200, "error": ""} for i in range(1, 21)]
        rows[0].update(error="wrong_content", status=200)
        self.assertEqual(summary(rows)["p95_correct_all_ms"], 20.0)
        self.assertEqual(summary(rows)["p95_ms"], 19.0)
        rows[1].update(error="missed_slot", status=0)
        self.assertIsNone(summary(rows)["p95_correct_all_ms"])
        self.assertIsNone(summary([])["p95_correct_all_ms"])
