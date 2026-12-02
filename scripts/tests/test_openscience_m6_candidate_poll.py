"""A foreground disk confirmation can service only an overlapping background poll."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, redirect_stderr
from datetime import datetime, timedelta, timezone
import io
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import Mock, patch

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(SCRIPTS), str(SCRIPTS.parent / "ops/openscience-per-user-dev")]
import candidate_water as host


class CandidatePollTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.policy = dict(filesystem_uuid="host", low_bytes=20, recover_bytes=30)
        self.claim = dict(phase="src", deployment="deploy", registry_sha256="registry",
                          filesystem_uuids={"a": "disk-a", "b": "disk-b"})
        self.registry = Mock(root=self.root, data={
            "disk_watermark": self.policy, "native_claim": self.claim,
            "candidate_owners": {"a": {"uid": 21}, "b": {"uid": 22}},
        })
        self.pool = host.CandidatePool(self.registry, self.policy)
        self.pool.control.mkdir()
        host.water_monitor.publish(self.pool.control / "installed.json", dict(claim=self.claim, filesystem_uuid="host"))
        self.path = self.pool.control / "state.json"
        self.space = dict(filesystem_uuid="host", filesystem_type="ext4", total_bytes=100, available_bytes=50)
        self.rows = {
            role: dict(uid=uid, filesystem_uuid="disk-" + role, user_hard_bytes=2_000_000_000,
                       group_gate="open", group_hard_kib=0, group_hard_inodes=0)
            for role, uid in (("a", 21), ("b", 22))
        }

    def publish(self, **changes):
        row = dict(**self.policy, configured=True, reason=None, state="normal", write_allowed=True,
                   available_bytes=50, environment="deploy-m6",
                   deployment="deploy", workspaces=self.rows, last_transition=None,
                   sampled_at=datetime.now(timezone.utc).isoformat())
        host.water_monitor.publish(self.path, {**row, **changes})

    def test_concurrent_foreground_sample_satisfies_one_background_tick(self):
        self.publish()
        entered = threading.Event()
        version = host.state_version

        def signal_entry(path):
            result = version(path)
            entered.set()
            return result

        with (
            patch.object(host, "state_version", side_effect=signal_entry),
            patch.object(host, "polling", return_value=True),
            patch.object(host.CandidatePool, "space", return_value=self.space),
            patch.object(host.CandidatePool, "guest", return_value=dict(workspaces=self.rows, errors={})) as guest,
            ThreadPoolExecutor(max_workers=1) as workers,
        ):
            with host.water_monitor.locked(self.pool.control):
                waiter = workers.submit(host.poll_sample, self.registry)
                self.assertTrue(entered.wait(timeout=3))
                self.assertTrue(host.observe(self.pool)["write_allowed"])
            delay = waiter.result(timeout=3)
            self.assertGreater(delay, 0)
            self.assertLessEqual(delay, host.water_monitor.CADENCE_SECONDS)
            self.assertEqual([c.args[0] for c in guest.call_args_list], ["inspect", "open"])
            host.command(self.registry, "sample", self.policy)
            self.assertEqual([c.args[0] for c in guest.call_args_list], ["inspect", "open"] * 2)

    def test_missing_unchanged_stale_faulted_or_mismatched_state_requires_full_poll(self):
        stale = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat()
        for reason, replace, active, free in (
            ("missing", None, True, 50),
            ("unchanged", None, True, 50),
            ("stale", {"sampled_at": stale}, True, 50),
            ("unavailable", {"state": "unavailable", "write_allowed": False}, True, 50),
            ("stopped", {}, False, 50),
            ("threshold changed", {"low_bytes": 19}, True, 50),
            ("other deployment", {"deployment": "other"}, True, 50),
            ("other disk", {"workspaces": {"a": self.rows["b"], "b": self.rows["b"]}}, True, 50),
            ("new low water", {}, True, 20),
        ):
            with self.subTest(reason=reason):
                self.publish()
                if reason == "missing":
                    self.path.unlink()

                @contextmanager
                def acquired(root):
                    if replace is not None:
                        self.publish(**replace)
                    yield

                with (
                    patch.object(host.water_monitor, "locked", side_effect=acquired),
                    patch.object(host, "polling", return_value=active),
                    patch.object(host.CandidatePool, "space", return_value={**self.space, "available_bytes": free}),
                    patch.object(host, "observe") as observe,
                ):
                    self.assertEqual(host.poll_sample(self.registry), host.water_monitor.CADENCE_SECONDS)
                    observe.assert_called_once()

    def test_five_second_lock_wait_uses_time_since_confirmation_for_the_next_tick(self):
        self.publish(sampled_at=datetime.fromtimestamp(105, timezone.utc).isoformat())
        with (
            patch.object(host.time, "time", return_value=105.25),
            patch.object(host.time, "monotonic", return_value=1005.25),
            patch.object(host.CandidatePool, "space", return_value=self.space),
        ):
            self.assertEqual(host.next_poll_after_confirmation(self.pool, self.path, 100, 1000), 1.75)
            # A backward wall-clock step must not extend a sample already more than two seconds old.
            self.assertIsNone(host.next_poll_after_confirmation(self.pool, self.path, 100, 990))

    def test_unexpected_poll_error_is_reported_and_the_next_tick_still_runs(self):
        stop = threading.Event()
        ticks = []

        @contextmanager
        def locked_registry(root, create, *, operation=None):
            self.assertEqual(operation, "check-write")
            yield self.registry

        def poll_sample(registry):
            ticks.append(registry)
            if len(ticks) == 1:
                raise TypeError("unexpected state value")  # Not one of the usual monitor errors.
            stop.set()
            return 0

        with patch.object(host, "poll_sample", poll_sample), patch.object(host.water_monitor, "CADENCE_SECONDS", 0.01), \
                redirect_stderr(io.StringIO()) as log:
            host._poll(self.root, stop, locked_registry)
        self.assertEqual(ticks, [self.registry, self.registry])
        self.assertIn("Candidate host watermark poll failed: TypeError", log.getvalue())
