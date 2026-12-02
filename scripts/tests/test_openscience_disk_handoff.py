"""Ordering of a candidate disk decision and the lifecycle lock handoff."""

from concurrent.futures import ThreadPoolExecutor
import fcntl
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ops/openscience-per-user-dev"))
import candidate_water


class DiskHandoffTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.control = root / "host-watermark"
        self.control.mkdir()
        self.policy = {"filesystem_uuid": "test-disk"}
        self.registry = SimpleNamespace(root=root, quota_keys=lambda: [], data={"native_claim": {"deployment": "test"}})
        candidate_water.water_monitor.publish(self.control / "installed.json",
                                             {"claim": self.registry.data["native_claim"], **self.policy})

    def sample(self, callback):
        return candidate_water.command(self.registry, "sample", self.policy, on_normal=callback)

    def test_another_observer_can_publish_low_only_after_normal_handoff(self):
        sampled, blocked = Event(), Event()
        order = []
        state_file = self.control / "state.json"
        lock_file = self.control / "monitor.lock"

        def observe(pool):
            normal = {"state": "normal", "write_allowed": True}
            candidate_water.water_monitor.publish(state_file, normal)
            sampled.set()
            self.assertTrue(blocked.wait(5))
            return normal

        def publish_low():
            self.assertTrue(sampled.wait(5))
            with lock_file.open("a") as fd:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                blocked.set()
                fcntl.flock(fd, fcntl.LOCK_EX)
                candidate_water.water_monitor.publish(state_file, {"state": "low", "write_allowed": False})
                order.append("low")

        def handoff():
            # Use a separate open file description, so this checks the live flock.
            with lock_file.open("a") as fd, self.assertRaises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(candidate_water.water_monitor.read(state_file)["state"], "normal")
            order.append("handoff")

        with ThreadPoolExecutor(max_workers=1) as workers, patch.object(candidate_water, "observe", observe):
            competing_observer = workers.submit(publish_low)
            self.assertTrue(self.sample(handoff)["write_allowed"])
            competing_observer.result(timeout=5)
        self.assertEqual(order, ["handoff", "low"])
        self.assertFalse(candidate_water.water_monitor.read(state_file)["write_allowed"])

    def test_denied_and_failed_samples_never_hand_off(self):
        callback = Mock()
        for state in ("low", "unavailable"):
            denied = {"state": state, "write_allowed": False}
            with self.subTest(state=state), patch.object(candidate_water, "observe", return_value=denied):
                self.assertEqual(self.sample(callback), denied)
        with patch.object(candidate_water, "observe", side_effect=OSError("guest down")):
            with self.assertRaisesRegex(OSError, "guest down"):
                self.sample(callback)
        callback.assert_not_called()


if __name__ == "__main__":
    unittest.main()
