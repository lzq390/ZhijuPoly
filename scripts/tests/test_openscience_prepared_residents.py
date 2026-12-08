"""Bounded, owner- and generation-specific resident handoffs on the ten-user station."""

from contextlib import nullcontext
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import openscience_prepared_residents as prepared
import openscience_prewarm_ten as cli
import openscience_per_user_dev as manager
from openscience_per_user_dev import pilot_module
from openscience_per_user_service import dispatch, sweep


class PreparedTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "m2-loopback-v1.py").touch()
        self.registry, self.ws = Mock(), Mock()
        self.registry.workspace.return_value = self.ws
        self.registry.capacity_station_slots.return_value = 10
        self.registry.data = {"image": "img", "template_version": "v", "native_claim": {},
                              "disk_watermark": {}, "host_media": {"deploy-m6/A": {}}}
        self.ws.registry = self.registry
        self.ws.env, self.ws.user, self.ws.uid = "deploy-m6", "A", "201"
        self.ws.control = self.root
        self.ws.nfs, self.ws.quota_binding = {"slot": "src-a"}, {"uid": 201, "filesystem_uuid": "fs-a"}
        self.ws.row = {"generation": 1, "id": "ws-a", "uid": 201}
        self.ws.volume = "volume-a"
        self.roles = {role: {"state": "running", "id": role} for role in ("backend", "fixture")}
        self.starts = ("backend-start", "fixture-start")
        self.ws.inspect_resident_pair.side_effect = lambda: (self.roles["backend"].copy(), self.roles["fixture"].copy(),
                                                            self.starts, {})
        self.ws.resource.side_effect = lambda role: self.roles[role].copy()
        self.ws.removal_pending.return_value = False
        self.ws.owner_probe.side_effect = nullcontext
        self.ws.reload_generation.return_value = self.ws
        self.ws.quota_status.return_value = {"uid": 201}
        self.ws.container_state.return_value = {"state": "running", "workspace": "ws-a"}
        self.db = patch.object(prepared, "locked_registry", side_effect=lambda *a, **kw: nullcontext(self.registry))
        self.db.start()
        self.addCleanup(self.db.stop)
        modules = {"quota_nfs": Mock(CLIENT_CHECK="pass", client_args=Mock(return_value=())),
                   "candidate_water": Mock(readable_resident=Mock(return_value=True))}
        self.water = modules["candidate_water"]
        self.nfs = modules["quota_nfs"]
        self.mock(prepared, "pilot_module", side_effect=lambda name: modules[name])
        self.probe = self.mock(prepared, "docker")
        self.pool = prepared.PreparedResidents(self.root, {"A"})
        self.row = {"environment": "deploy-m6", "user_id": "A", "state": "running", "container_id": "backend",
                    "generation": 1, "storage_backend": prepared.NFS_BACKEND, "uid": 201, "workspace": "ws-a",
                    "volume": "volume-a", "quota": {"uid": 201, "filesystem_uuid": "fs-a",
                    "hard_bytes": 2_000_000_000, "accounting": True, "enforced": True}}
        self.pool.register("A", self.row, 300)

    def mock(self, obj, name, **kw):
        change = patch.object(obj, name, **kw)
        self.addCleanup(change.stop)
        return change.start()

    def attach(self):
        return self.pool.attach("deploy-m6", "A")

    def test_fresh_handoff_verifies_live_backend_and_reuses_only_storage_proof(self):
        self.assertEqual(self.attach(), {"state": "running", "workspace": "ws-a", "prepared": True,
                                        "storage_backend": prepared.NFS_BACKEND})
        self.ws.quota_status.assert_not_called()  # Preparation already supplied a full attestation.
        self.ws.verify_pair_layout.assert_called_once()
        self.nfs.inspect_volume.assert_called_once()
        self.probe.assert_called_once()
        self.water.readable_resident.assert_called_once()
        self.assertGreater(self.ws.row["last_activity"], 0)
        self.registry.save.assert_called_once()

    def test_changed_generation_pid_storage_binding_and_draining_miss(self):
        self.ws.row["generation"] += 1
        self.assertIsNone(self.attach())
        self.ws.row["generation"] -= 1
        self.starts = ("backend-start", "restarted-fixture")
        self.assertIsNone(self.attach())
        self.starts = ("backend-start", "fixture-start")
        self.roles["backend"]["pid"] = 123
        self.assertIsNone(self.attach())
        del self.roles["backend"]["pid"]
        self.ws.quota_binding = {"uid": 202}
        self.assertIsNone(self.attach())
        self.ws.quota_binding = {"uid": 201, "filesystem_uuid": "fs-a"}
        (self.root / "draining").touch()
        self.assertIsNone(self.attach())
        self.probe.assert_not_called()
        self.registry.save.assert_not_called()

    def test_rejects_low_water_probe_failure_expired_proof_and_other_owners(self):
        self.water.readable_resident.return_value = False
        self.assertIsNone(self.attach())
        self.probe.side_effect = OSError("backend not running")
        self.assertIsNone(self.attach())
        with patch.object(prepared, "clock", return_value=prepared.clock() + 301):
            self.assertIsNone(self.attach())
        self.assertIsNone(self.pool.attach("deploy-m6", "K"))
        self.assertIsNone(self.pool.attach("dev-m1", "A"))
        request = {"operation": "prepare", "environment": "deploy-m6", "user_id": "K"}
        with self.assertRaisesRegex(ValueError, "roster"):
            dispatch(self.root, request, prepared=self.pool)
        with self.assertRaisesRegex(ValueError, "Unknown"):
            dispatch(self.root, {**request, "user_id": "A"})

    def test_only_same_live_pair_is_held_until_release_or_expiry(self):
        backend = self.roles["backend"]
        self.assertTrue(self.pool.retained(self.ws, backend))
        self.assertFalse(self.pool.retained(self.ws, {**backend, "id": "new"}))
        with patch.object(prepared, "clock", return_value=prepared.clock() + 301):
            self.assertFalse(self.pool.retained(self.ws, backend))
        self.pool.register("A", self.row, 300)
        self.pool.release("deploy-m6", "A")
        self.assertFalse(self.pool.retained(self.ws, backend))
        self.assertIsNone(self.attach())
        self.ws.ensure.assert_not_called()

    def test_prepare_reads_general_history_only_inside_the_verified_resident(self):
        self.pool.release("deploy-m6", "A")
        request = {"operation": "prepare", "environment": "deploy-m6", "user_id": "A", "warm_sessions": "true"}
        with patch("openscience_per_user_service.manager", return_value=self.row.copy()):
            result = dispatch(self.root, request, prepared=self.pool)
        self.assertIsInstance(result["session_list_warm_ms"], int)
        self.probe.assert_called_once_with("exec", "backend", "python3", "-ISB", "-c",
                                           prepared.WARM_GENERAL_SESSIONS, timeout=30)
        self.pool.release("deploy-m6", "A")
        self.probe.side_effect = prepared.Problem("list unavailable")
        with self.assertRaisesRegex(prepared.Problem, "list unavailable"):
            self.pool.register("A", self.row, 300, warm_sessions=True)
        self.assertIsNone(self.pool.record("A"))
        self.probe.reset_mock()
        with self.assertRaisesRegex(prepared.Problem, "generation"):
            self.pool.register("A", {**self.row, "generation": 9}, 300, warm_sessions=True)
        self.probe.assert_not_called()

    def test_dispatch_reports_hit_and_fallback_without_user_ids_or_tokens(self):
        request = {"operation": "attach", "environment": "deploy-m6", "user_id": "A"}
        with (patch("openscience_per_user_service.log_diagnostic") as logged,
              patch("openscience_per_user_service.manager", return_value=self.row) as full):
            self.assertTrue(dispatch(self.root, request, prepared=self.pool)["prepared"])
            full.assert_not_called()
            self.water.readable_resident.return_value = False
            self.assertEqual(dispatch(self.root, request, prepared=self.pool), self.row)
            full.assert_called_once()
        rows = [json.loads(call.args[0]) for call in logged.call_args_list]
        self.assertEqual([row["outcome"] for row in rows], ["hit", "fallback"])
        self.assertTrue(all(set(row) == {"event", "outcome", "eligible", "check_ms", "stages_ms"}
                            and row["eligible"] for row in rows))
        self.assertEqual(set(rows[0]["stages_ms"]), {"locks", "pair", "volume", "live_probe", "water", "touch"})

    def test_cannot_prepare_without_original_live_quota_binding(self):
        bad = {**self.row, "quota": {**self.row["quota"], "filesystem_uuid": "other-fs"}}
        with self.assertRaisesRegex(prepared.Problem, "attestation"):
            self.pool.register("A", bad, 300)
        self.registry.save.assert_not_called()

    def test_candidate_selected_before_preparation_is_rechecked_before_idle_reap(self):
        with (patch("openscience_per_user_service.sweep_candidates", return_value=[("deploy-m6", "A", "ws-a")]),
              patch("openscience_per_user_service.locked_registry", return_value=nullcontext(self.registry)),
              patch("openscience_per_user_service.manager") as reap):
            sweep(self.root, self.pool)
            reap.assert_not_called()
            self.pool.release("deploy-m6", "A")
            sweep(self.root, self.pool)
            reap.assert_called_once_with(self.root, "reap", "--environment", "deploy-m6", "--user-id", "A")

    def test_kernel_observation_must_match_live_space_owner_and_lease(self):
        water = pilot_module("candidate_water")
        pool = Mock()
        pool.policy = self.registry.data["disk_watermark"] = {"low_bytes": 10}
        self.registry.data["candidate_owners"] = {"a": {"uid": 201}}
        pool.space.return_value = {"available_bytes": 100}
        row = {"group_gate": "open", "group_hard_kib": 0, "group_hard_inodes": 0,
               "uid": 201, "user_hard_bytes": 2_000_000_000}
        stamp = prepared.clock()
        record = {"write_allowed": True, "state": "normal", "low_bytes": 10, "workspaces": {"a": row},
                  "resident_confirmation": {"boot": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                                            "started": stamp}}
        with (patch.object(water, "CandidatePool", return_value=pool),
              patch.object(water, "polling", return_value=True),
              patch.object(water, "installation_matches", return_value=True),
              patch.object(water.water_monitor, "previous_observation", return_value=record),
              patch.object(water.water_monitor, "checked_sample")):
            self.assertTrue(water.readable_resident(self.registry))
            row["uid"] += 1
            self.assertFalse(water.readable_resident(self.registry))
            row["uid"] -= 1
            record["resident_confirmation"]["started"] = stamp - 20
            self.assertFalse(water.readable_resident(self.registry))
            record["resident_confirmation"]["started"] = stamp
            pool.space.return_value = {"available_bytes": 10}
            self.assertFalse(water.readable_resident(self.registry))


