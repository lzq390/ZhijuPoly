"""Exercise durable operator readbacks and the relay's actual Unix HTTP protocol."""

from contextlib import closing, contextmanager
import errno
import json
import os
from pathlib import Path
import socketserver
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

OPS = Path(__file__).resolve().parents[2] / "ops/openscience-per-user-dev"
sys.path.insert(0, str(OPS))
import candidate_water as host  # noqa: E402
import oncall_receiver as inbox  # noqa: E402
import water_alerts  # noqa: E402


class OperatorReceipts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "oncall").mkdir(mode=0o700)
        (self.root / "ws").mkdir()
        self.fs = str(uuid4())
        self.deploy = uuid4().hex
        self.registry = {
            "format": 5,
            "deployment": self.deploy,
            "disk_watermark": {"filesystem_uuid": self.fs},
            "native_claim": {"phase": "src", "deployment": self.deploy},
            "candidate_owners": {r: {"environment": "deploy-m6"} for r in "ab"},
        }
        self.config = self.root / "ws/registry.json"
        self.config.write_text(json.dumps(self.registry))
        self.database = Path(inbox.initialize(self.root)["database"])
        self.sock = str(self.root / "inbox.sock")

    def event(self, seq, state):
        return {
            "id": water_alerts.event_id(self.fs, seq, self.deploy),
            "deployment": self.deploy,
            "filesystem_uuid": self.fs,
            "environment": "deploy-m6",
            "sequence": seq,
            "state": state,
            "notification": {"low": "firing", "normal": "resolved"}[state],
        }

    @contextmanager
    def service(self):
        with closing(sqlite3.connect(self.database, check_same_thread=False)) as db:
            with socketserver.UnixStreamServer(self.sock, inbox.Inbox) as server:
                server.identity = db.execute(
                    "SELECT deployment,filesystem_uuid FROM identity"
                ).fetchone()
                server.db = db
                thread = threading.Thread(
                    target=server.serve_forever, kwargs={"poll_interval": 0.01}
                )
                thread.start()
                try:
                    with patch.object(inbox, "SOCKET", self.sock):
                        yield
                finally:
                    server.shutdown()
                    thread.join(2)
        os.unlink(self.sock)

    def test_committed_readback_and_duplicate_after_restart(self):
        first, second = self.event(3, "low"), self.event(4, "normal")
        with self.service():
            self.assertEqual(inbox.lookup(None), {"receipts": []})
            water_alerts.post(self.sock, first)
            received = inbox.lookup(first["id"])
            self.assertEqual(received["event"], first)
            self.assertTrue(received["received_at"])
            self.assertEqual(len(received["receipt_id"]), 32)
        inbox.initialize(self.root)
        with self.service():
            water_alerts.post(self.sock, dict(reversed(first.items())))
            self.assertEqual(inbox.lookup(first["id"]), received)
            with self.assertRaisesRegex(ValueError, "409"):
                water_alerts.post(self.sock, dict(first, reason="different"))
            water_alerts.post(self.sock, second)
            resolved = inbox.lookup(second["id"])
            self.assertNotEqual(resolved["receipt_id"], received["receipt_id"])
            self.assertEqual(inbox.lookup(None), {"receipts": [resolved, received]})
        self.assertEqual(self.database.stat().st_mode & 0o777, 0o600)

    def test_missing_installation_receipt_degrades_both_users_and_sends_one_recovery(self):
        monitor = host.water_monitor
        policy = dict(filesystem_uuid=self.fs, low_bytes=10, recover_bytes=20)
        claim = dict(self.registry["native_claim"], filesystem_uuids={"a": "disk-a", "b": "disk-b"})
        registry = Mock(root=self.root / "ws", data=dict(self.registry, disk_watermark=policy, native_claim=claim))
        control = registry.root / "host-watermark"
        control.mkdir()
        binding = dict(claim=claim, filesystem_uuid=self.fs)
        marker = control / "installed.json"
        monitor.publish(marker, binding)

        def gate(mode, *args):
            rows = {r: dict(filesystem_uuid=fs, group_gate="block" if mode == "block" else "open")
                    for r, fs in claim["filesystem_uuids"].items()}
            return dict(policy, total_bytes=100, available_bytes=50, filesystem_type="ext4", workspaces=rows)

        water_alerts.register(control, self.sock, self.fs, deployment=self.deploy)
        with self.service(), patch.object(host, "polling", return_value=True), \
                patch.object(host.CandidatePool, "space", return_value=gate("inspect")), \
                patch.object(host.CandidatePool, "gate", side_effect=gate) as guest:
            self.assertTrue(host.command(registry, "sample", policy)["write_allowed"])
            marker.unlink()
            guest.reset_mock()
            snapshot = (control / "state.json").stat()
            with self.assertRaisesRegex(ValueError, "watchdog binding"):
                host.command(registry, "observed", policy)
            self.assertEqual(host.command(registry, "alerts", policy)["alerts"], [])
            self.assertEqual((control / "state.json").stat().st_ino, snapshot.st_ino)
            for _ in range(2):
                host.poll_sample(registry)
            handoff = Mock()
            self.assertFalse(host.command(registry, "sample", policy, on_normal=handoff)["write_allowed"])
            handoff.assert_not_called()
            guest.assert_not_called()
            event, = host.command(registry, "alerts", policy)["alerts"]
            self.assertEqual((event["notification"], event["reason"], event["sequence"]),
                             ("degraded", "installation_unverified", 1))
            self.assertTrue(water_alerts.send_next(control, monitor.HISTORY))
            self.assertEqual(inbox.lookup(event["id"])["event"], event)
            # A mismatched receipt cannot authorize the guest or clear the incident.
            monitor.publish(marker, dict(binding, filesystem_uuid=str(uuid4())))
            self.assertFalse(host.command(registry, "sample", policy)["write_allowed"])
            guest.assert_not_called()
            monitor.publish(marker, binding)
            host.poll_sample(registry)
            self.assertEqual([c.args[0] for c in guest.call_args_list], ["block", "open"])
            self.assertTrue(water_alerts.send_next(control, monitor.HISTORY))
            self.assertFalse(water_alerts.send_next(control, monitor.HISTORY))
            events = host.command(registry, "alerts", policy)["alerts"]
            self.assertEqual([e["notification"] for e in events], ["degraded", "resolved"])
            self.assertEqual(inbox.lookup(events[1]["id"])["event"], events[1])

    def test_relay_replays_failed_spool_write_while_sampler_stays_unavailable(self):
        monitor = host.water_monitor
        root = self.root / "ws/host-watermark"
        root.mkdir()
        policy = dict(filesystem_uuid=self.fs, environment="deploy-m6", claim=self.registry["native_claim"],
                      low_bytes=10, recover_bytes=20)
        water_alerts.register(root, self.sock, self.fs, deployment=self.deploy)
        publish = monitor.publish
        missing = root / "alerts/000000000002.json"

        def no_space_for_event(path, record):
            if path == missing:
                raise OSError(errno.ENOSPC, "injected spool write failure")
            publish(path, record)

        with monitor.locked(root):
            low = monitor.record_observation(root, policy, {}, "low", None)
            with patch.object(monitor, "publish", side_effect=no_space_for_event), self.assertRaises(OSError):
                monitor.record_observation(root, policy, low, "unavailable", "installation_unverified")
        state = monitor.read(root / "state.json")
        event = state["last_transition"]
        self.assertEqual((event["sequence"], event["state"]), (2, "unavailable"))
        self.assertFalse(missing.exists())

        receiver = water_alerts.read(root / "receiver.json")
        water_alerts.save(root, dict(receiver, deployment=uuid4().hex))
        with self.assertRaisesRegex(ValueError, "deployment"):
            host.report_stale(root)
        self.assertFalse(missing.exists())
        water_alerts.save(root, receiver)

        with self.service():
            stop = Mock()
            stop.is_set.side_effect = [False, False, False, True]
            host.relay(root.parent, stop)
            self.assertEqual(inbox.lookup(event["id"])["event"], event)
            spool_inode = missing.stat().st_ino
            host.report_stale(root)
            self.assertEqual(missing.stat().st_ino, spool_inode)
            self.assertFalse(water_alerts.send_next(root, monitor.HISTORY))
        self.assertEqual(monitor.read(root / "state.json"), state)
        self.assertEqual(monitor.read(missing), event)
        receipts = monitor.alerts_status(root)["receiver"]["receipts"]
        self.assertEqual([row["id"] for row in receipts], [low["last_transition"]["id"], event["id"]])

    def test_wrong_target_and_missing_id(self):
        event = self.event(1, "low")
        with self.service():
            for bad in (
                dict(environment="dev-m1"),
                dict(filesystem_uuid=str(uuid4())),
                dict(deployment=uuid4().hex),
                dict(sequence=9),
                dict(notification="resolved"),
            ):
                with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "400"):
                    water_alerts.post(self.sock, dict(event, **bad))
            with self.assertRaisesRegex(ValueError, "receipt_not_found"):
                inbox.lookup(event["id"])
            self.assertEqual(inbox.lookup(None)["receipts"], [])
        self.registry["disk_watermark"]["filesystem_uuid"] = str(uuid4())
        self.config.write_text(json.dumps(self.registry))
        with self.assertRaisesRegex(ValueError, "already belongs"):
            inbox.initialize(self.root)
