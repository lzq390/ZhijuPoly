#!/usr/bin/env python3
"""Read-only fence for the existing 9001 stack before the first isolated cutover.

Run with --dev-root PATH snapshot, review and separately freeze scope_sha256.
Repeat with --dev-root PATH verify --expected-sha256 DIGEST before maintenance.
Only the three application IDs are targets. PostgreSQL is an observed dependency.
A successful check is point-in-time evidence, not permission to deploy.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys


PROJECT = "nexpoly_dev"
NETWORK = PROJECT + "_default"
FRONTEND, API, BATCH, DB = "frontend-dev", "backend", "polymerization-batch-worker", "lab-postgres"
TARGETS = (FRONTEND, API, BATCH)
PORTS = {
    FRONTEND: {"5173/tcp": [{"HostIp": "0.0.0.0", "HostPort": "9001"}]},
    API: {"8000/tcp": [{"HostIp": "127.0.0.1", "HostPort": "18000"}]},
    BATCH: {"8000/tcp": None},
    DB: {"5432/tcp": [{"HostIp": "127.0.0.1", "HostPort": "15532"}]},
}
OVERLAY = ("components", "styles", "hooks/useTgStructureCanvas.ts", "hooks/useWorkbenchAssistant.ts",
           "hooks/useWorkbenchAssistantAdapter.ts", "services/workbenchAssistant.ts", "structure/workspace.ts")
# Remaining binds on the legacy stack. Freeze full mount records (including their
# sources) in the digest, but never return host paths in the snapshot.
READ_ONLY = {
    FRONTEND: {"/app/contracts", "/app/polymer_md", "/app/backend/tests/fixtures", "/root/.npmrc",
               "/app/server-monitoring"},
    API: {"/app/backend/data", "/app/database", "/app/model", "/app/monomer-dft-worker",
          "/app/polymer-md-socket", "/app/polymer-md-artifacts", "/app/gpu-operator", "/app/.runtime/gpu-resource"},
}
WRITABLE = {
    FRONTEND: {"/root/.npm"},
    API: {"/app/.runtime/monomer-dft-download-spool", "/app/monomer-md-canaries", "/app/monomer-md-worker"},
}
# Never load Config.Env, the command, unrestricted labels or health logs.
INSPECT = """{
"id":{{json .Id}},"name":{{json .Name}},"image":{{json .Image}},
"status":{{json .State.Status}},"health":{{json .State.Health.Status}},
"started":{{json .State.StartedAt}},"restarts":{{.RestartCount}},
"project":{{json (index .Config.Labels "com.docker.compose.project")}},
"service":{{json (index .Config.Labels "com.docker.compose.service")}},
"directory":{{json (index .Config.Labels "com.docker.compose.project.working_dir")}},
"config":{{json (index .Config.Labels "com.docker.compose.config-hash")}},
"composeImage":{{json (index .Config.Labels "com.docker.compose.image")}},
"revision":{{json (index .Config.Labels "org.opencontainers.image.revision")}},
"tree":{{json (index .Config.Labels "com.nexpoly.source.tree")}},
"environment":{{json (index .Config.Labels "com.nexpoly.gpu.environment")}},
"privileged":{{json .HostConfig.Privileged}},"ports":{{json .NetworkSettings.Ports}},
"mode":{{json .HostConfig.NetworkMode}},"networks":{{len .NetworkSettings.Networks}},
"network":{{with index .NetworkSettings.Networks "nexpoly_dev_default"}}{{json .NetworkID}}{{else}}null{{end}},
"mounts":{{json .Mounts}}
}""".replace("\n", "")


class ScopeError(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise ScopeError(message)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def run(*command):
    # Select a local engine explicitly. Never follow a caller's remote context or Git worktree.
    env = {k: v for k, v in os.environ.items() if not k.startswith(("DOCKER_", "GIT_"))}
    return subprocess.run(command, capture_output=True, text=True, timeout=20, check=True,
                          env={**env, "GIT_NO_LAZY_FETCH": "1"}).stdout


def inspect():
    output = run("docker", "--host", "unix:///var/run/docker.sock", "container", "inspect", "--format", INSPECT,
                 *(f"{PROJECT}-{service}-1" for service in PORTS))
    return [json.loads(line) for line in output.splitlines()]


def git(root, *args):
    return run("git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", str(root), *args)


def overlay_version(root, directory):
    match = re.fullmatch(r"workbench-assistant-ui-([a-f0-9]{12})-\d{8}T\d{6}", directory.name)
    require(directory.parent == root / ".runtime" and match, "Unexpected frontend overlay")
    revision = git(root, "rev-parse", "--verify", match[1] + "^{commit}").strip()
    require(re.fullmatch("[a-f0-9]{40}", revision) and revision.startswith(match[1]), "Overlay revision mismatch")
    entries = git(root, "ls-tree", "-rz", revision + ":frontend/src", "--", *OVERLAY)
    expected = {}
    for item in entries.rstrip("\0").split("\0"):
        metadata, name = item.split("\t", 1)
        expected[name] = metadata.split()[2]
    actual = {}
    base = directory / "src"
    for name in OVERLAY:
        target = base / name
        require(target.resolve(strict=True) == target, "Unexpected overlay link")
        for path in target.rglob("*") if target.is_dir() else [target]:
            require(not path.is_symlink(), "Unexpected overlay link")
            if path.is_dir():
                continue
            require(path.is_file(), "Unexpected overlay object")
            data = path.read_bytes()
            actual[path.relative_to(base).as_posix()] = hashlib.sha1(
                f"blob {len(data)}\0".encode() + data, usedforsecurity=False).hexdigest()
    require(expected == actual, "Mounted workbench files differ from Git")
    return revision


def check_mounts(service, mounts, root, overlay):
    by_dest = {m["Destination"]: m for m in mounts}
    require(len(by_dest) == len(mounts), "Duplicate mount")
    volumes = {FRONTEND: ("/app/frontend/node_modules", "frontend_node_modules"),
               DB: ("/var/lib/postgresql/data", "postgres_data")}
    expected = {}
    if service == FRONTEND:
        expected["/app/frontend"] = (root / "frontend", True)
        expected.update({"/app/frontend/src/" + name: (overlay / "src" / name, False) for name in OVERLAY})
    elif service in (API, BATCH):
        expected["/app/backend"] = (root / "backend", True)
        expected["/app/.runtime/monomer-polymerization-batch"] = (root / ".runtime/state/monomer-polymerization-batch", True)
    for dest, (source, writable) in expected.items():
        mount = by_dest[dest]
        require(mount["Type"] == "bind" and mount["Source"] == str(source) and mount["RW"] is writable
                and source.resolve(strict=True) == source,
                f"{service} source mount mismatch")
    if service in volumes:
        dest, suffix = volumes[service]
        mount = by_dest[dest]
        require(mount["Type"] == "volume" and mount["RW"] is True
                and Path(mount["Source"]).parts[-2:] == (mount["Name"], "_data") and
                mount["Name"] == f"{PROJECT}_{PROJECT}_{suffix}", f"{service} volume mismatch")
    for dest, mount in by_dest.items():
        if dest in expected or dest == volumes.get(service, (None,))[0]:
            continue
        require(mount["Type"] == "bind" and type(mount["RW"]) is bool, "Unexpected mount")
        allowed = WRITABLE if mount["RW"] else READ_ONLY
        require(dest in allowed.get(service, ()), "Unexpected mount destination or permissions")
        source = Path(mount["Source"])
        require(source.resolve(strict=True) == source, "Unexpected bind source")
        if mount["RW"]:
            require(source.is_relative_to(root / ".runtime"),
                    "Writable mount outside development runtime")
    return digest(by_dest)


def snapshot(root):
    require(root.is_absolute() and root.resolve(strict=True) == root, "Use a canonical development checkout")
    rows = inspect()
    require([r["service"] for r in rows] == list(PORTS) and len({r["id"] for r in rows}) == len(PORTS),
            "Unexpected development service selection")
    require(all(r["directory"] == str(root) for r in rows if r["service"] != FRONTEND),
            "Unexpected Compose directory")
    overlay = Path(rows[0]["directory"])
    revision, tree = git(root, "rev-parse", "HEAD", "HEAD^{tree}").splitlines()
    require(all(re.fullmatch("[0-9a-f]{40}", v) for v in (revision, tree)), "Invalid live source identity")
    require(not git(root, "status", "--porcelain", "--untracked-files=normal"), "Live checkout has changed")
    require(rows[1]["image"] == rows[2]["image"] and rows[1]["environment"] == "dev",
            "Unexpected development application images")
    services = {}
    for row in rows:
        service = row["service"]
        require(row["project"] == PROJECT and row["name"] == f"/{PROJECT}-{service}-1", "Unexpected Compose identity")
        require(row["status"] == "running" and row["health"] == "healthy" and row["privileged"] is False
                and type(row["restarts"]) is int and re.fullmatch(r"[0-9T:.-]+Z", row["started"]),
                f"{service} is not ready")
        require(row["ports"] == PORTS[service] and row["mode"] == NETWORK and row["networks"] == 1
                and row["network"] == rows[0]["network"], f"{service} network or published port mismatch")
        require(all(re.fullmatch("[a-f0-9]{64}", row[k]) for k in ("id", "config", "network"))
                and re.fullmatch("sha256:[a-f0-9]{64}", row["image"]) and row["composeImage"] == row["image"],
                "Invalid container or image identity")
        if service in (API, BATCH):
            require(row["revision"] == revision and row["tree"] == tree, "Live source differs from image")
        mounts = check_mounts(service, row["mounts"], root, overlay)
        services[service] = {"id": row["id"], "image": row["image"], "mounts_sha256": mounts,
                             "ports": row["ports"], "config": row["config"],
                             "started": row["started"], "restarts": row["restarts"]}
    return {"schema_version": 1, "project": PROJECT, "network_id": rows[0]["network"], "revision": revision,
            "tree": tree, "workbench_revision": overlay_version(root, overlay),
            "targets": {key: services[key] for key in TARGETS}, "dependencies": {DB: services[DB]}}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--dev-root", type=Path, required=True)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("snapshot")
    commands.add_parser("verify", allow_abbrev=False).add_argument("--expected-sha256", required=True)
    args = parser.parse_args(argv)
    try:
        if args.action == "verify":
            require(re.fullmatch("[a-f0-9]{64}", args.expected_sha256), "Expected a full frozen SHA-256")
        scope = snapshot(args.dev_root)
        sha = digest(scope)
        if args.action == "verify":
            require(sha == args.expected_sha256, "Live 9001 scope differs from frozen scope")
    except ScopeError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError):
        print("Cannot verify 9001 metadata", file=sys.stderr)
        return 1
    print(json.dumps({"scope_sha256": sha, "verified": args.action == "verify", "scope": scope}, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
