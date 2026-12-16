"""Candidate clients must be recoverable while the storage transport is offline."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(SCRIPTS / "ci"))

import openscience_m5_native_storage as storage
import openscience_m6_nfs_clients as clients
import openscience_per_user_dev as manager


class ClientMaintenanceTest(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.vm = Path(tmp.name)
        (self.vm / "native").mkdir(mode=0o700)
        self.slot = "src-u"
        self.args = SimpleNamespace(action="stop", vm=self.vm, state_dir=self.vm / "registry", slot=self.slot)

    def test_stopping_without_relay_or_image_tag_uses_only_existing_carrier(self):
        roles = "abcdefghijklmnopqrstu"
        endpoints = {r: {"slot": "src-" + r, "run_id": "a" * 12, "ssh_config": str(self.vm / "ssh.conf")} for r in roles}
        manifest = {"run_id": "a" * 12, "workspaces": {p + r: {} for p in ("src-", "dst-") for r in roles}}
        registry = Mock(data={"format": 5, "nfs_endpoints": endpoints, "quota_storage": dict.fromkeys(roles, {})})
        registry.quota_keys.return_value = list(roles)
        def driver(*args, **kwargs):
            self.assertNotIn("image", args)
            if args[:2] == ("ps", "-aq"):
                return "test-carrier" if len(args) > 2 else ""
            if args[0] in ("stop", "rm"):
                return ""
            self.fail("Unexpected Docker call")
        with (patch.object(storage, "read", return_value=manifest),
              patch.object(storage, "socket_dir", side_effect=AssertionError("relay unavailable")),
              patch.object(storage, "mounted_paths", return_value=set()),
              patch.object(manager, "locked_registry", return_value=nullcontext(registry)),
              patch.object(clients, "docker", side_effect=driver) as docker):
            clients.configure(self.args)
            docker.assert_any_call("stop", "-t", "15", "test-carrier")
            docker.assert_any_call("rm", "test-carrier")

    def test_disconnected_mount_detaches_from_existing_container_or_pinned_image(self):
        mount = self.vm / "workspace"
        endpoint = {"slot": self.slot, "port": 12345}
        for running in ("true", "false"):
            with self.subTest(running=running):
                def driver(*args, **kwargs):
                    if args[0] == "inspect":
                        return running if args[2] == "{{.State.Running}}" else "sha256:pinned"
                    if args[0] in ("exec", "run"):
                        self.assertEqual(args[-3:], ("detach", self.slot, "12345"))
                        self.assertIn("MNT_DETACH", kwargs["program"])
                        if args[0] == "run":
                            self.assertIn("sha256:pinned", args)
                            self.assertIn("--pull=never", args)
                    return ""
                with (patch.object(storage, "mounted_paths", side_effect=[{mount}, set()]),
                      patch.object(clients, "docker", side_effect=driver) as docker):
                    clients.stop_carrier("carrier", mount, self.vm / "receipt", endpoint, storage)
                    docker.assert_any_call("rm", "carrier")

    def test_detach_refuses_wrong_export_before_unmount(self):
        good = "4 3 0:1 / /stage/workspace rw - nfs4 :/m5-src-u/workspace rw,vers=4.1,addr=127.0.0.1,port=12345"
        with patch.object(Path, "read_text", return_value=good), patch.object(clients, "syscall") as syscall:
            with self.assertRaisesRegex(ValueError, "foreign"):
                clients.detach("src-a", 12345)
            syscall.assert_not_called()
            clients.detach("src-u", 12345)
            syscall.assert_called_once_with("umount2", b"/stage/workspace", 2)

    def test_client_operations_hold_same_vm_lock_as_refresh_and_relay_stop(self):
        for action in ("refresh-exports", "stop"):
            with self.subTest(action=action):
                entered, released, maintenance = Event(), Event(), Event()
                def hold(*args):
                    entered.set()
                    self.assertTrue(released.wait(3))
                def mark(*args):
                    maintenance.set()
                config = {"port": 12345, "workspaces": {}}
                with (ThreadPoolExecutor(2) as pool,
                      patch.object(clients, "configure_locked", side_effect=hold),
                      patch.object(sys, "argv", ["tool", "--vm", str(self.vm), action]),
                      patch.object(storage.os, "umask"),
                      patch.object(storage, "read", return_value=config),
                      patch.object(storage.manager, "local_engine"),
                      patch.object(storage, "require_detached_clients"),
                      patch.object(storage, "refresh_exports", side_effect=mark),
                      patch.object(storage, "control", side_effect=mark),
                      patch.object(storage, "socket_dir", return_value=self.vm)):
                    carrier = pool.submit(clients.configure, self.args)
                    self.assertTrue(entered.wait(2))
                    relay = pool.submit(storage.main)
                    try:
                        self.assertFalse(maintenance.wait(.15))
                    finally:
                        released.set()
                    carrier.result(2)
                    relay.result(2)
                    self.assertTrue(maintenance.is_set())
