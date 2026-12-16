"""Candidate backing-image checks, group allocation leases and threshold update recovery."""

import fcntl
import os
from pathlib import Path
import stat
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(SCRIPTS), str(SCRIPTS.parent / "ops/openscience-per-user-dev")]
import candidate_gate as guest  # noqa: E402
import candidate_water as host  # noqa: E402
import quota_nfs  # noqa: E402


class CandidateGuard(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.policy = dict(
            filesystem_uuid=str(uuid4()), low_bytes=128, recover_bytes=192
        )
        self.claim = dict(
            deployment=uuid4().hex,
            phase="src",
            registry_sha256="d" * 64,
            filesystem_uuids={role: str(uuid4()) for role in "ab"},
        )
        self.registry = Mock(root=self.root, data=dict(native_claim=self.claim))
        self.registry.quota_keys.return_value = ["a", "b"]

    def test_backing_image_replacement_refused_even_on_same_host_partition(self):
        image = self.root / "src-a.raw"
        image.write_bytes(b"test")
        info = image.stat()
        pin = dict(
            file=str(image),
            inode=info.st_ino,
            device=f"{os.major(info.st_dev)}:{os.minor(info.st_dev)}",
        )
        free, total = quota_nfs.host_space(pin)
        self.assertGreater(total, free)
        with patch.object(quota_nfs, "host_space", return_value=(free, total)):
            self.assertEqual(quota_nfs.host_free_mib(pin), free // 1024**2)
        image.rename(self.root / "previous")
        image.write_bytes(b"other")
        with self.assertRaisesRegex(ValueError, "differs"):
            quota_nfs.host_space(pin)

    def test_direct_inode_reserve_has_distinct_trigger_and_recovery_boundaries(self):
        import candidate_direct_guard as direct

        sample = direct.inode_space(SimpleNamespace(f_files=234_422_272, f_favail=1_000_000))
        sample["available_bytes"] = self.policy["recover_bytes"] + 1
        self.assertEqual((sample["low_inodes"], sample["recover_inodes"]), (234_423, 293_029))
        self.assertFalse(host.water_monitor.capacity_low(self.policy, "normal", sample))
        for available, previous, expected in (
            (234_423, "normal", True), (234_424, "normal", False),
            (293_028, "low", True), (293_029, "low", False), (293_028, "unavailable", True),
        ):
            with self.subTest(available=available, previous=previous):
                self.assertEqual(host.water_monitor.capacity_low(
                    self.policy, previous, dict(sample, available_inodes=available)), expected)
        with self.assertRaisesRegex(ValueError, "inode sample"):
            host.water_monitor.capacity_low(self.policy, "normal", dict(sample, available_inodes=-1))

    def test_direct_rebind_invalidates_watchdog_proof_even_if_all_uuids_match(self):
        self.registry.data["direct_storage"] = {
            r: dict(role=r, guard_revision=2, guard_containers=["1" * 64, "2" * 64],
                    workspace_device=f"7:{i}", workspace_inode=12)
            for i, r in enumerate("ab")
        }
        pool = host.CandidatePool(self.registry, self.policy)
        pool.control.mkdir(mode=0o700)
        before = host.installation_record(pool)
        host.water_monitor.publish(pool.control / "installed.json", before)
        self.assertTrue(host.installation_matches(pool))
        self.registry.data["direct_storage"]["b"]["workspace_device"] = "7:100"
        self.assertFalse(host.installation_matches(pool))
        self.registry.data["direct_storage"]["b"]["workspace_device"] = "7:1"
        self.registry.data["direct_storage"]["b"]["guard_containers"][0] = "3" * 64
        self.assertFalse(host.installation_matches(pool))
        # Recovery after a rebind saved its watermark but left the previous
        # generation's installed.json behind.
        self.registry.data["disk_watermark"] = self.policy
        with (
            patch.object(host, "polling", return_value=True),
            patch.object(host.CandidatePool, "space"),
            patch.object(host.CandidatePool, "guest", return_value={
                "errors": {}, "workspaces": {"a": {}, "b": {}}
            }) as install,
            patch.object(host, "observe", return_value={"state": "normal"}),
        ):
            self.assertEqual(host.configure(self.registry, self.policy, None)["state"], "normal")
            install.assert_called_once_with("install")
            self.assertTrue(host.installation_matches(pool))

    def test_direct_watchdog_can_attempt_expiry_while_rpc_owns_the_lock(self):
        import candidate_direct_guard as direct

        self.assertEqual(direct.LEASE_SECONDS, guest.LEASE_SECONDS)
        with patch.object(direct, "ADMIN", self.root):
            with direct.locked() as owner:
                self.assertTrue(owner)
                with direct.locked(blocking=False) as acquired:
                    self.assertFalse(acquired)
            with direct.locked(blocking=False) as acquired:
                self.assertTrue(acquired)

    def test_holder_can_fence_while_watchdog_keeps_the_lock(self):
        import candidate_direct_guard as direct

        with patch.object(direct, "ADMIN", self.root), direct.locked():
            # Simulate a stalled watchdog that never releases its advisory lock.
            with patch.object(direct, "clock", side_effect=[5., 5.3]):
                with direct.locked() as acquired:
                    self.assertFalse(acquired)
            (self.root / "deadline").write_text("20")
            (self.root / "heartbeat").write_text("1")
            handles = {"a": (12, 210000)}
            with patch.object(direct, "clock", return_value=5.), patch.object(
                direct, "close_all", side_effect=[{"a": "retry"}, {}]
            ) as close:
                direct.fence_stale_lease(handles)
                self.assertTrue((self.root / "deadline").exists())
                direct.fence_stale_lease(handles)
                self.assertFalse((self.root / "deadline").exists())
                self.assertEqual(close.call_count, 2)
                close.assert_called_with(handles)

    def test_absent_supervisor_and_stale_lock_file_do_not_authorize_registration(self):
        self.assertFalse(host.polling(self.root))
        with self.assertRaisesRegex(ValueError, "updated candidate supervisor"):
            host.configure(self.registry, self.policy, None)
        with (self.root / "host-watermark-poller.lock").open("a") as fd:
            fcntl.flock(fd, fcntl.LOCK_EX)
            self.assertTrue(host.polling(self.root))
        self.assertFalse(host.polling(self.root))

    def test_six_user_gate_requires_every_image_and_every_guest_quota(self):
        roles = "abcdef"
        self.claim["filesystem_uuids"] = {role: str(uuid4()) for role in roles}
        self.registry.quota_keys.return_value = list(roles)
        self.registry.data.update(
            host_media={role: dict(device="1:2", inode=i) for i, role in enumerate(roles)},
            nfs_endpoints={role: {"slot": "src-" + role} for role in roles},
            candidate_owners={role: {"uid": 220000 + i} for i, role in enumerate(roles)},
        )
        pool = host.CandidatePool(self.registry, self.policy)
        self.registry.data["host_media"]["f"]["inode"] = self.registry.data["host_media"]["a"]["inode"]
        with self.assertRaisesRegex(ValueError, "distinct source images"):
            pool.space()
        rows = {role: dict(user_hard_bytes=2_000_000_000, uid=self.registry.data["candidate_owners"][role]["uid"])
                for role in roles}
        with patch.object(pool, "space", return_value={}), patch.object(pool, "guest", return_value=dict(workspaces=rows, errors={})):
            self.assertEqual(set(pool.gate("inspect")["workspaces"]), set(roles))
            del rows["f"]
            with self.assertRaisesRegex(ValueError, "omitted"):
                pool.gate("inspect")

    def test_failed_install_is_retried_with_pinned_configuration(self):
        failed = {"errors": {"b": "quota"}, "workspaces": {}}
        ok = {"errors": {}, "workspaces": {"a": {}, "b": {}}}
        with (
            patch.object(host, "polling", return_value=True),
            patch.object(host.CandidatePool, "space"),
            patch.object(
                host.CandidatePool, "guest", side_effect=[failed, ok]
            ) as install,
            patch.object(host, "observe", return_value={"state": "normal"}),
        ):
            with self.assertRaisesRegex(ValueError, "All candidate watchdog"):
                host.configure(self.registry, self.policy, None)
            self.assertEqual(self.registry.data["format"], 5)
            self.assertFalse((self.root / "host-watermark/installed.json").exists())
            host.configure(self.registry, self.policy, None)
            changed = {**self.policy, "low_bytes": 150}
            host.configure(self.registry, changed, None)
            self.assertEqual(install.call_count, 2)
            self.assertEqual(self.registry.data["disk_watermark"], changed)
            with self.assertRaisesRegex(ValueError, "Different host filesystem"):
                host.configure(
                    self.registry, {**changed, "filesystem_uuid": str(uuid4())}, None
                )
            self.assertEqual(self.registry.data["disk_watermark"], changed)

    def test_bulk_probe_maps_each_signature_to_its_device_and_refuses_wrong_or_missing_rows(self):
        devices = [Path("/dev/vdb"), Path("/dev/vdc")]
        def device_stat(device):
            index = devices.index(device)
            return SimpleNamespace(st_mode=stat.S_IFBLK, st_dev=5, st_ino=index + 100, st_rdev=index + 200)
        a = "DEVNAME=/dev/vdb\nLABEL=src-a\nUUID=a-uuid\nTYPE=ext4"
        b = "DEVNAME=/dev/vdc\nLABEL=src-b\nUUID=b-uuid\nTYPE=ext4"
        with patch.object(Path, "stat", device_stat), patch.object(guest.quota.subprocess, "run") as probe:
            probe.return_value.stdout = b + "\n\n" + a
            rows = guest.quota.probe_devices(devices)
            self.assertEqual(rows[(5, 100, 200)]["UUID"], "a-uuid")
            self.assertEqual(rows[(5, 101, 201)]["LABEL"], "src-b")
            self.assertEqual(probe.call_args.args[0], ["blkid", "-p", "-o", "export", "/dev/vdb", "/dev/vdc"])
            for malformed in (a, a + "\n\n" + a, a + "\n\n" + b.replace("/dev/vdc", "/dev/vdd")):
                with self.subTest(malformed=malformed), self.assertRaises(guest.quota.QuotaError):
                    probe.return_value.stdout = malformed
                    guest.quota.probe_devices(devices)

    def test_six_owner_open_shares_one_live_probe_and_bulk_failure_blocks_each_disk_independently(self):
        roles = list("abcdef")
        claim = dict(self.claim, filesystem_uuids={role: "disk-" + role for role in roles})
        snapshots = {"example": "one operation"}
        with (
            patch.object(guest, "owners", return_value=dict.fromkeys(roles)),
            patch.object(Path, "resolve", lambda path, strict: path),
            patch.object(guest.quota, "probe_devices", return_value=snapshots) as probe,
            patch.object(guest, "volume", side_effect=lambda role, *args: (role, {})) as volume,
            patch.object(guest.kernel, "set_group_gate") as gate,
        ):
            self.assertEqual(set(guest.apply(claim, "open")["workspaces"]), set(roles))
            probe.assert_called_once()
            self.assertTrue(all(c.args[-1] is snapshots for c in volume.call_args_list))
            gate.reset_mock()
            volume.reset_mock()
            probe.side_effect = OSError("one disk disappeared")
            self.assertEqual(set(guest.apply(claim, "open")["errors"]), set(roles))
            self.assertEqual([(c.args[0], c.args[-1]) for c in gate.call_args_list], [(r, "block") for r in roles])
            self.assertEqual([(c.args[0], c.args[-1]) for c in volume.call_args_list], [(r, None) for r in roles])

    def test_guest_lease_expiry_and_partial_open(self):
        ok = {"errors": {}, "workspaces": {}}
        with (
            patch.object(guest, "RUN", self.root),
            patch.object(guest, "apply", return_value=ok) as apply,
        ):
            with patch.object(guest.time, "monotonic", return_value=100):
                guest.guarded(self.claim, "open")
            with patch.object(
                guest.time, "monotonic", return_value=100 + guest.LEASE_SECONDS - 1
            ):
                guest.guarded(self.claim, "expiry")
            self.assertEqual(apply.call_count, 1)
            with patch.object(
                guest.time, "monotonic", return_value=100 + guest.LEASE_SECONDS
            ):
                guest.guarded(self.claim, "expiry")
            apply.assert_called_with(self.claim, "block", enable=True)
            self.assertFalse((self.root / "deadline").exists())
        with (
            patch.object(guest, "owners", return_value=dict(a="A", b="B")),
            patch.object(
                guest, "volume", side_effect=lambda role, *args: (role, {"role": role})
            ),
            patch.object(guest.kernel, "set_group_gate") as gate,
        ):

            def update(node, row, mode):
                if node == "b" and mode == "open":
                    raise ValueError("injected open failure")

            gate.side_effect = update
            result = guest.apply(self.claim, "open")
            self.assertIn("b", result["errors"])
            self.assertEqual(
                [(c.args[0], c.args[2]) for c in gate.call_args_list],
                [("a", "open"), ("b", "open"), ("a", "block"), ("b", "block")],
            )

    def test_bad_host_stat_still_blocks_guest_allocations(self):
        pool = host.CandidatePool(self.registry, self.policy)
        with (
            patch.object(
                pool, "guest", return_value=dict(workspaces={}, errors={})
            ) as rpc,
            patch.object(pool, "space", side_effect=OSError("missing host medium")),
        ):
            with self.assertRaises(OSError):
                pool.gate("open")
            rpc.assert_not_called()
            with self.assertRaises(OSError):
                pool.gate("block")
            rpc.assert_called_once_with("block")
