"""Idle sweep discovery and the owner's final eligibility checks."""

from contextlib import redirect_stderr
import fcntl
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import threading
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
                         "template_version": "test", "workspaces": {}, "quota_storage": {}, "idle_seconds": 60}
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
            if args[-1] in (self.a.backend, self.a.fixture):
                return None
            self.assertEqual(args[-1], self.b.backend)
            return "\n".join([json.dumps(self.b.labels("backend")), "backend-b", "running", "expected-image", "125"])

        with patch.object(manager, "docker", side_effect=local_inspect) as inspect, \
                patch.object(manager.Workspace, "quota_status", side_effect=AssertionError("remote quota in discovery")):
            self.assertEqual(service.sweep_candidates(self.root), [(self.b.env, self.b.user, self.b.row["id"])])
        self.assertEqual(inspect.call_count, 3)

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

    def test_discovery_reaps_stopped_backends_and_orphaned_companions(self):
        for backend, fixture, selected in (
            ("exited", "running", True), ("dead", None, True), ("created", None, True),
            (None, "running", True), (None, "exited", True), (None, None, False),
            ("paused", "running", False), (None, "restarting", False),
        ):
            with self.subTest(backend=backend, fixture=fixture):
                def resource(ws, role):
                    state = (backend if role == "backend" else fixture) if ws.user == self.a.user else None
                    return {"state": state} if state else None

                with patch.object(manager.Workspace, "resource", resource):
                    owners = [user for _, user, _ in service.sweep_candidates(self.root)]
                self.assertEqual(owners, [self.a.user] if selected else [])

    def test_recent_owner_skips_reap_while_other_owner_reaches_the_idle_boundary(self):
        self.a.row["last_activity"] = 940.01
        self.b.row["last_activity"] = 940
        self.a.registry.save()
        with patch.object(service.time, "time", return_value=1000), \
                patch.object(manager.Workspace, "resource", return_value={"state": "running"}), \
                patch.object(service, "manager", return_value={}) as run:
            service.sweep(self.root)
            run.assert_called_once_with(self.root, "reap", "--environment", self.b.env, "--user-id", self.b.user)
            run.reset_mock()
            with patch.object(service.time, "time", return_value=1001):
                service.sweep(self.root)
            self.assertEqual([call.args[-1] for call in run.call_args_list], [self.a.user, self.b.user])

    def test_recent_activity_requires_valid_registry_times(self):
        self.b.row["last_activity"] = 1000
        with patch.object(service.time, "time", return_value=1000), \
                patch.object(manager.Workspace, "resource", return_value={"state": "running"}):
            for last in (None, False, "999", float("nan"), float("inf"), -1, 0, 1000.01, 900):
                with self.subTest(last=last):
                    self.a.row["last_activity"] = last
                    if last is None:
                        del self.a.row["last_activity"]
                    self.a.registry.save()
                    self.assertEqual([user for _, user, _ in service.sweep_candidates(self.root)], [self.a.user])

            self.a.row["last_activity"] = 999
            for idle in (None, True, -1, 86401, "60"):
                with self.subTest(idle=idle):
                    self.a.registry.data["idle_seconds"] = idle
                    if idle is None:
                        del self.a.registry.data["idle_seconds"]
                    self.a.registry.save()
                    users = [user for _, user, _ in service.sweep_candidates(self.root)]
                    self.assertEqual(users, [self.a.user, self.b.user])

    def test_recent_timestamp_still_sends_an_abnormal_pair_to_locked_reap(self):
        self.a.row["last_activity"] = self.b.row["last_activity"] = 1000
        self.a.control.mkdir(parents=True)
        flag = self.a.control / "draining"
        for scenario in ("missing fixture", "exited fixture", "unverified fixture", "failed start", "draining", "uninitialized"):
            with self.subTest(scenario=scenario):
                def resource(ws, role):
                    if ws.user == self.a.user and role == "fixture":
                        if scenario == "missing fixture":
                            return None
                        if scenario == "exited fixture":
                            return {"state": "exited"}
                        if scenario == "unverified fixture":
                            raise manager.Problem("generation changed during discovery")
                    return {"state": "running"}

                self.a.row["failed_starts"] = int(scenario == "failed start")
                if scenario == "uninitialized":
                    self.a.registry.data["format"] = 1
                    del self.a.registry.data["quota_storage"]
                    self.a.row["initialized"] = False
                if scenario == "draining":
                    flag.touch()
                else:
                    flag.unlink(missing_ok=True)
                self.a.registry.save()
                with patch.object(service.time, "time", return_value=1000), \
                        patch.object(manager.Workspace, "resource", resource), \
                        patch.object(service, "manager", return_value={}) as run:
                    service.sweep(self.root)
                run.assert_called_once_with(self.root, "reap", "--environment", self.a.env, "--user-id", self.a.user)

    def test_reap_rechecks_current_lease_after_discovery(self):
        def reap(root, operation, env_flag, env, owner_flag, user):
            # A new request has arrived after the supervisor observed a running backend.
            with manager.locked_registry(root, False, operation="begin", workspace=(env, user)) as registry:
                registry.workspace(env, user).row["leases"].append("current-lease")
                registry.save()
            result = manager.execute(SimpleNamespace(state_dir=root, command=operation, environment=env, user_id=user))
            self.assertEqual(result["reason"], "busy")
            return result

        with patch.object(service, "sweep_candidates", return_value=[(self.a.env, self.a.user, self.a.row["id"])]), \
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

    def test_one_unreadable_binding_does_not_stop_discovering_the_others(self):
        real_workspace = manager.Registry.workspace
        running = {"state": "running"}
        for failing in ("binding", "backend", "recent"):
            with self.subTest(failing=failing):
                def workspace(registry, env, user, create=False):
                    if failing == "binding" and user == self.a.user:
                        raise KeyError("nfs_endpoints")  # Not one of the reaper's usual errors.
                    return real_workspace(registry, env, user, create)

                def resource(ws, role):
                    if failing == "backend" and ws.user == self.a.user:
                        raise IndexError("truncated docker inspect")
                    return running

                def recent(ws, backend):
                    if failing == "recent" and ws.user == self.a.user:
                        raise TypeError("unexpected registry value")
                    return False

                with patch.object(manager.Registry, "workspace", workspace), \
                        patch.object(manager.Workspace, "resource", resource), \
                        patch.object(service, "recently_active", recent), redirect_stderr(io.StringIO()) as log:
                    users = [user for _, user, _ in service.sweep_candidates(self.root)]
                # An unverifiable binding is retained; an unconfirmed recent stamp goes to the locked reap.
                self.assertEqual(users, [self.a.user, self.b.user] if failing == "recent" else [self.b.user])
                if failing != "recent":
                    self.assertIn("Workspace " + self.a.row["id"] + " retained", log.getvalue())

    def test_one_failed_reap_does_not_skip_the_other_owner(self):
        found = [(self.a.env, self.a.user, self.a.row["id"]), (self.b.env, self.b.user, self.b.row["id"])]
        replies = {self.a.user: ["not", "a", "reply"], self.b.user: {}}
        with patch.object(service, "sweep_candidates", return_value=found), \
                patch.object(service, "manager", side_effect=lambda root, *args: replies[args[-1]]) as run, \
                redirect_stderr(io.StringIO()) as log:
            service.sweep(self.root)
        self.assertEqual([call.args[-1] for call in run.call_args_list], [self.a.user, self.b.user])
        self.assertIn("Workspace " + self.a.row["id"] + " retained", log.getvalue())

    def test_reaper_keeps_running_after_an_unexpected_error(self):
        stopping = threading.Event()
        calls = []

        def sweep(root):
            calls.append(root)
            if len(calls) == 1:
                raise KeyError("nfs_endpoints")
            stopping.set()

        with patch.object(service, "sweep", sweep), redirect_stderr(io.StringIO()) as log:
            service.reaper(self.root, 0.001, stopping)
        self.assertEqual(calls, [self.root, self.root])
        self.assertIn("Workspace sweep failed: KeyError", log.getvalue())

    def test_reaper_retries_even_when_its_error_log_is_full(self):
        stopping = threading.Event()
        with io.TextIOWrapper(io.FileIO("/dev/full", "w"), write_through=True) as full, redirect_stderr(full), \
                patch.object(service, "sweep", side_effect=[ValueError("bad sample"), None]) as sweep, \
                patch.object(stopping, "wait", side_effect=[False, False, True]):
            service.reaper(self.root, 1, stopping)
            self.assertEqual(sweep.call_count, 2)


if __name__ == "__main__":
    unittest.main()
