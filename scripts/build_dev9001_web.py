#!/usr/bin/env python3
"""Build or recheck three immutable portal bundles. Never install or activate a release."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from app.auth.dev9001_origins import validate_origins

if __package__:
    from . import dev9001_legacy_nav as nav
else:
    sys.path.insert(0, str(ROOT / "scripts"))
    import dev9001_legacy_nav as nav

ROLLBACK = nav.OLD_UI
NAV_PATCH = "scripts/ci/dev9001_chain/legacy-md-navigation.patch"
NAV_PATCH_SHA256 = "74268abd541bbc73de2be6c39c596c00ee166d7127d0e40fd715bc98f4dd8501"
FLAVORS = ("isolated", "closed", "rollback")
SAMPLE_SELECTION = "samples/monomer-polymerization-batch/selection.json"
# Only content-addressed Vite chunks and versioned Ketcher runtime files
# can be shared between tabs from the three variants of this release.
IMMUTABLE_ASSET = re.compile(
    r"assets/(?:[A-Za-z0-9_.-]+-[A-Za-z0-9_-]{8}\.(?:js|css)"
    r"|ketcher/[0-9a-f]{20}/[A-Za-z0-9_.-]+\.(?:js|css)(?:\.(?:br|gz))?)"
)
SOURCES = ("frontend", "polymer_md/capability_catalog.json", "polymer_md/user_configuration.json",
           "contracts/monomer_dft_api_contract_v1.json",
           "backend/tests/fixtures/monomer_dft_scientific_result_v1_legacy.json")


def build_flags(flavor: str, parent: str, agent: str, *, http_dev=False) -> dict[str, str]:
    validate_origins(parent, agent, http_dev=http_dev)
    if flavor not in FLAVORS:
        raise ValueError("Unknown 9001 release flavor")
    enabled = flavor == "isolated"
    values = {
        **({"VITE_DEV9001_HTTP": "1"} if http_dev else {}),
        "VITE_DEV9001_WORKSPACE": "isolated" if enabled else "closed",
        "VITE_DEV9001_PARENT_ORIGIN": parent,
        "VITE_AGENT_WORKSPACE_URL": "",
        "VITE_OPENSCIENCE_ROUTER_URL": agent + "/" if enabled else "",
        "VITE_STRUCTURE_EDITOR_ENGINE": "react",
        "VITE_API_BASE_URL": "/api/v1",
        # The HTTP cutover and L2 edges have no monitoring socket. The legacy
        # Vite service cannot authenticate the new HTTP session cookie.
        "VITE_SERVER_MONITORING_ENABLED": "false" if http_dev and not enabled else "true",
        "VITE_DEV_GPU_SESSION_CONTROL": "true",
        "VITE_SUBSCRIPTION_ENABLED": "true",
        "VITE_REGISTRATION_ENABLED": "true",
        "OPENSCIENCE_M6_LOCAL_FONTS": "1",
    }
    for key in ("PER_USER", "REUSE_FRAME", "LOGIN_PRELOAD_TRIAL", "WAIT_AT_LOGIN", "EARLY_ENTRY_CHECK_TRIAL"):
        values["VITE_OPENSCIENCE_" + key] = "true" if enabled else "false"
    return values


def digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def sample_metadata(directory, *, prepare=False):
    """Keep sample provenance without publishing the generator's local directory."""
    path = directory / SAMPLE_SELECTION
    if directory.is_symlink() or path.resolve() != directory.resolve() / SAMPLE_SELECTION or not path.is_file():
        raise ValueError("Missing or indirect sample selection metadata")
    data = json.loads(path.read_bytes())
    original = data.get("source_file") if isinstance(data, dict) else None
    if not isinstance(original, str) or original.replace("\\", "/").rsplit("/", 1)[-1] != "classified_monomers.csv":
        raise ValueError("Unexpected sample selection source")
    if original != "classified_monomers.csv":
        if not prepare:
            raise ValueError("Sample metadata contains a local path")
        data["source_file"] = "classified_monomers.csv"
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def files(directory):
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError("Expected a real portal bundle directory")
    result = {}
    for path in sorted(directory.rglob("*")):
        if path.is_symlink():
            raise ValueError("Release contains a symlink")
        if path.is_file():
            result[path.relative_to(directory).as_posix()] = digest(path)
        elif not path.is_dir() or not any(path.iterdir()):
            raise ValueError("Unexpected portal entry")
    if "index.html" not in result or not any(f.startswith("assets/") and f.endswith(".js") for f in result):
        raise ValueError("Missing portal assets")
    if SAMPLE_SELECTION not in result:
        raise ValueError("Missing sample selection metadata")
    sample_metadata(directory)
    return result


