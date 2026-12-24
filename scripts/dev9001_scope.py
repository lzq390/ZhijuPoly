#!/usr/bin/env python3
"""Read-only fence for the existing 9001 stack before the first isolated cutover.

Run with --dev-root PATH snapshot, review and separately freeze scope_sha256.
Repeat with --dev-root PATH verify --expected-sha256 DIGEST before maintenance.
Only the three application IDs are targets. PostgreSQL is an observed dependency.
A successful check is point-in-time evidence, not permission to deploy.
The original GPU-labelled layout is the default. --mode cpu selects only the
observed degraded installation. Its digest cannot authorize a GPU session.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

if __package__:
    from . import dev9001_legacy_nav as nav
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import dev9001_legacy_nav as nav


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
                          env={**env, "GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1"}).stdout


def inspect():
    output = run("docker", "--host", "unix:///var/run/docker.sock", "container", "inspect", "--format", INSPECT,
                 *(f"{PROJECT}-{service}-1" for service in PORTS))
    return [json.loads(line) for line in output.splitlines()]


# This is the legacy CPU fallback, including its still-enabled operator UI.
# No selector is optional and an unexpected or duplicate value fails closed.
CPU_APPLICATION = (
    "GPU_BROKER_ENABLED=false", "GPU_BROKER_ENVIRONMENT=dev", "GPU_PRELOAD_MODE=lazy",
    "NVIDIA_VISIBLE_DEVICES=none", "MONOMER_DFT_SUBMIT_ENABLED=false", "MONOMER_MD_SUBMIT_ENABLED=false",
    "GEN_DEVICE=cpu", "GEN_MODEL_ENABLED=false", "OCSR_DEVICE=cpu", "OCSR_ENABLED=false",
    "RETRO_DEVICE=cpu", "RETRO_MODEL_ENABLED=false", "POLYTAO_DEVICE=cpu", "POLYTAO_ENABLED=false",
    "DEPLOYMENT_DRAIN_ENABLED=true", "MONOMER_POLYMERIZATION_BATCH_ENABLED=true",
    "USAGE_METERING_ENABLED=true", "USAGE_ENTITLEMENTS_ENABLED=false", "USAGE_ENTITLEMENTS_ALLOW_EXAMPLE=false",
    "WEB_CONCURRENCY=1",
)
CPU_FLAGS = {
    FRONTEND: ("VITE_DEV_GPU_SESSION_CONTROL=true",),
    API: CPU_APPLICATION + ("AUTH_COOKIE_SECURE=false", "DEV_GPU_OPERATOR_ENABLED=true"),
    BATCH: CPU_APPLICATION,
    DB: (),
}
CPU_ABSENT = ("CUDA_VISIBLE_DEVICES", "NEXPOLY_DEV9001_RUNTIME", "NEXPOLY_DB_POOL_ENABLED",
              "OPENSCIENCE_M2_ENVIRONMENT", "RF_PREDICTION_NUMERIC_PROCESSES", "RF_PREDICTION_QUEUE_CAPACITY")
CPU_FILES = ("docker-compose.yml", "docker-compose.dev.yml", "docker-compose.dev-gpu-launcher.yml",
             "docker-compose.user-isolation-dev.yml", "docker-compose.polymer-md-dev.yml",
             "docker-compose.literature-dev.yml", "docker-compose.research-dev.yml",
             "docker-compose.billing-simulation-dev.yml")


def inspect_cpu(rows):
    # Project just expected names and exact matches. Even on mismatch the
    # Docker client never prints an arbitrary environment value or label.
    expected = sorted({item for flags in CPU_FLAGS.values() for item in flags})
    names = [item.split("=", 1)[0] for item in expected] + list(CPU_ABSENT)
    template = """{
        "id":{{json .Id}}, "ipc":{{json .HostConfig.IpcMode}}, "runtime":{{json .HostConfig.Runtime}},
        "device_access":{{if or .HostConfig.Devices .HostConfig.DeviceRequests .HostConfig.DeviceCgroupRules .HostConfig.CapAdd}}true{{else}}false{{end}},
        "pid_mode":{{json .HostConfig.PidMode}}, "oom":{{json .State.OOMKilled}},
        "restart":{{json .HostConfig.RestartPolicy.Name}},
        "compose":{{json (index .Config.Labels "com.docker.compose.project.config_files")}},
        "gpu_labels":"{{range $key,$value := .Config.Labels}}{{if and (ge (len $key) 16) (eq (slice $key 0 16) "com.nexpoly.gpu.")}}x{{end}}{{end}}",
        "flags":[{{range .Config.Env}}{{if eq (index (split . "=") 0) KEYS}}
        {{if eq . VALUES}}{{json .}},{{else}}"invalid",{{end}}{{end}}{{end}}null]
    }""".replace("\n", "").replace("KEYS", " ".join(map(json.dumps, names))).replace(
        "VALUES", " ".join(map(json.dumps, expected)))
    output = run("docker", "--host", "unix:///var/run/docker.sock", "container", "inspect", "--format", template,
                 *(row["id"] for row in rows))
    return [json.loads(line) for line in output.splitlines()]


def cpu_runtime(root, overlay, rows):
    projected = inspect_cpu(rows)
    require(len(projected) == len(rows), "Incomplete CPU service inventory")
    signatures = {}
    for row, item in zip(rows, projected):
        service = row["service"]
        require(item["id"] == row["id"] and item["gpu_labels"] == "" and row["environment"] is None
                and item["ipc"] == "private" and item["runtime"] == "runc" and item["pid_mode"] == ""
                and item["oom"] is False and item["restart"] == ("no" if service == FRONTEND else "unless-stopped")
                and item["device_access"] is False,
                "Unexpected CPU container identity, runtime or device allocation")
        flags = item["flags"]
        require(isinstance(flags, list) and flags[-1:] == [None] and all(isinstance(f, str) for f in flags[:-1])
                and sorted(flags[:-1]) == sorted(CPU_FLAGS[service]),
                "Unexpected CPU runtime flags")
        readonly = READ_ONLY.get(service, set()) - {"/app/.runtime/gpu-resource"}
        destinations = {m["Destination"] for m in row["mounts"]}
        require((readonly | WRITABLE.get(service, set())) <= destinations
                and "/app/.runtime/gpu-resource" not in destinations, "Unexpected CPU mount set")
        for mount in row["mounts"]:
            if mount["Type"] == "bind":
                source = Path(mount["Source"])
                require(source != Path("/") and not source.is_relative_to("/dev") and not source.is_char_device(),
                        "Unexpected CPU device bind")
        files = [root / name for name in (CPU_FILES[:2] if service == DB else CPU_FILES)]
        if service == FRONTEND:
            files = [overlay / "promote.compose.private.json"]
        require(item["compose"] == ",".join(map(str, files)), "Unexpected CPU Compose sources")
        for path in files:
            require(path.resolve(strict=True) == path and path.is_file(), "Invalid CPU Compose source")
            key = str(path.relative_to(root))
            value = hashlib.sha256(path.read_bytes()).hexdigest()
            require(signatures.setdefault(key, value) == value, "Compose source changed during inspection")
    return digest({"projection": projected, "compose_sha256": signatures})


def git(root, *args):
    return run("git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-c", "core.filemode=true",
               "-c", "core.untrackedCache=false", "-C", str(root), *args)


def live_source(root, mode, workbench):
    """Keep the original API tree. Only one exact unstaged frontend repair is admissible."""
    revision, tree = git(root, "rev-parse", "HEAD", "HEAD^{tree}").splitlines()
    require(all(re.fullmatch("[0-9a-f]{40}", v) for v in (revision, tree)), "Invalid live source identity")
    status = git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignore-submodules=none")
    source = {"revision": revision, "tree": tree}
    if (revision, tree) != (nav.OLD_API, nav.OLD_TREE):
        require(not status, "Live checkout has changed")
        return source

    require(git(root, "rev-parse", "--show-toplevel").rstrip("\n") == str(root),
            "Unexpected legacy worktree")
    # A skip-worktree or assume-unchanged bit can make status omit a fifth change.
    tracked = git(root, "ls-files", "-v", "-z").split("\0")
    require(all(item.startswith("H ") for item in tracked[:-1]) and tracked[-1] == "",
            "Unexpected legacy index flags")
    if status:
        require(mode == "cpu" and workbench == nav.OLD_UI, "Live checkout has changed")
        expected = sorted(" M frontend/" + name for name in nav.NAV_FILES)
        require(sorted(status.split("\0")) == ["", *expected], "Unexpected legacy navigation changes")
    hashes = {}
    for name, (original, patched) in nav.NAV_FILES.items():
        path = root / "frontend" / name
        info = path.lstat()
        require(path.resolve(strict=True) == path and stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                and stat.S_IMODE(info.st_mode) in (0o600, 0o640, 0o644, 0o660, 0o664)
                and info.st_size <= 128 * 1024,
                "Unexpected legacy navigation file")
        hashes[name] = hashlib.sha256(path.read_bytes()).hexdigest()
        require(hashes[name] == (patched if status else original), "Legacy navigation content changed")
    if status:
        source["legacy_navigation_sha256"] = digest(hashes)
    return source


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


def _snapshot(root, mode):
    require(root.is_absolute() and root.resolve(strict=True) == root, "Use a canonical development checkout")
    rows = inspect()
    require([r["service"] for r in rows] == list(PORTS) and len({r["id"] for r in rows}) == len(PORTS),
            "Unexpected development service selection")
    require(all(r["directory"] == str(root) for r in rows if r["service"] != FRONTEND),
            "Unexpected Compose directory")
    overlay = Path(rows[0]["directory"])
    workbench = overlay_version(root, overlay)
    source = live_source(root, mode, workbench)
    require(rows[1]["image"] == rows[2]["image"] and rows[1]["environment"] == ("dev" if mode == "gpu" else None),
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
            require(row["revision"] == source["revision"] and row["tree"] == source["tree"],
                    "Live source differs from image")
        mounts = check_mounts(service, row["mounts"], root, overlay)
        services[service] = {"id": row["id"], "image": row["image"], "mounts_sha256": mounts,
                             "ports": row["ports"], "config": row["config"],
                             "started": row["started"], "restarts": row["restarts"]}
    layout = {"schema_version": 1, "project": PROJECT, "network_id": rows[0]["network"], **source,
              "workbench_revision": workbench,
              "targets": {key: services[key] for key in TARGETS}, "dependencies": {DB: services[DB]}}
    if mode == "cpu":
        return {**layout, "schema_version": 2, "mode": "cpu", "layout_sha256": digest(layout),
                "runtime_sha256": cpu_runtime(root, overlay, rows)}
    return layout


def snapshot(root, *, mode="gpu"):
    require(mode in ("gpu", "cpu"), "Unknown 9001 baseline mode")
    result = _snapshot(root, mode)
    if mode == "cpu":
        require(result == _snapshot(root, mode), "CPU baseline changed during inspection")
    return result


def verify(root, expected_sha256, *, mode="gpu"):
    require(isinstance(expected_sha256, str) and re.fullmatch("[a-f0-9]{64}", expected_sha256),
            "Expected a full frozen SHA-256")
    scope = snapshot(root, mode=mode)
    require(digest(scope) == expected_sha256, "Live 9001 scope differs from frozen scope")
    return scope


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--dev-root", type=Path, required=True)
    parser.add_argument("--mode", choices=("gpu", "cpu"), default="gpu")
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("snapshot")
    commands.add_parser("verify", allow_abbrev=False).add_argument("--expected-sha256", required=True)
    args = parser.parse_args(argv)
    try:
        scope = (verify(args.dev_root, args.expected_sha256, mode=args.mode) if args.action == "verify"
                 else snapshot(args.dev_root, mode=args.mode))
        sha = digest(scope)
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