class PairSnapshotTest(unittest.TestCase):
    def setUp(self):
        self.ws = object.__new__(manager.Workspace)
        self.ws.registry = Mock(data={"image": "app", "template_version": "v"})
        self.ws.env, self.ws.deployment, self.ws.uid = "deploy-m6", "test", "201"
        self.ws.backend, self.ws.fixture, self.ws.row = "backend-name", "fixture-name", {"generation": 3, "id": "ws"}
        self.ws.quota_binding = {"uid": 201}
        self.rows = [
            {"name": "/" + getattr(self.ws, role), "id": role, "image": image, "state": "running",
             "labels": self.ws.labels(role), "pid": 100 + i, "started": "start" + role, "env": ["PATH", None]}
            for i, (role, image) in enumerate((("backend", "app"), ("fixture", manager.PYTHON)))
        ]

    def inspect(self):
        with patch.object(manager, "docker", return_value="\n".join(map(json.dumps, reversed(self.rows)))) as call:
            result = self.ws.inspect_resident_pair()
            self.assertEqual(call.call_count, 1)
            self.assertEqual(call.call_args.args[-2:], (self.ws.backend, self.ws.fixture))
            return result

    def test_maps_each_checked_role_and_its_own_live_layout_by_identity(self):
        backend, fixture, starts, rows = self.inspect()
        self.assertEqual(backend, {"id": "backend", "state": "running", "pid": 100})
        self.assertEqual(fixture, {"id": "fixture", "state": "running"})
        self.assertEqual(starts, ("startbackend", "startfixture"))
        self.assertEqual(rows["backend"]["env"], ["PATH"])
        for row in rows.values():
            row.update(mounts=[], network="none", user="1", ports={}, cmd=self.ws.backend_command(),
                       health={"Test": ["CMD-SHELL", manager.QUOTA_HEALTH_CMD]})
        rows["backend"]["env"].append("BUN_JSC_test")
        with self.assertRaisesRegex(manager.Problem, "runtime settings"):
            self.ws.verify_pair_layout(backend, fixture, inspected=rows)

    def test_missing_conflicting_or_stopped_container_fails_closed(self):
        original = self.rows[1].copy()
        for change in ({"labels": self.ws.labels("backend")}, {"state": "exited"}, {"started": ""},
                       {"name": "/other"}, {"id": "backend"}, {"image": "wrong"}):
            with self.subTest(change=change):
                self.rows[1] = {**original, **change}
                with self.assertRaises(manager.Problem):
                    self.inspect()


class ConnectTest(unittest.TestCase):
    @patch.object(cli.time, "sleep")
    @patch.object(cli.socket, "socket")
    def test_backlogged_connect_retries_before_sending_and_obeys_deadline(self, socket, sleep):
        busy, connected = Mock(), Mock()
        busy.connect.side_effect = BlockingIOError()
        socket.side_effect = [busy, connected]
        with patch.object(cli.time, "monotonic", side_effect=[0., .04]):
            self.assertIs(cli.connect_supervisor(1), connected)
        busy.close.assert_called_once()
        busy.sendall.assert_not_called()
        connected.settimeout.assert_called_once_with(.96)
        sleep.assert_called_once()
        socket.side_effect = [busy]
        with patch.object(cli.time, "monotonic", side_effect=[0., 1.]):
            with self.assertRaises(TimeoutError):
                cli.connect_supervisor(1.)


if __name__ == "__main__":
    unittest.main()
