from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import copy
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scripts import dev9001_scope as fence


class ScopeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.overlay = self.root / ".runtime/workbench-assistant-ui-eeeeeeeeeeee-20261209T163654"
        self.front, self.api, self.worker, self.db = self.rows = [
            dict(service=name, project="nexpoly_dev", name=f"/nexpoly_dev-{name}-1",
                 directory=str(self.overlay if name == fence.FRONTEND else self.root),
                 id=str(i) * 64, network="a" * 64, networks=1, mode="nexpoly_dev_default",
                 ports=copy.deepcopy(fence.PORTS[name]), revision="b" * 40, environment="dev",
                 image="sha256:" + "3" * 64, composeImage="sha256:" + "3" * 64, tree="c" * 40,
                 status="running", health="healthy", started="2026-12-15T00:00:00.000Z",
                 restarts=0, privileged=False, config="0" * 64, mounts=[])
            for i, name in enumerate(fence.PORTS, 1)
        ]
        for service, destination, suffix in (
            (self.front, "/app/frontend/node_modules", "frontend_node_modules"),
            (self.db, "/var/lib/postgresql/data", "postgres_data"),
        ):
            name = "nexpoly_dev_nexpoly_dev_" + suffix
            service["mounts"].append(dict(Destination=destination, Type="volume", Name=name, RW=True,
                                          Source=f"/var/lib/docker/volumes/{name}/_data"))
        self.bind(self.front, "/app/frontend", self.root / "frontend")
        for service in (self.api, self.worker):
            self.bind(service, "/app/backend", self.root / "backend")
            self.bind(service, "/app/.runtime/monomer-polymerization-batch",
                      self.root / ".runtime/state/monomer-polymerization-batch")
        self.tree_entries = ""
        for name in fence.OVERLAY:
            source = self.overlay / "src" / name
            file = source if source.suffix else source / "file.tsx"
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(b"fixture")
            oid = hashlib.sha1(b"blob 7\0fixture", usedforsecurity=False).hexdigest()
            self.tree_entries += f"100644 blob {oid}\t{file.relative_to(self.overlay / 'src')}\0"
            self.bind(self.front, "/app/frontend/src/" + name, source, False)
        self.dirty = ""
        patches = (patch.object(fence, "inspect", return_value=self.rows),
                   patch.object(fence, "git", side_effect=self.git))
        for mocker in patches:
            mocker.start()
            self.addCleanup(mocker.stop)

    def bind(self, service, dest, source, writable=True):
        if not source.exists():
            source.mkdir(parents=True)
        service["mounts"].append(dict(Destination=dest, Type="bind", Source=str(source), RW=writable))

    def git(self, root, *cmd):
        self.assertEqual(root, self.root)
        if cmd[0] == "status":
            return self.dirty
        if cmd[0] == "ls-tree":
            return self.tree_entries
        self.assertEqual(cmd[0], "rev-parse")
        return "e" * 40 if cmd[1] == "--verify" else "b" * 40 + "\n" + "c" * 40

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = fence.main(["--dev-root", str(self.root), *args])
        self.assertNotIn(str(self.root), out.getvalue() + err.getvalue())
        return code, out.getvalue(), err.getvalue()

    def test_scope_and_digest_ignore_mount_order_and_exclude_database_from_targets(self):
        code, body, err = self.cli("snapshot")
        self.assertEqual((code, err), (0, ""))
        payload = json.loads(body)
        self.assertFalse(payload["verified"])
        self.assertEqual(set(payload["scope"]["targets"]), {"frontend-dev", "backend", "polymerization-batch-worker"})
        self.assertEqual(set(payload["scope"]["dependencies"]), {"lab-postgres"})
        self.front["mounts"].reverse()
        code, body, _ = self.cli("verify", "--expected-sha256", payload["scope_sha256"])
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(body)["verified"])

    def test_rejects_protected_entries_project_collisions_aliases_and_wrong_versions(self):
        for target, changes in (
            (self.api, {"name": "/nexpoly-capacity20-platform-api"}),
            (self.worker, {"id": self.api["id"]}),
            (self.api, {"project": "nexpoly_prod"}),
            (self.api, {"environment": "prod"}),
            (self.api, {"networks": 2}),
            (self.worker, {"network": "8" * 64}),
            (self.db, {"mode": "host"}),
            (self.api, {"tree": "d" * 40}),
            (self.worker, {"revision": "0" * 40}),
            (self.front, {"service": "other"}),
            (self.front, {"status": "stopped"}),
            (self.front, {"health": "starting"}),
            (self.front, {"directory": str(self.root)}),
            (self.db, {"ports": {"5432/tcp": [{"HostIp": "0.0.0.0", "HostPort": "15532"}]}}),
            (self.worker, {"ports": {"8000/tcp": [{"HostIp": "127.0.0.1", "HostPort": "9011"}]}}),
        ):
            with self.subTest(changes=changes), patch.dict(target, changes), self.assertRaises(fence.ScopeError):
                fence.snapshot(self.root)
        for port in ("9000", "9011", "19260", "19261"):
            with patch.dict(self.front["ports"]["5173/tcp"][0], HostPort=port), self.assertRaises(fence.ScopeError):
                fence.snapshot(self.root)
        self.rows.pop()
        with self.assertRaises(fence.ScopeError):
            fence.snapshot(self.root)

    def test_mismatched_mounts_and_overlay_files_are_rejected(self):
        for mount, changes in ((self.api["mounts"][0], {"Source": "/wrong"}),
                               (self.db["mounts"][0], {"Name": "prod-postgres"}),
                               (self.front["mounts"][2], {"RW": True})):
            with patch.dict(mount, changes), self.assertRaises(fence.ScopeError):
                fence.snapshot(self.root)
        self.bind(self.front, "/extra", self.root / ".runtime/foreign", False)
        with self.assertRaises(fence.ScopeError):
            fence.snapshot(self.root)
        self.front["mounts"].pop()
        (self.overlay / "src/components/file.tsx").write_bytes(b"changed")
        with self.assertRaisesRegex(fence.ScopeError, "workbench files"):
            fence.snapshot(self.root)

    def test_rejects_recreated_container_restarts_drift_and_dirty_checkout(self):
        expected = fence.digest(fence.snapshot(self.root))
        for target, changes in ((self.api, {"id": "f" * 64}), (self.db, {"restarts": 1}),
                                (self.front, {"config": "1" * 64}),
                                (self.front, {"image": "sha256:" + "9" * 64, "composeImage": "sha256:" + "9" * 64})):
            with patch.dict(target, changes):
                self.assertEqual(self.cli("verify", "--expected-sha256", expected)[:2], (1, ""))
        self.dirty = "?? sensitive.txt"
        code, _, err = self.cli("verify", "--expected-sha256", expected)
        self.assertEqual(code, 1)
        self.assertNotIn("sensitive", err)

    def test_invalid_digest_rejected_before_docker_and_no_command_detail_on_failure(self):
        self.assertEqual(self.cli("verify", "--expected-sha256", "bad")[:2], (1, ""))
        fence.inspect.assert_not_called()
        fence.inspect.side_effect = subprocess.CalledProcessError(1, ["sensitive"])
        self.assertEqual(self.cli("snapshot"), (1, "", "Cannot verify 9001 metadata\n"))

    def cpu_installation(self):
        projected = []
        for row in self.rows:
            name = row["service"]
            row["environment"] = None
            for path in fence.READ_ONLY.get(name, set()) - {"/app/.runtime/gpu-resource"}:
                self.bind(row, path, self.root / ("source-" + path.strip("/")), False)
            for path in fence.WRITABLE.get(name, set()):
                self.bind(row, path, self.root / ".runtime" / path.strip("/"))
            files = [self.root / path for path in (fence.CPU_FILES[:2] if name == fence.DB else fence.CPU_FILES)]
            if name == fence.FRONTEND:
                files = [self.overlay / "promote.compose.private.json"]
            for path in files:
                path.write_text("private fixture")
            projected.append(dict(id=row["id"], ipc="private", runtime="runc", pid_mode="", gpu_labels="",
                                  device_access=False, oom=False, restart="no" if name == fence.FRONTEND else "unless-stopped",
                                  compose=",".join(map(str, files)), flags=[*fence.CPU_FLAGS[name], None]))
        mocker = patch.object(fence, "inspect_cpu", return_value=projected)
        mocker.start()
        self.addCleanup(mocker.stop)
        return projected

    def test_cpu_is_explicit_and_rejects_old_layout_digest_and_runtime_drift(self):
        self.cpu_installation()
        self.assertEqual(self.cli("snapshot")[:2], (1, ""))
        code, body, err = self.cli("--mode", "cpu", "snapshot")
        self.assertEqual((code, err), (0, ""))
        self.assertNotIn("private fixture", body)
        self.assertNotIn("NVIDIA_VISIBLE_DEVICES", body)
        payload = json.loads(body)
        scope = payload["scope"]
        self.assertEqual((scope["schema_version"], scope["mode"]), (2, "cpu"))
        self.assertEqual(set(scope["targets"]), set(fence.TARGETS))
        self.assertEqual(set(scope["dependencies"]), {fence.DB})
        self.assertEqual(fence.verify(self.root, payload["scope_sha256"], mode="cpu"), scope)
        for old in (scope["layout_sha256"], scope["runtime_sha256"]):
            self.assertEqual(self.cli("--mode", "cpu", "verify", "--expected-sha256", old)[:2], (1, ""))
        (self.root / "docker-compose.yml").write_text("changed")
        with self.assertRaisesRegex(fence.ScopeError, "frozen scope"):
            fence.verify(self.root, payload["scope_sha256"], mode="cpu")

    def test_cpu_rejects_ambiguous_hardware_or_unexpected_environment_on_any_service(self):
        front, api, worker, db = self.cpu_installation()
        for target, key, bad in (
            (front, "gpu_labels", "x"), (db, "device_access", True), (api, "runtime", "nvidia"),
            (worker, "ipc", "host"), (api, "pid_mode", "host"), (api, "id", worker["id"]),
            (api, "compose", worker["compose"] + ",/other"), (worker, "oom", True),
            (db, "flags", ["invalid", None]), (api, "flags", api["flags"][1:]),
            (worker, "flags", ["GPU_BROKER_ENABLED=false", *worker["flags"]]),
            (api, "flags", [v if v != "NVIDIA_VISIBLE_DEVICES=none" else "invalid" for v in api["flags"]]),
        ):
            with self.subTest(key=key), patch.dict(target, {key: bad}), self.assertRaises(fence.ScopeError):
                fence.snapshot(self.root, mode="cpu")
        asset = next(m for m in self.api["mounts"] if m["Destination"] == "/app/model")
        with patch.dict(asset, Source="/dev"), self.assertRaisesRegex(fence.ScopeError, "device bind"):
            fence.snapshot(self.root, mode="cpu")
        self.bind(self.api, "/app/.runtime/gpu-resource", self.root / ".runtime/gpu-resource", False)
        with self.assertRaisesRegex(fence.ScopeError, "CPU mount"):
            fence.snapshot(self.root, mode="cpu")

    def test_cpu_rejects_dependency_change_between_reads(self):
        self.cpu_installation()
        later = copy.deepcopy(self.rows)
        later[-1]["restarts"] = 1
        fence.inspect.side_effect = [self.rows, later]
        with self.assertRaisesRegex(fence.ScopeError, "changed during inspection"):
            fence.snapshot(self.root, mode="cpu")

    def test_repair_changes_both_layout_and_scope_and_cannot_disappear_between_reads(self):
        self.cpu_installation()
        clean = fence.snapshot(self.root, mode="cpu")
        source = {key: clean[key] for key in ("revision", "tree")}
        updated = dict(source, legacy_navigation_sha256="7" * 64)
        with patch.object(fence, "live_source", return_value=updated):
            repaired = fence.snapshot(self.root, mode="cpu")
            self.assertNotEqual(clean["layout_sha256"], repaired["layout_sha256"])
            self.assertEqual(repaired["legacy_navigation_sha256"], "7" * 64)
            with self.assertRaisesRegex(fence.ScopeError, "frozen scope"):
                fence.verify(self.root, fence.digest(clean), mode="cpu")
        with patch.object(fence, "live_source", side_effect=[updated, source]):
            with self.assertRaisesRegex(fence.ScopeError, "changed during inspection"):
                fence.snapshot(self.root, mode="cpu")


