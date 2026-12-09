"""Exercise ordering, full-denominator statistics and cleanup without any live site."""

from contextlib import contextmanager
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ci"))
import verify_openscience_ten_assistant_click as trial
import verify_openscience_twenty_interactive as twenty


class TenClickTrialTests(TestCase):
    def simulate(self, failing=None, slow_mode=None):
        with TemporaryDirectory() as tmp:
            path = Path(tmp)
            (path / "deployment").write_text("benchmark")
            (path / "images.json").write_text('{"ui_image":"ui","backend_image":"backend"}')
            out = path / "results"
            args = SimpleNamespace(state=path, output_dir=out, shared_output=path,
                                   storage_parent=path, backup_parent=path)
            steps = []

            @contextmanager
            def gate(*_):
                steps.append("open")
                try:
                    yield
                finally:
                    steps.append("close")

            def fake_run(command, *, stdout, **_):
                name = Path(stdout.name).stem
                steps.append(name)
                if command[0] == "node":
                    dest = Path(command[command.index("--output") + 1])
                    duration = 2001 if slow_mode and name.startswith(slow_mode + "-final") else 2000
                    records = {a: {"ok": True, "interactive_ms": duration} for a in "abcdefghij"}
                    if name == failing:
                        records["a"] = {"ok": False}
                        records["b"] = {"ok": False}
                    dest.write_text(json.dumps({"rounds": {phase: {"accounts":records} for phase in trial.PHASES}}))
                else:
                    if name == "prepare":
                        self.assertEqual(command[-4:], ["--parallel", "2", "--hold-seconds", "900"])
                    stdout.write("[]")
                return SimpleNamespace(returncode=int(name == failing))

            with (patch.object(trial, "isolated", return_value=({}, {"host_media": {}})),
                  patch.object(trial, "preflight", return_value={"ready": True, "blockers":[]}),
                  patch.object(trial, "device", return_value=1), patch.object(trial, "browser_gate", gate),
                  patch.object(trial.subprocess, "run", side_effect=fake_run)):
                if failing == "prepare":
                    with self.assertRaisesRegex(ValueError, "preparation failed"):
                        trial.run(args)
                else:
                    self.assertEqual(trial.run(args), failing is None and slow_mode != "isolated")
            result = json.loads((out / "summary.json").read_text())
            self.assertTrue(result["gate_closed"])
            return steps, result

    def test_seeds_precede_final_prepare_and_arms_are_interleaved(self):
        steps, report = self.simulate()
        self.assertEqual(steps, ["open", "seed-shared", "seed-isolated", "prepare", "shared-finalA", "isolated-finalA",
                                 "isolated-finalB", "shared-finalB", "shared-finalC", "isolated-finalC", "release", "close"])
        self.assertEqual(report["pooled"]["isolated"]["first"],
                         {"successful": 30, "planned": 30, "p95_all_ms": 2000, "within_2000ms": 30, "meets_2000ms": True})

    def test_failed_arm_stays_in_denominator_and_later_rounds_run(self):
        steps, report = self.simulate("isolated-finalB")
        self.assertEqual(steps[-4:], ["shared-finalC", "isolated-finalC", "release", "close"])
        self.assertFalse(report["steps"]["isolated-finalB"]["ok"])
        self.assertEqual(report["pooled"]["isolated"]["first"],
                         {"successful": 28, "planned": 30, "p95_all_ms": None, "within_2000ms": 28, "meets_2000ms": False})

    def test_partial_preparation_is_released_even_if_no_round_runs(self):
        steps, report = self.simulate("prepare")
        self.assertEqual(steps[-3:], ["prepare", "release", "close"])
        self.assertFalse(report["ok"])

    def test_complete_measurement_can_miss_isolated_latency_target(self):
        _, report = self.simulate(slow_mode="isolated")
        self.assertTrue(report["measurement_complete"])
        self.assertFalse(report["ok"])
        self.assertEqual(report["pooled"]["isolated"]["first"]["within_2000ms"], 0)
        self.assertFalse(report["pooled"]["isolated"]["first"]["meets_2000ms"])

    def test_shared_target_is_only_a_comparison(self):
        _, report = self.simulate(slow_mode="shared")
        self.assertTrue(report["measurement_complete"])
        self.assertTrue(report["ok"])
        self.assertFalse(report["pooled"]["shared"]["return"]["meets_2000ms"])

    def test_twenty_user_summary_counts_only_planned_owners_and_load(self):
        with TemporaryDirectory() as tmp:
            output = Path(tmp)
            # The overflow account has a result but the twentieth active account is missing.
            accounts = {tag: {"ok": True, "interactive_ms": 900} for tag in "abcdefghijklmnopqrsu"}
            for index, planned_users in enumerate((20, 1, 20), 1):
                sample = {"planned_users": planned_users, "rounds": {"first": {"accounts": accounts}}}
                (output / f"round-{index}-20.json").write_text(json.dumps(sample))
            result = twenty.summarize(output, 20)["first"]
            self.assertEqual(result, {"planned": 60, "successful": 38, "within_2s": 38, "p95_all_ms": None})
