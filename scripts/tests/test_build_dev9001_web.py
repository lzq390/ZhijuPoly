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

from scripts import build_dev9001_web as web


PARENT = "https://app.dev.test:9001"
AGENT = "https://agent.dev.test:9001"
HEAD = "a" * 40
CHUNK = "assets/app-Abcd1234.js"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def test_http_cutover_does_not_probe_an_unmounted_monitor():
    ip = "http://114.214.255.154:9001"
    for variant in web.FLAVORS:
        flags = web.build_flags(variant, ip, ip, http_dev=True)
        assert flags["VITE_SERVER_MONITORING_ENABLED"] == ("true" if variant == "isolated" else "false")
        assert web.build_flags(variant, PARENT, AGENT)["VITE_SERVER_MONITORING_ENABLED"] == "true"


def test_navigation_patch_is_the_reviewed_file():
    data = (web.ROOT / web.NAV_PATCH).read_bytes()
    assert sha(data) == web.NAV_PATCH_SHA256
    prefix = "+++ b/frontend/"
    paths = [line.removeprefix(prefix) for line in data.decode().splitlines() if line.startswith("+++ ")]
    assert sorted(paths) == sorted(web.nav.NAV_FILES)


class PortalReleaseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "web"
        self.root.mkdir()
        self.path = self.root / "manifest.json"
        self.manifest = {"parent": PARENT, "agent": AGENT, "node": "v22.23.2", "candidate": HEAD, "bundles": {}}
        page = "src/components/AgentWorkspaceHomePage.tsx"
        css = "src/index.css"
        self.blobs = {
            f"{web.ROLLBACK}:frontend/{page}": "VITE_AGENT_WORKSPACE_URL 正在同步".encode(),
            f"{web.ROLLBACK}:frontend/{css}": b'@import url("https://fonts.googleapis.com/css");\nbody {}',
        }
        changes = {page: sha("VITE_AGENT_WORKSPACE_URL <h2>个人工作区暂未开放</h2>".encode()),
                   css: sha(b"body {}")}
        # CI has no private rollback history. Exercise real Git patching with
        # small, independently pinned preimages and outputs for all four paths.
        self.originals = {name: f"old {name}\n".encode() for name in web.nav.NAV_FILES}
        self.fixed = {name: f"new {name}\n".encode() for name in self.originals}
        pins = {name: (sha(raw), sha(self.fixed[name])) for name, raw in self.originals.items()}
        diff = b""
        for name, raw in self.originals.items():
            self.blobs[f"{web.ROLLBACK}:frontend/{name}"] = raw
            changes[name] = sha(self.fixed[name])
            diff += f"--- a/frontend/{name}\n+++ b/frontend/{name}\n@@ -1 +1 @@\n".encode()
            diff += b"-" + raw + b"+" + self.fixed[name]
        self.blobs[f"{HEAD}:{web.NAV_PATCH}"] = diff
        self.enterContext(patch.object(web.nav, "NAV_FILES", pins))
        self.enterContext(patch.object(web, "NAV_PATCH_SHA256", sha(diff)))
        for name in ("src/components/StructureWorkbenchPage.test.tsx",
                     "src/components/structure-workbench/WorkbenchAssistantPanel.test.tsx",
                     "src/hooks/useWorkbenchAssistantAdapter.test.tsx"):
            self.blobs[f"{HEAD}:frontend/{name}"] = name.encode()
            changes[name] = sha(name.encode())
        for flavor in ("isolated", "closed", "rollback"):
            rev = web.ROLLBACK if flavor == "rollback" else HEAD
            self.blobs[f"{rev}:frontend/package-lock.json"] = rev.encode()
            content = {"index.html": flavor.encode(), CHUNK: b"shared",
                       web.SAMPLE_SELECTION: b'{"source_file":"classified_monomers.csv"}',
                       "samples/monomer-polymerization-batch/README.md": b"sample files"}
            for name, data in content.items():
                path = self.root / flavor / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
            self.manifest["bundles"][flavor] = {
                "source": rev, "lock_sha256": sha(rev.encode()), "flags": web.build_flags(flavor, PARENT, AGENT),
                "rollback_changes_sha256": changes if flavor == "rollback" else None,
                "files": {name: sha(data) for name, data in content.items()},
            }
        self.sha = self.write_manifest(self.manifest)
        git = patch.object(web, "git", side_effect=self.read_git)
        self.mock_git = git.start()
        self.addCleanup(git.stop)

    def read_git(self, *args):
        if args == ("cat-file", "-e", web.ROLLBACK + "^{commit}"):
            return b""
        if args == ("rev-parse", "--verify", "HEAD^{commit}"):
            return HEAD.encode() + b"\n"
        self.assertEqual(args[0], "show")
        return self.blobs[args[1]]

    def write_manifest(self, data):
        raw = json.dumps(data, sort_keys=True).encode() + b"\n"
        self.path.write_bytes(raw)
        return sha(raw)

    def cli(self, *options, output=None):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = web.main(["--output", str(output or self.root), "--parent", PARENT, "--agent", AGENT, *options])
        return code, out.getvalue(), err.getvalue()

    def test_public_sample_retains_provenance_without_the_local_source_directory(self):
        for variant, prefix in zip(web.FLAVORS, ("/data/build/", "C:\\data\\", "../work/"), strict=True):
            directory = self.root / variant
            path = directory / web.SAMPLE_SELECTION
            meta = {"source_file": "classified_monomers.csv", "source_sha256": "a" * 64, "counts": {"a": 10}}
            raw = json.dumps(dict(meta, source_file=prefix + meta["source_file"]))
            path.write_text(raw)
            with self.assertRaisesRegex(ValueError, "local path"):
                web.files(directory)
            self.assertEqual(path.read_text(), raw)
            web.sample_metadata(directory, prepare=True)
            self.assertEqual(json.loads(path.read_bytes()), meta)
            self.assertIn(web.SAMPLE_SELECTION, web.files(directory))

    def test_each_bundle_requires_sample_metadata_even_with_a_matching_manifest(self):
        for flavor in web.FLAVORS:
            with self.subTest(flavor=flavor):
                directory = self.root / flavor
                path = directory / web.SAMPLE_SELECTION
                original = path.read_bytes()
                path.unlink()
                try:
                    data = copy.deepcopy(self.manifest)
                    del data["bundles"][flavor]["files"][web.SAMPLE_SELECTION]
                    code, out, err = self.cli("--verify-sha256", self.write_manifest(data))
                    self.assertEqual((code, out), (1, ""))
                    self.assertIn("sample selection metadata", err)
                    with self.assertRaisesRegex(ValueError, "sample selection metadata"):
                        web.files(directory)
                finally:
                    path.write_bytes(original)

    def test_sample_processing_rejects_links_and_unexpected_inputs(self):
        path = self.root / web.SAMPLE_SELECTION
        path.parent.mkdir(parents=True)
        for bad in (None, {}, {"source_file": 5}, {"source_file": "/tmp/other.csv"}):
            path.write_text(json.dumps(bad))
            with self.assertRaises(ValueError):
                web.sample_metadata(self.root, prepare=True)
        path.unlink()
        path.symlink_to(self.path)
        with self.assertRaisesRegex(ValueError, "indirect"):
            web.sample_metadata(self.root, prepare=True)

    def test_verify_is_read_only_and_never_invokes_build_or_browser(self):
        before = {p: p.stat().st_mtime_ns for p in self.root.rglob("*")}
        with patch.object(web, "build") as build, patch.object(subprocess, "run") as run:
            code, out, err = self.cli("--verify-sha256", self.sha)
            self.assertEqual((code, err), (0, ""))
            self.assertIn(self.sha, out)
            build.assert_not_called()
            run.assert_not_called()
        self.assertEqual(before, {p: p.stat().st_mtime_ns for p in self.root.rglob("*")})

    def test_patch_rollback_matches_manifest_and_rejects_changed_archive(self):
        frontend = self.root.parent / "frontend"
        expected = self.manifest["bundles"]["rollback"]["rollback_changes_sha256"]
        for name in expected:
            path = frontend / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(self.originals.get(name, b"untouched"))
        (frontend / "src/routing.ts").write_bytes(b"drift")
        with self.assertRaisesRegex(ValueError, "unpacked navigation"):
            web.patch_rollback(frontend, HEAD)
        self.assertEqual((frontend / "src/index.css").read_bytes(), b"untouched")
        (frontend / "src/routing.ts").write_bytes(self.originals["src/routing.ts"])
        self.assertEqual(web.patch_rollback(frontend, HEAD), expected)
        for name, data in self.fixed.items():
            self.assertEqual((frontend / name).read_bytes(), data)

    def test_rejects_changed_navigation_inputs_and_manifest_even_with_matching_digest(self):
        for entry in [f"{HEAD}:{web.NAV_PATCH}", *(f"{web.ROLLBACK}:frontend/{n}" for n in self.originals)]:
            with self.subTest(entry=entry), patch.dict(self.blobs, {entry: self.blobs[entry] + b"drift"}):
                with self.assertRaisesRegex(ValueError, "legacy navigation"):
                    web.rollback_sources(HEAD)
                self.assertIn("legacy navigation", self.cli("--verify-sha256", self.sha)[2])
        for name in self.fixed:
            data = copy.deepcopy(self.manifest)
            del data["bundles"]["rollback"]["rollback_changes_sha256"][name]
            with self.subTest(missing=name):
                self.assertIn("rollback bundle", self.cli("--verify-sha256", self.write_manifest(data))[2])

    def test_navigation_output_must_match_reviewed_bytes(self):
        name = "src/App.tsx"
        with patch.dict(web.nav.NAV_FILES, {name: (sha(self.originals[name]), sha(b"unexpected"))}):
            with self.assertRaisesRegex(ValueError, "patched navigation"):
                web.rollback_sources(HEAD)

    def test_build_refuses_dirty_navigation_inputs_before_unpacking(self):
        def git(*args):
            if args[0] == "status":
                self.assertIn("scripts/dev9001_legacy_nav.py", args)
                self.assertIn(web.NAV_PATCH, args)
                return b" M scripts/dev9001_legacy_nav.py\n"
            return self.read_git(*args)

        self.mock_git.side_effect = git
        with patch.object(subprocess, "check_output", return_value="v22.23.2\n"), patch.object(web, "unpack") as unpack:
            with self.assertRaisesRegex(ValueError, "Commit the build inputs"):
                web.build(self.root.parent / "new", PARENT, AGENT)
            unpack.assert_not_called()

    def test_requires_separate_digest_before_reading_git_or_parsing_manifest(self):
        for bad in ("", "X" * 64, "a" * 63, "0" * 64):
            with self.subTest(bad=bad):
                self.assertEqual(self.cli("--verify-sha256", bad)[:2], (1, ""))
        self.path.write_bytes(self.path.read_bytes() + b" ")
        self.assertIn("SHA-256 mismatch", self.cli("--verify-sha256", self.sha)[2])
        self.mock_git.assert_not_called()

    def test_rejects_mismatched_provenance_even_with_matching_digest(self):
        for keys, value in (
            (("candidate",), "b" * 40),
            (("parent",), "https://other.dev.test:9001"),
            (("agent",), "https://other.dev.test:9001"),
            (("bundles", "isolated", "source"), web.ROLLBACK),
            (("bundles", "rollback", "source"), HEAD),
            (("bundles", "closed", "lock_sha256"), sha(web.ROLLBACK.encode())),
            (("bundles", "rollback", "lock_sha256"), sha(HEAD.encode())),
            (("bundles", "rollback", "rollback_changes_sha256"), {}),
            (("bundles", "closed", "flags", "VITE_OPENSCIENCE_PER_USER"), "true"),
            (("bundles", "isolated", "flags", "VITE_OPENSCIENCE_ROUTER_URL"), ""),
            (("bundles", "rollback", "flags", "VITE_AGENT_WORKSPACE_URL"), AGENT),
            (("bundles", "closed", "files", "../index.html"), sha(b"portal")),
            (("bundles", "extra"), {}),
        ):
            data = copy.deepcopy(self.manifest)
            dest = data
            for key in keys[:-1]:
                dest = dest[key]
            dest[keys[-1]] = value
            with self.subTest(keys=keys):
                self.assertEqual(self.cli("--verify-sha256", self.write_manifest(data))[:2], (1, ""))

    def test_rejects_missing_added_and_changed_files_in_each_bundle(self):
        for flavor in self.manifest["bundles"]:
            asset = self.root / flavor / CHUNK
            original = asset.read_bytes()
            with self.subTest(flavor=flavor):
                asset.write_bytes(b"changed")
                self.assertEqual(self.cli("--verify-sha256", self.sha)[0], 1)
                asset.unlink()
                self.assertEqual(self.cli("--verify-sha256", self.sha)[0], 1)
                asset.write_bytes(original)
                extra = asset.with_suffix(".bak")
                extra.touch()
                self.assertEqual(self.cli("--verify-sha256", self.sha)[0], 1)
                extra.unlink()
        (self.root / ".extra").touch()
        self.assertEqual(self.cli("--verify-sha256", self.sha)[0], 1)

    def test_each_single_image_keeps_its_own_entry_and_all_lazy_chunks(self):
        bundles = self.manifest["bundles"]
        chunks = {"isolated": "assets/StructureWorkbenchPage-aB3cD4_e.js",
                  "closed": "assets/App-12345678.css",
                  "rollback": "assets/ketcher/0123456789abcdef0123/indigo-worker-12.js.gz"}
        for flavor, name in chunks.items():
            asset = self.root / flavor / name
            asset.parent.mkdir(parents=True, exist_ok=True)
            asset.write_bytes(flavor.encode())
            bundles[flavor]["files"][name] = sha(flavor.encode())
        web.retain_tab_assets(self.root, bundles)
        for flavor in bundles:
            self.assertEqual((self.root / flavor / "index.html").read_text(), flavor)
            for source, name in chunks.items():
                self.assertEqual((self.root / flavor / name).read_text(), source)
        self.assertEqual(self.cli("--verify-sha256", self.write_manifest(self.manifest))[0], 0)
        # Even a manifest regenerated after dropping a chunk fails the cross-image check.
        (self.root / "closed" / chunks["isolated"]).unlink()
        del bundles["closed"]["files"][chunks["isolated"]]
        self.assertIn("Missing retained", self.cli("--verify-sha256", self.write_manifest(self.manifest))[2])

    def test_rejects_digest_conflicts_and_unversioned_assets_before_copying(self):
        bundles = self.manifest["bundles"]
        (self.root / "closed" / CHUNK).write_bytes(b"conflict")
        bundles["closed"]["files"][CHUNK] = sha(b"conflict")
        with patch.object(web.shutil, "copy2") as copy_file, self.assertRaisesRegex(ValueError, "Conflicting"):
            web.retain_tab_assets(self.root, bundles)
        copy_file.assert_not_called()
        self.assertIn("Conflicting", self.cli("--verify-sha256", self.write_manifest(self.manifest))[2])
        for name in ("assets/app.js", "assets/other/app-00000000.js", "assets/ketcher/dev/main.js",
                     "assets/../index-00000000.js", "assets/data-00000000.json"):
            with self.subTest(name=name), patch.dict(bundles["isolated"]["files"], {name: sha(b"extra")}):
                with self.assertRaisesRegex(ValueError, "unversioned"):
                    web.retain_tab_assets(self.root, bundles)

    def test_rejects_symlinks_even_when_target_bytes_match_and_rejects_special_files(self):
        for path in (self.path, self.root / "isolated", self.root / "closed/assets",
                     self.root / "rollback" / web.SAMPLE_SELECTION,
                     self.root / "rollback/index.html", self.root):
            with self.subTest(path=path):
                original = self.root.parent / "original"
                path.rename(original)
                path.symlink_to(original)
                self.assertEqual(self.cli("--verify-sha256", self.sha)[0], 1)
                path.unlink()
                original.rename(path)
        os.mkfifo(self.root / "closed/pipe")
        self.assertEqual(self.cli("--verify-sha256", self.sha)[0], 1)

    def test_missing_rollback_commit_stops_before_node_or_output_creation(self):
        self.mock_git.side_effect = subprocess.CalledProcessError(1, ["git", "cat-file"])
        output = self.root.parent / "new"
        with patch.object(subprocess, "check_output") as node:
            code, out, err = self.cli(output=output)
            node.assert_not_called()
        self.assertEqual((code, out), (1, ""))
        self.assertIn("Missing rollback commit " + web.ROLLBACK, err)
        self.assertFalse(output.exists())


if __name__ == "__main__":
    unittest.main()
