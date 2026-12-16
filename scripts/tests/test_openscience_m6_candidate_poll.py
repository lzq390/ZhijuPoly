"""Overlapping admissions and polls share one kernel confirmation, with a live disk check per caller."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, redirect_stderr
from datetime import datetime, timedelta, timezone
import fcntl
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
        self.registry.quota_keys.return_value = ["deploy-m6/a", "deploy-m6/b"]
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
            self.assertEqual([c.args[0] for c in guest.call_args_list], ["open"])
            host.command(self.registry, "sample", self.policy)
            self.assertEqual([c.args[0] for c in guest.call_args_list], ["open", "open"])

    def test_five_overlapping_admissions_share_one_kernel_probe_and_restat_for_each_handoff(self):
        self.publish()
        barrier = threading.Barrier(6)
        lock = host.water_monitor.locked

        @contextmanager
        def contended(root):
            barrier.wait(timeout=3)
            with lock(root) as acquired:
                yield acquired

        def admit():
            def handoff():
                with (self.pool.control / "monitor.lock").open("a") as fd, self.assertRaises(BlockingIOError):
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return host.command(self.registry, "sample", self.policy, on_normal=handoff)

        with (
            patch.object(host.water_monitor, "locked", side_effect=contended),
            patch.object(host, "polling", return_value=True),
            patch.object(host.CandidatePool, "space", return_value=self.space) as space,
            patch.object(host.CandidatePool, "guest", return_value=dict(workspaces=self.rows, errors={})) as guest,
            ThreadPoolExecutor(max_workers=5) as workers,
        ):
            requests = [workers.submit(admit) for _ in range(5)]
            barrier.wait(timeout=3)
            results = [future.result(timeout=3) for future in requests]
            self.assertTrue(all(state["write_allowed"] for state in results))
            self.assertEqual(len({state["sampled_at"] for state in results}), 1)
            guest.assert_called_once_with("open")
            # The confirming caller checks before and after opening the guest
            # gates. Even the four callers sharing its result inspect the host.
            self.assertGreaterEqual(space.call_count, 6)

    def test_overlapping_write_at_low_water_blocks_every_kernel_gate(self):
        self.publish()
        @contextmanager
        def concurrent_confirmation(root):
            self.publish()
            yield

        closed = {r: {**row, "group_gate": "block", "group_hard_kib": 1, "group_hard_inodes": 1}
                  for r, row in self.rows.items()}
        with (
            patch.object(host.water_monitor, "locked", side_effect=concurrent_confirmation),
            patch.object(host, "polling", return_value=True),
            patch.object(host.CandidatePool, "space", return_value={**self.space, "available_bytes": 20}),
            patch.object(host.CandidatePool, "guest", return_value=dict(workspaces=closed, errors={})) as guest,
        ):
            handoff = Mock()
            result = host.command(self.registry, "sample", self.policy, on_normal=handoff)
            self.assertFalse(result["write_allowed"])
            self.assertEqual(result["state"], "low")
            guest.assert_called_once_with("block")
            handoff.assert_not_called()

    def test_cold_admission_waiting_for_the_lifecycle_lock_respects_its_original_scope_and_deadline(self):
        origin = host.confirmation_origin(self.root)
        other = host.confirmation_origin(self.root / "other-registry")
        with (
            patch.object(host, "polling", return_value=True),
            patch.object(host.CandidatePool, "space", return_value=self.space),
            patch.object(host.CandidatePool, "guest", return_value=dict(workspaces=self.rows, errors={})) as guest,
        ):
            # The normal sample was published during this cold request, before
            # its lifecycle lock became available. The host still gets restatted.
            self.publish()
            self.assertTrue(host.command(self.registry, "sample", self.policy, since=origin)["write_allowed"])
            guest.assert_not_called()
            self.assertTrue(host.command(self.registry, "sample", self.policy, since=other)["write_allowed"])
            guest.assert_called_once_with("open")
            guest.reset_mock()
            old = (datetime.now(timezone.utc) - timedelta(seconds=3)).isoformat()
            self.publish(sampled_at=old)
            self.assertTrue(host.command(self.registry, "sample", self.policy, since=origin)["write_allowed"])
            guest.assert_called_once_with("open")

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
            ("reassigned uid", {"workspaces": {**self.rows, "b": {**self.rows["b"], "uid": 999}}}, True, 50),
            ("changed user quota", {"workspaces": {**self.rows, "a": {**self.rows["a"], "user_hard_bytes": 0}}}, True, 50),
            ("partial group gate", {"workspaces": {**self.rows, "a": {**self.rows["a"], "group_hard_inodes": 1}}}, True, 50),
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
            patch.object(host, "polling", return_value=True),
        ):
            start = host.ConfirmationOrigin(self.path, None, 100, 1000)
            self.assertEqual(host.overlapping_confirmation(self.pool, start)[1], 1.75)
            # A backward wall-clock step must not extend a sample already more than two seconds old.
            self.assertIsNone(host.overlapping_confirmation(self.pool, start._replace(monotonic_clock=990)))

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

    def test_startup_waits_for_probe_and_supports_stop_while_waiting(self):
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                stop, ready, contended = threading.Event(), threading.Event(), threading.Event()
                real_wait = stop.wait

                def waited(timeout):
                    contended.set()
                    return real_wait(timeout)

                with patch.object(stop, "wait", side_effect=waited), patch.object(host, "_poll") as sample:
                    with ThreadPoolExecutor(1) as workers:
                        try:
                            with (self.root / "host-watermark-poller.lock").open("a") as probe:
                                fcntl.flock(probe, fcntl.LOCK_SH)
                                self.assertFalse(host.polling(self.root), "another probe implied a live sampler")
                                poller = workers.submit(host.poll, self.root, stop, ready)
                                self.assertTrue(contended.wait(2))
                                self.assertFalse(ready.is_set())
                                if cancel:
                                    stop.set()
                                    poller.result(timeout=2)
                            poller.result(timeout=2)
                        finally:
                            stop.set()
                    self.assertEqual(ready.is_set(), not cancel)
                    self.assertEqual(sample.call_count, int(not cancel))

    def test_poll_continues_after_diagnostics_disk_is_full(self):
        stop = threading.Event()
        ticks = []

        @contextmanager
        def locked_registry(*args, **kwargs):
            yield self.registry

        def sample(registry):
            ticks.append(registry)
            if len(ticks) == 1:
                raise OSError("sample failed")
            stop.set()
            return 0

        with io.TextIOWrapper(io.FileIO("/dev/full", "w"), write_through=True) as disk_full, \
                redirect_stderr(disk_full), patch.object(host, "poll_sample", sample), \
                patch.object(host.water_monitor, "CADENCE_SECONDS", 0.001):
            host._poll(self.root, stop, locked_registry)
        self.assertEqual(ticks, [self.registry, self.registry])

    def test_relay_delivers_backlog_while_sampler_locked_then_reports_stale_sample_once(self):
        monitor = host.water_monitor
        self.publish(sequence=0)
        policy = self.pool.monitor_policy
        with monitor.locked(self.pool.control):
            low = monitor.record_observation(
                self.pool.control, policy, monitor.previous_observation(self.pool.control, policy), "low", None
            )
            old = datetime.now(timezone.utc) - timedelta(seconds=host.LEASE_SECONDS + 1)
            monitor.publish(self.path, dict(low, sampled_at=old.isoformat()))
            monitor.water_alerts.register(self.pool.control, str(self.root / "inbox.sock"), "host", deployment="deploy")
        stop, delivered = threading.Event(), threading.Event()

        def acknowledge(path, event):
            delivered.set()
            stop.set()

        with patch.object(monitor.water_alerts, "post", side_effect=acknowledge), ThreadPoolExecutor(1) as workers:
            with monitor.locked(self.pool.control):
                relay = workers.submit(host.relay, self.root, stop)
                try:
                    self.assertTrue(delivered.wait(2), "a busy monitor prevented sending the queued event")
                finally:
                    stop.set()
            relay.result(timeout=2)
        self.assertEqual(monitor.read(self.path)["state"], "low")
        with patch.object(host.CandidatePool, "guest") as guest:
            host.report_stale(self.pool.control)
            host.report_stale(self.pool.control)
            guest.assert_not_called()
        state = monitor.read(self.path)
        self.assertEqual((state["state"], state["reason"], state["write_allowed"]), ("unavailable", "sample_expired", False))
        alerts = monitor.alerts_status(self.pool.control)
        self.assertEqual([e["notification"] for e in alerts["alerts"]], ["firing", "degraded"])
        self.assertEqual(alerts["receiver"]["last_receipt"]["id"], low["last_transition"]["id"])
        self.assertEqual(alerts["pending"], 1)

    def test_unexpected_guest_reply_blocks_and_marks_unavailable(self):
        self.publish(sequence=0)
        with patch.object(host, "polling", return_value=True), \
                patch.object(host.CandidatePool, "space", return_value=self.space), \
                patch.object(host.CandidatePool, "guest", return_value={"workspaces": [], "errors": {}}) as guest:
            result = host.command(self.registry, "sample", self.policy)
        self.assertEqual([c.args[0] for c in guest.call_args_list], ["open", "block"])
        self.assertFalse(result["write_allowed"])
        self.assertEqual(result["last_transition"]["notification"], "degraded")
