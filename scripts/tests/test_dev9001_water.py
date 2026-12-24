"""Exercise the disk monitor and durable inbox with no live socket, mount or registry."""
from contextlib import nullcontext
from copy import deepcopy
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "ops/openscience-per-user-dev")]

import candidate_water as host  # noqa: E402
import dev9001_registry as manifest  # noqa: E402
import oncall_receiver as inbox  # noqa: E402
import water_alerts as alerts  # noqa: E402
import water_monitor as monitor  # noqa: E402


def registry(count):
    users = [str(uuid4()) for _ in range(count)]
    export = dict(environment="dev-9001", members=[dict(user_id=u, workspace_user_id=u) for u in users])
    profile = manifest.plan(export, str(uuid4()), 10, 20)
    owners = manifest.validate(profile)
    direct = {"dev-9001/" + row["user_id"]: {"role": r} for r, row in owners.items()}
    claim = dict(phase="src", deployment=profile["deployment"],
                 filesystem_uuids={r: row["filesystem_uuid"] for r, row in profile["owners"].items()})
    data = dict(format=7, dev9001=profile, deployment=profile["deployment"], candidate_owners=owners,
                native_claim=claim, direct_storage=direct)
    return SimpleNamespace(root=Path("/private/dev9001/workspaces"), data=data, quota_keys=lambda: list(direct),
                           save=Mock(), check_format=Mock())