def asset_inventory(bundles):
    inventory = {}
    for flavor in FLAVORS:
        for name, sha in bundles[flavor]["files"].items():
            if not name.startswith("assets/"):
                continue
            if not IMMUTABLE_ASSET.fullmatch(name):
                raise ValueError(f"Unexpected unversioned portal asset: {name}")
            if inventory.setdefault(name, (flavor, sha))[1] != sha:
                raise ValueError(f"Conflicting portal asset digests: {name}")
    return inventory


def retain_tab_assets(bundle, bundles):
    # Each image contains just one variant. Old tabs must still be able to
    # import their own lazy routes after the operator switches the image.
    # Detect collisions before copying anything. Never replace an entry or metadata.
    inventory = asset_inventory(bundles)
    for flavor in FLAVORS:
        entries = bundles[flavor]["files"]
        for name, (source, sha) in inventory.items():
            if name not in entries:
                dest = bundle / flavor / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(bundle / source / name, dest)
                entries[name] = sha


def git(*args):
    # Use only this checkout's local objects, including in shallow / partial clones.
    env = {k: value for k, value in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="")
    return subprocess.check_output(["git", *args], cwd=ROOT, env=env, stderr=subprocess.DEVNULL)


def source_revision():
    try:
        git("cat-file", "-e", ROLLBACK + "^{commit}")
    except subprocess.CalledProcessError as error:
        raise ValueError(f"Missing rollback commit {ROLLBACK}. Include its history in the checkout.") from error
    return git("rev-parse", "--verify", "HEAD^{commit}").decode().strip()


def unpack(revision, directory):
    archive = directory / "source.tar"
    git("archive", "--output", str(archive), revision, "--", *SOURCES)
    subprocess.run(["tar", "-xf", str(archive), "-C", str(directory)], check=True)
    archive.unlink()
    frontend = directory / "frontend"
    if any(f.name != ".env.example" for f in frontend.glob(".env*")):
        raise ValueError("Unexpected environment file in archive")
    return frontend


def _rollback_inputs(revision):
    # The old development server transpiled without checking tests. Keep tsc
    # enabled and bring only the fixed test callers into this staging area.
    fixes = ("src/components/StructureWorkbenchPage.test.tsx",
             "src/components/structure-workbench/WorkbenchAssistantPanel.test.tsx",
             "src/hooks/useWorkbenchAssistantAdapter.test.tsx")
    changes = {name: git("show", f"{revision}:frontend/{name}") for name in fixes}

    # This pinned legacy UI has no private mode. An empty URL disables its
    # iframe but leaves the member staring at a permanent loading indicator.
    page = "src/components/AgentWorkspaceHomePage.tsx"
    source = git("show", f"{ROLLBACK}:frontend/{page}").decode()
    if source.count("正在同步") != 1 or source.count("VITE_AGENT_WORKSPACE_URL") != 1:
        raise ValueError("Unknown rollback component")
    changes[page] = source.replace("正在同步", "<h2>个人工作区暂未开放</h2>").encode()
    # The original Vite configuration predates the M2 local-font option.
    css = "src/index.css"
    first, rest = git("show", f"{ROLLBACK}:frontend/{css}").decode().split("\n", 1)
    if not first.startswith('@import url("https://fonts.googleapis.com/'):
        raise ValueError("Unknown legacy font declaration")
    changes[css] = rest.encode()
    # Only the navigation fix is portable to the pinned old portal. Taking
    # App.tsx from the candidate would also import unrelated runtime changes.
    patch = git("show", f"{revision}:{NAV_PATCH}")
    if hashlib.sha256(patch).hexdigest() != NAV_PATCH_SHA256:
        raise ValueError("Unexpected legacy navigation patch")
    sources = {}
    for name, (original, _) in nav.NAV_FILES.items():
        source = git("show", f"{ROLLBACK}:frontend/{name}")
        if hashlib.sha256(source).hexdigest() != original:
            raise ValueError(f"Unexpected legacy navigation source: {name}")
        sources[name] = source
    return changes, sources, patch


