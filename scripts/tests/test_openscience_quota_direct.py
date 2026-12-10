import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import openscience_per_user_dev as manager

direct = manager.pilot_module("quota_direct")
nfs = manager.pilot_module("quota_nfs")


class DirectStorageTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.registry = manager.Registry(self.root)
        owners = {role: dict(environment="deploy-m6", user_id=str(uuid4()), workspace=uuid4().hex, uid=210000 + i,
                             gid=210000 + i) for i, role in enumerate(manager.CANDIDATE_ROLES)}
        self.registry.data = dict(format=6, candidate_owners=owners, deployment=uuid4().hex, workspaces={},
                                  max_active=20, template_version="test", image="image", memory_profile="interactive")
        self.manifest = self.root / "manifest.json"
        self.guard = Mock()
        registry_hash = nfs.ownership(self.registry)[1]
        self.spec = dict(format=1, holder_id="c"*64, watchdog_id="d"*64, socket=str(self.root / "guard.sock"), claim="a" * 64,
                         deployment=self.registry.data["deployment"], registry_sha256=registry_hash, workspaces={})
        self.reply = dict(errors=[], workspaces={}, deployment=self.spec["deployment"], registry_sha256=registry_hash)
        for i, (role, owner) in enumerate(owners.items()):
            image = self.root / (role + ".img")
            image.touch(mode=0o600)
            st = image.stat()
            sample = dict(file=str(image), source=f"/mount/{role}/workspace", device=f"{os.major(st.st_dev)}:{os.minor(st.st_dev)}",
                          inode=st.st_ino, filesystem_uuid=str(uuid4()), workspace_device=f"7:{i}", workspace_inode=12,
                          uid=owner["uid"], workspace=owner["workspace"], user_id=owner["user_id"],
                          volume_label=manager.pilot_module("quota").volume_label(owner, "src"))
            self.spec["workspaces"][role] = sample
            self.reply["workspaces"][role] = dict(sample, user_hard_bytes=2_000_000_000, user_used_bytes=4096,
                                                   quota_flags=15, group_gate="open", group_hard_kib=0, group_hard_inodes=0)
        self.manifest.write_text(json.dumps(self.spec))
        self.manifest.chmod(0o600)
        self.guard.request.side_effect = lambda *args: (self.reply if len(args) == 3 else
                dict(self.reply, workspaces={args[3]: self.reply["workspaces"][args[3]]}))
        modules = {"quota_nfs": nfs, "candidate_direct_guard": self.guard, "quota": manager.pilot_module("quota")}
        patched = patch.object(direct, "pilot_module", side_effect=lambda name: modules[name])
        patched.start()
        self.addCleanup(patched.stop)

    def test_registration_pins_live_quota_owner_and_independent_media(self):
        pins, media, endpoints, claim = direct.register(self.registry, self.manifest)
        self.assertEqual(len(pins), 21)
        self.assertEqual(len({m["inode"] for m in media.values()}), 21)
        key, pin = next(iter(pins.items()))
        ep = endpoints[key]
        self.assertEqual(direct.attest(ep, pin, None, owner=claim)["used_bytes"], 4096)
        direct.inspect_volume(ep, pin, None)
        self.assertEqual(direct.client_args(ep, pin, "/openscience"), ("/openscience", "7:0", "12", pin["workspace"], str(pin["uid"])))
        sample = self.reply["workspaces"]["a"]
        for k, invalid in (("workspace_device", "7:99"), ("inode", -4), ("uid", 0), ("quota_flags", 3),
                           ("user_hard_bytes", 0), ("group_gate", "closed"), ("group_hard_inodes", 1)):
            with self.subTest(k), patch.dict(sample, {k: invalid}), self.assertRaises(ValueError):
                direct.inspect_volume(ep, pin, None)
        with patch.dict(self.reply, registry_sha256="b" * 64), self.assertRaises(ValueError):
            direct.register(self.registry, self.manifest)

    def test_direct_cold_recovery_blocks_an_attached_subdirectory_and_a_stopped_volume_alias(self):
        _, _, endpoints, _ = direct.register(self.registry, self.manifest)
        endpoint = next(iter(endpoints.values()))
        other = "e" * 64
        ids = "\n".join([*endpoint["guard_containers"], other])
        descendant = {"Source": endpoint["source"] + "/files", "Type": "bind"}
        named = {"Source": "/var/lib/docker/volumes/alias/_data", "Type": "volume", "Name": "alias"}
        for mount, options in ((descendant, None), (named, {"type": "none", "o": "bind", "device": endpoint["source"]})):
            answers = [ids, other + " 0 " + json.dumps([mount])]
            if options:
                answers.append(json.dumps(options))
            engine = Mock(side_effect=answers)
            with self.subTest(mount=mount["Type"]):
                self.assertTrue(direct.has_consumers([endpoint], engine))
        engine = Mock(side_effect=[ids, other + " 0 []"])
        self.assertFalse(direct.has_consumers([endpoint], engine))
        with self.assertRaisesRegex(ValueError, "guards are unavailable"):
            direct.has_consumers([endpoint], Mock(return_value=other))

    def test_reattachment_requires_same_durable_identity_released_old_guards_and_closed_gates(self):
        _, _, old, _ = direct.register(self.registry, self.manifest)
        new = {}
        self.reply["watchdog_active"] = True
        for i, (key, endpoint) in enumerate(old.items()):
            next_device = "7:" + str(i + 20)
            new[key] = dict(endpoint, workspace_device=next_device, guard_containers=["e" * 64, "f" * 64])
            self.reply["workspaces"][endpoint["role"]].update(workspace_device=next_device, group_gate="block",
                                                         group_hard_kib=1, group_hard_inodes=1)
        census = Mock(return_value="\n".join(["e" * 64, "f" * 64]))
        direct.verify_reattachment(old, new, census)
        key = next(iter(new))
        for field in ("filesystem_uuid", "inode", "workspace_inode", "uid", "file", "source", "claim", "registry_sha256"):
            with self.subTest(field), patch.dict(new[key], {field: "changed"}), self.assertRaisesRegex(ValueError, "durable"):
                direct.verify_reattachment(old, new, census)
        with self.assertRaisesRegex(ValueError, "released"):
            direct.verify_reattachment(old, new, Mock(return_value="c" * 64))
        with patch.dict(self.reply["workspaces"]["a"], group_gate="open"), self.assertRaisesRegex(ValueError, "closed"):
            direct.verify_reattachment(old, new, census)
        with patch.dict(self.reply, watchdog_active=False), self.assertRaisesRegex(ValueError, "guard"):
            direct.verify_reattachment(old, new, census)

    def test_manager_registers_only_quiescent_owned_roster_and_preserves_quota_guard(self):
        with (patch.object(self.registry, "resident_ids", return_value=set()),
              patch.object(direct, "has_consumers", return_value=False),
              patch.object(manager.pilot_module("quota_web_files"), "prepare")):
            self.registry.register_direct(self.manifest)
        self.assertEqual(self.registry.data["format"], 7)
        with self.assertRaisesRegex(manager.CapacityRefusal, "monitor_unavailable"):
            self.registry.check_disk_admission(start=True)
        ws = self.registry.bindings()[0]
        self.assertEqual(ws.data_mount("/openscience"), "type=bind,src=/mount/a/workspace,dst=/openscience,bind-propagation=rprivate")
        self.assertEqual(ws.quota_status()["hard_bytes"], 2_000_000_000)
        with patch.object(self.registry, "resident_ids", return_value={"running"}), self.assertRaises(manager.Problem):
            self.registry.register_direct(self.manifest)
        key = ws.env + "/" + ws.user
        self.registry.data["direct_storage"][key]["uid"] += 1
        with self.assertRaises(ValueError):
            self.registry.workspace(ws.env, ws.user)