class WaterTests(unittest.TestCase):
    def setUp(self):
        self.registry = registry(2)
        self.policy = manifest.watermark(self.registry.data["dev9001"])
        self.pool = host.CandidatePool(self.registry, self.policy)
        self.root = self.pool.control
        self.target = self.pool.receiver
        self.subscription = dict(self.target, first_sequence=1, last_receipt=None, receipts=[])
        self.files = {self.root / "receiver.json": self.subscription}

        def read(path):
            if path not in self.files:
                raise FileNotFoundError(path)
            return deepcopy(self.files[path])

        def store(path, value, mode):
            self.assertEqual(mode, 0o600)
            self.files[path] = json.loads(value)

        for module in (monitor, alerts):
            self.enterContext(patch.object(module, "read", side_effect=read))
            self.enterContext(patch.object(module, "write_atomic", side_effect=store))
        self.enterContext(patch.object(Path, "exists", lambda path: path in self.files))
        self.enterContext(patch.object(Path, "mkdir"))
        self.enterContext(patch.object(Path, "open"))
        self.enterContext(patch.object(alerts.fcntl, "flock"))
        self.enterContext(patch.object(monitor, "locked", return_value=nullcontext(True)))
        self.enterContext(patch("builtins.print"))
        self.enterContext(patch.object(inbox.socket, "socket", side_effect=AssertionError("No real listener")))
        self.guest = self.enterContext(patch.object(host.CandidatePool, "guest"))
        self.post = self.enterContext(patch.object(alerts, "post"))

    def test_only_bound_direct_owners_and_exact_disk_policy(self):
        for n in (2, 21):
            test = registry(n)
            policy = manifest.watermark(test.data["dev9001"])
            pool = host.CandidatePool(test, policy)
            self.assertEqual(pool.monitor_policy["environment"], "dev-9001")
            self.assertEqual(pool.receiver["socket"], str(self.root / "oncall.sock"))
            self.assertEqual(host.installation_record(pool)["environment"], "dev-9001")
            for change in (dict(format=6), dict(format=5), dict(direct_storage={}),
                           dict(deployment=uuid4().hex), dict(dev9001=None)):
                with self.subTest(n=n, change=list(change)), self.assertRaises(ValueError):
                    host.CandidatePool(SimpleNamespace(**{**vars(test), "data": dict(test.data, **change)}), policy)
            with self.assertRaises(ValueError):
                host.CandidatePool(test, dict(policy, low_bytes=1))
            test.data["candidate_owners"]["a"]["environment"] = "deploy-m6"
            with self.assertRaises(ValueError):
                host.CandidatePool(test, policy)
        del self.registry.data["dev9001"]
        with self.assertRaises(ValueError):
            host.CandidatePool(self.registry, self.policy)

    def test_no_install_or_write_lease_without_the_dedicated_receiver(self):
        for path in (None, inbox.SOCKET, "/other/oncall.sock"):
            with self.assertRaises(ValueError):
                host.configure(self.registry, self.policy, path)
        self.registry.data["disk_watermark"] = self.policy
        for record in (None, dict(self.subscription, socket=inbox.SOCKET), dict(self.subscription, environment=None),
                       dict(self.subscription, deployment=uuid4().hex), dict(self.subscription, first_sequence=0),
                       dict(self.subscription, filesystem_uuid=str(uuid4()))):
            self.files.clear()
            if record:
                self.files[self.root / "receiver.json"] = record
            for action in (lambda: host.command(self.registry, "sample", self.policy),
                           lambda: host.poll_sample(self.registry), lambda: host.readable_resident(self.registry)):
                with self.assertRaises((FileNotFoundError, ValueError)):
                    action()
        self.registry.save.assert_not_called()
        self.guest.assert_not_called()
        self.post.assert_not_called()

    def test_monitor_can_start_before_explicit_configuration(self):
        del self.files[self.root / "receiver.json"]
        self.files[self.registry.root / "registry.json"] = self.registry.data
        with patch.object(alerts, "serve") as serve:
            host.relay(self.registry.root, Mock())
            self.assertEqual(serve.call_args.kwargs["target"], self.target)
        self.assertNotIn("disk_watermark", self.registry.data)
        self.guest.return_value = dict(workspaces={"a": {}, "b": {}}, errors={})
        with (patch.object(inbox, "confirm_dev9001"), patch.object(host, "polling", return_value=True),
              patch.object(host.CandidatePool, "space"), patch.object(host, "prepare_root"),
              patch.object(host, "observe", return_value={"state": "normal"})):
            self.assertEqual(host.configure(self.registry, self.policy, self.target["socket"])["state"], "normal")
        self.guest.assert_called_once_with("install")
        self.assertEqual(self.files[self.root / "receiver.json"], self.subscription)
        self.assertTrue(host.installation_matches(self.pool))
        del self.files[self.root / "installed.json"]["environment"]
        self.assertFalse(host.installation_matches(self.pool))

    def test_dev_listener_identity_and_socket_mode(self):
        info = SimpleNamespace(st_mode=stat.S_IFSOCK | 0o600, st_uid=os.getuid(), st_nlink=1)
        identity = {k: v for k, v in self.target.items() if k != "socket"}
        with (patch.object(inbox, "dev9001_directory", return_value=self.root), patch.object(Path, "lstat", return_value=info),
              patch.object(inbox.socket, "socket") as socket, patch.object(inbox.http.client, "HTTPConnection") as http):
            peer = socket.return_value.__enter__.return_value
            response = http.return_value.getresponse.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = json.dumps(identity).encode()
            inbox.confirm_dev9001(self.registry.root, self.target)
            peer.connect.assert_called_once_with(self.target["socket"])
            http.return_value.request.assert_called_once_with("GET", "/dev-9001/identity")
            for other in (dict(identity, environment="deploy-m6"), dict(identity, filesystem_uuid=str(uuid4())),
                          dict(identity, deployment=uuid4().hex), {}):
                response.read.return_value = json.dumps(other).encode()
                with self.assertRaises(ValueError):
                    host.command(self.registry, "sample", self.policy)
            peer.connect.reset_mock()
            for mode in (stat.S_IFLNK | 0o600, stat.S_IFSOCK | 0o666, stat.S_IFREG | 0o600):
                info.st_mode = mode
                with self.assertRaises(ValueError):
                    inbox.confirm_dev9001(self.registry.root, self.target)
            peer.connect.assert_not_called()
        self.guest.assert_not_called()

    def test_explicit_dev_init_uses_its_own_inbox_before_watermark_configuration(self):
        with (patch.object(Path, "read_bytes", return_value=json.dumps(self.registry.data).encode()),
              patch.object(inbox, "dev9001_directory", return_value=self.root) as directory,
              patch.object(inbox, "inbox_path", return_value="db") as path,
              patch.object(inbox, "initialize_database") as initialize):
            inbox.initialize(self.registry.root, dev9001=True)
            directory.assert_called_once_with(self.registry.root, create=True)
            path.assert_called_once_with(self.root, dev9001=True)
            initialize.assert_called_once_with("db", self.target["deployment"], self.target["filesystem_uuid"],
                                               "dev-9001")
        command = ["oncall_receiver.py", "--dev9001-registry", str(self.registry.root), "--socket", inbox.SOCKET, "init"]
        with (patch.object(sys, "argv", command), patch.object(os, "umask"), patch.object(inbox, "initialize") as init,
              self.assertRaises(SystemExit)):
            inbox.main()
        init.assert_not_called()

    def test_low_recovery_receipt_replay_and_cross_station_rejection(self):
        policy = self.pool.monitor_policy
        low = monitor.record_observation(self.root, policy, {}, "low", None)
        normal = monitor.record_observation(self.root, policy, low, "normal", None)
        self.assertTrue(normal["last_transition"]["id"].startswith("dev-9001:"))
        self.assertFalse(low["write_allowed"])
        self.assertEqual(normal["environment"], "dev-9001")
        with patch.object(inbox, "confirm_dev9001"):
            with self.assertRaisesRegex(ValueError, "awaiting its receipt"):
                self.pool.check_receiver()
            for key in ("receiver.json", "state.json", "alerts/000000000001.json"):
                path = self.root / key
                previous = self.files[path]
                self.files[path] = dict(previous, environment="deploy-m6")
                with self.assertRaises(ValueError):
                    alerts.send_next(self.root, 64, target=self.target)
                self.files[path] = previous
            self.post.assert_not_called()
            for event in (low["last_transition"], normal["last_transition"]):
                self.assertTrue(alerts.send_next(self.root, 64, target=self.target))
                self.post.assert_called_with(self.target["socket"], event)
            self.assertFalse(alerts.send_next(self.root, 64, target=self.target))
            self.assertEqual(self.pool.check_receiver(), 2)
        self.assertEqual(monitor.alerts_status(self.root)["pending"], 0)
        self.files[self.root / "state.json"]["last_transition"]["environment"] = "deploy-m6"
        with self.assertRaises(ValueError):
            monitor.previous_observation(self.root, policy)

    def test_recovery_cannot_hand_off_a_write_until_its_receipt_arrives(self):
        policy = self.pool.monitor_policy
        monitor.record_observation(self.root, policy, {}, "low", None)
        handoff = Mock()

        def recover(pool):
            previous = monitor.previous_observation(pool.control, pool.monitor_policy)
            return monitor.record_observation(pool.control, pool.monitor_policy, previous, "normal", None)

        with (patch.object(inbox, "confirm_dev9001"), patch.object(host, "installation_failure", return_value=None),
              patch.object(host, "overlapping_confirmation", return_value=None), patch.object(host, "observe", recover)):
            self.assertTrue(alerts.send_next(self.root, 64, target=self.target))
            with self.assertRaisesRegex(ValueError, "awaiting its receipt"):
                host.command(self.registry, "sample", self.policy, on_normal=handoff)
            handoff.assert_not_called()
            self.assertTrue(alerts.send_next(self.root, 64, target=self.target))
            host.command(self.registry, "sample", self.policy, on_normal=handoff)
            handoff.assert_called_once_with()

    def test_legacy_relay_fallback_is_forbidden_on_a_dev_source(self):
        self.files[self.registry.root / "dev9001-source.json"] = {}
        with patch.object(alerts, "serve") as serve:
            with self.assertRaisesRegex(ValueError, "registered profile"):
                host.relay(self.registry.root, Mock())
            serve.assert_not_called()

    def test_stale_observation_stays_on_the_dev_feed(self):
        monitor.record_observation(self.root, self.pool.monitor_policy, {}, "normal", None)
        with patch.object(host.time, "time", return_value=10**10):
            host.report_stale(self.root)
        row = self.files[self.root / "state.json"]
        self.assertEqual((row["state"], row["reason"]), ("unavailable", "sample_expired"))
        self.assertEqual(row["last_transition"]["environment"], "dev-9001")
        self.assertTrue(row["last_transition"]["id"].startswith("dev-9001:"))

    def test_same_disk_and_deployment_do_not_share_inbox_events(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE receipts(event_id TEXT PRIMARY KEY, receipt_id TEXT, received_at TEXT, event TEXT)")
        identity = self.target["deployment"], self.target["filesystem_uuid"]
        dev = monitor.record_observation(self.root, self.pool.monitor_policy, {}, "low", None)["last_transition"]
        legacy = dict(dev, environment="deploy-m6", id=alerts.event_id(identity[1], 1, identity[0]))
        self.assertEqual(legacy["id"], f"{identity[0]}:{identity[1]}:1")
        for event, env in ((legacy, "dev-9001"), (dev, "deploy-m6")):
            with self.assertRaises(ValueError):
                inbox.receive(db, identity, event["id"], event, environment=env)
        for _ in range(2):
            inbox.receive(db, identity, dev["id"], dev, environment="dev-9001")
            inbox.receive(db, identity, legacy["id"], legacy)
        self.assertEqual(db.execute("SELECT count(*) FROM receipts").fetchone()[0], 2)


if __name__ == "__main__":
    unittest.main()
