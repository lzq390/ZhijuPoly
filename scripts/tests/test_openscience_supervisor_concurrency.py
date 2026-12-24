"""Concurrency at the private supervisor socket and its cross-process locks."""

from concurrent.futures import ThreadPoolExecutor
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import select
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import openscience_per_user_dev as manager
import openscience_per_user_service as service

REAL_REMOVE_PAIR = manager.Workspace.remove_pair
REAL_ROTATE = manager.Workspace.rotate_credential
REAL_RESOURCE = manager.Workspace.resource
REAL_STATE = manager.Workspace.state
from openscience_m5_native_storage import ssh_config_text


def rpc(address, operation, owner):
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(5)
        client.connect(str(address))
        req = {"operation": operation, "environment": "dev-m1", "user_id": owner}
        client.sendall(json.dumps(req).encode() + b"\n")
        with client.makefile("rb") as reply:
            return json.loads(reply.readline())


def install_test_guard(registry):
    root = registry.root
    ssh_config = root / "ssh.conf"
    ssh_config.touch(mode=0o600)
    ssh_config.write_text(ssh_config_text(root, 39001))
    (root / "vm.json").write_text(json.dumps({"format": "nexpoly-m5-isolated-browser-v1", "ssh_port": 39001}))
    nfs = manager.pilot_module("quota_nfs")
    bindings, endpoints = {}, {}
    for letter in "ab":
        user = "test-user-" + letter
        ws = registry.workspace("dev-m1", user)
        ws.row["initialized"] = True
        slot = "src-" + letter
        key = "dev-m1/" + user
        bindings[key] = {"user_id": user, "environment": "dev-m1", "uid": ws.row["uid"],
                         "workspace": ws.row["id"], "filesystem_uuid": str(uuid4()),
                         "mount": nfs.GUEST_ROOT + "/" + slot, "generation": 0}
        endpoints[key] = {"slot": slot, "volume": "test-" + slot, "ssh_config": str(ssh_config),
                          "ssh_sha256": hashlib.sha256(ssh_config.read_bytes()).hexdigest()}
    claim = nfs.claim_record("src", *nfs.ownership(registry), *(b["filesystem_uuid"] for b in bindings.values()))
    policy = {"filesystem_uuid": str(uuid4()), "low_bytes": 100, "recover_bytes": 160}
    registry.data.update(format=5, quota_storage=bindings, nfs_endpoints=endpoints, native_claim=claim,
                         disk_watermark=policy)
    registry.save()
    return policy


