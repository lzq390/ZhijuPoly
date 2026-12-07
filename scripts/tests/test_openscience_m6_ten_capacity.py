"""Boundary checks for preparing ten and the retained two deployment slots."""

import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ci"))
import verify_openscience_m6_ten_capacity as ten


class TenPreflightTest(TestCase):
    source = {"candidate_owners": {"a": {}, "b": {}}, "max_active": 2, "capacity": ten.DEFAULT_CAPACITY}

    def sample(self, docker_free, layout="local-destinations", provision=True):
        with TemporaryDirectory() as tmp:
            target, backup = (Path(tmp) / key for key in ("data", "backup"))
            target.mkdir()
            backup.mkdir()
            free = {target: 118 * ten.GIB, backup: docker_free}
            with (patch.object(ten, "read", return_value=self.source),
                  patch.object(ten, "local_engine"), patch.object(ten, "separate_disks"),
                  patch.object(ten.subprocess, "check_output", return_value=str(backup)),
                  patch.object(ten, "available_bytes", side_effect=free.__getitem__),
                  patch.object(ten, "host_available_mib", return_value=42112)):
                return ten.preflight(target, backup, layout, provision=provision)

    def test_exact_free_disk_is_enough_and_one_byte_short_blocks(self):
        self.assertTrue(self.sample(56 * ten.GIB)["ready"])
        failed = self.sample(56 * ten.GIB - 1)
        self.assertEqual(failed["blockers"], ["docker"])
        self.assertEqual(failed["disks"]["docker"]["shortfall_bytes"], 1)

    def test_split_cold_changes_only_the_engine_reserve_on_verified_separate_disks(self):
        with patch.object(ten, "ten_docker_reserve_mib", return_value=1024):
            report = self.sample(46 * ten.GIB, provision=False)
            self.assertTrue(report["ready"])
            self.assertEqual(report["disk_policy"], "split_cold")
            self.assertEqual(report["standard_docker_required_bytes"], 56 * ten.GIB)
            self.assertEqual(report["disks"]["target"]["required_bytes"], 56 * ten.GIB)
            self.assertEqual(self.sample(46 * ten.GIB - 1, provision=False)["blockers"], ["docker"])
            self.assertEqual(self.sample(46 * ten.GIB)["blockers"], ["backup_build"])

    def test_build_requires_the_disks_for_the_selected_layout(self):
        local = self.sample(56 * ten.GIB)
        split = self.sample(56 * ten.GIB, "split")
        self.assertEqual([local["disks"][s]["required_bytes"] // ten.GIB for s in ("target_build", "backup_build")], [118, 48])
        self.assertEqual([split["disks"][s]["required_bytes"] // ten.GIB for s in ("target_build", "backup_build")], [85, 81])
        self.assertEqual(split["blockers"], ["backup_build"])
        self.assertTrue(self.sample(56 * ten.GIB, "split", provision=False)["ready"])

    def test_protected_deploy_roster_and_budget_are_required(self):
        for field, value in (("max_active", 1), ("candidate_owners", {"a": {}}),
                             ("capacity", {**ten.DEFAULT_CAPACITY, "workspace_memory_mib": 2144})):
            with self.subTest(field=field), self.assertRaises(ValueError):
                ten.limits({**self.source, field: value})

    def test_refuse_existing_station_names_outside_the_ten_profile(self):
        with self.assertRaises(ValueError):
            ten.prepare("nexpoly-m6-deploy-01")

    def test_gate_closes_after_lost_open_receipt_and_preserves_an_existing_open_gate(self):
        members = [{"user_id": role, "workspace_user_id": role} for role in ten.ROLES]
        stack = {"members": members}
        registry = {"candidate_owners": {r: {"user_id": r} for r in ten.ROLES}}
        was_open = False
        def dispatch(command, **_):
            nonlocal was_open
            was_open = command[-2] == "true"
            if was_open:
                raise TimeoutError("lost commit receipt")
            return SimpleNamespace(stdout=json.dumps({"changed": 1, "enabled": False}))
        with (patch.object(ten, "pg_target"), patch.object(ten, "query", side_effect=lambda *_: [was_open]),
              patch.object(ten.subprocess, "run", side_effect=dispatch) as switches):
            with self.assertRaises(TimeoutError), ten.browser_gate(stack, registry):
                self.fail("Unconfirmed admission")
            self.assertFalse(was_open)
            self.assertEqual(switches.call_count, 2)
            was_open = True
            with self.assertRaises(ValueError), ten.browser_gate(stack, registry):
                self.fail("Already open station")
            self.assertEqual(switches.call_count, 2)
            self.assertTrue(was_open)