def rollback_sources(revision):
    changes, sources, patch = _rollback_inputs(revision)
    # Apply the pinned zero-context diff only to copies of the four verified
    # files. No checkout, index, live portal or other archive entry is exposed.
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for name, source in sources.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(source)
        subprocess.run(["git", "apply", "-p2", "--unidiff-zero", "--whitespace=error"],
                       input=patch, cwd=root, check=True,
                       env={"PATH": os.environ["PATH"], "GIT_CEILING_DIRECTORIES": str(root.parent),
                            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull})
        for name, (_, fixed) in nav.NAV_FILES.items():
            data = (root / name).read_bytes()
            if hashlib.sha256(data).hexdigest() != fixed:
                raise ValueError(f"Unexpected patched navigation source: {name}")
            changes[name] = data
    return changes


def patch_rollback(frontend, revision):
    changes = rollback_sources(revision)
    for name, (original, _) in nav.NAV_FILES.items():
        path = frontend / name
        if path.resolve() != frontend.resolve() / name or not path.is_file() or digest(path) != original:
            raise ValueError(f"Unexpected unpacked navigation source: {name}")
    for name, content in changes.items():
        (frontend / name).write_bytes(content)
    return {name: digest(frontend / name) for name in changes}


def verify(output, parent, agent, expected, *, http_dev=False, runtime_revision=None):
    """Read only local files and Git objects. Trust the separately supplied manifest digest."""
    validate_origins(parent, agent, http_dev=http_dev)
    if not re.fullmatch(r"[a-fA-F0-9]{64}", expected):
        raise ValueError("Expected a trusted SHA-256 digest")
    if any(p.is_symlink() for p in (output, *output.parents)) or not output.is_dir():
        raise ValueError("Expected a release directory without symlinks")
    manifest_path = output / "manifest.json"
    if ({p.name for p in output.iterdir()} != {"manifest.json", *FLAVORS}
            or manifest_path.is_symlink() or not manifest_path.is_file()):
        raise ValueError("Unexpected release contents or missing manifest")
    raw = manifest_path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected.lower():
        raise ValueError("Manifest SHA-256 mismatch")
    manifest = json.loads(raw)
    revision = source_revision()
    if runtime_revision is not None:
        if (not http_dev or not re.fullmatch("[a-f0-9]{40}", runtime_revision)
                or git("rev-parse", "--verify", "HEAD^").decode().strip() != runtime_revision
                or git("diff", "--name-only", runtime_revision, revision, "--", *SOURCES, NAV_PATCH)):
            raise ValueError("Unrelated portal source")
        revision = runtime_revision
    if (not isinstance(manifest, dict) or set(manifest) != {"candidate", "node", "parent", "agent", "bundles"}
            or manifest["candidate"] != revision or manifest["parent"] != parent or manifest["agent"] != agent
            or not isinstance(manifest["node"], str) or not manifest["node"].startswith("v22.")
            or not isinstance(manifest["bundles"], dict) or set(manifest["bundles"]) != set(FLAVORS)):
        raise ValueError("Unexpected release metadata, origins or Git HEAD")
    locks = {rev: hashlib.sha256(git("show", f"{rev}:frontend/package-lock.json")).hexdigest()
             for rev in (revision, ROLLBACK)}
    # Verification checks the same immutable inputs and pinned outputs without
    # creating a temporary directory, applying a patch or invoking the build.
    fixes, _, _ = _rollback_inputs(revision)
    changes = {name: hashlib.sha256(data).hexdigest() for name, data in fixes.items()}
    changes.update({name: fixed for name, (_, fixed) in nav.NAV_FILES.items()})
    for flavor in FLAVORS:
        rev = ROLLBACK if flavor == "rollback" else revision
        item = {"source": rev, "lock_sha256": locks[rev], "flags": build_flags(flavor, parent, agent, http_dev=http_dev),
                "rollback_changes_sha256": changes if flavor == "rollback" else None,
                "files": files(output / flavor)}
        if item != manifest["bundles"][flavor]:
            raise ValueError(f"Unexpected {flavor} bundle metadata or content")
    inventory = asset_inventory(manifest["bundles"])
    for flavor in FLAVORS:
        if inventory.keys() - manifest["bundles"][flavor]["files"].keys():
            raise ValueError(f"Missing retained tab assets in {flavor}")