class SupervisorConcurrencyTest(unittest.TestCase):
    def test_hot_write_check_completes_before_another_users_cold_probe_returns(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            registry = manager.Registry(root)
            registry.data = {"format": 1, "deployment": uuid4().hex, "image": "test-image", "workspaces": {}}
            registry.workspace("dev-m1", "test-user-a", create=True)
            cold = registry.workspace("dev-m1", "test-user-b", create=True)
            for name in manager.FIXTURE_HASHES:
                (root / name).write_bytes((manager.FIXTURE / name).read_bytes())
            # Use the normal service, manager subprocesses and CLI locks.
            # Stub Docker to hold B's start and SSH to report guest disk state.
            docker = root / "docker"
            docker.write_text("""#!/bin/sh
if [ "$1" = container ] && [ "$2" = inspect ]; then
    if [ "$5" = "$SLOW_BACKEND" ] && [ -e "$TEST_STATE/hold" ]; then
        touch "$TEST_STATE/probing"
        while [ -e "$TEST_STATE/hold" ]; do sleep 0.02; done
        echo 'end of test probe' >&2
    else
        echo 'No such container' >&2
    fi
    exit 1
fi
exit 2
""")
            docker.chmod(0o700)
            ssh = root / "ssh"
            ssh.write_text('#!/bin/sh\ncase "$*" in *water_monitor.py\\ sample*) cat "$TEST_STATE/sample";; *) exit 2;; esac\n')
            ssh.chmod(0o700)
            env = {**os.environ, "PATH": f"{root}:{os.environ['PATH']}", "TEST_STATE": str(root),
                   "DOCKER_HOST": "unix:///unused", "DOCKER_CONTEXT": "", "SLOW_BACKEND": cold.backend}
            address = root / "supervisor.sock"
            command = [sys.executable, str(SCRIPTS / "openscience_per_user_service.py"), "--state-dir", str(root)]
            with subprocess.Popen(command, env=env, stdout=subprocess.PIPE, text=True) as server:
                try:
                    self.assertTrue(select.select([server.stdout], [], [], 5)[0])
                    self.assertIn("listening", server.stdout.readline())
                    with manager.locked_registry(root, False) as config:
                        policy = install_test_guard(config)
                    with ThreadPoolExecutor(max_workers=1) as pool:
                        (root / "hold").touch()
                        slow = pool.submit(rpc, address, "ensure", cold.user)
                        try:
                            deadline = time.monotonic() + 3
                            while not (root / "probing").exists() and time.monotonic() < deadline:
                                time.sleep(0.02)
                            self.assertTrue((root / "probing").exists())
                            sample = root / "sample"
                            for state in ("normal", "low", "unavailable", "normal"):
                                sample.write_text(json.dumps({**policy, "configured": True, "state": state,
                                                              "write_allowed": state == "normal"}))
                                result = rpc(address, "check-write", "test-user-a")
                                if state == "normal":
                                    self.assertEqual(result, {"ok": True, "result": {"configured": True,
                                                                                    "write_allowed": True}})
                                else:
                                    reason = "low_watermark" if state == "low" else "monitor_unavailable"
                                    self.assertEqual(result, {"ok": False, "error": "workspace_disk_" + reason})
                            self.assertFalse(rpc(address, "check-write", "unknown-user")["ok"])
                            self.assertFalse(slow.done())
                        finally:
                            (root / "hold").unlink()
                        self.assertIn("end of test probe", slow.result()["error"])
                finally:
                    server.terminate()
                    server.wait(timeout=5)

    def test_lifecycle_stays_exclusive_and_configuration_excludes_write_checks(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            with manager.locked_registry(root, False, operation="ensure"):
                with (root / "lifecycle.lock").open("a") as serial:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(serial, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with (root / "supervisor.lock").open("a") as config:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(config, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with manager.locked_registry(root, False, operation="set-disk-watermark"):
                with (root / "supervisor.lock").open("a") as admission:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(admission, fcntl.LOCK_SH | fcntl.LOCK_NB)


class Started(threading.Thread):
    """Run one call in a thread and keep its result or exception."""

    def __init__(self, function, *args):
        super().__init__(daemon=True)
        self.function, self.args, self.result, self.error = function, args, None, None
        self.start()

    def run(self):
        try:
            self.result = self.function(*self.args)
        except Exception as error:  # Re-raised by the test that expects it.
            self.error = error


class ColdStartLockScopeTest(unittest.TestCase):
    """Owners share admission, but a readiness probe holds only its own workspace."""

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        registry = manager.Registry(self.root)
        registry.data = {"format": 1, "deployment": uuid4().hex, "image": "test-image", "workspaces": {},
                         "max_active": 2, "idle_seconds": 1800}
        registry.save()
        self.containers, self.created, self.removed, self.admissions = {}, [], [], []
        self.removal_attempts, self.fail_saves_after_success = [], False
        self.partial_removals, self.inspect_failures, self.inspections = {}, set(), []
        self.mounts, self.activity_reason, self.input_only = {}, None, None
        self.entered, self.gates, self.entries = {}, {}, []
        self.probe_failures, self.cleanup_failures = {}, set()
        self.fail_saves_after_probe, self.fail_reload_after_probe = False, False
        self.saves_fail = self.reload_fails = False
        test = self

        def resource(ws, role):
            test.inspections.append((ws.user, role))
            if (ws.user, role) in test.inspect_failures:
                raise manager.Problem("Docker inspect failed: synthetic")
            if role == "volume":
                return {"name": ws.volume} if ws.row["initialized"] else None
            return test.containers.get((ws.row["id"], role))

        def prepare_volume(ws):
            ws.row["initialized"] = True

        def create_pair(ws):
            test.created.append(ws.user)
            if root := ws.m3_root():
                # As rotate_credential: the row records, and the marker holds, the token's hash.
                token = uuid4().hex.encode("ascii")
                ws.row["authorization_digest"] = hashlib.sha256(token).hexdigest()
                ws.registry.save()
                ws.secret_dir.mkdir(parents=True, exist_ok=True)
                (ws.secret_dir / "token").write_bytes(token)
                (root / "generations").mkdir(parents=True, exist_ok=True)
                (root / "generations" / ws.user).write_text(hashlib.sha256(token).hexdigest())
                test.mounts[ws.user + "-backend"] = [{"Destination": "/m3-code", "Source": str(root / "code")}]
                test.mounts[ws.user + "-fixture"] = [{"Destination": "/m3-model.py",
                                                      "Source": str(root / "code" / "model.py")}]
            else:
                test.mounts.pop(ws.user + "-backend", None)
                test.mounts.pop(ws.user + "-fixture", None)
            for role in ("backend", "fixture"):
                test.containers[(ws.row["id"], role)] = {"state": "running", "id": ws.user + "-" + role}

        def ready(ws, fixture, backend):
            test.entered.setdefault(ws.user, threading.Event()).set()
            gate = test.gates.get(ws.user)
            if gate is not None:
                assert gate.wait(5), "test did not release the readiness probe"
            if ws.user not in test.probe_failures:
                test.saves_fail = test.fail_saves_after_success
            if ws.user in test.probe_failures:
                ws.row["last_readiness_failure"] = test.probe_failures[ws.user]
                test.saves_fail = test.fail_saves_after_probe
                test.reload_fails = test.fail_reload_after_probe
                raise manager.Problem("Workspace readiness failed: synthetic")

        def remove_pair(ws, **_):
            test.removal_attempts.append(ws.user)
            mode = test.partial_removals.get(ws.user)
            if ws.user in test.cleanup_failures and mode == "before_retire":
                raise manager.Problem("Docker inspect failed: synthetic")
            residual = ws.check_overlay_source(test.containers.get((ws.row["id"], "backend")),
                                               test.containers.get((ws.row["id"], "fixture")))
            ws.retire_generation(residual=residual)
            if ws.user in test.cleanup_failures:
                if mode == "backend_exited":
                    test.containers[(ws.row["id"], "backend")]["state"] = "exited"
                elif mode == "fixture_only":
                    test.containers.pop((ws.row["id"], "backend"), None)
                raise manager.Problem("Docker rm failed: synthetic")
            test.removed.append(ws.user)
            for role in ("backend", "fixture"):
                test.containers.pop((ws.row["id"], role), None)
            return True

        def state(ws, reason=None):
            running = (ws.row["id"], "backend") in test.containers
            return {"workspace": ws.row["id"], "generation": ws.row["generation"],
                    "state": "running" if running else "recycled"}

        def admit(registry, ws):
            test.admissions.append((ws.user, {key[0] for key in test.containers if key[1] == "backend"}))

        def verify_template_files(ws):
            test.entries.append(ws.user)

        for name, value in (("verify_template_files", verify_template_files), ("prepare_volume", prepare_volume),
                            ("verify_pair_layout", lambda ws, *a, **k: None),
                            ("verify_live_quota_mount", lambda ws, backend: None), ("resource", resource),
                            ("create_pair", create_pair), ("ready", ready), ("remove_pair", remove_pair),
                            ("state", state)):
            patcher = patch.object(manager.Workspace, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        save, lookup = manager.Registry.save, manager.Registry.workspace

        def failing_save(registry):
            if test.saves_fail:
                raise OSError(errno.ENOSPC, "No space left on device")
            return save(registry)

        def failing_lookup(registry, *args, **kwargs):
            if test.reload_fails:
                raise manager.Problem("registry unreadable")
            return lookup(registry, *args, **kwargs)

        for name, value in (("save", failing_save), ("workspace", failing_lookup)):
            patcher = patch.object(manager.Registry, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        def docker(*args, **kwargs):
            if args[:1] == ("exec",):
                if test.activity_reason == "unreachable":
                    raise manager.Problem("Docker exec failed: synthetic")
                if test.activity_reason:
                    detail = {} if test.input_only is None else {"input_only": test.input_only}
                    return json.dumps({"idle": False, "reason": test.activity_reason, "last_activity_ms": 1, **detail})
                return json.dumps({"idle": True, "last_activity_ms": None})
            if args[:2] == ("container", "inspect") and "{{json .Mounts}}" in args:
                return json.dumps(test.mounts.get(args[-1], []))
            return ""

        patcher = patch.object(manager, "docker", docker)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.admit = patch.object(manager.Registry, "admit", admit)
        self.admit.start()
        self.addCleanup(self.admit.stop)
        self.threads = []
        # Cleanups run last-in first-out: release and join probes before the patches stop.
        self.addCleanup(self.finish_threads)

    def finish_threads(self):
        for gate in self.gates.values():
            gate.set()
        for thread in self.threads:
            thread.join(10)

    def start(self, command, user):
        thread = Started(self.run_command, command, user)
        self.threads.append(thread)
        return thread

    def gate(self, user):
        self.gates[user] = threading.Event()
        self.entered[user] = threading.Event()
        return self.gates[user]

    def run_command(self, command, user):
        return manager.execute(SimpleNamespace(state_dir=self.root, command=command,
                                               environment="dev-m1", user_id=user))

    def row(self, user):
        return manager.Registry(self.root).data["workspaces"]["dev-m1/" + user]

    def assert_lock(self, name, mode, available):
        with (self.root / name).open("a") as handle:
            try:
                fcntl.flock(handle, mode | fcntl.LOCK_NB)
            except BlockingIOError:
                self.assertFalse(available, name)
            else:
                self.assertTrue(available, name)
                fcntl.flock(handle, fcntl.LOCK_UN)

    def assert_workspace_lock(self, user, kind, held):
        with manager.workspace_lock(self.root, "dev-m1", user, kind=kind, blocking=False) as owned:
            self.assertEqual(owned, not held, (user, kind))

    def register_cold_quota_pair(self):
        registry = manager.Registry(self.root)
        for user in ("test-user-a", "test-user-b"):
            registry.workspace("dev-m1", user, create=True)
        install_test_guard(registry)
        self.admit.stop()

    def register_running_quota_pair(self):
        for user in ("test-user-a", "test-user-b"):
            self.run_command("ensure", user)
        install_test_guard(manager.Registry(self.root))
        return manager.Registry(self.root).workspace("dev-m1", "test-user-a")

    def test_twenty_owner_warm_inspect_is_protected_and_refreshes_on_a_miss(self):
        a = self.register_running_quota_pair()
        inspected = []

        def inspect(ws, *, allow_absent):
            self.assertTrue(allow_absent and ws.registry.unlocked)
            self.assert_lock("lifecycle.lock", fcntl.LOCK_EX, True)
            self.assert_lock("supervisor.lock", fcntl.LOCK_EX, False)
            self.assert_workspace_lock(ws.user, "lock", True)
            self.assert_workspace_lock(ws.user, "probe", True)
            self.assertEqual(self.run_command("touch", "test-user-b")["state"], "running")
            inspected.append(ws)
            return None

        ensure_pair = manager.Workspace._ensure_pair

        def resumed(ws, snapshot, unlocked):
            self.assertIsNone(snapshot)
            self.assertIsNot(ws.registry, inspected[0].registry)
            self.assertTrue(ws.registry.locks.lifecycle_held)
            self.assertEqual(ws.registry.data, manager.Registry(self.root).data)
            return ensure_pair(ws, snapshot, unlocked)

        with patch.object(manager.Workspace, "dev9001_twenty", return_value=True), \
                patch.object(manager.Workspace, "inspect_resident_pair", inspect), \
                patch.object(manager.Workspace, "_ensure_pair", resumed):
            self.assertEqual(self.run_command("ensure", a.user)["state"], "running")
        self.assertEqual(len(inspected), 1)

    def test_twenty_owner_warm_inspect_timeout_does_not_lock_out_a_retry(self):
        a = self.register_running_quota_pair()
        with patch.object(manager.Workspace, "dev9001_twenty", return_value=True), \
                patch.object(manager.Workspace, "inspect_resident_pair", side_effect=[TimeoutError, None]):
            with self.assertRaises(TimeoutError):
                self.run_command("ensure", a.user)
            self.assert_workspace_lock(a.user, "probe", False)
            self.assert_workspace_lock(a.user, "lock", False)
            self.assert_lock("lifecycle.lock", fcntl.LOCK_EX, True)
            self.assertEqual(self.run_command("ensure", a.user)["state"], "running")

    def test_twenty_owner_warm_inspect_rejects_a_changed_generation(self):
        a = self.register_running_quota_pair()

        def inspect(ws, *, allow_absent):
            with manager.locked_registry(self.root, False, operation="ensure") as other:
                other.workspace(ws.env, ws.user).row["generation"] += 1
                other.save()
            return object()

        with patch.object(manager.Workspace, "dev9001_twenty", return_value=True), \
                patch.object(manager.Workspace, "inspect_resident_pair", inspect), \
                patch.object(manager.Workspace, "_ensure_pair", side_effect=AssertionError("stale snapshot")):
            with self.assertRaisesRegex(manager.Problem, "registration changed"):
                self.run_command("ensure", a.user)
        self.assert_workspace_lock(a.user, "probe", False)

    def test_warm_nfs_verification_allows_another_owner_to_use_the_supervisor(self):
        a = self.register_running_quota_pair()
        entered, release = threading.Event(), threading.Event()
        simulated_resource = manager.Workspace.resource
        flag = a.control / "draining"
        a.control.mkdir(parents=True)
        flag.write_text("draining")

        def resource(ws, role):
            if role == "volume" and ws.user == a.user:
                return REAL_RESOURCE(ws, role)  # Reach the real quota attestation call site.
            return simulated_resource(ws, role)

        def live_mount(ws, backend):
            self.assertTrue(ws.registry.unlocked)
            self.assert_workspace_lock(ws.user, "probe", True)

        def attest(ws):
            self.assertTrue(flag.exists())
            entered.set()
            self.assertTrue(release.wait(8))

        with patch.object(manager.Workspace, "resource", resource), \
                patch.object(manager.Workspace, "verify_live_quota_mount", live_mount), \
                patch.object(manager.Workspace, "quota_status", attest):
            first = self.start("ensure", a.user)
            try:
                self.assertTrue(entered.wait(5))
                self.assert_lock("lifecycle.lock", fcntl.LOCK_EX, True)
                self.assert_lock("supervisor.lock", fcntl.LOCK_EX, False)
                self.assert_workspace_lock(a.user, "lock", True)
                self.assert_workspace_lock(a.user, "probe", True)
                self.assertEqual(self.run_command("touch", "test-user-b")["state"], "running")
            finally:
                release.set()
                first.join(8)
        self.assertIsNone(first.error)
        self.assertEqual((first.result["generation"], first.result["state"]), (1, "running"))
        self.assertFalse(flag.exists())

    def test_failed_warm_nfs_attestation_keeps_the_pair_draining(self):
        a = self.register_running_quota_pair()
        a.control.mkdir(parents=True)
        flag = a.control / "draining"
        flag.write_text("draining")
        simulated_resource = manager.Workspace.resource

        def resource(ws, role):
            if role == "volume":
                return REAL_RESOURCE(ws, role)
            return simulated_resource(ws, role)

        with patch.object(manager.Workspace, "resource", resource), \
                patch.object(manager.Workspace, "quota_status", side_effect=manager.Problem("quota unavailable")), \
                patch.object(manager.Workspace, "ready") as ready:
            with self.assertRaisesRegex(manager.Problem, "quota unavailable"):
                self.run_command("ensure", a.user)
        ready.assert_not_called()
        self.assertTrue(flag.exists())
        self.assertEqual(self.removed, [])
        self.assert_workspace_lock(a.user, "probe", False)

    def test_successful_nfs_restart_releases_lifecycle_before_final_quota_read(self):
        a = self.register_running_quota_pair()
        a.control.mkdir(parents=True)
        entered, release = threading.Event(), threading.Event()

        def attest(ws):
            if ws.user == a.user:
                self.assertTrue(ws.registry.unlocked)
                self.assertFalse((a.control / "draining").exists())
                entered.set()
                self.assertTrue(release.wait(8))
            return {"hard_bytes": 2000000000}

        with patch.object(manager.Workspace, "quota_status", attest), \
                patch.object(manager.Workspace, "state", REAL_STATE), \
                patch.object(manager.Workspace, "activity", return_value=None), \
                patch.object(manager.Workspace, "rotate_credential"), \
                patch.object(manager.Registry, "check_disk_admission"):
            first = self.start("restart", a.user)
            try:
                self.assertTrue(entered.wait(5))
                self.assert_lock("lifecycle.lock", fcntl.LOCK_EX, True)
                self.assert_workspace_lock(a.user, "lock", True)
                self.assert_workspace_lock(a.user, "probe", True)
                self.assertEqual(self.run_command("status", "test-user-b")["state"], "running")
                with (self.root / "lifecycle.lock").open("a") as serial:
                    fcntl.flock(serial, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    release.set()
                    first.join(5)
                    self.assertFalse(first.is_alive(), "restart queued again after reading the quota")
            finally:
                release.set()
                first.join(8)
        self.assertIsNone(first.error)
        self.assertEqual((first.result["generation"], first.result["quota"]["hard_bytes"]), (1, 2000000000))

    def test_warm_nfs_login_releases_the_lifecycle_lock_once_before_its_final_readback(self):
        a = self.register_running_quota_pair()
        a.control.mkdir(parents=True)
        (a.control / "draining").write_text("draining")
        real_released = manager.RegistryLocks.lifecycle_released
        windows, events = [], []

        def released(locks, *, reacquire=True):
            windows.append(reacquire)
            return real_released(locks, reacquire=reacquire)

        def live_mount(ws, backend):
            events.append(("attest", ws.registry.unlocked, (ws.control / "draining").exists()))

        def ready(ws, fixture, backend):
            events.append(("ready", ws.registry.unlocked, (ws.control / "draining").exists()))

        with patch.object(manager.RegistryLocks, "lifecycle_released", released), \
                patch.object(manager.Workspace, "verify_live_quota_mount", live_mount), \
                patch.object(manager.Workspace, "ready", ready):
            self.assertEqual(self.run_command("ensure", a.user)["state"], "running")
        # Mount attestation and readiness share one window; only the probe result requeues.
        self.assertEqual(events, [("attest", True, True), ("ready", True, False)])
        self.assertEqual(windows, [True, False])

    def stop_backend(self, ws):
        self.containers[(ws.row["id"], "backend")]["state"] = "exited"

    def test_idle_reap_of_a_stopped_nfs_pair_attests_without_the_lifecycle_lock(self):
        a = self.register_running_quota_pair()
        self.stop_backend(a)
        entered, release = threading.Event(), threading.Event()
        calls = []

        def attest(ws):
            if ws.user == a.user:
                calls.append(ws.registry.unlocked)
                self.assert_workspace_lock(a.user, "probe", True)
                if len(calls) == 1:
                    entered.set()
                    self.assertTrue(release.wait(8))
            return {"hard_bytes": 2000000000}

        with patch.object(manager.Workspace, "quota_status", attest), \
                patch.object(manager.Workspace, "state", REAL_STATE):
            first = self.start("reap", a.user)
            try:
                self.assertTrue(entered.wait(5))
                self.assert_lock("lifecycle.lock", fcntl.LOCK_EX, True)
                self.assert_workspace_lock(a.user, "lock", True)
                self.assertEqual(self.run_command("status", "test-user-b")["state"], "running")
                self.assertEqual(self.removed, [])
            finally:
                release.set()
                first.join(8)
        self.assertIsNone(first.error)
        self.assertEqual(first.result["state"], "recycled")
        self.assertEqual(self.removed, [a.user])
        # The removal attestation and the final readback both ran without the lifecycle lock.
        self.assertEqual(calls, [True, True])
        self.assert_workspace_lock(a.user, "probe", False)

    def test_failed_stopped_nfs_reap_attestation_backs_off_the_next_sweeps(self):
        a = self.register_running_quota_pair()
        self.stop_backend(a)
        calls = []

        def attest(ws):
            calls.append(ws.registry.unlocked)
            raise manager.Problem("storage unavailable")

        with patch.object(manager.Workspace, "state", REAL_STATE), patch.object(manager.Workspace, "quota_status", attest):
            with self.assertRaisesRegex(manager.StorageUnattested, "storage unavailable"):
                self.run_command("reap", a.user)
            self.assertEqual(calls, [True])
            retry_after = self.row(a.user)["retry_after"]
            self.assertGreater(retry_after, time.time())
            self.assertEqual(self.row(a.user)["failed_generation"], None)
            self.assert_lock("lifecycle.lock", fcntl.LOCK_EX, True)
            self.assert_workspace_lock(a.user, "probe", False)
            # While it backs off, a sweep neither attests again nor removes the pair.
            with patch.object(manager.time, "time", return_value=retry_after - 1):
                deferred = self.run_command("reap", a.user)
                self.assertEqual((deferred["state"], deferred["reason"]), ("exited", "reap_deferred"))
                self.assertNotIn("quota", deferred)
                self.assertEqual(calls, [True])
                self.assertEqual(self.removed, [])
                # An explicit status still checks the live volume during the backoff.
                with self.assertRaisesRegex(manager.Problem, "storage unavailable"):
                    self.run_command("status", a.user)
                self.assertEqual(len(calls), 2)
            with patch.object(manager.time, "time", return_value=retry_after), \
                    patch.object(manager.Workspace, "quota_status", return_value={"hard_bytes": 2000000000}) as healthy:
                recovered = self.run_command("reap", a.user)
            self.assertEqual((recovered["state"], recovered["quota"]["hard_bytes"]), ("recycled", 2000000000))
            self.assertEqual(healthy.call_count, 2)  # Verification before removal and final readback.
            self.assertEqual(self.removed, [a.user])

    def test_nfs_preflight_and_final_readback_do_not_block_another_owner(self):
        self.register_cold_quota_pair()
        a, b = "test-user-a", "test-user-b"
        preparing, release_prepare = threading.Event(), threading.Event()
        reading, release_read = threading.Event(), threading.Event()
        real_state = manager.Workspace.state  # Uses this suite's simulated containers.

        def prepare(ws):
            if ws.user == a:
                preparing.set()
                self.assertTrue(release_prepare.wait(8))

        def state(ws, reason=None):
            if ws.user == a and ws.registry.unlocked:
                reading.set()
                self.assertTrue(release_read.wait(8))
            return real_state(ws, reason)

        def free(ws):
            self.assertTrue(ws.registry.locks.lifecycle_held)
            return 100000

        with patch.object(manager.Workspace, "quota_status", prepare), patch.object(manager.Workspace, "verify_nfs_client"), \
                patch.object(manager.Workspace, "state", state), \
                patch.object(manager.Workspace, "volume_free_mib", side_effect=AssertionError("repeated attestation")), \
                patch.object(manager.Workspace, "driver_free_mib", free), \
                patch.object(manager.Registry, "check_disk_admission"), \
                patch.object(manager, "host_available_mib", return_value=100000):
            first = self.start("ensure", a)
            try:
                self.assertTrue(preparing.wait(5))
                self.assert_lock("lifecycle.lock", fcntl.LOCK_EX, True)
                self.assert_workspace_lock(a, "lock", True)
                self.assertEqual(self.run_command("ensure", b)["state"], "running")
                release_prepare.set()
                self.assertTrue(reading.wait(5))
                self.assert_lock("lifecycle.lock", fcntl.LOCK_EX, True)
                self.assert_workspace_lock(a, "probe", True)
                self.assertEqual(self.run_command("status", b)["state"], "running")
            finally:
                release_prepare.set()
                release_read.set()
                first.join(8)
        self.assertIsNone(first.error)
        self.assertEqual([self.row(user)["generation"] for user in (a, b)], [1, 1])

    def test_final_readback_returns_while_another_owner_holds_the_lifecycle_lock(self):
        self.register_cold_quota_pair()
        a = "test-user-a"
        real_state = manager.Workspace.state  # Uses this suite's simulated containers.
        serial = (self.root / "lifecycle.lock").open("a")
        self.addCleanup(serial.close)
        taken = threading.Event()

        def state(ws, reason=None):
            if ws.user == a and ws.registry.unlocked and not taken.is_set():
                # Another owner's admission or reap takes the lock during the readback.
                fcntl.flock(serial, fcntl.LOCK_EX | fcntl.LOCK_NB)
                taken.set()
            return real_state(ws, reason)

        with patch.object(manager.Workspace, "quota_status"), patch.object(manager.Workspace, "verify_nfs_client"), \
                patch.object(manager.Workspace, "state", state), \
                patch.object(manager.Workspace, "driver_free_mib", lambda ws: 100000), \
                patch.object(manager.Registry, "check_disk_admission"), \
                patch.object(manager, "host_available_mib", return_value=100000):
            first = self.start("ensure", a)
            try:
                first.join(5)
                self.assertFalse(first.is_alive(), "ensure queued for the lifecycle lock after its readback")
            finally:
                fcntl.flock(serial, fcntl.LOCK_UN)
                first.join(8)
        self.assertTrue(taken.is_set())
        self.assertIsNone(first.error)
        self.assertEqual((first.result["state"], first.result["generation"]), ("running", 1))
        self.assertEqual(self.row(a)["generation"], 1)

    def test_lifecycle_lock_released_for_the_rest_of_a_command_refuses_saves(self):
        with manager.locked_registry(self.root, False, operation="status", workspace=("dev-m1", "test-user-a")) as registry:
            with registry.locks.lifecycle_released(reacquire=False):
                pass
            self.assert_lock("lifecycle.lock", fcntl.LOCK_EX, True)
            with self.assertRaisesRegex(manager.Problem, "lifecycle lock"):
                registry.save()
            with self.assertRaisesRegex(manager.Problem, "not held"):
                with registry.locks.lifecycle_released():
                    pass

    def test_disk_decision_is_repeated_after_queuing_for_admission(self):
        self.register_cold_quota_pair()
        # Deploy-m6 uses a host monitor and can transfer the lock while publishing.
        registry = manager.Registry(self.root)
        registry.data.update(candidate_owners={}, host_media={})
        for role in "ab":
            old = "dev-m1/test-user-" + role
            user = str(uuid4())
            key = "deploy-m6/" + user
            for field in ("quota_storage", "workspaces", "nfs_endpoints"):
                registry.data[field][key] = registry.data[field].pop(old)
            row = registry.data["workspaces"][key]
            owner = dict(environment="deploy-m6", user_id=user, workspace=row["id"], uid=row["uid"], gid=row["uid"])
            registry.data["candidate_owners"][role] = owner
            registry.data["quota_storage"][key].update(environment="deploy-m6", user_id=user)
            registry.data["host_media"][key] = {}
        registry.save()
        owner_a = registry.data["candidate_owners"]["a"]["user_id"]
        sampling, resume, queued = threading.Event(), threading.Event(), threading.Event()
        checked_under_lock = []
        attempt = manager.RegistryLocks.try_reacquire

        def disk(registry, *, start, on_normal=None):
            self.assertTrue(start)
            checked_under_lock.append(registry.locks.lifecycle_held)
            if registry.unlocked:
                sampling.set()
                self.assertTrue(resume.wait(8))
                on_normal()
            else:
                raise manager.CapacityRefusal("global_disk", "workspace_disk_low_watermark")

        def relock(locks):
            ok = attempt(locks)
            if not ok:
                queued.set()
            return ok

        with patch.object(manager.Workspace, "quota_status"), \
                patch.object(manager.Registry, "check_disk_admission", disk), \
                patch.object(manager.RegistryLocks, "try_reacquire", relock), \
                patch.object(manager.Workspace, "verify_nfs_client") as mount:
            first = Started(manager.execute, SimpleNamespace(state_dir=self.root, command="ensure",
                                                            environment="deploy-m6", user_id=owner_a))
            try:
                self.assertTrue(sampling.wait(5))
                with manager.locked_registry(self.root, False, operation="status",
                                             workspace=("dev-m1", "test-user-b")):
                    resume.set()
                    self.assertTrue(queued.wait(5))
            finally:
                resume.set()
                first.join(8)
            mount.assert_not_called()
        self.assertIsInstance(first.error, manager.CapacityRefusal)
        self.assertEqual(checked_under_lock, [False, True])
        self.assertEqual(self.created, [])
        self.assertEqual(manager.Registry(self.root).workspace("deploy-m6", owner_a).row["generation"], 0)

    def test_quota_preflight_cannot_bypass_low_disk_or_reserve_a_slot(self):
        self.register_cold_quota_pair()
        with patch.object(manager.Workspace, "quota_status") as prepare, \
                patch.object(manager.Workspace, "verify_nfs_client") as mount, \
                patch.object(manager.Registry, "check_disk_admission",
                             side_effect=manager.CapacityRefusal("global_disk", "workspace_disk_low_watermark")):
            for error in (None, ValueError("storage offline")):
                prepare.side_effect = error
                with self.assertRaisesRegex(manager.CapacityRefusal, "workspace_disk_low_watermark"):
                    self.run_command("ensure", "test-user-a")
        mount.assert_not_called()
        self.assertEqual(self.created, [])
        self.assertEqual(self.row("test-user-a")["generation"], 0)

    def test_five_active_cold_volume_reads_overlap_but_low_water_blocks_creation(self):
        self.register_cold_quota_pair()
        checking, release = threading.Event(), threading.Event()
        samples = []

        def client(ws):
            self.assertTrue(ws.registry.unlocked)
            if ws.user == "test-user-a":
                checking.set()
                self.assertTrue(release.wait(5))

        def admission(registry, *, start, since, on_normal):
            self.assertTrue(start and registry.unlocked)
            self.assertEqual(since.path, self.root / "host-watermark/state.json")
            samples.append(since)
            if release.is_set():
                raise manager.CapacityRefusal("global_disk", "workspace_disk_low_watermark")
            on_normal()

        def free(ws):
            self.assertTrue(ws.registry.locks.lifecycle_held)
            return 100000

        with (patch.object(manager.Registry, "capacity_station_slots", return_value=5),
              patch.object(manager.Workspace, "quota_status"),
              patch.object(manager.Workspace, "verify_nfs_client", client),
              patch.object(manager.Workspace, "create_fixture", lambda ws: self.simulated_fixture(ws)),
              patch.object(manager.Workspace, "create_backend", lambda ws, *args: self.simulated_backend(ws, *args)),
              patch.object(manager.Registry, "check_disk_admission", admission),
              patch.object(manager.Workspace, "driver_free_mib", free),
              patch.object(manager, "host_available_mib", return_value=100000)):
            first = self.start("ensure", "test-user-a")
            try:
                self.assertTrue(checking.wait(3))
                self.assertEqual(self.run_command("ensure", "test-user-b")["state"], "running")
            finally:
                release.set()
                first.join(5)
        self.assertIsInstance(first.error, manager.CapacityRefusal)
        self.assertIn("workspace_disk_low_watermark", str(first.error))
        self.assertEqual(len(samples), 2)
        self.assertEqual(self.created, ["test-user-b"])
        self.assertEqual(self.row("test-user-a")["generation"], 0)

    def simulated_fixture(self, ws):
        self.assertTrue(ws.registry.locks.lifecycle_held)
        identifier = ws.user + "-fixture"
        self.containers[(ws.row["id"], "fixture")] = {"id": identifier, "state": "running"}
        return identifier, {}, False

    def simulated_backend(self, ws, fixture, overlay, model):
        self.assertTrue(ws.registry.unlocked)
        self.assert_workspace_lock(ws.user, "probe", True)
        self.assertEqual(self.containers[(ws.row["id"], "fixture")]["id"], fixture)
        identifier = ws.user + "-backend"
        self.containers[(ws.row["id"], "backend")] = {"id": identifier, "state": "running"}
        self.created.append(ws.user)
        return identifier

    def test_five_active_lost_handoff_checks_water_again_outside_lifecycle(self):
        self.register_cold_quota_pair()
        sampling, attempt, contended = threading.Event(), threading.Event(), threading.Event()
        origins = []

        def water(registry, *, start, since, on_normal):
            self.assertTrue(start and registry.unlocked)
            origins.append(since)
            if len(origins) == 1:
                sampling.set()
                self.assertTrue(attempt.wait(5))
                self.assertFalse(on_normal())
                contended.set()
                return
            self.assertIs(since, origins[0])
            raise manager.CapacityRefusal("global_disk", "workspace_disk_low_watermark")

        with (patch.object(manager.Registry, "capacity_station_slots", return_value=5),
              patch.object(manager.Workspace, "quota_status"), patch.object(manager.Workspace, "verify_nfs_client"),
              patch.object(manager.Registry, "check_disk_admission", water),
              patch.object(manager.Workspace, "create_fixture") as create):
            first = self.start("ensure", "test-user-a")
            try:
                self.assertTrue(sampling.wait(3))
                with manager.locked_registry(self.root, False, operation="status", workspace=("dev-m1", "test-user-b")):
                    attempt.set()
                    self.assertTrue(contended.wait(3))
            finally:
                attempt.set()
                first.join(5)
            create.assert_not_called()
        self.assertIsInstance(first.error, manager.CapacityRefusal)
        self.assertIn("workspace_disk_low_watermark", str(first.error))
        self.assertEqual(len(origins), 2)
        self.assertEqual(self.row("test-user-a")["generation"], 0)

    def test_fixture_charges_full_slot_during_backend_start_and_failure_releases_it(self):
        self.register_cold_quota_pair()
        registry = manager.Registry(self.root)
        registry.data["max_active"] = 1
        registry.save()
        starting, release = threading.Event(), threading.Event()

        def launch(ws, *args):
            if ws.user == "test-user-a":
                self.assertTrue(ws.registry.unlocked)
                starting.set()
                self.assertTrue(release.wait(5))
                raise manager.Problem("backend creation failed")
            return self.simulated_backend(ws, *args)

        with (patch.object(manager.Registry, "capacity_station_slots", return_value=5),
              patch.object(manager.Workspace, "quota_status"), patch.object(manager.Workspace, "verify_nfs_client"),
              patch.object(manager.Registry, "check_disk_admission", lambda registry, **k: k["on_normal"]()),
              patch.object(manager.Workspace, "create_fixture", lambda ws: self.simulated_fixture(ws)),
              patch.object(manager.Workspace, "create_backend", launch),
              patch.object(manager.Registry, "resident_ids", lambda registry: {key[0] for key in self.containers}),
              patch.object(manager.Workspace, "driver_free_mib", return_value=100000),
              patch.object(manager, "host_available_mib", return_value=100000)):
            first = self.start("ensure", "test-user-a")
            try:
                self.assertTrue(starting.wait(3))
                self.assert_lock("lifecycle.lock", fcntl.LOCK_EX, True)
                self.assert_workspace_lock("test-user-a", "probe", True)
                with self.assertRaisesRegex(manager.CapacityRefusal, "instance_count"):
                    self.run_command("ensure", "test-user-b")
                self.assertEqual(self.removed, [])
            finally:
                release.set()
                first.join(5)
            self.assertIn("backend creation failed", str(first.error))
            self.assertEqual(self.removed, ["test-user-a"])
            self.assertEqual(self.containers, {})
            self.assertEqual(self.row("test-user-a")["failed_starts"], 1)
            self.assertEqual(self.run_command("ensure", "test-user-b")["state"], "running")

    def test_other_owner_starts_and_saves_while_a_cold_start_waits_for_readiness(self):
        release = self.gate("test-user-a")
        a = self.start("ensure", "test-user-a")
        self.assertTrue(self.entered["test-user-a"].wait(5))
        # A holds its workspace, its probe marker and the shared configuration lock, not lifecycle.
        self.assert_lock("lifecycle.lock", fcntl.LOCK_EX, True)
        self.assert_lock("supervisor.lock", fcntl.LOCK_EX, False)
        self.assert_workspace_lock("test-user-a", "lock", True)
        self.assert_workspace_lock("test-user-a", "probe", True)
        b = self.start("ensure", "test-user-b")
        b.join(5)
        self.assertFalse(b.is_alive())
        self.assertIsNone(b.error)
        self.assertEqual(b.result["state"], "running")
        # B's admission charged A's created, still starting pair.
        a_id = self.row("test-user-a")["id"]
        self.assertIn(("test-user-b", {a_id}), self.admissions)
        touched = time.time()
        self.assertEqual(self.run_command("touch", "test-user-b")["state"], "running")
        # A second request for A waits on A's workspace lock without entering ensure.
        again = self.start("ensure", "test-user-a")
        again.join(0.3)
        self.assertTrue(again.is_alive())
        self.assertEqual(self.entries.count("test-user-a"), 1)
        release.set()
        a.join(5)
        again.join(5)
        self.assertIsNone(a.error)
        self.assertIsNone(again.error)
        self.assertEqual((a.result["state"], a.result["generation"]), ("running", 1))
        self.assertEqual((again.result["state"], again.result["generation"]), ("running", 1))
        self.assertEqual(self.created, ["test-user-a", "test-user-b"])
        self.assert_workspace_lock("test-user-a", "probe", False)
        # A's result was applied to a fresh registry copy without losing B's writes.
        a_row, b_row = self.row("test-user-a"), self.row("test-user-b")
        self.assertEqual((a_row["generation"], a_row["failed_starts"], a_row["retry_after"]), (1, 0, 0))
        self.assertEqual((b_row["generation"], b_row["failed_starts"]), (1, 0))
        self.assertGreaterEqual(b_row["last_activity"], touched)

    def test_cold_start_returns_while_another_owners_running_probe_still_waits(self):
        self.assertEqual(self.run_command("ensure", "test-user-b")["state"], "running")
        probe_b = self.gate("test-user-b")
        b = self.start("ensure", "test-user-b")
        self.assertTrue(self.entered["test-user-b"].wait(5))
        # B probes its running pair holding only its own workspace and probe marker.
        self.assert_lock("lifecycle.lock", fcntl.LOCK_EX, True)
        self.assert_workspace_lock("test-user-b", "probe", True)
        a = self.start("ensure", "test-user-a")
        a.join(5)
        self.assertFalse(a.is_alive())
        self.assertIsNone(a.error)
        self.assertEqual(a.result["state"], "running")
        self.assertTrue(b.is_alive())
        probe_b.set()
        b.join(5)
        self.assertIsNone(b.error)
        self.assertEqual((b.result["state"], b.result["generation"]), ("running", 1))
        self.assertEqual(self.created, ["test-user-b", "test-user-a"])

    def test_operator_restart_probes_without_holding_other_owners(self):
        self.assertEqual(self.run_command("ensure", "test-user-b")["state"], "running")
        b_ws = manager.Registry(self.root).workspace("dev-m1", "test-user-b")
        b_ws.control.mkdir(parents=True, exist_ok=True)
        before = self.row("test-user-b")["last_activity"]
        probe_b = self.gate("test-user-b")
        with patch.object(manager, "docker", return_value=""), \
                patch.object(manager.Workspace, "activity", lambda ws, *a: None), \
                patch.object(manager.Workspace, "check_overlay_source", lambda ws, *a: False), \
                patch.object(manager.Workspace, "retire_generation", lambda ws, **_: None), \
                patch.object(manager.Workspace, "rotate_credential", lambda ws: None):
            restart = self.start("restart", "test-user-b")
            self.assertTrue(self.entered["test-user-b"].wait(5))
            self.assert_lock("lifecycle.lock", fcntl.LOCK_EX, True)
            self.assertEqual(self.run_command("ensure", "test-user-a")["state"], "running")
            probe_b.set()
            restart.join(5)
        self.assertIsNone(restart.error)
        self.assertEqual(restart.result["state"], "running")
        self.assertGreater(self.row("test-user-b")["last_activity"], before)
        self.assertFalse((b_ws.control / "draining").exists())

    def test_failed_readiness_is_recorded_after_relocking_and_keeps_other_owner_rows(self):
        release = self.gate("test-user-a")
        self.probe_failures["test-user-a"] = {"probe_result": "URLError"}
        a = self.start("ensure", "test-user-a")
        self.assertTrue(self.entered["test-user-a"].wait(5))
        self.assertEqual(self.run_command("ensure", "test-user-b")["state"], "running")
        before = time.time()
        release.set()
        a.join(5)
        self.assertIsInstance(a.error, manager.Problem)
        self.assertIn("synthetic", str(a.error))
        self.assertEqual(self.removed, ["test-user-a"])
        a_row, b_row = self.row("test-user-a"), self.row("test-user-b")
        self.assertEqual((a_row["generation"], a_row["failed_starts"]), (1, 1))
        self.assertGreater(a_row["retry_after"], before)
        self.assertEqual(a_row["last_readiness_failure"], {"probe_result": "URLError"})
        self.assertEqual((b_row["generation"], b_row["failed_starts"]), (1, 0))
        self.assertEqual(self.run_command("status", "test-user-b")["state"], "running")

    def test_failed_cleanup_keeps_the_probe_error_and_its_saved_diagnostics(self):
        self.probe_failures["test-user-a"] = {"probe_result": "URLError", "exit_code": 132}
        self.cleanup_failures.add("test-user-a")
        before = time.time()
        with self.assertRaises(manager.Problem) as caught:
            self.run_command("ensure", "test-user-a")
        message = str(caught.exception)
        self.assertIn("Workspace readiness failed: synthetic", message)
        self.assertIn("Docker rm failed: synthetic", message)
        self.assertIn("synthetic", str(caught.exception.__cause__))
        row = self.row("test-user-a")
        self.assertEqual(row["last_readiness_failure"], {"probe_result": "URLError", "exit_code": 132})
        self.assertEqual(row["failed_starts"], 1)
        self.assertGreater(row["retry_after"], before)
        self.assert_workspace_lock("test-user-a", "probe", False)

    def test_single_slot_admission_reclaims_a_stopped_pair_behind_a_queued_request(self):
        self.admit.stop()
        registry = manager.Registry(self.root)
        registry.data["max_active"] = 1
        registry.save()
        stopped = registry.workspace("dev-m1", "test-user-b", create=True)
        self.containers[(stopped.row["id"], "backend")] = {"state": "exited", "id": "b"}
        self.containers[(stopped.row["id"], "fixture")] = {"state": "running", "id": "f"}

        def residents(registry):
            return {key[0] for key in self.containers}

        with patch.object(manager.Registry, "resident_ids", residents), \
                patch.object(manager, "host_available_mib", return_value=1 << 30), \
                patch.object(manager.Workspace, "volume_free_mib", lambda ws: 1 << 30):
            # B's probe is in flight: its pair stays charged and A is refused.
            with manager.workspace_lock(self.root, "dev-m1", "test-user-b", kind="probe") as owned:
                self.assertTrue(owned)
                with self.assertRaisesRegex(manager.CapacityRefusal, "instance_count"):
                    self.run_command("ensure", "test-user-a")
            self.assertEqual(self.removed, [])
            # B's status only queues behind the lifecycle lock: A reclaims the stopped pair.
            with manager.workspace_lock(self.root, "dev-m1", "test-user-b") as owned:
                self.assertTrue(owned)
                self.assertEqual(self.run_command("ensure", "test-user-a")["state"], "running")
        self.assertEqual(self.removed, ["test-user-b"])
        self.assertEqual(self.created, ["test-user-a"])

    def test_failed_start_removes_its_pair_when_recording_the_failure_fails(self):
        self.probe_failures["test-user-a"] = {"probe_result": "URLError"}
        self.fail_saves_after_probe = True
        with self.assertRaises(manager.Problem) as caught:
            self.run_command("ensure", "test-user-a")
        message = str(caught.exception)
        self.assertIn("Workspace readiness failed: synthetic", message)
        self.assertIn("recording the failed start also failed", message)
        self.assertIn("No space left on device", message)
        self.assertIn("synthetic", str(caught.exception.__cause__))
        self.assertEqual(self.removed, ["test-user-a"])
        self.saves_fail = False
        self.assertNotIn((self.row("test-user-a")["id"], "backend"), self.containers)

    def test_failed_start_removes_its_pair_when_the_registry_cannot_be_reread(self):
        self.probe_failures["test-user-a"] = {"probe_result": "URLError"}
        self.fail_reload_after_probe = True
        with self.assertRaises(manager.Problem) as caught:
            self.run_command("ensure", "test-user-a")
        message = str(caught.exception)
        self.assertIn("could not be re-read", message)
        self.assertIn("registry unreadable", message)
        self.assertIn("readiness probe: Workspace readiness failed: synthetic", message)
        self.assertEqual(self.removed, ["test-user-a"])
        self.reload_fails = False
        # The stale copy was never saved over the registry.
        self.assertEqual(self.row("test-user-a")["failed_starts"], 0)

    def test_abandoned_pair_waits_for_the_backoff_and_is_then_rebuilt(self):
        self.probe_failures["test-user-a"] = {"probe_result": "URLError"}
        self.cleanup_failures.add("test-user-a")
        with self.assertRaisesRegex(manager.Problem, "Docker rm failed"):
            self.run_command("ensure", "test-user-a")
        a_id = self.row("test-user-a")["id"]
        self.assertEqual(self.containers[(a_id, "backend")]["state"], "running")
        self.assertEqual(self.row("test-user-a")["failed_starts"], 1)
        # The probe would now pass, but the failed start's pair is never reused.
        del self.probe_failures["test-user-a"]
        self.cleanup_failures.clear()
        with self.assertRaisesRegex(manager.Problem, "backoff"):
            self.run_command("ensure", "test-user-a")
        self.assertEqual((self.created, self.removed), (["test-user-a"], []))
        registry = manager.Registry(self.root)
        registry.data["workspaces"]["dev-m1/test-user-a"]["retry_after"] = time.time() - 1
        registry.save()
        result = self.run_command("ensure", "test-user-a")
        self.assertEqual((result["state"], result["generation"]), ("running", 2))
        self.assertEqual((self.created, self.removed), (["test-user-a", "test-user-a"], ["test-user-a"]))
        self.assertEqual(self.row("test-user-a")["failed_starts"], 0)

    def test_running_pair_without_its_tool_authorization_is_rebuilt(self):
        overlay = self.root / "overlay"
        marker = overlay / "generations" / "test-user-a"
        marker.parent.mkdir(parents=True)
        marker.write_text("a" * 64)
        with patch.object(manager.Workspace, "m3_root", lambda ws: overlay):
            self.assertEqual(self.run_command("ensure", "test-user-a")["generation"], 1)
            ws = manager.Registry(self.root).workspace("dev-m1", "test-user-a")
            running = {"state": "running", "id": "test-user-a-backend"}
            self.assertFalse(ws.removal_pending(running))
            self.assertFalse(ws.removal_pending(None))
            # Removal retires the authorization before stopping; a failed stop leaves it retired.
            marker.unlink()
            self.assertTrue(ws.removal_pending(running))
            result = self.run_command("ensure", "test-user-a")
            self.assertEqual((result["state"], result["generation"]), ("running", 2))
            # The rebuilt pair carries a fresh authorization and is reused as a warm instance.
            self.assertTrue(marker.is_file())
            self.assertEqual(self.run_command("ensure", "test-user-a")["generation"], 2)
        self.assertEqual((self.created, self.removed), (["test-user-a", "test-user-a"], ["test-user-a"]))

    def abandon(self, user):
        """Leave a failed start's pair running with a recorded failure."""
        self.probe_failures[user] = {"probe_result": "URLError"}
        self.cleanup_failures.add(user)
        with self.assertRaisesRegex(manager.Problem, "Docker rm failed"):
            self.run_command("ensure", user)
        del self.probe_failures[user]

    def expire_backoff(self, user):
        registry = manager.Registry(self.root)
        registry.data["workspaces"]["dev-m1/" + user]["retry_after"] = time.time() - 1
        registry.save()

    def test_failed_removal_of_an_abandoned_pair_backs_off_again(self):
        self.abandon("test-user-a")
        self.expire_backoff("test-user-a")
        attempts = len(self.removal_attempts)
        with self.assertRaisesRegex(manager.Problem, "Docker rm failed"):
            self.run_command("ensure", "test-user-a")
        self.assertEqual(len(self.removal_attempts), attempts + 1)
        row = self.row("test-user-a")
        self.assertEqual(row["failed_starts"], 2)
        self.assertGreater(row["retry_after"], time.time())
        # The next retry waits for the new backoff instead of trying again under the lock.
        with self.assertRaisesRegex(manager.Problem, "backoff"):
            self.run_command("ensure", "test-user-a")
        self.assertEqual(len(self.removal_attempts), attempts + 1)

    def test_pair_created_before_the_tool_overlay_is_not_treated_as_abandoned(self):
        self.assertEqual(self.run_command("ensure", "test-user-a")["generation"], 1)
        self.assertIsNone(self.row("test-user-a")["authorized_generation"])
        overlay = self.root / "overlay"
        (overlay / "generations").mkdir(parents=True)
        with patch.object(manager.Workspace, "m3_root", lambda ws: overlay):
            ws = manager.Registry(self.root).workspace("dev-m1", "test-user-a")
            self.assertFalse(ws.removal_pending({"state": "running", "id": "test-user-a-backend"}))
            self.assertEqual(self.run_command("ensure", "test-user-a")["generation"], 1)
        self.assertEqual((self.created, self.removed), (["test-user-a"], []))

    def test_successful_restart_clears_the_recorded_failure(self):
        self.abandon("test-user-a")
        self.cleanup_failures.clear()
        a_ws = manager.Registry(self.root).workspace("dev-m1", "test-user-a")
        a_ws.control.mkdir(parents=True, exist_ok=True)
        with patch.object(manager, "docker", return_value=""), \
                patch.object(manager.Workspace, "activity", lambda ws, *a: None), \
                patch.object(manager.Workspace, "check_overlay_source", lambda ws, *a: False), \
                patch.object(manager.Workspace, "retire_generation", lambda ws, **_: None), \
                patch.object(manager.Workspace, "rotate_credential", lambda ws: None):
            self.assertEqual(self.run_command("restart", "test-user-a")["state"], "running")
        row = self.row("test-user-a")
        self.assertEqual((row["failed_starts"], row["retry_after"], row["failed_generation"]), (0, 0, None))
        self.assertEqual(self.run_command("ensure", "test-user-a")["generation"], 1)
        self.assertEqual((self.created, self.removed), (["test-user-a"], []))

    def test_ready_pair_stays_reusable_when_saving_its_success_fails(self):
        self.probe_failures["test-user-a"] = {"probe_result": "URLError"}
        with self.assertRaisesRegex(manager.Problem, "synthetic"):
            self.run_command("ensure", "test-user-a")
        del self.probe_failures["test-user-a"]
        self.expire_backoff("test-user-a")
        self.fail_saves_after_success = True
        with self.assertRaises(OSError):
            self.run_command("ensure", "test-user-a")
        self.saves_fail = self.fail_saves_after_success = False
        row = self.row("test-user-a")
        self.assertEqual((row["generation"], row["failed_starts"], row["failed_generation"]), (2, 1, 1))
        # The failure belongs to generation 1; the ready generation 2 is reused, not rebuilt.
        result = self.run_command("ensure", "test-user-a")
        self.assertEqual((result["state"], result["generation"]), ("running", 2))
        self.assertEqual(self.created, ["test-user-a", "test-user-a"])

    def test_admission_defers_an_abandoned_pair_whose_removal_fails(self):
        self.admit.stop()
        registry = manager.Registry(self.root)
        registry.data["max_active"] = 1
        registry.save()

        def residents(registry):
            return {key[0] for key in self.containers}

        with patch.object(manager.Registry, "resident_ids", residents), \
                patch.object(manager, "host_available_mib", return_value=1 << 30), \
                patch.object(manager.Workspace, "volume_free_mib", lambda ws: 1 << 30):
            self.abandon("test-user-b")
            # Within B's backoff its pair is not touched, and A gets the ordinary refusal.
            with self.assertRaisesRegex(manager.CapacityRefusal, "instance_count"):
                self.run_command("ensure", "test-user-a")
            self.assertEqual(self.removal_attempts.count("test-user-b"), 1)
            # After the backoff a failed removal is deferred again instead of failing admission.
            self.expire_backoff("test-user-b")
            with self.assertRaisesRegex(manager.CapacityRefusal, "instance_count"):
                self.run_command("ensure", "test-user-a")
            self.assertEqual(self.removal_attempts.count("test-user-b"), 2)
            self.assertGreater(self.row("test-user-b")["retry_after"], time.time())
            self.assertEqual(self.row("test-user-b")["failed_starts"], 2)
            # Once removal works again, A reclaims the slot.
            self.cleanup_failures.clear()
            self.expire_backoff("test-user-b")
            self.assertEqual(self.run_command("ensure", "test-user-a")["state"], "running")
        self.assertEqual(self.removed, ["test-user-b"])

    def single_slot(self):
        self.admit.stop()
        registry = manager.Registry(self.root)
        registry.data["max_active"] = 1
        registry.save()

        def residents(registry):
            return {key[0] for key in self.containers}

        return (patch.object(manager.Registry, "resident_ids", residents),
                patch.object(manager, "host_available_mib", return_value=1 << 30),
                patch.object(manager.Workspace, "volume_free_mib", lambda ws: 1 << 30))

    def check_partly_removed_pair_shares_its_owners_backoff(self, mode):
        residents, memory, volume = self.single_slot()
        with residents, memory, volume:
            self.partial_removals["test-user-b"] = mode
            self.abandon("test-user-b")
            remaining = {role for (_, role) in self.containers}
            self.assertEqual(remaining, {"backend", "fixture"} if mode == "backend_exited" else {"fixture"})
            # During B's backoff, A's logins get the ordinary refusal and leave B's pair alone.
            for _ in range(2):
                with self.assertRaisesRegex(manager.CapacityRefusal, "instance_count"):
                    self.run_command("ensure", "test-user-a")
            self.assertEqual(self.removal_attempts.count("test-user-b"), 1)
            # After it, one more failed attempt extends the same backoff.
            self.expire_backoff("test-user-b")
            with self.assertRaisesRegex(manager.CapacityRefusal, "instance_count"):
                self.run_command("ensure", "test-user-a")
            self.assertEqual(self.removal_attempts.count("test-user-b"), 2)
            self.assertEqual(self.row("test-user-b")["failed_starts"], 2)
            self.assertGreater(self.row("test-user-b")["retry_after"], time.time())
            self.cleanup_failures.clear()
            self.expire_backoff("test-user-b")
            self.assertEqual(self.run_command("ensure", "test-user-a")["state"], "running")
        self.assertEqual(self.removed, ["test-user-b"])

    def test_stopped_backend_left_by_a_removal_shares_its_owners_backoff(self):
        self.check_partly_removed_pair_shares_its_owners_backoff("backend_exited")

    def test_lone_companion_left_by_a_removal_shares_its_owners_backoff(self):
        self.check_partly_removed_pair_shares_its_owners_backoff("fixture_only")

    def test_owner_retry_of_a_lone_companion_backs_off_again(self):
        self.partial_removals["test-user-a"] = "fixture_only"
        self.abandon("test-user-a")
        self.assertEqual({role for (_, role) in self.containers}, {"fixture"})
        self.expire_backoff("test-user-a")
        with self.assertRaisesRegex(manager.Problem, "Docker rm failed"):
            self.run_command("ensure", "test-user-a")
        self.assertEqual(self.removal_attempts.count("test-user-a"), 2)
        self.assertEqual(self.row("test-user-a")["failed_starts"], 2)
        with self.assertRaisesRegex(manager.Problem, "backoff"):
            self.run_command("ensure", "test-user-a")
        self.assertEqual(self.removal_attempts.count("test-user-a"), 2)

    def test_abandoned_pair_in_an_unknown_state_is_retained(self):
        self.abandon("test-user-b")
        b_id = self.row("test-user-b")["id"]
        self.containers[(b_id, "backend")]["state"] = "paused"
        self.expire_backoff("test-user-b")
        with self.assertRaisesRegex(manager.Problem, "state is unknown"):
            self.run_command("ensure", "test-user-b")
        residents, memory, volume = self.single_slot()
        with residents, memory, volume:
            with self.assertRaisesRegex(manager.CapacityRefusal, "instance_count"):
                self.run_command("ensure", "test-user-a")
        self.assertEqual(self.removal_attempts.count("test-user-b"), 1)

    def recycle_with_tool_overlay(self):
        """Drop A's authorization field like a record written before it existed, then
        interrupt a recycle after the authorization was retired."""
        overlay = self.root / "overlay"
        (overlay / "generations").mkdir(parents=True, exist_ok=True)
        registry = manager.Registry(self.root)
        del registry.data["workspaces"]["dev-m1/test-user-a"]["authorized_generation"]
        registry.save()
        ws = manager.Registry(self.root).workspace("dev-m1", "test-user-a")
        ws.control.mkdir(parents=True, exist_ok=True)
        self.cleanup_failures.add("test-user-a")
        with patch.object(manager.Workspace, "m3_root", lambda ws: overlay):
            with self.assertRaisesRegex(manager.Problem, "Docker rm failed"):
                self.run_command("recycle", "test-user-a")
            self.assertFalse((overlay / "generations" / "test-user-a").exists())
            self.cleanup_failures.clear()
            return self.run_command("ensure", "test-user-a")

    def test_recycled_pre_tracking_m3_pair_without_authorization_is_rebuilt(self):
        with patch.object(manager.Workspace, "m3_root", lambda ws: self.root / "overlay"):
            self.assertEqual(self.run_command("ensure", "test-user-a")["generation"], 1)
        result = self.recycle_with_tool_overlay()
        self.assertEqual((result["state"], result["generation"]), ("running", 2))
        self.assertEqual(self.created, ["test-user-a", "test-user-a"])

    def test_recycled_pre_tracking_pair_without_m3_mounts_is_reused(self):
        self.assertEqual(self.run_command("ensure", "test-user-a")["generation"], 1)
        result = self.recycle_with_tool_overlay()
        self.assertEqual((result["state"], result["generation"]), ("running", 1))
        self.assertEqual(self.created, ["test-user-a"])

    def test_pre_tracking_failure_stays_with_its_own_generation(self):
        registry = manager.Registry(self.root)
        ws = registry.workspace("dev-m1", "test-user-a", create=True)
        ws.row.update(generation=1, failed_starts=1, retry_after=0, initialized=True)
        for key in ("failed_generation", "authorized_generation"):
            ws.row.pop(key, None)
        registry.save()
        self.fail_saves_after_success = True
        with self.assertRaises(OSError):
            self.run_command("ensure", "test-user-a")
        self.saves_fail = self.fail_saves_after_success = False
        row = self.row("test-user-a")
        self.assertEqual((row["generation"], row["failed_generation"]), (2, 1))
        # Generation 2 became ready; generation 1's failure does not get it rebuilt.
        result = self.run_command("ensure", "test-user-a")
        self.assertEqual((result["state"], result["generation"]), ("running", 2))
        self.assertEqual(self.created, ["test-user-a"])

    def capacity(self, slots):
        self.admit.stop()
        registry = manager.Registry(self.root)
        registry.data["max_active"] = slots
        registry.save()

        def residents(registry):
            return {key[0] for key in self.containers}

        return (patch.object(manager.Registry, "resident_ids", residents),
                patch.object(manager, "host_available_mib", return_value=1 << 30),
                patch.object(manager.Workspace, "volume_free_mib", lambda ws: 1 << 30))

    def check_unverifiable_instance_does_not_stop_reclaiming(self, failing_role):
        residents, memory, volume = self.capacity(2)
        with residents, memory, volume:
            for user in ("test-user-a", "test-user-b"):
                self.assertEqual(self.run_command("ensure", user)["state"], "running")
            self.containers[(self.row("test-user-b")["id"], "backend")]["state"] = "exited"
            self.inspect_failures.add(("test-user-a", failing_role))
            self.inspections.clear()
            self.assertEqual(self.run_command("ensure", "test-user-c")["state"], "running")
        self.assertEqual(self.removed, ["test-user-b"])
        # A live backend is retained without inspecting its companion.
        self.assertNotIn(("test-user-a", "fixture"), self.inspections)
        self.assertIn((self.row("test-user-a")["id"], "backend"), self.containers)

    def test_failed_companion_check_of_a_running_instance_does_not_stop_reclaiming(self):
        self.check_unverifiable_instance_does_not_stop_reclaiming("fixture")

    def test_unverifiable_instance_stays_charged_while_others_are_reclaimed(self):
        self.check_unverifiable_instance_does_not_stop_reclaiming("backend")

    def served_m3_pair(self):
        """A ready M3 pair whose removal was interrupted after retiring its authorization."""
        overlay = self.root / "overlay"
        m3 = patch.object(manager.Workspace, "m3_root", lambda ws: overlay)
        m3.start()
        self.addCleanup(m3.stop)
        self.assertEqual(self.run_command("ensure", "test-user-a")["generation"], 1)
        ws = manager.Registry(self.root).workspace("dev-m1", "test-user-a")
        ws.control.mkdir(parents=True, exist_ok=True)
        return ws, overlay / "generations" / "test-user-a"

    def test_failed_recycle_keeps_refusing_new_work_until_the_pair_is_removed(self):
        ws, marker = self.served_m3_pair()
        self.cleanup_failures.add("test-user-a")
        if True:
            with self.assertRaisesRegex(manager.Problem, "Docker rm failed"):
                self.run_command("recycle", "test-user-a")
            self.assertFalse(marker.exists())
            self.assertTrue((ws.control / "draining").exists())
            with self.assertRaisesRegex(manager.Problem, "removal is pending"):
                self.run_command("begin", "test-user-a")
            self.assertEqual(self.row("test-user-a")["leases"], [])
            self.cleanup_failures.clear()
            result = self.run_command("ensure", "test-user-a")
        self.assertEqual((result["state"], result["generation"]), ("running", 2))
        self.assertEqual(self.removed, ["test-user-a"])
        self.assertIsNone(self.row("test-user-a")["failed_generation"])

    def test_failed_removal_of_a_served_pair_backs_off_without_becoming_a_failed_start(self):
        ws, marker = self.served_m3_pair()
        marker.unlink()
        self.cleanup_failures.add("test-user-a")
        if True:
            with self.assertRaisesRegex(manager.Problem, "Docker rm failed"):
                self.run_command("ensure", "test-user-a")
            row = self.row("test-user-a")
            self.assertEqual((row["failed_starts"], row["failed_generation"]), (1, None))
            self.assertGreater(row["retry_after"], time.time())
            ws = manager.Registry(self.root).workspace("dev-m1", "test-user-a")
            self.assertEqual(ws.pending_removal({"state": "running", "id": "test-user-a-backend"}),
                             "interrupted_removal")

    def test_served_pair_with_a_lease_is_not_removed_by_its_owner_or_another_owner(self):
        ws, marker = self.served_m3_pair()
        registry = manager.Registry(self.root)
        registry.data["workspaces"]["dev-m1/test-user-a"]["leases"] = ["in-flight"]
        registry.save()
        marker.unlink()
        residents, memory, volume = self.capacity(1)
        with residents, memory, volume:
            with self.assertRaisesRegex(manager.CapacityRefusal, "instance_count"):
                self.run_command("ensure", "test-user-b")
            with self.assertRaisesRegex(manager.Problem, "deferred: busy"):
                self.run_command("ensure", "test-user-a")
            self.assertEqual(self.removal_attempts, [])
            self.assertTrue((ws.control / "draining").exists())
            # Once the lease ends, another owner's admission reclaims the idle pair.
            registry = manager.Registry(self.root)
            registry.data["workspaces"]["dev-m1/test-user-a"]["leases"] = []
            registry.save()
            self.assertEqual(self.run_command("ensure", "test-user-b")["state"], "running")
        self.assertEqual(self.removed, ["test-user-a"])

    def unverified_failure(self, leases):
        """A ready M3 pair whose deployed-format row still counts an earlier failed start.

        The deployed manager kept only failed_starts and saved a successful start after
        the pair could already serve, so its row cannot tell whether the pair served.
        Its tool authorization is still in place.
        """
        ws, marker = self.served_m3_pair()
        self.assertTrue(marker.is_file())
        registry = manager.Registry(self.root)
        row = registry.data["workspaces"]["dev-m1/test-user-a"]
        row.update(failed_starts=2, retry_after=time.time() - 1, leases=list(leases))
        for key in ("failed_generation", "failure_reason", "authorized_generation"):
            row.pop(key, None)
        registry.save()
        return ws

    def test_unverified_failure_with_a_lease_is_kept_until_its_business_ends(self):
        ws = self.unverified_failure(["in-flight"])
        residents, memory, volume = self.capacity(1)
        with residents, memory, volume:
            with self.assertRaisesRegex(manager.CapacityRefusal, "instance_count"):
                self.run_command("ensure", "test-user-b")
            with self.assertRaisesRegex(manager.Problem, "deferred: busy"):
                self.run_command("ensure", "test-user-a")
            self.assertEqual(self.removal_attempts, [])
            registry = manager.Registry(self.root)
            registry.data["workspaces"]["dev-m1/test-user-a"]["leases"] = []
            registry.save()
            self.assertEqual(self.run_command("ensure", "test-user-b")["state"], "running")
        self.assertEqual(self.removed, ["test-user-a"])

    def test_unverified_failure_keeps_its_slot_while_the_probe_is_unreachable(self):
        self.unverified_failure([])
        residents, memory, volume = self.capacity(1)
        with residents, memory, volume:
            for reason in ("active_session", "unreachable", "active_session"):
                self.activity_reason = reason
                with self.assertRaisesRegex(manager.CapacityRefusal, "instance_count"):
                    self.run_command("ensure", "test-user-b")
                with self.assertRaisesRegex(manager.Problem, "deferred"):
                    self.run_command("ensure", "test-user-a")
            self.assertEqual(self.removal_attempts, [])
            self.activity_reason = None
            self.assertEqual(self.run_command("ensure", "test-user-b")["state"], "running")
        self.assertEqual(self.removed, ["test-user-a"])

    def test_unverified_failure_with_a_stopped_backend_is_still_recovered(self):
        self.unverified_failure([])
        self.containers[(self.row("test-user-a")["id"], "backend")]["state"] = "exited"
        self.activity_reason = "unreachable"
        result = self.run_command("ensure", "test-user-a")
        self.assertEqual((result["state"], result["generation"]), ("running", 2))
        self.assertEqual(self.removed, ["test-user-a"])

    def test_pending_input_releases_the_slot_once_the_old_tab_cancels_it(self):
        ws, marker = self.served_m3_pair()
        marker.unlink()
        self.activity_reason = "pending_input"
        residents, memory, volume = self.capacity(1)
        with residents, memory, volume:
            with self.assertRaisesRegex(manager.CapacityRefusal, "instance_count"):
                self.run_command("ensure", "test-user-b")
            with self.assertRaisesRegex(manager.Problem, "deferred: pending_input"):
                self.run_command("ensure", "test-user-a")
            self.assertTrue((ws.control / "draining").exists())
            # While draining, cancelling the session in the original page also rejects its
            # unanswered prompts, so the probe reports idle (activity.test.mjs covers that).
            self.activity_reason = None
            self.assertEqual(self.run_command("ensure", "test-user-b")["state"], "running")
        self.assertEqual(self.removed, ["test-user-a"])

    def abandon_prompts(self, user, generation=None):
        if generation is None:
            generation = self.row(user)["generation"]
        return manager.execute(SimpleNamespace(state_dir=self.root, command="abandon-pending-input",
                                               environment="dev-m1", user_id=user, generation=generation))

    def probe_sequence(self, *answers, flag=None):
        """Answer successive activity probes (None is idle, "waiting" only unanswered prompts).

        With a flag path, also records whether new work was refused at each probe.
        """
        answers, docker = list(answers), manager.docker
        probes = []
        self.refusing = []

        def answer(*args, **kwargs):
            if args[:1] == ("exec",):
                if flag is not None:
                    self.refusing.append(flag.exists())
                probes.append(answers[0] if len(answers) == 1 else answers.pop(0))
                if probes[-1] is None:
                    return json.dumps({"idle": True, "reason": "idle", "input_only": False, "last_activity_ms": None})
                if probes[-1] == "waiting":
                    return json.dumps({"idle": False, "reason": "pending_input", "input_only": True,
                                       "last_activity_ms": 1})
                return json.dumps({"idle": False, "reason": probes[-1], "input_only": False, "last_activity_ms": 1})
            return docker(*args, **kwargs)

        patcher = patch.object(manager, "docker", answer)
        patcher.start()
        self.addCleanup(patcher.stop)
        return probes

    def test_operator_releases_a_slot_held_only_by_an_unanswered_prompt(self):
        ws, marker = self.served_m3_pair()
        self.activity_reason, self.input_only = "pending_input", True
        residents, memory, volume = self.capacity(1)
        with residents, memory, volume:
            with self.assertRaisesRegex(manager.CapacityRefusal, "instance_count"):
                self.run_command("ensure", "test-user-b")
            self.assertEqual(self.run_command("recycle", "test-user-a")["state"], "running")
            with self.assertRaisesRegex(manager.Problem, "generation is now 1, not 0"):
                self.abandon_prompts("test-user-a", 0)
            self.assertEqual(self.removal_attempts, [])
            self.assertTrue(marker.is_file())
            probes = self.probe_sequence("waiting", flag=ws.control / "draining")
            self.assertEqual(self.abandon_prompts("test-user-a", 1)["state"], "recycled")
            # Probed again once new work was refused, then removed with its authorization.
            self.assertEqual(probes, ["waiting", "waiting"])
            self.assertEqual(self.refusing, [False, True])
            self.assertFalse(marker.exists())
            self.assertFalse((ws.control / "draining").exists())
            self.assertTrue(self.row("test-user-a")["initialized"])
            self.assertEqual(self.run_command("ensure", "test-user-b")["state"], "running")
        self.assertEqual(self.removed, ["test-user-a"])

    def test_operator_abandon_keeps_a_pair_with_other_running_work(self):
        ws, marker = self.served_m3_pair()
        for reason, input_only in (("pending_input", False), ("pending_input", None), ("active_session", None),
                                   ("active_request", None), ("unreachable", None), (None, None), ("lease", None)):
            registry = manager.Registry(self.root)
            registry.data["workspaces"]["dev-m1/test-user-a"]["leases"] = ["in-flight"] if reason == "lease" else []
            registry.save()
            self.activity_reason = None if reason == "lease" else reason
            self.input_only = input_only
            with self.subTest(reason=reason, input_only=input_only):
                # Mixed prompts and running sessions, or an older probe without that detail, keep the pair.
                expected = "other sessions are running" if reason == "pending_input" else "not only waiting for input"
                with self.assertRaisesRegex(manager.Problem, expected):
                    self.abandon_prompts("test-user-a")
                self.assertFalse((ws.control / "draining").exists())
        self.assertEqual(self.removal_attempts, [])
        self.assertTrue(marker.is_file())
        self.assertIn("lease", self.run_command("begin", "test-user-a"))

    def test_operator_abandon_stops_when_work_starts_before_new_work_is_refused(self):
        ws, marker = self.served_m3_pair()
        probes = self.probe_sequence("waiting", "active_request")
        with self.assertRaisesRegex(manager.Problem, "not only waiting for input: active_request"):
            self.abandon_prompts("test-user-a")
        self.assertEqual(probes, ["waiting", "active_request"])
        self.assertEqual(self.removal_attempts, [])
        self.assertTrue(marker.is_file())
        self.assertFalse((ws.control / "draining").exists())

    def test_operator_abandon_removes_a_pair_whose_prompts_were_settled_meanwhile(self):
        ws, marker = self.served_m3_pair()
        probes = self.probe_sequence("waiting", None)
        self.assertEqual(self.abandon_prompts("test-user-a")["state"], "recycled")
        self.assertEqual(probes, ["waiting", None])
        self.assertEqual(self.removed, ["test-user-a"])

    def test_operator_retry_after_a_lost_reply_keeps_the_owners_new_instance(self):
        ws, marker = self.served_m3_pair()
        self.probe_sequence("waiting")
        self.assertEqual(self.abandon_prompts("test-user-a", 1)["state"], "recycled")
        # The owner signs in again before the operator, who missed the reply, retries.
        self.assertEqual(self.run_command("ensure", "test-user-a")["generation"], 2)
        probes = self.probe_sequence(None)
        with self.assertRaisesRegex(manager.Problem, "generation is now 2, not 1"):
            self.abandon_prompts("test-user-a", 1)
        # Even with the new generation, an idle instance is not abandoned.
        with self.assertRaisesRegex(manager.Problem, "not only waiting for input: idle"):
            self.abandon_prompts("test-user-a", 2)
        self.assertEqual(probes, [None])
        self.assertEqual(self.removed, ["test-user-a"])
        self.assertIn((self.row("test-user-a")["id"], "backend"), self.containers)
        self.assertIn("lease", self.run_command("begin", "test-user-a"))

    def test_operator_abandon_keeps_refusing_work_for_a_pair_already_draining(self):
        ws, marker = self.served_m3_pair()
        marker.unlink()
        self.activity_reason = "pending_input"
        with self.assertRaisesRegex(manager.Problem, "deferred: pending_input"):
            self.run_command("ensure", "test-user-a")
        self.probe_sequence("waiting", "active_request", "waiting")
        with self.assertRaisesRegex(manager.Problem, "active_request"):
            self.abandon_prompts("test-user-a")
        self.assertTrue((ws.control / "draining").exists())
        self.cleanup_failures.add("test-user-a")
        with self.assertRaisesRegex(manager.Problem, "Docker rm failed"):
            self.abandon_prompts("test-user-a")
        self.assertTrue((ws.control / "draining").exists())
        self.cleanup_failures.clear()
        self.assertEqual(self.abandon_prompts("test-user-a")["state"], "recycled")
        self.assertEqual(self.removed, ["test-user-a"])

    def test_operator_abandon_failing_after_retiring_the_authorization_keeps_refusing_work(self):
        ws, marker = self.served_m3_pair()
        self.activity_reason, self.input_only = "pending_input", True
        self.cleanup_failures.add("test-user-a")
        self.partial_removals["test-user-a"] = "before_retire"
        with self.assertRaisesRegex(manager.Problem, "Docker inspect failed"):
            self.abandon_prompts("test-user-a")
        self.assertTrue(marker.is_file())
        self.assertFalse((ws.control / "draining").exists())
        self.partial_removals.clear()
        with self.assertRaisesRegex(manager.Problem, "Docker rm failed"):
            self.abandon_prompts("test-user-a")
        self.assertFalse(marker.exists())
        self.assertTrue((ws.control / "draining").exists())
        with self.assertRaisesRegex(manager.Problem, "removal is pending"):
            self.run_command("begin", "test-user-a")

    def test_operator_abandon_retires_nothing_for_another_overlays_pair(self):
        ws, marker = self.served_m3_pair()
        self.activity_reason, self.input_only = "pending_input", True
        self.mounts["test-user-a-backend"] = [{"Destination": "/m3-code", "Source": str(self.root / "elsewhere")}]
        with self.assertRaisesRegex(manager.Problem, "overlay differs"):
            self.abandon_prompts("test-user-a")
        self.assertTrue(marker.is_file())
        self.assertFalse((ws.control / "draining").exists())
        self.assertEqual(self.removal_attempts, [])

    def test_repeated_recycle_keeps_another_configurations_authorization(self):
        ws, marker = self.served_m3_pair()
        self.assertEqual(self.run_command("recycle", "test-user-a")["state"], "recycled")
        self.assertFalse(marker.exists())
        # The real removal also deletes the runtime directory with the pair's token.
        ws = manager.Registry(self.root).workspace("dev-m1", "test-user-a")
        REAL_REMOVE_PAIR(ws)
        self.assertFalse(ws.runtime.exists())
        other = self.root / "other-overlay"
        (other / "generations").mkdir(parents=True)
        other_marker = other / "generations" / "test-user-a"
        other_marker.write_text(hashlib.sha256(b"another configuration").hexdigest())
        with patch.object(manager.Workspace, "m3_root", lambda ws: other):
            self.assertEqual(self.run_command("recycle", "test-user-a")["state"], "recycled")
            ws = manager.Registry(self.root).workspace("dev-m1", "test-user-a")
            REAL_REMOVE_PAIR(ws)
            # Even with this workspace's runtime restored, a marker for another token stays.
            ws.secret_dir.mkdir(parents=True)
            (ws.secret_dir / "token").write_bytes(b"this workspace")
            REAL_REMOVE_PAIR(ws)
        self.assertTrue(other_marker.is_file())

    def test_recycle_retires_this_generations_authorization_after_its_token_is_lost(self):
        ws, marker = self.served_m3_pair()
        (ws.secret_dir / "token").unlink()
        self.assertEqual(self.run_command("recycle", "test-user-a")["state"], "recycled")
        self.assertFalse(marker.exists())

    def test_unconfirmable_retirement_of_a_residual_pair_is_reported_and_changes_nothing(self):
        ws, marker = self.served_m3_pair()
        (ws.secret_dir / "token").unlink()
        registry = manager.Registry(self.root)
        del registry.data["workspaces"]["dev-m1/test-user-a"]["authorization_digest"]  # A deployed-format row.
        registry.save()
        with self.assertRaisesRegex(manager.Problem, "Cannot confirm"):
            self.run_command("recycle", "test-user-a")
        self.assertTrue(marker.is_file())
        self.assertIn((self.row("test-user-a")["id"], "backend"), self.containers)
        self.assertFalse((ws.control / "draining").exists())
        # The real removal refuses before stopping anything or deleting the runtime.
        ws = manager.Registry(self.root).workspace("dev-m1", "test-user-a")
        with patch.object(manager, "docker", wraps=manager.docker) as docker:
            with self.assertRaisesRegex(manager.Problem, "Cannot confirm"):
                REAL_REMOVE_PAIR(ws)
        self.assertFalse([c for c in docker.call_args_list if c.args[:1] in (("stop",), ("rm",))])
        self.assertTrue(ws.runtime.is_dir())
        self.assertTrue(marker.is_file())

    def test_restart_refuses_before_stopping_when_the_authorization_cannot_be_confirmed_retired(self):
        ws, marker = self.served_m3_pair()
        (ws.secret_dir / "token").unlink()
        registry = manager.Registry(self.root)
        del registry.data["workspaces"]["dev-m1/test-user-a"]["authorization_digest"]  # A deployed-format row.
        registry.save()
        issued = marker.read_bytes()
        with patch.object(manager, "docker", wraps=manager.docker) as docker:
            with self.assertRaisesRegex(manager.Problem, "Cannot confirm"):
                self.run_command("restart", "test-user-a")
        self.assertFalse([c for c in docker.call_args_list if c.args[:1] in (("stop",), ("start",))])
        self.assertEqual(marker.read_bytes(), issued)
        self.assertFalse((ws.control / "draining").exists())
        row = self.row("test-user-a")
        self.assertNotIn("authorization_digest", row)
        self.assertEqual(row["generation"], 1)
        self.assertEqual(self.run_command("begin", "test-user-a")["state"], "running")

    def check_restart_failing_after_the_backend_stopped(self, *, lose_token, deployed_row):
        ws, marker = self.served_m3_pair()
        if lose_token:
            (ws.secret_dir / "token").unlink()
        if deployed_row:
            registry = manager.Registry(self.root)
            del registry.data["workspaces"]["dev-m1/test-user-a"]["authorization_digest"]
            registry.save()
        fake = manager.docker
        stopped = []

        def docker(*args, **kwargs):
            if args[:1] == ("stop",):
                # Saving the new generation's digest fails once the backend is down.
                stopped.append(args[-1])
                self.saves_fail = True
            return fake(*args, **kwargs)

        with patch.object(manager, "docker", docker), self.assertRaises(OSError):
            self.run_command("restart", "test-user-a")
        self.saves_fail = False
        self.assertEqual(stopped, ["test-user-a-backend"])
        # The authorization was retired before the stop, so new work stays refused.
        self.assertFalse(marker.exists())
        self.assertTrue((ws.control / "draining").exists())
        with self.assertRaisesRegex(manager.Problem, "removal is pending"):
            self.run_command("begin", "test-user-a")
        self.assertEqual(self.run_command("recycle", "test-user-a")["state"], "recycled")

    def test_restart_failing_after_the_stop_retired_a_lost_tokens_authorization_first(self):
        self.check_restart_failing_after_the_backend_stopped(lose_token=True, deployed_row=False)

    def test_restart_failing_after_the_stop_retired_a_deployed_rows_authorization_first(self):
        self.check_restart_failing_after_the_backend_stopped(lose_token=False, deployed_row=True)

    def test_retirement_without_a_token_or_digest_keeps_markers_when_nothing_remains(self):
        ws, marker = self.served_m3_pair()
        self.assertEqual(self.run_command("recycle", "test-user-a")["state"], "recycled")
        registry = manager.Registry(self.root)
        del registry.data["workspaces"]["dev-m1/test-user-a"]["authorization_digest"]
        registry.save()
        ws = manager.Registry(self.root).workspace("dev-m1", "test-user-a")
        REAL_REMOVE_PAIR(ws)
        other = self.root / "other-overlay"
        (other / "generations").mkdir(parents=True)
        (other / "generations" / "test-user-a").write_text(hashlib.sha256(b"another configuration").hexdigest())
        with patch.object(manager.Workspace, "m3_root", lambda ws: other):
            self.assertEqual(self.run_command("recycle", "test-user-a")["state"], "recycled")
        self.assertTrue((other / "generations" / "test-user-a").is_file())

    def test_the_issued_digest_is_saved_before_the_token_and_marker_are_written(self):
        ws, marker = self.served_m3_pair()
        write = manager.write_atomic

        def interrupted(path, *args, **kwargs):
            if path.name == "token":
                raise OSError(errno.EIO, "Input/output error", str(path))
            return write(path, *args, **kwargs)

        ws = manager.Registry(self.root, manager.RegistryLocks(None)).workspace("dev-m1", "test-user-a")
        issued = ws.row["authorization_digest"]
        with patch.object(manager, "write_atomic", interrupted), self.assertRaises(OSError):
            REAL_ROTATE(ws)
        recorded = self.row("test-user-a")["authorization_digest"]
        self.assertNotEqual(recorded, issued)
        self.assertRegex(recorded, "^[0-9a-f]{64}$")
        self.assertFalse(marker.exists())

    def test_failed_start_without_containers_still_retires_its_own_authorization(self):
        overlay = self.root / "overlay"
        m3 = patch.object(manager.Workspace, "m3_root", lambda ws: overlay)
        m3.start()
        self.addCleanup(m3.stop)
        marker = overlay / "generations" / "test-user-a"
        marker.parent.mkdir(parents=True)

        def create_without_containers(ws):
            # As create_pair: the token and marker are written before any container exists.
            ws.secret_dir.mkdir(parents=True)
            REAL_ROTATE(ws)
            self.assertTrue(marker.is_file())
            raise manager.Problem("Docker run failed: synthetic")

        with patch.object(manager.Workspace, "create_pair", create_without_containers), \
                patch.object(manager.Workspace, "remove_pair", REAL_REMOVE_PAIR):
            with self.assertRaisesRegex(manager.Problem, "Docker run failed"):
                self.run_command("ensure", "test-user-a")
        self.assertFalse(marker.exists())

    def test_the_workspace_service_does_not_offer_abandoning_prompts(self):
        with patch.object(service, "manager") as run:
            with self.assertRaisesRegex(ValueError, "Unknown workspace operation"):
                service.dispatch(self.root, {"operation": "abandon-pending-input", "environment": "dev-m1",
                                             "user_id": "test-user-a"})
        run.assert_not_called()

    def test_recycle_failing_before_the_authorization_is_retired_resumes_service(self):
        ws, marker = self.served_m3_pair()
        self.cleanup_failures.add("test-user-a")
        self.partial_removals["test-user-a"] = "before_retire"
        with self.assertRaisesRegex(manager.Problem, "Docker inspect failed"):
            self.run_command("recycle", "test-user-a")
        self.assertTrue(marker.is_file())
        self.assertFalse((ws.control / "draining").exists())
        self.assertIn("lease", self.run_command("begin", "test-user-a"))

    def test_leftover_draining_flag_refuses_leases_until_the_owner_resumes_service(self):
        # A flag can be left behind, for example by a manager stopped while draining.
        ws, marker = self.served_m3_pair()
        write = manager.write_atomic
        write(ws.control / "draining", b"draining\n", 0o444)
        self.assertTrue(marker.is_file())
        with self.assertRaisesRegex(manager.Problem, "removal is pending"):
            self.run_command("begin", "test-user-a")
        # The owner's next ensure reuses the healthy pair and resumes service.
        self.assertEqual(self.run_command("ensure", "test-user-a")["generation"], 1)
        self.assertFalse((ws.control / "draining").exists())
        self.assertIn("lease", self.run_command("begin", "test-user-a"))

    def test_recycle_keeps_service_when_retiring_the_authorization_fails(self):
        ws, marker = self.served_m3_pair()
        unlink = Path.unlink

        def refuse(path, *args, **kwargs):
            if path == marker:
                raise PermissionError(13, "Permission denied", str(path))
            return unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", refuse):
            with self.assertRaises(PermissionError):
                self.run_command("recycle", "test-user-a")
        self.assertTrue(marker.is_file())
        self.assertFalse((ws.control / "draining").exists())
        self.assertIn((self.row("test-user-a")["id"], "backend"), self.containers)
        self.assertIn("lease", self.run_command("begin", "test-user-a"))

    def test_recorded_failure_or_lone_companion_from_another_overlay_is_left_unchanged(self):
        ws, marker = self.served_m3_pair()
        other = self.root / "other-overlay"
        (other / "generations").mkdir(parents=True)
        other_marker = other / "generations" / "test-user-a"
        other_marker.write_text("b" * 64)
        cases = (("failed_start", False), ("unverified_failure", False), ("failed_start", True))
        for reason, lone_companion in cases:
            with self.subTest(reason=reason, lone_companion=lone_companion):
                registry = manager.Registry(self.root)
                row = registry.data["workspaces"]["dev-m1/test-user-a"]
                row.update(failed_starts=1, failed_generation=row["generation"], retry_after=time.time() - 1)
                row.pop("failure_reason", None)
                if reason == "failed_start":
                    row["failure_reason"] = "failed_start"
                registry.save()
                if lone_companion:
                    self.containers.pop((row["id"], "backend"), None)
                with patch.object(manager.Workspace, "m3_root", lambda ws: other):
                    with self.assertRaisesRegex(manager.Problem, "differs from this manager"):
                        self.run_command("ensure", "test-user-a")
                    residents, memory, volume = self.capacity(1)
                    with residents, memory, volume:
                        with self.assertRaisesRegex(manager.CapacityRefusal, "instance_count"):
                            self.run_command("ensure", "test-user-b")
                self.assertEqual((self.removal_attempts, self.created), ([], ["test-user-a"]))
                self.assertTrue(marker.is_file())
                self.assertTrue(other_marker.is_file())
                self.assertFalse((ws.control / "draining").exists())

    def test_remove_pair_checks_the_overlay_source_before_retiring_anything(self):
        ws, marker = self.served_m3_pair()
        other = self.root / "other-overlay"
        (other / "generations").mkdir(parents=True)
        other_marker = other / "generations" / "test-user-a"
        other_marker.write_text("b" * 64)
        for root in (other, None):
            with self.subTest(root=root), patch.object(manager.Workspace, "m3_root", lambda ws: root):
                ws = manager.Registry(self.root).workspace("dev-m1", "test-user-a")
                with self.assertRaisesRegex(manager.Problem, "differs from this manager"):
                    REAL_REMOVE_PAIR(ws)
        self.assertTrue(marker.is_file())
        self.assertTrue(other_marker.is_file())
        self.assertIn((self.row("test-user-a")["id"], "backend"), self.containers)

    def test_m3_mount_from_another_overlay_is_reported_and_the_pair_left_unchanged(self):
        ws, marker = self.served_m3_pair()
        other = self.root / "other-overlay"
        (other / "generations").mkdir(parents=True)
        for drop in (False, True):
            with self.subTest(pre_tracking_record=drop):
                if drop:
                    registry = manager.Registry(self.root)
                    del registry.data["workspaces"]["dev-m1/test-user-a"]["authorized_generation"]
                    registry.save()
                with patch.object(manager.Workspace, "m3_root", lambda ws: other):
                    with self.assertRaisesRegex(manager.Problem, "differs from this manager"):
                        self.run_command("ensure", "test-user-a")
                    residents, memory, volume = self.capacity(1)
                    with residents, memory, volume:
                        with self.assertRaisesRegex(manager.CapacityRefusal, "instance_count"):
                            self.run_command("ensure", "test-user-b")
                self.assertTrue(marker.is_file())
                self.assertFalse((ws.control / "draining").exists())
                self.assertEqual(self.removal_attempts, [])

    def test_single_slot_admission_reclaims_another_owners_abandoned_pair(self):
        self.admit.stop()
        registry = manager.Registry(self.root)
        registry.data["max_active"] = 1
        registry.save()
        abandoned = registry.workspace("dev-m1", "test-user-b", create=True)
        abandoned.row["failed_starts"] = 1
        registry.save()
        for role in ("backend", "fixture"):
            self.containers[(abandoned.row["id"], role)] = {"state": "running", "id": "b-" + role}

        def residents(registry):
            return {key[0] for key in self.containers}

        with patch.object(manager.Registry, "resident_ids", residents), \
                patch.object(manager, "host_available_mib", return_value=1 << 30), \
                patch.object(manager.Workspace, "volume_free_mib", lambda ws: 1 << 30):
            with manager.workspace_lock(self.root, "dev-m1", "test-user-b", kind="probe"):
                with self.assertRaisesRegex(manager.CapacityRefusal, "instance_count"):
                    self.run_command("ensure", "test-user-a")
            self.assertEqual(self.removed, [])
            self.assertEqual(self.run_command("ensure", "test-user-a")["state"], "running")
        self.assertEqual(self.removed, ["test-user-b"])

    def test_registry_writes_are_refused_while_the_lifecycle_lock_is_released(self):
        with manager.locked_registry(self.root, False, operation="ensure",
                                     workspace=("dev-m1", "test-user-a")) as registry:
            with registry.locks.lifecycle_released():
                with self.assertRaisesRegex(manager.Problem, "lifecycle lock"):
                    registry.save()
            registry.save()
        with self.assertRaisesRegex(manager.Problem, "lifecycle operations"):
            with manager.locked_registry(self.root, False, operation="set-capacity", workspace=("dev-m1", "x-y")):
                pass
        with self.assertRaisesRegex(manager.Problem, "requires the lifecycle lock"):
            manager.Registry(self.root).workspace("dev-m1", "test-user-a", create=True).ensure(unlocked_readiness=True)
        self.assertEqual(self.created, [])
        with self.assertRaisesRegex(manager.Problem, "Unsupported workspace environment"):
            manager.execute(SimpleNamespace(state_dir=self.root, command="status", environment="Dev_M1",
                                            user_id="test-user-a"))


class SupervisorWorkerTest(unittest.TestCase):
    def test_one_owner_cold_start_does_not_queue_another_owners_requests(self):
        started, release, calls = threading.Event(), threading.Event(), []

        def fake_manager(root, command, *args):
            user = args[args.index("--user-id") + 1]
            calls.append((command, user))
            if (command, user) == ("ensure", "test-user-b"):
                started.set()
                assert release.wait(5)
            return {"state": "running", "user": user}

        def request(operation, user):
            return service.dispatch(Path("/unused"), {"operation": operation, "environment": "dev-m1",
                                                       "user_id": user})

        with patch.object(service, "manager", fake_manager):
            cold = Started(request, "ensure", "test-user-b")
            self.assertTrue(started.wait(5))
            other = Started(request, "touch", "test-user-a")
            other.join(2)
            self.assertFalse(other.is_alive())
            self.assertEqual(other.result["user"], "test-user-a")
            same = Started(request, "status", "test-user-b")
            same.join(0.3)
            self.assertTrue(same.is_alive())
            release.set()
            for thread in (cold, same):
                thread.join(5)
                self.assertIsNone(thread.error)
        self.assertEqual(calls, [("ensure", "test-user-b"), ("touch", "test-user-a"), ("status", "test-user-b")])
        self.assertEqual(service._WORKSPACE_WORKERS, {})
