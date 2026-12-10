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

    def sample(self, docker_free, layout="local-destinations", provision=True, active=10):
        with TemporaryDirectory() as tmp:
            target, backup = (Path(tmp) / key for key in ("data", "backup"))
            target.mkdir()
            backup.mkdir()
            free = {target: (178 if active == 20 else 118) * ten.GIB, backup: docker_free}
            with (patch.object(ten, "read", return_value=self.source),
                  patch.object(ten, "local_engine"), patch.object(ten, "separate_disks"),
                  patch.object(ten.subprocess, "check_output", return_value=str(backup)),
                  patch.object(ten, "available_bytes", side_effect=free.__getitem__),
                  patch.object(ten, "host_available_mib", return_value=42112)):
                return ten.preflight(target, backup, layout, provision=provision, active=active)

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

    def test_twenty_owner_media_and_budget(self):
        with patch.object(ten, "ten_docker_reserve_mib", side_effect=AssertionError("ten-only discount")):
            report = self.sample(80 * ten.GIB, active=20)
        self.assertTrue(report["ready"])
        self.assertEqual(report["archive_image_bytes"], 64 * ten.GIB)
        self.assertEqual([report["disks"][name]["required_bytes"] // ten.GIB
                          for name in ("docker", "target", "target_build", "backup_build")], [76, 76, 178, 80])
        self.assertEqual(report["host_memory_mib"]["required"], 37952)
        self.assertEqual(self.sample(80 * ten.GIB - 1, active=20)["blockers"], ["backup_build"])

    def test_protected_deploy_roster_and_budget_are_required(self):
        for field, value in (("max_active", 1), ("candidate_owners", {"a": {}}),
                             ("capacity", {**ten.DEFAULT_CAPACITY, "workspace_memory_mib": 2144})):
            with self.subTest(field=field), self.assertRaises(ValueError):
                ten.limits({**self.source, field: value})

    def test_direct_station_keeps_per_owner_pins_and_source_watermark_thresholds(self):
        with TemporaryDirectory() as tmp:
            parent = Path(tmp)
            original, station = parent / "original", parent / "isolated"
            profile = ten.PROFILES["capacity_twenty"]
            source_deployment = "1" * 32
            water = {"filesystem_uuid": "source-fs", "low_bytes": 32*ten.GIB, "recover_bytes": 36*ten.GIB}
            source = {**self.source, "candidate_owners": {r: dict(user_id=r, uid=i, workspace=r)
                      for i, r in enumerate("ab")}, "deployment": source_deployment, "disk_watermark": water,
                      "quota_storage": {}, "host_media": {}}
            owners = {tag: dict(user_id="user-"+tag, uid=210000+i, workspace="work-"+tag)
                      for i, tag in enumerate("abcdefghijklmnopqrstu")}
            direct, quotas, media = {}, {}, {}
            for i, (role, owner) in enumerate(owners.items()):
                key = "deploy-m6/" + owner["user_id"]
                direct[key] = dict(uid=owner["uid"], role=role, source="/d/"+role, file="/img/"+role, filesystem_uuid=role)
                quotas[key] = {"filesystem_uuid": role}
                media[key] = dict(device="259:0", inode=100+i, file="/img/"+role)
            reg = dict(deployment="candidate", format=7, memory_profile="interactive", max_active=20,
                       candidate_owners=owners, capacity=ten.TWENTY_CAPACITY, disk_watermark={**water, "filesystem_uuid":"data-fs"},
                       direct_storage=direct, quota_storage=quotas, host_media=media)
            stack = dict(capacity_twenty=True, registry=str(station/"ws"), state_dir=str(station/"site"),
                         deployment="site-candidate", environment="deploy-m6", parent=profile["parent"], agent=profile["agent"])
            for directory in (original, station):
                (directory/"site").mkdir(parents=True)
                (directory/"ws").mkdir()
            (original/"ws/registry.json").write_text(json.dumps(source))
            (original/"site/deployment").write_text(source_deployment)
            (station/"site/deployment").write_text(stack["deployment"])
            (station/"site/running.json").write_text(json.dumps(stack))
            with patch.object(ten, "SOURCE", original), patch.object(ten.subprocess, "check_output", return_value="data-fs\n"):
                def validate(candidate):
                    (station/"ws/registry.json").write_text(json.dumps(candidate))
                    return ten.isolated(station/"site", 20)
                self.assertEqual(validate(reg), (stack, reg))
                with self.assertRaisesRegex(ValueError, "watermarks"):
                    validate({**reg, "disk_watermark": water})
                with self.assertRaisesRegex(ValueError, "direct storage bindings"):
                    validate({**reg, "nfs_endpoints": {}})
                direct["deploy-m6/user-a"]["uid"] = owners["b"]["uid"]
                with self.assertRaisesRegex(ValueError, "enrolled owner"):
                    validate(reg)

    def test_prepare_uses_short_cold_and_long_interactive_residency(self):
        with TemporaryDirectory() as tmp:
            source_path = Path(tmp) / "nexpoly-m6-deploy-01"
            (source_path / "ws").mkdir(parents=True)
            source = {**self.source, "deployment": "source", "image": "immutable",
                      "candidate_owners": {r: dict(user_id=r, workspace=r, uid=i) for i, r in enumerate("ab")}}
            (source_path / "ws/registry.json").write_text(json.dumps(source))
            for active, title, seconds in ((10, "ten", 90), (20, "twenty", 1800)):
                def initialize(args, **kwargs):
                    self.assertEqual(args[args.index("--idle-seconds") + 1], str(seconds))
                    self.assertEqual("--memory-profile" in args, active == 20)
                    directory = Path(args[args.index("--state-dir") + 1])
                    directory.mkdir()
                    owners = json.loads((directory.parent / "owners.json").read_bytes())
                    registry = dict(deployment="fresh", image="immutable", max_active=active, candidate_owners=owners,
                                    capacity=ten.limits(source, active), workspaces={})
                    (directory / "registry.json").write_text(json.dumps(registry))
                with self.subTest(active=active), patch.object(ten, "SOURCE", source_path), patch.object(
                    ten.subprocess, "run", side_effect=initialize
                ):
                    result = ten.prepare("nexpoly-m6-" + title + "-test", active)
                    self.assertEqual(result["members"], active + 1)

    def test_refuse_existing_station_names_outside_the_ten_profile(self):
        with self.assertRaises(ValueError):
            ten.prepare("nexpoly-m6-deploy-01")

    def test_admission_status_only_reads_the_attested_roster(self):
        members = [{"user_id": r, "workspace_user_id": r} for r in ten.ROLES]
        reg = {"candidate_owners": {r: {"user_id": r} for r in ten.ROLES}}
        row = {"changed": False, "enabled": True, "roster_matches": True}
        with (patch.object(ten, "pg_target", return_value="dedicated"),
              patch.object(ten, "query", return_value=[row]) as select,
              patch.object(ten.subprocess, "run") as mutate):
            self.assertEqual(ten.capacity_admission({"members": members}, reg, 10), row)
            pg, sql, roster, db = select.call_args.args
            self.assertEqual((pg, db), ("dedicated", "nexpoly_deploy_m6"))
            self.assertEqual(roster, {r: r for r in ten.ROLES})
            self.assertNotRegex(sql.upper(), "FOR UPDATE|UPDATE |LOCK TABLE|FOR SHARE")
            mutate.assert_not_called()
            row["roster_matches"] = False
            with self.assertRaisesRegex(ValueError, "roster"):
                ten.capacity_admission({"members": members}, reg, 10)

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