def build(output, parent, agent, *, http_dev=False):
    validate_origins(parent, agent, http_dev=http_dev)
    if output.exists() or output.is_symlink() or output.resolve().is_relative_to(ROOT):
        raise ValueError("Use a new output directory outside the checkout")
    revision = source_revision()
    node = subprocess.check_output(["node", "--version"], text=True).strip()
    if not node.startswith("v22."):
        raise ValueError("Node 22 required")
    # Do not silently build something other than the reviewed checkout.
    if git("status", "--porcelain", "--", *SOURCES, "scripts/build_dev9001_web.py",
           "scripts/dev9001_legacy_nav.py", NAV_PATCH,
           "backend/app/auth/dev9001_origins.py"):
        raise ValueError("Commit the build inputs first")
    env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "TMPDIR") if k in os.environ}
    manifest = {"candidate": revision, "node": node, "parent": parent, "agent": agent, "bundles": {}}
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        bundle = Path(tmp) / "release"
        bundle.mkdir()
        for rev, flavors in ((revision, ("closed", "isolated")), (ROLLBACK, ("rollback",))):
            with tempfile.TemporaryDirectory() as work:
                frontend = unpack(rev, Path(work))
                sample_metadata(frontend / "public", prepare=True)
                change = patch_rollback(frontend, revision) if rev == ROLLBACK else None
                subprocess.run(["npm", "ci", "--offline", "--no-audit", "--no-fund"],
                               env=env, cwd=frontend, check=True)
                for flavor in flavors:
                    flags = build_flags(flavor, parent, agent, http_dev=http_dev)
                    subprocess.run(["npm", "run", "build", "--", "--mode", "m2"], cwd=frontend,
                                   env={**env, **flags}, check=True)
                    subprocess.run(["npm", "run", "test:structure-resources"], cwd=frontend, env=env, check=True)
                    dest = bundle / flavor
                    shutil.move(frontend / "dist", dest)
                    manifest["bundles"][flavor] = {
                        "source": rev, "lock_sha256": digest(frontend / "package-lock.json"),
                        "flags": flags, "rollback_changes_sha256": change, "files": files(dest)}
        retain_tab_assets(bundle, manifest["bundles"])
        # The verifier needs the installed browser library from the reviewed checkout.
        subprocess.run(["node", "scripts/verify-dev9001-web.mjs", "--root", str(bundle),
                        "--parent", parent, "--agent", agent, *(["--http-dev"] if http_dev else [])], cwd=ROOT / "frontend", check=True, env=env)
        for flavor, item in manifest["bundles"].items():
            if files(bundle / flavor) != item["files"]:
                raise ValueError("Portal content changed during verification")
        target = bundle / "manifest.json"
        target.write_text(json.dumps(manifest, sort_keys=True, indent=2) + "\n")
        print("9001 portal manifest SHA-256", digest(target))
        bundle.rename(output)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--http-dev", action="store_true")
    parser.add_argument("--parent", required=True)
    parser.add_argument("--agent", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--verify-sha256", metavar="SHA",
                        help="Recheck --output against a previously trusted manifest SHA-256 without building")
    args = parser.parse_args(argv)
    try:
        if args.verify_sha256 is None:
            build(args.output.absolute(), args.parent, args.agent, http_dev=args.http_dev)
        else:
            verify(args.output.absolute(), args.parent, args.agent, args.verify_sha256, http_dev=args.http_dev)
            print("Verified 9001 portal manifest SHA-256", args.verify_sha256.lower())
        return 0
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"9001 portal check failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
