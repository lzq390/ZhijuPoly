import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ci"))
from benchmark_station_soak import scheduled_slots, summary
from verify_openscience_mixed_rounds import (
    model_windows,
    metrics,
    reconcile_workload,
    rf_coverage,
    summarize,
    verdict,
    ENTRY_STAGES,
    PHASES,
    TAGS,
)


class MixedRoundsTest(TestCase):
    def test_phase_waves_deduplicate_owners_and_exclude_background_and_http_only_from_foreground(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            output = root / "mixed-browser"
            output.mkdir()
            waves = root / "model-waves"
            for i in range(1, 4):
                for phase in PHASES:
                    label = f"r{i}-{phase}"
                    real = label in {"r1-first", "r1-return"}
                    start = 100 if real else 500
                    accounts = [{"tag": tag, "start_ms": start, "post_ms": 100} for tag in TAGS]
                    accounts[0]["terminal_epoch_ms"] = start + 100
                    physical = None if label == "r1-strict" else real
                    rows = [{"request_fingerprint": label, "physical_prefill_epoch_ms": 110,
                             "physical_finish_epoch_ms": 145, "background": physical is False}]
                    if physical is None:
                        rows[0].pop("background")
                    pin = {"container": "worker", "model": "test", "model_manifest_sha256": "pinned"}
                    model = {"run": label, "planned": 20, "status": "measured", "ended": True, "accounts": accounts,
                             "worker_before": pin, "worker_after": pin,
                             "ledger": {"per_owner": {"a": {"rows": rows}}}}
                    f = root / "model-20-final.json" if label == "r1-first" else waves / label / "model-20-final.json"
                    f.parent.mkdir(parents=True, exist_ok=True)
                    f.write_text(json.dumps(model))
                    rf = [{"tag": tag, "sent_epoch_ms": 110, "completed_epoch_ms": 155} for tag in TAGS]
                    (root / f"rf-{label}.json").write_text(json.dumps({"rows": rf}))
            accounts = {tag: {"ok": False} for tag in TAGS}
            accounts["a"]["click_epoch_ms"] = 142
            accounts["b"]["click_epoch_ms"] = 145
            (output / "r1-ordinary.json").write_text(json.dumps({
                "planned_users": 20, "mode": "isolated", "login_preload": True, "rounds": {"return": {"accounts": accounts}}
            }))
            first = root / "model-20-final.json"
            reconcile_workload(output, first, phase_models=waves)
            report = json.loads((output / "workload-overlap-phases.json").read_bytes())
            result = next(r for r in report["phases"] if r["phase"] == "return" and r["round"] == 1)
            self.assertEqual(report["model_wave_count"], 9)
            self.assertEqual((result["during_confirmed_native_and_rf"], result["during_physical_foreground_and_rf"],
                              result["during_confirmed_native_and_rf_without_foreground"]), (2, 1, 1))
            point = result["points"][0]
            self.assertEqual((point["model_pending"], point["model_pending_with_observed_terminal"],
                              point["model_worker_foreground"], point["model_worker_background"]), (20, 1, 1, 1))
            self.assertEqual(point["model_worker_foreground_waves"], ["r1-first", "r1-return"])
            self.assertFalse((output / "workload-overlap.json").exists())
            (waves / "r1-return/model-20-final.json").write_bytes(first.read_bytes())
            with self.assertRaisesRegex(ValueError, "duplicated model wave"):
                reconcile_workload(output, first, phase_models=waves)

    def test_per_round_tail_is_reported_separately_from_the_original_pooled_target(self):
        samples = [{"recorded": True} for _ in TAGS]
        phases = {
            p: {
                "all": {"p95_correct_all_ms": 1700},
                "rounds": [{"p95_correct_all_ms": 1800, "accounts": samples} for _ in range(3)],
            }
            for p in PHASES
        }
        phases["return"]["rounds"][1]["p95_correct_all_ms"] = 2001
        business = {"planned": 2000, "all_steady": {"n": 2000}, "browser_finished_observed": True}
        report = verdict(phases, business, {n: 0 for n in range(7)})
        self.assertTrue(report["measurement_complete"])
        self.assertTrue(report["strict_slo_met"])
        self.assertFalse(report["every_round_slo_met"])
        self.assertFalse(report["all_three_entries_every_round_passed"])
        self.assertTrue(report["slo_met"])
        self.assertTrue(report["ok"])
        phases["return"]["all"]["p95_correct_all_ms"] = 2100
        self.assertFalse(verdict(phases, business, {n: 0 for n in range(7)})["overall_ok"])
        samples[0]["recorded"] = False
        self.assertFalse(verdict(phases, business, {})["measurement_complete"])

    def test_login_acceptance_requires_nine_round_results_and_complete_entry_traces(self):
        accounts = [{"recorded": True} for _ in TAGS]
        phases = {
            p: {"all": {"p95_correct_all_ms": 1500},
                "rounds": [{"p95_correct_all_ms": 1500, "accounts": accounts,
                            **{key: {"successful": 20} for key in ENTRY_STAGES}}
                           for _ in range(3)]}
            for p in PHASES
        }
        business = {"planned": 60, "all_steady": {"n": 60}, "browser_finished_observed": True}
        steps = {n: 0 for n in range(7)}
        self.assertTrue(verdict(phases, business, steps)["all_three_entries_every_round_passed"])
        last = phases["strict"]["rounds"][-1]
        last["p95_correct_all_ms"] = 2001
        self.assertFalse(verdict(phases, business, steps)["all_three_entries_every_round_passed"])
        self.assertFalse(verdict(phases, business, steps, entry_timing=True)["ok"])
        self.assertTrue(verdict(phases, business, steps)["ok"])
        last["p95_correct_all_ms"] = 2000
        last["editor_focus_ms"]["successful"] = 19
        self.assertFalse(verdict(phases, business, steps)["all_three_entries_every_round_passed"])

    def test_all_owners_finish_the_slot_in_progress_at_browser_completion(self):
        with TemporaryDirectory() as folder:
            p = Path(folder, "finished")
            self.assertEqual(scheduled_slots(100, 3, 10, p), 10)
            p.touch()
            os.utime(p, (105, 105))
            self.assertEqual(scheduled_slots(100, 3, 10, p), 2)
            os.utime(p, (106.1, 106.1))
            self.assertEqual(scheduled_slots(100, 3, 10, p), 3)

    def test_missing_attempts_remain_in_the_success_latency_denominator(self):
        samples = [{"ok": True, "latency_ms": i, "click_epoch_ms": None} for i in range(1, 21)]
        samples[0]["ok"] = False
        self.assertEqual(metrics(samples)["p95_correct_all_ms"], 20)
        samples[1]["ok"] = False
        self.assertIsNone(metrics(samples)["p95_correct_all_ms"])
        partial = [{"scheduled_ms": 10, "queue_ms": 0, "ms": 10, "status": 200, "error": ""}] * 18
        self.assertIsNone(summary(partial, planned=20)["p95_correct_all_ms"])

    def test_missing_browser_round_preserves_all_twenty_scheduled_accounts(self):
        with TemporaryDirectory() as folder:
            out = Path(folder)
            records = {tag: {"ok": True, "interactive_ms": 100, "click_epoch_ms": 10000,
                             "verification_request_start_ms": 15, "verified_session_list_ms": 85} for tag in TAGS}
            del records["a"]["verification_request_start_ms"]
            (out / "r1-ordinary.json").write_text(
                json.dumps(
                    {
                        "mode": "isolated",
                        "planned_users": 20,
                        "login_preload": True,
                        "rounds": {"first": {"accounts": records}},
                    }
                )
            )
            result = summarize(out)
            first_round = result["first"]["rounds"][0]
            self.assertEqual(first_round["click_to_latest_list_ms"]["p95_correct_all_ms"], 85)
            self.assertEqual(first_round["latest_list_request_ms"]["p95_correct_all_ms"], 70)
            self.assertEqual(first_round["latest_list_request_ms"]["successful"], 19)
            self.assertIsNone(result["first"]["latest_list_request_ms"]["p95_correct_all_ms"])
            self.assertEqual(result["first"]["all"]["planned"], 60)
            self.assertEqual(result["first"]["all"]["successful"], 20)
            self.assertIsNone(result["first"]["all"]["p95_correct_all_ms"])
            self.assertEqual(result["return"]["all"]["successful"], 0)
            self.assertEqual(result["strict"]["all"]["planned"], 60)

    def test_common_launch_timestamp_is_not_accepted_as_request_overlap(self):
        with TemporaryDirectory() as folder:
            rf = Path(folder, "rf.json")
            rf.write_text(
                json.dumps({"rows": [{"tag": "a", "sent_epoch_ms": 100, "completed_epoch_ms": 200}]})
            )
            result = rf_coverage(
                [
                    {"role": "a", "click_epoch_ms": 190, "latency_ms": 30},
                    {"role": "b", "click_epoch_ms": 200, "latency_ms": 20},
                ],
                rf,
            )
            self.assertEqual(result["observed_clicks"], 2)
            self.assertEqual(result["click_during_any_rf"], 1)
            self.assertEqual(result["click_during_own_rf"], 1)
            self.assertEqual(result["click_during_all_20_rf"], 0)

    def test_failed_history_observation_cannot_extend_a_returned_post(self):
        model = {
            "run": "trial",
            "wave_start": "start",
            "accounts": [
                {
                    "tag": tag,
                    "start_ms": 100,
                    "post_ms": 50,
                    "http": 200,
                    "verdict": "no_terminal_reply_at_deadline",
                }
                for tag in TAGS
            ],
        }
        history = {
            "source_run": "trial",
            "wave_start": "start",
            "accounts": [{"tag": "a", "terminal_epoch_ms": 130}],
        }
        native, http, _, sources = model_windows(model, history)
        self.assertEqual(native[0], ("a", 100, 130))
        self.assertEqual(http[0], ("a", 100, 150))
        self.assertEqual(native[1], ("b", 100, 150))
        self.assertEqual(sources["client_response_upper_bound"], 19)
        with self.assertRaises(ValueError):
            model_windows(model, dict(history, source_run="different"))

    def test_joint_coverage_requires_both_requests_open_at_that_exact_click(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            out = root / "mixed"
            out.mkdir()
            models = [{"tag": t, "start_ms": 100, "terminal_epoch_ms": 160} for t in TAGS]
            (root / "model.json").write_text(json.dumps({"accounts": models}))
            rf = [{"tag": t, "sent_epoch_ms": 145, "completed_epoch_ms": 200} for t in TAGS]
            for i in range(1, 4):
                for phase in ("first", "return", "strict"):
                    (root / f"rf-r{i}-{phase}.json").write_text(json.dumps({"rows": rf}))
            accounts = {
                t: {"ok": True, "click_epoch_ms": 140 if t == "a" else 150 if t == "b" else 175}
                for t in TAGS
            }
            (out / "r1-ordinary.json").write_text(
                json.dumps(
                    {
                        "planned_users": 20,
                        "mode": "isolated",
                        "login_preload": True,
                        "rounds": {"first": {"accounts": accounts}},
                    }
                )
            )
            reconcile_workload(out, root / "model.json")
            phase = json.loads((out / "workload-overlap.json").read_text())["phases"][0]
            self.assertEqual((phase["during_model"], phase["during_rf"], phase["during_both"]), (2, 19, 1))
            self.assertEqual(phase["during_all20_both"], 1)