class LegacyNavigationTests(unittest.TestCase):
    """Exercise real index/worktree semantics without requiring local-only rollback commits."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.git("init", "-q")
        self.paths = [self.root / "frontend" / name for name in fence.nav.NAV_FILES]
        self.extra = self.root / "tracked"
        self.extra.write_bytes(b"unrelated")
        for path in self.paths:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"base")
        self.git("add", ".")
        self.git("-c", "user.name=CI", "-c", "user.email=ci@example.invalid", "commit", "-qm", "base")
        self.rev, self.tree = self.git("rev-parse", "HEAD", "HEAD^{tree}").splitlines()
        hashes = {name: (hashlib.sha256(b"base").hexdigest(), hashlib.sha256(name.encode()).hexdigest())
                  for name in fence.nav.NAV_FILES}
        pins = patch.multiple(fence.nav, OLD_API=self.rev, OLD_TREE=self.tree, NAV_FILES=hashes)
        pins.start()
        self.addCleanup(pins.stop)
        self.clean = self.source()
        for path, name in zip(self.paths, hashes, strict=True):
            path.write_bytes(name.encode())

    def git(self, *args):
        return fence.git(self.root, *map(str, args))

    def source(self):
        return fence.live_source(self.root, "cpu", fence.nav.OLD_UI)

    def test_only_the_frozen_api_tree_overlay_and_cpu_mode_accept_the_complete_repair(self):
        self.assertEqual(self.clean, dict(revision=self.rev, tree=self.tree))
        expected = fence.digest({name: pair[1] for name, pair in fence.nav.NAV_FILES.items()})
        self.assertEqual(self.source(), dict(self.clean, legacy_navigation_sha256=expected))
        for key in ("OLD_TREE", "OLD_API"):
            with patch.object(fence.nav, key, "0" * 40), self.assertRaises(fence.ScopeError):
                self.source()
        for mode, revision in (("gpu", fence.nav.OLD_UI), ("cpu", "0" * 40)):
            with self.assertRaises(fence.ScopeError):
                fence.live_source(self.root, mode, revision)

    def test_rejects_staged_partial_extra_and_tampered_edits(self):
        p = self.paths[0]
        data = p.read_bytes()
        p.write_bytes(data + b"\n")
        with self.assertRaises(fence.ScopeError):
            self.source()
        p.write_bytes(b"base")
        with self.assertRaises(fence.ScopeError):
            self.source()
        p.write_bytes(data)
        other = self.root / "untracked"
        other.write_bytes(b"x")
        with self.assertRaises(fence.ScopeError):
            self.source()
        other.unlink()
        self.git("add", p)
        with self.assertRaises(fence.ScopeError):
            self.source()

    def test_rejects_hidden_fifth_change(self):
        self.extra.write_bytes(b"change")
        with self.assertRaises(fence.ScopeError):
            self.source()
        for option in ("skip-worktree", "assume-unchanged"):
            self.git("update-index", "--" + option, self.extra)
            with self.assertRaises(fence.ScopeError):
                self.source()
            self.git("update-index", "--no-" + option, self.extra)

    def test_hidden_navigation_repair_cannot_pass_as_clean_on_gpu_or_another_overlay(self):
        self.git("update-index", "--assume-unchanged", *self.paths)
        self.assertEqual(self.git("status", "--porcelain"), "")
        for mode, revision in (("gpu", fence.nav.OLD_UI), ("cpu", "0" * 40)):
            with self.assertRaisesRegex(fence.ScopeError, "index flags"):
                fence.live_source(self.root, mode, revision)

    def test_rejects_links_and_executable_even_with_matching_contents(self):
        p = self.paths[1]
        p.chmod(0o755)
        with self.assertRaises(fence.ScopeError):
            self.source()
        p.chmod(0o644)
        other = self.root / ".git" / "copy"
        os.link(p, other)
        with self.assertRaises(fence.ScopeError):
            self.source()
        p.unlink()
        p.symlink_to(other)
        with self.assertRaises(fence.ScopeError):
            self.source()


class InspectionCommandTests(unittest.TestCase):
    def test_fixed_local_engine_and_exact_names_only(self):
        with patch.dict(os.environ, DOCKER_CONTEXT="another", DOCKER_HOST="tcp://another", GIT_WORK_TREE="other"):
            with patch.object(subprocess, "run") as run:
                run.return_value.stdout = "{}\n"
                fence.inspect()
        command = run.call_args.args[0]
        self.assertEqual(command[:6], ("docker", "--host", "unix:///var/run/docker.sock", "container", "inspect", "--format"))
        self.assertNotIn(".Config.Env", command[6])
        self.assertEqual(command[7:], tuple("nexpoly_dev-" + key + "-1" for key in fence.PORTS))
        self.assertFalse({"DOCKER_CONTEXT", "DOCKER_HOST", "GIT_WORK_TREE"} & set(run.call_args.kwargs["env"]))

    def test_cpu_projection_uses_only_fully_selected_ids_and_no_raw_environment_dump(self):
        rows = [{"id": str(i) * 64} for i in range(1, 5)]
        with patch.object(fence, "run", return_value="") as run:
            fence.inspect_cpu(rows)
        command = run.call_args.args
        self.assertEqual(command[:6], ("docker", "--host", "unix:///var/run/docker.sock", "container", "inspect", "--format"))
        self.assertEqual(command[7:], tuple(row["id"] for row in rows))
        self.assertNotIn("json .Config.Env", command[6])
        for field in ("Devices", "DeviceRequests", "DeviceCgroupRules", "CapAdd"):
            self.assertIn(".HostConfig." + field, command[6])
