"""9001 enrollment contracts. No Docker, kernel mounts or deployed fixtures."""
import copy
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import socket
import struct
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import time
import unittest
from unittest.mock import MagicMock, patch
from uuid import UUID, uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "ops/openscience-per-user-dev")]
import openscience_per_user_dev as manager
import openscience_per_user_service as service
import dev9001_registry as dev
import candidate_direct_volumes as media
import candidate_direct_guard as guard_module

direct = manager.pilot_module("quota_direct")


def roster(n):
    ids = [str(uuid4()) for _ in range(n)]
    return dict(environment=dev.ENV, members=[dict(user_id=user, workspace_user_id=user) for user in ids])


class Enrollment(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(dir="/tmp")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.registry = manager.Registry(self.root / "workspaces")
        self.registry.root.mkdir(mode=0o700)
        self.source = self.root / "storage"
        self.setup_profile(2)
        self.args = SimpleNamespace(image="sha256:"+"a"*64, candidate_members=self.root / "members",
                                    candidate_owners=None, dev9001_plan=self.root / "plan",
                                    idle_seconds=100, max_active=2, memory_profile=None)

    def setup_profile(self, n):
        self.bindings = roster(n)
        self.plan = dev.plan(self.bindings, str(uuid4()), 32768, 36864)

    def init(self):
        dev.create_exclusive(self.args.dev9001_plan, self.plan)
        dev.create_exclusive(self.args.candidate_members, self.bindings)
        with patch.object(manager, "software_image"), patch.object(manager, "docker"):
            result = self.registry.initialize(self.args)
            self.assertEqual(self.registry.initialize(self.args), result)
        self.assertEqual((result["registered"], result["format"]), (len(self.plan["owners"]), 6))

    def manifest(self):
        # Simulate holder replies, while open-file inode checks still use real private test files.
        self.init()
        dev.create_exclusive(self.registry.root / "dev9001-source.json", dev.source_record(self.source, self.plan))
        (self.source / "images").mkdir(parents=True)
        device = media.device(self.source.stat().st_dev)
        host = dict(filesystem_type="ext4", filesystem_uuid=self.plan["backing_uuid"], device=device)
        self.spec = dict(format=1, claim="f"*64, holder_id="1"*64, watchdog_id="2"*64, host_media=host,
                         deployment=self.plan["deployment"], socket=str(self.source / "rpc/guard.sock"),
                         registry_sha256=hashlib.sha256(os.fsencode(self.registry.root)).hexdigest(), workspaces={})
        self.live = dict(errors=[], watchdog_active=True, space=host.copy(), workspaces={},
                         deployment=self.plan["deployment"], registry_sha256=self.spec["registry_sha256"])
        for i, (role, row) in enumerate(self.plan["owners"].items()):
            file = self.source / "images" / (role + ".ext4")
            file.touch(mode=0o600)
            entry = dict(row, device=device, file=str(file), inode=file.stat().st_ino, workspace_device="7:"+str(i),
                         workspace_inode=12, source=str(self.source / "published" / ("vol-" + role) / "workspace"),
                         volume_label=manager.pilot_module("quota").volume_label(row, "src"))
            self.spec["workspaces"][role] = entry
            self.live["workspaces"][role] = dict(entry, user_hard_bytes=2_000_000_000, user_used_bytes=4096,
                                                   quota_flags=15, group_gate="open", group_hard_kib=0, group_hard_inodes=0)
        self.file = self.root / "manifest"
        dev.create_exclusive(self.file, self.spec)
        def inspect(*args):
            if len(args) == 3:
                return self.live
            return dict(self.live, workspaces={args[3]: self.live["workspaces"][args[3]]})
        guard = direct.pilot_module("candidate_direct_guard")
        for effect in [patch.object(guard, "request", side_effect=inspect),
                       patch.object(self.registry, "resident_ids", return_value=set()),
                       patch.object(direct, "has_consumers", return_value=False),
                       patch.object(manager.pilot_module("quota_web_files"), "prepare")]:
            effect.start()
            self.addCleanup(effect.stop)

    def test_reject_duplicate_or_other_site_bindings(self):
        for n in (0, 1, 3, 20, 22):
            with self.assertRaises(ValueError):
                dev.plan(roster(n), str(uuid4()), 64, 1024)
        for field in ("workspace", "uid", "filesystem_uuid", "user_id", "environment", "gid"):
            bad = copy.deepcopy(self.plan)
            row = bad["owners"]["a"]
            row[field] = bad["owners"]["b"][field] if field != "environment" else "deploy-m6"
            if field == "uid":
                row["gid"] = row["uid"]
            with self.subTest(field), self.assertRaises(ValueError):
                dev.validate(bad)
        self.bindings["members"].reverse()
        with self.assertRaises(ValueError):
            dev.enrollment(self.plan, self.bindings)
        self.bindings["members"][0]["workspace_user_id"] = str(uuid4())
        with self.assertRaises(ValueError):
            dev.accounts(self.bindings)

    def test_manifest_never_overwrites_or_accepts_aliases(self):
        path = self.args.dev9001_plan
        dev.create_exclusive(path, self.plan)
        with self.assertRaises(FileExistsError):
            dev.create_exclusive(path, {})
        path.chmod(0o644)
        with self.assertRaises(ValueError):
            dev.read(path)
        path.chmod(0o600)
        path.write_text('{"deployment": "x", "deployment":"y"}')
        with self.assertRaises(ValueError):
            dev.read(path)
        alias = self.root / "alias"
        alias.symlink_to(path)
        with self.assertRaises(ValueError):
            dev.read(alias)

    def test_legacy_registry_cannot_auto_create_9001(self):
        self.registry.data = dict(format=1, deployment="legacy", workspaces={})
        with self.assertRaises(manager.Problem):
            self.registry.workspace(dev.ENV, str(uuid4()), create=True)
        self.assertFalse(self.registry.data["workspaces"])
        self.assertFalse(self.registry.file.exists())

    def test_unbound_and_wrong_storage_fail_before_docker(self):
        self.init()
        with self.assertRaises(manager.Problem):
            self.registry.workspace(dev.ENV, self.plan["owners"]["a"]["user_id"], create=True)
        with self.assertRaises(manager.Problem):
            self.registry.register_quota_storage([])
        with self.assertRaises(manager.Problem):
            self.registry.register_direct(self.root / "unknown", reattach=True)
        with patch.object(media, "run") as run, self.assertRaises((OSError, ValueError)):
            media.prepare(self.source, self.registry.root)
        run.assert_not_called()
        self.assertFalse(self.source.exists())
        self.assertFalse((self.registry.root / "dev9001-source.json").exists())

    def test_reserve_once_before_provisioning(self):
        self.init()
        with (patch.object(media, "check_backing") as backing,
              patch.object(media, "_prepare") as prepare):
            media.prepare(self.source, self.registry.root)
            backing.assert_called_once()
            self.assertIsNone(backing.call_args.kwargs["reserved"])
            prepare.assert_called_once()
            _, _, _, claim, policy = prepare.call_args.args
            self.assertEqual(policy, dev.watermark(self.plan))
            self.assertEqual(claim["filesystem_uuids"], {
                role: row["filesystem_uuid"] for role, row in self.plan["owners"].items()
            })
            for path in [self.source, self.root / "other"]:
                with self.assertRaises(FileExistsError):
                    media.prepare(path, self.registry.root)
            prepare.assert_called_once()

    def test_in_place_capacity_counts_metadata_without_charging_images_twice(self):
        import dev9001_disk as disk

        gib = 1024**3
        profile = dev.plan(roster(21), str(uuid4()), 76 * 1024, 80 * 1024)
        data = dict(dev9001=profile, capacity=manager.TWENTY_CAPACITY)
        policy = dev.watermark(profile)
        margin = disk._budget(63 * gib, 0)
        self.assertGreater(margin, 0)
        docker = SimpleNamespace(f_bavail=100, f_frsize=gib)
        with (patch.object(manager, "local_engine"), patch.object(manager, "docker_data_root"),
              patch.object(os, "statvfs", return_value=docker),
              patch.object(manager, "host_available_mib", return_value=128 * 1024)):
            def check(available, *, in_place=True):
                media._check_capacity(data, policy, "8:2", available, in_place=in_place)

            check(110 * gib)
            check(80 * gib + margin)
            with self.assertRaisesRegex(ValueError, "recovery floor"):
                check(80 * gib + margin - 1)
            with self.assertRaisesRegex(ValueError, "recovery floor"):
                check(143 * gib - 1, in_place=False)
            check(143 * gib, in_place=False)
            # A lower plan watermark cannot relax the supervisor's own floors.
            policy["recover_bytes"] = 36 * gib
            with self.assertRaisesRegex(manager.CapacityRefusal, "workspace media"):
                check(76 * gib + margin - 1)
            docker.f_bavail = 75
            with self.assertRaisesRegex(manager.CapacityRefusal, "Docker"):
                check(110 * gib)

    def reservations(self):
        import dev9001_disk as disk
        self.setup_profile(21)
        self.args.max_active = 20
        self.args.memory_profile = "interactive"
        self.init()
        self.base = self.root / "private"
        self.base.mkdir(mode=0o700)
        self.source = self.base / "media"
        self.blank = self.base / "reserve"
        self.blank.mkdir(mode=0o700)
        self.ledger = self.base / "reservations.json"
        self.claim = self.registry.root / "dev9001-source.json"
        self.rows = {}
        for effect in (patch.object(disk, "DATA", self.root), patch.object(media, "IMAGE_BYTES", 128 * 1024),
                       patch.object(media, "RESERVED_MEDIA", self.source),
                       patch.object(media, "_image_device", return_value=self.base.stat().st_dev),
                       patch.object(media, "check_backing")):
            effect.start()
            self.addCleanup(effect.stop)
        for r in dev.ROLES:
            path = self.blank / (r + ".raw")
            path.touch(mode=0o600)
            with path.open("r+b") as f:
                os.posix_fallocate(f.fileno(), 0, media.IMAGE_BYTES)
            s = path.stat()
            self.rows[r] = dict(path=str(path), future_ext4_path=str(self.source / "images" / (r + ".ext4")),
                                role=r.upper(), purpose="denied_control" if r == "u" else "tenant",
                                allocated_bytes=s.st_blocks * 512, ctime_ns=s.st_ctime_ns,
                                device=s.st_dev, inode=s.st_ino, size_bytes=s.st_size)
        ledger = dict(kind="blank_capacity_reservations_only", environment=dev.ENV, reserved=self.rows,
                      paths=[[p.stat().st_dev, p.stat().st_ino] for p in (self.base, self.blank)],
                      backing_uuid=self.plan["backing_uuid"], media_root_must_remain_absent=str(self.source),
                      max_active=20, accounts_bound=0, volumes_enrolled=0, quota_enabled=False,
                      deployment_authorized=False, intended_per_user_quota_bytes=2_000_000_000)
        dev.create_exclusive(self.ledger, ledger)
        return dict(plan=self.args.dev9001_plan, plan_sha256=hashlib.sha256(self.args.dev9001_plan.read_bytes()).hexdigest(),
                    reservations_sha256=hashlib.sha256(self.ledger.read_bytes()).hexdigest())

    def test_reservations_never_fall_back_or_allow_modified_blank_media(self):
        pins = self.reservations()
        with patch.object(media, "run") as run:
            for bad in ({}, dict(pins, plan_sha256="0"*64), dict(pins, reservations_sha256="0"*64)):
                with self.assertRaises(ValueError):
                    media.prepare(self.source, self.registry.root, **bad)
            last = self.blank / "u.raw"
            last.chmod(0o640)
            with self.assertRaises(ValueError):
                media.prepare(self.source, self.registry.root, **pins)
            last.chmod(0o600)
            # A written zero block must be refused even when the ledger matches its new stat.
            with last.open("r+b") as f:
                f.write(bytes(4096))
                f.flush()
                os.fsync(f.fileno())
            ledger = dev.read(self.ledger)
            ledger["reserved"]["u"].update(ctime_ns=last.stat().st_ctime_ns, allocated_bytes=last.stat().st_blocks * 512)
            self.ledger.write_text(json.dumps(ledger))
            pins["reservations_sha256"] = hashlib.sha256(self.ledger.read_bytes()).hexdigest()
            with self.assertRaisesRegex(ValueError, "fully unwritten"):
                media.prepare(self.source, self.registry.root, **pins)
            run.assert_not_called()
        self.assertFalse(self.claim.exists())
        self.assertFalse(self.source.exists())

    def test_reserved_images_keep_original_inodes_claim_before_move_and_never_retry(self):
        pins = self.reservations()
        def format_image(*args, pass_fds, stdin):
            self.assertEqual(dev.read(self.claim), dev.source_record(self.source, self.plan))
            self.assertFalse(list(self.blank.iterdir()))
            self.assertIn("quotatype=usrquota:grpquota,nodiscard", args)
            fd, = pass_fds
            self.assertEqual(args[-1], f"/proc/self/fd/{fd}")
            sb = bytearray(1024)
            sb[56:58] = b"\x53\xef"
            sb[101] = 1
            sb[104:120] = UUID(args[args.index("-U")+1]).bytes
            sb[120:136] = args[args.index("-L")+1].encode()
            struct.pack_into("<II", sb, 0x240, 3, 4)
            # Reopen as mkfs does. The file lease probe must have been released.
            self.assertEqual(fcntl.fcntl(fd, fcntl.F_GETLEASE), fcntl.F_UNLCK)
            with open(args[-1], "r+b") as out:
                os.pwrite(out.fileno(), sb, 1024)
        with patch.object(media, "run", side_effect=format_image) as run:
            media.prepare(self.source, self.registry.root, **pins)
            self.assertIsInstance(media.check_backing.call_args.kwargs["reserved"], media.ReservedImages)
            cfg = dev.read(self.source / "admin/config.json")
            for r, expected in self.rows.items():
                row = cfg["workspaces"][r]
                self.assertEqual(row["file"], expected["future_ext4_path"])
                self.assertEqual(row["inode"], expected["inode"])
                self.assertEqual(row["filesystem_uuid"], self.plan["owners"][r]["filesystem_uuid"])
            with self.assertRaises(ValueError):
                media.prepare(self.source, self.registry.root, **pins)
            self.assertEqual(run.call_count, 21)

    def test_reserved_rejects_open_writer_and_inode_replacement_before_claim(self):
        pins = self.reservations()
        path = self.blank / "u.raw"
        with patch.object(media, "run") as run:
            with path.open("r+b"), self.assertRaises(BlockingIOError):
                media.prepare(self.source, self.registry.root, **pins)
            displaced = self.base / "old.raw"
            path.rename(displaced)
            path.touch(mode=0o600)
            with path.open("r+b") as f:
                os.posix_fallocate(f.fileno(), 0, media.IMAGE_BYTES)
            with self.assertRaisesRegex(ValueError, "reservation identity"):
                media.prepare(self.source, self.registry.root, **pins)
            self.assertEqual(displaced.stat().st_ino, self.rows["u"]["inode"])
            self.assertFalse(self.claim.exists())
            self.assertFalse(self.source.exists())
            run.assert_not_called()

    def test_reserved_mkfs_failure_keeps_images_and_claim_without_config_or_retry(self):
        pins = self.reservations()
        with patch.object(media, "run", side_effect=OSError("mkfs interrupted")) as run:
            with self.assertRaisesRegex(OSError, "mkfs interrupted"):
                media.prepare(self.source, self.registry.root, **pins)
            self.assertTrue(self.claim.exists())
            self.assertFalse((self.source / "admin/config.json").exists())
            for row in self.rows.values():
                self.assertEqual(Path(row["future_ext4_path"]).stat().st_ino, row["inode"])
            with self.assertRaises(ValueError):
                media.prepare(self.source, self.registry.root, **pins)
            run.assert_called_once()

    def test_reserved_image_racing_destination_never_replaced_and_partial_claim_retained(self):
        pins = self.reservations()
        destination = self.source / "images/b.ext4"
        move = media._rename_new
        def race(src, original, dst, name):
            if name == destination.name:
                destination.write_bytes(b"existing")
            move(src, original, dst, name)
        with patch.object(media, "_rename_new", side_effect=race), patch.object(media, "run") as run:
            with self.assertRaises(FileExistsError):
                media.prepare(self.source, self.registry.root, **pins)
            self.assertTrue(self.claim.exists())
            self.assertEqual(destination.read_bytes(), b"existing")
            self.assertEqual((self.blank / "b.raw").stat().st_ino, self.rows["b"]["inode"])
            self.assertEqual((self.source / "images/a.ext4").stat().st_ino, self.rows["a"]["inode"])
            with self.assertRaises(ValueError):
                media.prepare(self.source, self.registry.root, **pins)
            run.assert_not_called()

    def test_initial_layout_is_private_and_never_reused(self):
        pin = self.plan["owners"]["a"]
        with patch.object(os, "chown") as chown:
            guard_module.initialize_workspace(self.source, pin)
            self.assertEqual(chown.call_count, 9)
            chown.assert_called_with(self.source, pin["uid"], pin["uid"])
            self.assertEqual((self.source / ".m1-owner").read_text(), pin["workspace"])
            for child in ["files/general", "files/projects", "records", "home", "state", "config", "cache"]:
                self.assertEqual((self.source / child).stat().st_mode & 0o777, 0o700)
            with self.assertRaises(FileExistsError):
                guard_module.initialize_workspace(self.source, pin)

    def test_9001_relay_never_mounts_or_starts_the_demo_model(self):
        self.manifest()
        self.registry.register_direct(self.file)
        a = self.registry.workspace(dev.ENV, self.plan["owners"]["a"]["user_id"])
        with (patch.object(manager, "docker", return_value="opaque") as docker,
              patch.object(a, "m3_overlay", return_value=({}, {}))):
            self.assertEqual(a.create_fixture(), ("opaque", {}, False))
            command = docker.call_args.args
            self.assertEqual(command[:2], ("run", "-d"))
            self.assertEqual(command[-len(manager.DEV9001_RELAY):], tuple(manager.DEV9001_RELAY))
            self.assertNotIn("/fixture.py", " ".join(command))

    def cold_relay(self, *, failure=None):
        """Exercise the real registry, owner/probe locks, generation and failure cleanup."""
        self.setup_profile(21)
        self.args.max_active, self.args.memory_profile = 20, "interactive"
        self.manifest()
        self.registry.register_direct(self.file)
        self.registry.data["disk_watermark"] = dev.watermark(self.plan)
        self.registry.save()
        root, user = self.registry.root, self.plan["owners"]["a"]["user_id"]
        fixture_id, backend_id = "1"*64, "2"*64
        containers, actions = {}, []

        def docker(*args, **kwargs):
            if args[:2] == ("ps", "-a"):
                return "fixture|" + ws.row["id"]
            if args[:2] == ("container", "inspect"):
                if args[-1] == fixture_id:
                    return "[]"  # No M3 overlay on the relay during failure cleanup.
                role = {ws.fixture: "fixture", ws.backend: "backend"}[args[-1]]
                if role not in containers:
                    return None
                identifier, state = containers[role]
                image = manager.PYTHON if role == "fixture" else reg.data["image"]
                return "\n".join([json.dumps(ws.labels(role)), identifier, state, image, "123"])
            actions.append(args[0])
            if args[0] == "create":
                self.assertTrue(reg.locks.lifecycle_held)
                self.assertNotIn("-d", args)
                self.assertEqual(args[args.index("--network")+1], "none")
                self.assertEqual(args[args.index("--memory")+1], f"{manager.FIXTURE_MEMORY_MIB}m")
                self.assertEqual(args[-len(manager.DEV9001_RELAY):], tuple(manager.DEV9001_RELAY))
                containers["fixture"] = (fixture_id, "running" if failure == "early" else "created")
                return fixture_id
            if args[0] == "start":
                self.assertEqual(args, ("start", fixture_id))
                self.assertTrue(reg.unlocked)
                for kind in ("lock", "probe"):
                    with manager.workspace_lock(root, dev.ENV, user, kind=kind, blocking=False) as acquired:
                        self.assertFalse(acquired)
                with (root / "lifecycle.lock").open("a") as serial:
                    fcntl.flock(serial, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    other = manager.Registry(root)
                    charged = other.resident_ids()
                    self.assertEqual(charged, {ws.row["id"]})
                    self.assertEqual(other.reconcile_residents(charged, "other"), (charged, 0))
                if failure == "start":
                    raise manager.Problem("start failed")
                containers["fixture"] = ("3"*64 if failure == "replaced" else fixture_id,
                                         "exited" if failure == "exited" else "running")
                if failure == "ack":
                    raise manager.Problem("lost start reply")
                return fixture_id
            if args[:2] == ("run", "-d"):
                self.assertTrue(reg.unlocked)
                self.assertEqual(containers["fixture"], (fixture_id, "running"))
                self.assertEqual(args[args.index("--network")+1], "container:" + fixture_id)
                containers["backend"] = (backend_id, "running")
                return backend_id
            if args[0] in ("stop", "rm"):
                self.assertTrue(reg.locks.lifecycle_held)
                self.assertEqual(args[-1], fixture_id)
                if args[0] == "rm":
                    containers.pop("fixture")
                return fixture_id
            self.fail(f"Unexpected Docker action {args[0]}")

        with (manager.locked_registry(root, False, operation="ensure", workspace=(dev.ENV, user)) as reg,
              patch.object(manager, "docker", docker),
              patch.object(manager.Workspace, "m3_overlay", return_value=({}, {})),
              patch.object(manager.Workspace, "verify_pair") as verify,
              patch.object(manager.Workspace, "verify_live_quota_mount"),
              patch.object(manager.Workspace, "ready") as ready):
            ws = reg.workspace(dev.ENV, user)
            if failure:
                with self.assertRaisesRegex(manager.Problem, {
                        "early": "could not be verified", "exited": "did not start as expected",
                        "start": "start failed", "ack": "lost start reply", "replaced": "left in place"}[failure]):
                    ws.start_pair(True, reserve_with_fixture=True)
                verify.assert_not_called()
                ready.assert_not_called()
            else:
                result = ws.start_pair(True, reserve_with_fixture=True)
                self.assertEqual((result["container_id"], result["generation"]), (backend_id, 1))
                verify.assert_called_once()
                ready.assert_called_once()
                self.assertEqual(ready.call_args.args[0], {"id": fixture_id, "state": "running"})
        row = manager.Registry(root).workspace(dev.ENV, user).row
        self.assertEqual(row["failed_starts"], int(bool(failure)))
        self.assertEqual(row["retry_after"] > 0, bool(failure))
        return actions, set(containers)

    def test_twenty_reserves_relay_before_unlocked_launch(self):
        self.assertEqual(self.cold_relay(), (["create", "start", "run"], {"fixture", "backend"}))

    def test_unstarted_relay_releases_reservation(self):
        self.assertEqual(self.cold_relay(failure="start"), (["create", "start", "rm"], set()))

    def test_relay_cannot_run_before_reservation_is_verified(self):
        self.assertEqual(self.cold_relay(failure="early"), (["create", "stop", "rm"], set()))

    def test_exited_relay_never_launches_backend(self):
        self.assertEqual(self.cold_relay(failure="exited"), (["create", "start", "rm"], set()))

    def test_relay_start_lost_reply_cleans_up_live_reservation(self):
        self.assertEqual(self.cold_relay(failure="ack"), (["create", "start", "stop", "rm"], set()))

    def test_replaced_relay_is_neither_used_nor_removed(self):
        self.assertEqual(self.cold_relay(failure="replaced"), (["create", "start"], {"fixture"}))

    def resident(self, *, for_command=False):
        self.setup_profile(21)
        self.args.max_active, self.args.memory_profile = 20, "interactive"
        self.manifest()
        self.registry.register_direct(self.file)
        self.registry.data["disk_watermark"] = dev.watermark(self.plan)
        user = self.plan["owners"]["a"]["user_id"]
        self.registry.data["workspaces"][dev.ENV + "/" + user]["generation"] = 1
        self.registry.save()
        reg = self.registry if for_command else self.enterContext(
            manager.locked_registry(self.registry.root, False, operation="ensure", workspace=(dev.ENV, user)))
        ws = reg.workspace(dev.ENV, user)
        ws.secret_dir.mkdir(parents=True)
        ws.rotate_credential()
        self.enterContext(patch.object(manager.Workspace, "m3_overlay", return_value=({}, {})))

        def mount(dst, src, rw=False):
            return dict(Destination=dst, Source=str(src), RW=rw, Type="bind", Propagation="rprivate")

        token = mount(manager.TOKEN_DIR, ws.secret_dir)
        backend = dict(name="/"+ws.backend, labels=ws.labels("backend"), state="running", started="b",
                       id="b"*64, pid=23, image=reg.data["image"], network="container:"+"f"*64,
                       user=ws.identity, ports={}, cmd=ws.backend_command(), env=["PATH", None],
                       health={"Test":["CMD-SHELL", manager.QUOTA_HEALTH_CMD]},
                       mounts=[token, mount(manager.MOUNT, ws.direct["source"], True),
                               mount(manager.CONTROL, ws.control), mount("/m1-config.json", ws.config_file({}))])
        fixture = dict(name="/"+ws.fixture, labels=ws.labels("fixture"), state="running", started="f",
                       id="f"*64, pid=22, image=manager.PYTHON, network="none", user="65534:65534", ports={},
                       cmd=manager.DEV9001_RELAY, env=[None], health=None,
                       mounts=[token, mount("/m2-loopback.py", ws.transport_program()),
                               mount("/m2-transport", ws.runtime / "transport", True)])
        return ws, backend, fixture

    @staticmethod
    def relay(payload, peer=(22, 65534, 65534), status=200):
        stream = MagicMock()
        stream.__enter__.return_value = stream
        stream.getsockopt.return_value = struct.pack("3i", *peer)
        response = f"HTTP/1.1 {status} Response\r\nContent-Length: {len(payload)}\r\n\r\n".encode() + payload
        stream.makefile.return_value = io.BytesIO(response)
        return stream

    def test_timed_ensure_uses_pinned_resident_and_rechecks_storage_and_grant(self):
        ws, backend, fixture = self.resident(for_command=True)
        command = SimpleNamespace(command="ensure", environment=dev.ENV, user_id=ws.user, state_dir=self.registry.root)
        backend["env"].append("OPENSCIENCE_CONFIG=/m3-code/config.json")
        rows = "\n".join(map(json.dumps, [fixture, backend]))
        final = "\n".join([json.dumps(ws.labels("backend")), backend["id"], "running", backend["image"], "23"])
        sockets = [self.relay(b'{"healthy":true}'), self.relay(b'{"id":"current"}')]
        digest = hashlib.sha256((ws.secret_dir / "token").read_bytes()).hexdigest()
        marker = self.root / "generations" / ws.user
        marker.parent.mkdir()
        marker.write_text(digest)
        marker.chmod(0o444)
        ws.row.update(authorization_digest=digest, authorized_generation=ws.row["generation"])
        ws.registry.save()
        assistant = manager.pilot_module("dev9001_assistant")
        with (patch.dict(os.environ, DEV9001_CHAIN_ASSISTANT="1", DEV9001_DISPOSABLE_CI="1"),
              patch.object(manager.Workspace, "m3_root", return_value=self.root),
              patch.object(assistant, "peer"), patch.object(assistant, "verify_grant", wraps=assistant.verify_grant) as grant,
              patch.object(manager.Registry, "disk_watermark", return_value={"write_allowed": True}),
              patch.object(manager, "docker", side_effect=[rows, "", final, ""]) as docker,
              patch.object(socket, "socket", side_effect=sockets) as connect):
            result = manager.execute(command)
        self.assertEqual(result["container_id"], backend["id"])
        self.assertEqual(grant.call_count, 2)
        self.assertEqual([c.args[:2] for c in docker.call_args_list], [
            ("container", "inspect"), ("exec", backend["id"]),
            ("container", "inspect"), ("exec", backend["id"])])
        self.assertEqual(connect.call_count, 2)
        for request, stream, path in zip(connect.call_args_list, sockets, (b"/global/health", b"/project/current")):
            self.assertEqual(request.args, (socket.AF_UNIX, socket.SOCK_STREAM))
            stream.connect.assert_called_once_with(str(ws.runtime / "transport/api"))
            stream.getsockopt.assert_called_once_with(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            request_bytes = stream.sendall.call_args.args[0]
            self.assertIn(b"GET " + path + b" HTTP/1.1", request_bytes)
            self.assertIn(b"Authorization: Bearer " + (ws.secret_dir / "token").read_bytes(), request_bytes)
        timings = result["ensure_ms"]
        self.assertEqual(set(timings), {"lock", "inspect", "layout", "disk", "mount", "quota",
                                       "ready", "reload", "readback", "grant", "other", "total"})
        self.assertTrue(all(isinstance(v, float) and 0 <= v <= timings["total"] for v in timings.values()))
        self.assertAlmostEqual(sum(timings.values()), 2 * timings["total"], delta=.01)
        self.assertIsNone(manager._ENSURE_NS.get())

    def test_unverified_relay_never_receives_a_credential(self):
        ws, backend, fixture = self.resident()
        fixture["relay_pid"] = 22
        for peer in [(23, 65534, 65534), (22, 0, 65534), (22, 65534, 0)]:
            wrong = self.relay(b'{"id":"x"}', peer)
            with (self.subTest(peer=peer), patch.object(manager, "docker") as docker,
                  patch.object(socket, "socket", side_effect=[self.relay(b'{"healthy":true}'), wrong]),
                  self.assertRaisesRegex(manager.Problem, "relay identity")):
                ws.ready(fixture, backend)
            wrong.sendall.assert_not_called()
            docker.assert_not_called()

    def test_unavailable_relay_preserves_full_probe_but_denial_fails_closed(self):
        ws, backend, fixture = self.resident()
        fixture["relay_pid"] = 22
        for payload in (b"{}", b"broken", b'{"id":""}'):
            with (patch.object(manager, "docker") as docker, patch.object(
                    socket, "socket", side_effect=[self.relay(b'{"healthy":true}'), self.relay(payload)])):
                ws.ready(fixture, backend)
            self.assertEqual(docker.call_args.args[:5], ("exec", fixture["id"], "python", "-Bc", manager.READY))
        with (patch.object(manager, "docker") as docker,
              patch.object(socket, "socket", return_value=self.relay(b"{}", status=401)),
              self.assertRaisesRegex(manager.Problem, "readiness denied")):
            ws.ready(fixture, backend)
        docker.assert_not_called()

    def test_only_disposable_assistant_ensures_report_stages_and_accept_the_relay(self):
        ws, backend, fixture = self.resident(for_command=True)
        command = SimpleNamespace(command="ensure", environment=dev.ENV, user_id=ws.user, state_dir=self.registry.root)
        rows = "\n".join(map(json.dumps, [fixture, backend]))
        final = "\n".join([json.dumps(ws.labels("backend")), backend["id"], "running", backend["image"], "23"])
        for ci, assistant in [("0", "0"), ("1", "0"), ("0", "1")]:
            with (patch.dict(os.environ, DEV9001_DISPOSABLE_CI=ci, DEV9001_CHAIN_ASSISTANT=assistant),
                  patch.object(manager.Workspace, "m3_root", return_value=None),
                  patch.object(manager.Registry, "check_disk_admission"),
                  patch.object(manager, "docker", side_effect=[rows, "", "", final, ""]) as docker,
                  patch.object(socket, "socket") as connect):
                self.assertNotIn("ensure_ms", manager.execute(command))
            self.assertEqual(docker.call_args_list[2].args[:2], ("exec", fixture["id"]))
            connect.assert_not_called()

    def test_enrolled_runtime_probes_resident_relay_without_ci_flags(self):
        ws, backend, fixture = self.resident()
        rows = "\n".join(map(json.dumps, [fixture, backend]))
        with (patch.dict(os.environ, {"NEXPOLY_DEV9001_RUNTIME": "1"}, clear=True),
              patch.object(manager, "docker", return_value=rows)):
            self.assertNotIn("relay_pid", ws.inspect_resident_pair()[1])
            ws.registry.data["dev9001_runtime_sha256"] = "a" * 64
            self.assertEqual(ws.inspect_resident_pair()[1]["relay_pid"], fixture["pid"])

    def test_resident_snapshot_keeps_both_attestations_and_fresh_readback(self):
        ws, backend, fixture = self.resident()
        rows = "\n".join(map(json.dumps, [fixture, backend]))
        final = "\n".join([json.dumps(ws.labels("backend")), backend["id"], "running", backend["image"], "23"])
        with (patch.object(manager, "docker", side_effect=[rows, final]) as inspect,
              patch.object(manager.Registry, "check_disk_admission") as check,
              patch.object(manager.Workspace, "verify_live_quota_mount") as live,
              patch.object(manager.Workspace, "ready") as ready):
            result = ws.ensure(unlocked_readiness=True)
        check.assert_called_once_with(start=True)
        ready.assert_called_once()
        self.assertEqual(live.call_count, 2)
        self.assertEqual(result["container_id"], backend["id"])
        self.assertEqual(result["quota"]["filesystem_uuid"], ws.direct["filesystem_uuid"])
        pair, readback = inspect.call_args_list
        self.assertEqual(pair.args[-2:], (ws.backend, ws.fixture))
        self.assertEqual(readback.args[-1], ws.backend)
        self.assertNotIn("json .Config.Env", pair.args[3])
        self.assertIn('eq . "OPENSCIENCE_CONFIG=/m3-code/config.json"', pair.args[3])

    def test_resident_snapshot_rejects_config_drift_and_runtime_overrides(self):
        ws, backend, fixture = self.resident()
        valid = "OPENSCIENCE_CONFIG=/m3-code/config.json"
        for env in ([], ["OPENSCIENCE_CONFIG="], [valid, valid], [valid, "BUN_JSC_test"], [valid]):
            backend["env"] = env
            with (self.subTest(env=env), patch.object(ws, "m3_root", return_value=self.root),
                  patch.object(manager, "docker", return_value="\n".join(map(json.dumps, [fixture, backend])))):
                b, f, _, rows = ws.inspect_resident_pair(allow_absent=True)
                if env == [valid]:
                    ws.verify_pair_layout(b, f, inspected=rows)
                else:
                    with self.assertRaises(manager.Problem):
                        ws.verify_pair_layout(b, f, inspected=rows)

    def test_resident_snapshot_falls_back_only_for_absent_or_stopped_roles(self):
        ws, backend, fixture = self.resident()
        stopped = "\n".join(map(json.dumps, [backend, dict(fixture, state="exited")]))
        for output in (None, stopped):
            with (patch.object(manager, "docker", return_value=output),
                  # The unlocked pair inspection reloads the workspace before recovery.
                  patch.object(manager.Workspace, "resource", side_effect=[None, None]) as resource,
                  patch.object(manager.Workspace, "start_cold_nfs", return_value="cold") as cold):
                self.assertEqual(ws.ensure(unlocked_readiness=True), "cold")
                cold.assert_called_once_with()
                self.assertEqual([c.args[0] for c in resource.call_args_list], ["backend", "fixture"])
        backend["labels"] = fixture["labels"]
        with (patch.object(manager, "docker", return_value="\n".join(map(json.dumps, [backend, fixture]))),
              patch.object(ws, "resource") as resource, self.assertRaisesRegex(manager.Problem, "Conflicting")):
            ws.ensure(unlocked_readiness=True)
        resource.assert_not_called()

    def test_refuse_when_guard_or_physical_identity_drift(self):
        self.manifest()
        for obj, patchset in [(self.live, {"watchdog_active":False}), (self.live["space"], {"filesystem_uuid":str(uuid4())}),
                              (self.live["workspaces"]["b"], {"quota_flags":3}),
                              (self.live["workspaces"]["a"], {"user_hard_bytes":1})]:
            with patch.dict(obj,patchset), self.assertRaises(ValueError):
                self.registry.register_direct(self.file)
        self.spec["workspaces"]["b"]["filesystem_uuid"] = str(uuid4())
        self.file.write_text(json.dumps(self.spec))
        with self.assertRaises(ValueError):
            self.registry.register_direct(self.file)
        self.assertEqual(manager.Registry(self.registry.root).data["format"], 6)

    def test_two_owner_registration_and_generation(self):
        self.manifest()
        for _ in range(2):
            self.assertEqual(self.registry.register_direct(self.file)["registered"], 2)
        reg = manager.Registry(self.registry.root)
        with self.assertRaisesRegex(manager.CapacityRefusal, "monitor_unavailable"):
            reg.check_disk_admission(start=True)
        with self.assertRaises(manager.Problem):
            reg.validate_watermark(dict(dev.watermark(self.plan), low_bytes=1))
        a, b = [reg.workspace(dev.ENV, self.plan["owners"][slot]["user_id"]) for slot in "ab"]
        self.assertNotEqual(a.volume, b.volume)
        self.assertNotEqual(a.data_mount("/openscience"), b.data_mount("/openscience"))
        with self.assertRaises(manager.Problem):
            reg.workspace(dev.ENV, str(uuid4()), create=True)
        with self.assertRaises(manager.Problem):
            reg.workspace("deploy-m6", a.user, create=True)
        a.row["generation"] = 1
        a.secret_dir.mkdir(parents=True)
        with (patch.object(a,"resource",return_value={"state":"running","id":"opaque"}),
              patch.object(a,"verify_live_quota_mount")):
            a.rotate_credential()
            first = a.state()
            self.assertEqual(first["quota"]["filesystem_uuid"], self.plan["owners"]["a"]["filesystem_uuid"])
            self.assertEqual(first["token_sha256"],hashlib.sha256((a.secret_dir/"token").read_bytes()).hexdigest())
            a.rotate_credential()
            self.assertNotEqual(first["token_sha256"], a.state()["token_sha256"])
        with patch.dict(os.environ, {"OPENSCIENCE_M3_OVERLAY":"/old"}), self.assertRaises(manager.Problem):
            a.m3_root()
        key = dev.ENV + "/" + a.user
        reg.data["direct_storage"][key]["file"] = b.direct["file"]
        with self.assertRaises(manager.Problem):
            reg.workspace(a.env,a.user)

    def test_cold_reattachment_preserves_identity_and_requires_fresh_monitor(self):
        self.manifest()
        self.registry.register_direct(self.file)
        self.registry.data["disk_watermark"] = dev.watermark(self.plan)
        self.registry.save()
        self.spec.update(holder_id="3"*64, watchdog_id="4"*64)
        for i, role in enumerate("ab"):
            for entry in (self.spec, self.live):
                entry["workspaces"][role]["workspace_device"] = f"7:{8+i}"
        self.file.write_text(json.dumps(self.spec))
        with patch.object(manager, "docker", return_value=""):
            with self.assertRaisesRegex(manager.Problem, "reattachment"):
                self.registry.register_direct(self.file)
            with self.assertRaisesRegex(ValueError, "allocation gates"):
                self.registry.register_direct(self.file, reattach=True)
            for row in self.live["workspaces"].values():
                row.update(group_gate="block", group_hard_kib=1, group_hard_inodes=1)
            self.registry.register_direct(self.file, reattach=True)
        reg = manager.Registry(self.registry.root)
        reg.check_format()
        self.assertNotIn("disk_watermark", reg.data)
        with self.assertRaises(manager.CapacityRefusal):
            reg.check_disk_admission(start=True)
        a = reg.workspace(dev.ENV, self.plan["owners"]["a"]["user_id"])
        self.live["watchdog_active"] = False
        with self.assertRaisesRegex(ValueError, "watchdog"):
            direct.observed(a.direct, a.quota_binding)

    def test_twenty_and_control(self):
        self.setup_profile(21)
        self.args.max_active = 20
        self.args.memory_profile = "interactive"
        self.manifest()
        self.assertEqual(self.registry.register_direct(self.file)["registered"], 21)
        reg = manager.Registry(self.registry.root)
        self.assertEqual(reg.capacity_station_slots(), 20)
        self.assertEqual(len({b.volume for b in reg.bindings()}), 21)
        with self.assertRaisesRegex(manager.CapacityRefusal,"instance_count"):
            reg.check_capacity(lambda: 10**8, 21, reg.capacity())

    def test_runtime_enrollment_requires_offline_fresh_twenty_owner_registry_and_exact_plan(self):
        assistant = manager.pilot_module("dev9001_assistant")
        self.setup_profile(21)
        self.args.max_active, self.args.memory_profile = 20, "interactive"
        self.args.image = assistant.IMAGE
        self.args.dev9001_plan = self.root / "plan.json"
        self.manifest()
        self.registry.register_direct(self.file)
        root = self.root / "assistant"
        root.mkdir(mode=0o700)
        (root / "generations").mkdir()
        (root / "generations").chmod(0o755)
        env = {"NEXPOLY_DEV9001_RUNTIME":"1", "NEXPOLY_DEV9001_REGISTRY_SHA256":
               hashlib.sha256(self.args.dev9001_plan.read_bytes()).hexdigest()}
        args = SimpleNamespace(command="prepare-dev9001-assistant", state_dir=self.registry.root)
        net = self.root / "net"
        net.write_text("header\nheader\n lo: 0\n eth0: 1\n")

        def prepare(code, registry, **options):
            self.assertEqual(registry, self.registry.root)
            self.assertEqual(options, dict(m4=True, model_id=assistant.MODEL, queued_model=True, dev9001_titles=True))
            code.mkdir()
            code.chmod(0o755)
            for name in assistant.FILES | {"model.py"}:
                (code / name).touch()
                (code / name).chmod(0o444)

        builder = dict(prepare=prepare, model_settings=lambda **_: {})
        with (patch.dict(os.environ, env, clear=True), patch.object(assistant, "RUNTIME_ROOT", self.root),
              patch.object(os, "geteuid", return_value=os.getuid() or 1234),
              patch.object(manager.Registry, "resident_ids", return_value=set()),
              patch.object(assistant, "Path", side_effect=lambda path: net if path == "/proc/net/dev" else Path(path)),
              patch.object(assistant.runpy, "run_path", return_value=builder)):
            with self.assertRaisesRegex(ValueError, "offline network"):
                manager.execute(args)
            net.write_text("header\nheader\n lo: 0\n")
            with patch.dict(os.environ, {"NEXPOLY_DEV9001_RUNTIME":"0"}), self.assertRaises(manager.Problem):
                manager.execute(args)
            with patch.dict(os.environ, {"DEV9001_DISPOSABLE_CI":"1"}), self.assertRaises(ValueError):
                manager.execute(args)
            with (self.registry.root / "service.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                with self.assertRaisesRegex(manager.Problem, "Stop"):
                    manager.execute(args)
            self.assertFalse((root / "peers").exists())
            self.assertTrue(manager.execute(args)["assistant"])
            with self.assertRaisesRegex(ValueError, "new station"):
                manager.execute(args)
            reg = manager.Registry(self.registry.root)
            self.assertEqual(manager.assistant_root(reg), root)
            self.assertEqual(reg.data["dev9001_runtime_sha256"], env["NEXPOLY_DEV9001_REGISTRY_SHA256"])
            self.assertEqual(len(list((root / "peers").iterdir())), 20)
            u = self.plan["owners"]["u"]
            self.assertFalse((root / "peers" / u["workspace"]).exists())
            with self.assertRaisesRegex(manager.Problem, "control"):
                reg.workspace(dev.ENV, u["user_id"]).ensure()
            with patch.dict(os.environ, {"NEXPOLY_DEV9001_RUNTIME":"0"}), self.assertRaisesRegex(manager.Problem, "enrollment"):
                manager.assistant_root(reg)
            with self.args.dev9001_plan.open("ab") as plan:
                plan.write(b"\n")
            with self.assertRaisesRegex(ValueError, "digest"):
                manager.assistant_root(reg)

    def test_cleanup_accepts_only_bound_owner(self):
        self.manifest()
        self.registry.register_direct(self.file)
        req=dict(operation="cleanup", environment=dev.ENV, user_id=str(uuid4()), action="list",
                 data={"path":"","after":""}, until_ms=int(time.time()*1000)+20000)
        with self.assertRaisesRegex(manager.Problem, "registered account"):
            service.dispatch(self.registry.root, req)
