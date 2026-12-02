"""Idle sweep discovery and the owner's final eligibility checks."""

from contextlib import redirect_stderr
import fcntl
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import openscience_per_user_dev as manager
import openscience_per_user_service as service


class SweepTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        registry = manager.Registry(self.root)
        registry.data = {"format": 2, "deployment": uuid4().hex, "image": "expected-image",
                         "template_version": "test", "workspaces": {}, "quota_storage": {}}
        for uid, user in enumerate(("test-user-a", "test-user-b"), 210001):
            key = "dev-m1/" + user
            row = manager.new_row(uuid4().hex, uid, generation=1)
            row["initialized"] = True
            registry.data["workspaces"][key] = row
            registry.data["quota_storage"][key] = {"environment": "dev-m1", "user_id": user,
                                                    "workspace": row["id"], "uid": uid, "filesystem_uuid": str(uuid4())}
        registry.save()
        self.a, self.b = registry.bindings()

    def test_discovery_uses_local_backend_identity_and_allows_concurrent_lifecycle(self):
        def local_inspect(*args, **kwargs):
            self.assertEqual(args[:2], ("container", "inspect"))
            self.assertTrue(kwargs["missing"])
            with (self.root / "lifecycle.lock").open("a") as serial, (self.root / "supervisor.lock").open("a") as config:
                fcntl.flock(serial, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(config, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if args[-1] == self.a.backend:
                return None
            self.assertEqual(args[-1], self.b.backend)
            return "\n".join([json.dumps(self.b.labels("backend")), "backend-b", "running", "expected-image", "125"])

        with patch.object(manager, "docker", side_effect=local_inspect) as inspect, \
                patch.object(manager.Workspace, "quota_status", side_effect=AssertionError("remote quota in discovery")):
            self.assertEqual(service.running_workspaces(self.root), [(self.b.env, self.b.user, self.b.row["id"])])
        self.assertEqual(inspect.call_count, 2)

    def test_conflicting_generation_is_skipped_and_does_not_block_other_owner(self):
        def local_inspect(*args, **kwargs):
            ws = self.a if args[-1] == self.a.backend else self.b
            labels = ws.labels("backend")
            if ws is self.a:
                labels[manager.PREFIX + "generation"] = "2"
            return "\n".join([json.dumps(labels), ws.backend, "running", "expected-image", "126"])

        with patch.object(manager, "docker", side_effect=local_inspect), redirect_stderr(io.StringIO()) as diagnostics, \
                patch.object(service, "manager", return_value={}) as run:
            service.sweep(self.root)
        self.assertIn("Conflicting container ownership or generation", diagnostics.getvalue())
        run.assert_called_once_with(self.root, "reap", "--environment", self.b.env, "--user-id", self.b.user)

    def test_reap_rechecks_current_lease_after_discovery(self):
        def reap(root, operation, env_flag, env, owner_flag, user):
            # A new request has arrived after the supervisor observed a running backend.
            with manager.locked_registry(root, False, operation="begin", workspace=(env, user)) as registry:
                registry.workspace(env, user).row["leases"].append("current-lease")
                registry.save()
            result = manager.execute(SimpleNamespace(state_dir=root, command=operation, environment=env, user_id=user))
            self.assertEqual(result["reason"], "busy")
            return result

        with patch.object(service, "running_workspaces", return_value=[(self.a.env, self.a.user, self.a.row["id"])]), \
                patch.object(service, "manager", side_effect=reap) as run, redirect_stderr(io.StringIO()) as diagnostics, \
                patch.object(manager.Workspace, "resource", return_value={"id": "current", "state": "running"}), \
                patch.object(manager.Workspace, "verify_pair"), patch.object(manager.Workspace, "verify_live_quota_mount"), \
                patch.object(manager.Workspace, "quota_status", return_value={}), patch.object(manager.Workspace, "remove_pair") as remove:
            service.sweep(self.root)
        run.assert_called_once_with(self.root, "reap", "--environment", self.a.env, "--user-id", self.a.user)
        self.assertEqual(diagnostics.getvalue(), "")
        remove.assert_not_called()

    def test_idle_reap_retains_instance_if_storage_attestation_fails(self):
        self.a.control.mkdir(parents=True)
        with patch.object(self.a, "resource", return_value={"id": "current", "state": "running"}), \
                patch.object(self.a, "verify_pair"), patch.object(self.a, "activity", return_value=None), \
                patch.object(self.a, "quota_status", side_effect=manager.Problem("storage unavailable")), \
                patch.object(self.a, "remove_pair") as remove:
            with self.assertRaisesRegex(manager.Problem, "storage unavailable"):
                self.a.drain("reap")
        remove.assert_not_called()
        self.assertFalse((self.a.control / "draining").exists())

    def test_backend_that_exits_after_discovery_is_retained_if_its_storage_cannot_be_attested(self):
        def residual(role):
            return {"id": role, "state": "exited" if role == "backend" else "running"}

        with patch.object(self.a, "resource", side_effect=residual), \
                patch.object(self.a, "quota_status", side_effect=manager.Problem("storage unavailable")), \
                patch.object(self.a, "remove_pair") as remove:
            with self.assertRaisesRegex(manager.Problem, "storage unavailable"):
                self.a.drain("reap")
        remove.assert_not_called()


if __name__ == "__main__":
    unittest.main()
