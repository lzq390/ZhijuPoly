"""Supervisor readiness with an unavailable workspace and a contended poller lock."""

from concurrent.futures import ThreadPoolExecutor
import fcntl
import json
from pathlib import Path
import signal
import socket
import sys
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import openscience_per_user_dev as manager
import openscience_per_user_service as service


class SupervisorStartupTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.address = self.root / "supervisor.sock"
        self.registry = manager.Registry(self.root)

    def request(self, user, operation="status", environment="dev-m1"):
        with socket.socket(socket.AF_UNIX) as peer:
            peer.settimeout(5)
            peer.connect(str(self.address))
            request = {"operation": operation, "environment": environment, "user_id": user}
            peer.sendall(json.dumps(request).encode() + b"\n")
            with peer.makefile("rb") as reply:
                return json.loads(reply.readline())

    def test_one_unavailable_volume_still_allows_healthy_status_over_socket(self):
        users = ["test-user-a", "test-user-b"]
        self.registry.data = {"format": 2, "deployment": uuid4().hex, "workspaces": {}, "quota_storage": {}}
        for uid, user in enumerate(users, 210001):
            row = manager.new_row(uuid4().hex, uid)
            key = "dev-m1/" + user
            self.registry.data["workspaces"][key] = {**row, "initialized": True}
            self.registry.data["quota_storage"][key] = dict(environment="dev-m1", user_id=user, uid=uid,
                                                           workspace=row["id"], filesystem_uuid=str(uuid4()))
        self.registry.save()
        queried = []

        def quota(ws):
            queried.append(ws.user)
            if ws.user == users[0]:
                raise manager.Problem("unavailable owner volume")
            return {"uid": ws.row["uid"]}

        def run(root, operation, *args):
            if operation == "list":
                return manager.execute(SimpleNamespace(command=operation, state_dir=root))
            return manager.execute(SimpleNamespace(command=operation, state_dir=root, environment=args[1], user_id=args[3]))

        listening = threading.Event()
        handlers = {}
        with (patch.object(service, "local_engine"), patch.object(service.signal, "signal", handlers.__setitem__),
              patch.object(service, "log_diagnostic", side_effect=lambda *args, **kw: listening.set()),
              patch.object(service, "manager", side_effect=run), patch.object(manager.Workspace, "resource", return_value=None),
              patch.object(manager.Workspace, "quota_status", quota), ThreadPoolExecutor(max_workers=1) as pool):
            server = pool.submit(service.serve, self.root, 30)
            try:
                self.assertTrue(listening.wait(3))
                self.assertEqual(queried, [])
                self.assertEqual(self.request(users[0]), {"ok": False, "error": "unavailable owner volume"})
                healthy = self.request(users[1])
                self.assertTrue(healthy["ok"])
                self.assertEqual(healthy["result"]["quota"], {"uid": 210002})
                self.assertEqual(queried, users)
            finally:
                if signal.SIGTERM in handlers:
                    handlers[signal.SIGTERM]()
                server.result(timeout=5)
        self.assertFalse(self.address.exists())

    def test_capacity_station_admits_lifecycle_and_write_checks_independently(self):
        for capacity in (5, 20, 10):
            with self.subTest(capacity=capacity):
                socket_dir = None
                if capacity == 10:
                    # The short router path must work even for a registry too long for bind(2).
                    parent = self.root
                    self.root = parent / ("long-private-registry-" * 5)
                    self.root.mkdir(mode=0o700)
                    self.registry = manager.Registry(self.root)
                    socket_dir = parent / "ws"
                    socket_dir.symlink_to(self.root, target_is_directory=True)
                    self.address = socket_dir / "supervisor.sock"
                self.check_capacity_pools(capacity, socket_dir)

    def check_capacity_pools(self, capacity, socket_dir):
        owners = {role: dict(environment="deploy-m6", user_id=str(uuid4()), workspace=uuid4().hex, uid=uid, gid=uid)
                  for uid, role in enumerate(manager.CANDIDATE_ROLES[:capacity + 1], 210001)}
        self.registry.data = {"format": 6, "deployment": uuid4().hex, "workspaces": {},
                              "candidate_owners": owners, "max_active": capacity}
        if capacity == 20:
            self.registry.data.update(memory_profile="interactive", capacity=manager.TWENTY_CAPACITY)
        self.registry.save()
        users = [owner["user_id"] for owner in owners.values()]
        active = {"ensure": set(), "check-write": set()}
        entered = {op: threading.Event() for op in active}
        overflow = {op: threading.Event() for op in active}
        release, guard, listening = threading.Event(), threading.Lock(), threading.Event()
        handlers = {}
        dispatch = service.dispatch

        def received(root, request, *slots):
            if request["user_id"] == users[-1]:
                overflow[request["operation"]].set()
            return dispatch(root, request, *slots)

        def run(root, operation, *args):
            with guard:
                active[operation].add(args[-1])
                if len(active[operation]) == capacity:
                    entered[operation].set()
            self.assertTrue(release.wait(5))
            return {"user": args[-1]}

        host = SimpleNamespace(poll=lambda root, stop, ready: (ready.set(), stop.wait()),
                               relay=lambda root, stop: stop.wait())
        with (patch.object(service, "local_engine"), patch.object(service.signal, "signal", handlers.__setitem__),
              patch.object(service, "log_diagnostic", side_effect=lambda *a, **kw: listening.set()),
              patch.object(service, "dispatch", side_effect=received), patch.object(service, "manager", side_effect=run),
              patch.object(service, "pilot_module", return_value=host), ThreadPoolExecutor(max_workers=2 * capacity + 3) as pool):
            server = pool.submit(service.serve, self.root, 30, socket_dir)
            try:
                self.assertTrue(listening.wait(3))
                self.assertTrue(self.address.samefile(self.root / "supervisor.sock"))
                calls = []
                for operation in active:
                    calls.extend(pool.submit(self.request, user, operation, "deploy-m6") for user in users[:capacity])
                    self.assertTrue(entered[operation].wait(3))
                    calls.append(pool.submit(self.request, users[-1], operation, "deploy-m6"))
                    self.assertTrue(overflow[operation].wait(3))
                with guard:
                    self.assertTrue(all(started == set(users[:capacity]) for started in active.values()))
                release.set()
                self.assertTrue(all(call.result()["ok"] for call in calls))
            finally:
                release.set()
                if signal.SIGTERM in handlers:
                    handlers[signal.SIGTERM]()
                server.result(timeout=5)

    def test_mismatched_shared_bindings_still_refuse_startup(self):
        self.registry.data = {"format": 2, "deployment": uuid4().hex, "workspaces": {}, "quota_storage": {}}
        self.registry.save()
        with patch.object(service, "local_engine"), self.assertRaisesRegex(manager.Problem, "bindings are incomplete"):
            service.serve(self.root, 30)
        self.assertFalse(self.address.exists())

    def test_twenty_owner_handoffs_follow_first_watermark_registration_without_restart(self):
        owners = {role: {"user_id": str(uuid4())} for role in manager.CANDIDATE_ROLES}
        self.registry.data = {"format": 4, "max_active": 20, "candidate_owners": owners}
        self.registry.save()
        user = owners["t"]["user_id"]
        expected = {"state": "running", "user_id": user, "environment": "deploy-m6"}
        project = SimpleNamespace(ensure=lambda **kwargs: expected.copy())
        listening, handlers = threading.Event(), {}
        host = SimpleNamespace(poll=lambda root, stop, ready: (ready.set(), stop.wait()),
                               relay=lambda root, stop: stop.wait())

        def ensure(root, operation, *args):
            self.assertEqual(operation, "ensure")
            return manager.execute(SimpleNamespace(state_dir=root, command=operation, environment=args[1],
                                                   user_id=args[3], require_disk_watermark="--require-disk-watermark" in args))

        with (patch.object(service, "local_engine"), patch.object(service.signal, "signal", handlers.__setitem__),
              patch.object(service, "log_diagnostic", side_effect=lambda *args, **kw: listening.set()),
              patch.object(service, "manager", side_effect=ensure), patch.object(service, "pilot_module", return_value=host),
              patch.object(manager.Registry, "bindings"), patch.object(manager.Registry, "workspace", return_value=project) as workspace,
              patch.object(service.PreparedResidents, "register", return_value=None), ThreadPoolExecutor(1) as pool):
            server = pool.submit(service.serve, self.root, 30)
            try:
                self.assertTrue(listening.wait(3))
                for op in ("attach", "prepare"):
                    result = self.request(user, op, "deploy-m6")
                    self.assertFalse(result["ok"])
                    self.assertIn("Register the candidate disk watermark", result["error"])
                workspace.assert_not_called()
                self.registry.data.update(format=5, disk_watermark={"filesystem_uuid": str(uuid4())})
                self.registry.save()
                for op in ("prepare", "attach"):
                    self.assertTrue(self.request(user, op, "deploy-m6")["ok"])
                self.assertFalse(self.request(owners["u"]["user_id"], "prepare", "deploy-m6")["ok"])
            finally:
                if signal.SIGTERM in handlers:
                    handlers[signal.SIGTERM]()
                server.result(timeout=5)

    def test_socket_is_published_only_after_acquiring_watermark_poller_lock(self):
        owners = {
            role: dict(environment="deploy-m6", user_id=str(uuid4()), workspace=uuid4().hex, uid=uid, gid=uid)
            for uid, role in enumerate("ab", 210001)
        }
        self.registry.data = {"format": 6, "deployment": uuid4().hex, "workspaces": {}, "candidate_owners": owners}
        self.registry.save()
        # Run the real lock acquisition. Signal when the poller has actually tried
        # the contested lock, so the socket assertion does not depend on a sleep.
        real_host = manager.pilot_module("candidate_water")
        flock = fcntl.flock
        contested = threading.Event()
        listening = threading.Event()
        handlers = {}

        def observe_lock(fd, mode):
            try:
                return flock(fd, mode)
            except BlockingIOError:
                if getattr(fd, "name", None) == str(self.root / "host-watermark-poller.lock"):
                    contested.set()
                raise

        with ((self.root / "host-watermark-poller.lock").open("a") as probe,
              patch.object(service, "local_engine"), patch.object(service.signal, "signal", handlers.__setitem__),
              patch.object(service, "log_diagnostic", side_effect=lambda *args, **kw: listening.set()),
              patch.object(service, "pilot_module", return_value=real_host),
              patch.object(fcntl, "flock", side_effect=observe_lock), ThreadPoolExecutor(max_workers=1) as pool):
            flock(probe, fcntl.LOCK_SH)
            server = pool.submit(service.serve, self.root, 30)
            try:
                self.assertTrue(contested.wait(3))
                self.assertFalse(self.address.exists())
                self.assertFalse(listening.is_set())
                flock(probe, fcntl.LOCK_UN)
                self.assertTrue(listening.wait(3))
                self.assertTrue(self.address.is_socket())
                self.assertTrue(real_host.polling(self.root))
            finally:
                flock(probe, fcntl.LOCK_UN)
                if signal.SIGTERM in handlers:
                    handlers[signal.SIGTERM]()
                server.result(timeout=5)
