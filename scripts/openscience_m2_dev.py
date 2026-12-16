"""Run a private OpenScience browser candidate on loopback. Stopping it retains its data."""

import argparse
from contextlib import ExitStack
import fcntl
import hashlib
import runpy
import re
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from openscience_per_user_dev import (
    CANDIDATE_ROLES, KNOWN_STATES, DIRECT_BACKEND, MOUNT, NFS_BACKEND, TEN_CAPACITY, TWENTY_CAPACITY, candidate_roster, check_ten_host_headroom,
    check_twenty_host_headroom, local_engine, locked_registry,
    pilot_module, validate_quota_binding, write_atomic,
)
from openscience_per_user_service import ensure_timeout_seconds
from openscience_mcp_dev import read_private_path
from openscience_m4_deepseek_egress import MODEL_ID as DEEPSEEK_ID, ORIGIN as DEEPSEEK_ORIGIN


ROOT = Path(__file__).resolve().parents[1]
OPS = ROOT / "ops/openscience-per-user-dev"
DEFAULT = Path.home() / ".local/state"
REGISTRY = DEFAULT / "nexpoly-openscience-m1-dev"
sys.path.insert(0, str(ROOT / "backend"))
from app.auth.openscience_candidate import PROFILES, candidate_database, candidate_members, candidate_profile
from app.auth.openscience_m4_instruct_release import INSTRUCT_MANIFEST_SHA256, INSTRUCT_MODEL

SECOND_ROOT = DEFAULT / "nexpoly-m6-ac22"
DEPLOY_ROOT = DEFAULT / "nexpoly-m6-deploy-01"
API_IMAGE = "sha256:886fc49f0ad7a4a4922e9f820886a9b0f7e76829f6dfbc84a41b02fbd9a68961"
PG_IMAGE = "sha256:eb4759788a2182f08257135e61a34f2cfc3c2914079f3465d64ee62350f4d081"
UI_IMAGE = "sha256:fea8a3c294bb324a98041f8f8354448e6ca5c6502dedc565c4b884994c567bb0"
M3_MODEL_SHA = "f8a207538832b1d1ecdf80cc380194dcf8f92d13d2381042022170c217559df2"
MANAGER = ROOT / "scripts/openscience_per_user_dev.py"


def run(*args, **kw):
    return subprocess.check_output(args, text=True, **kw).strip()


def file(path, content, mode=0o600):
    path.write_text(content)
    path.chmod(mode)


def install_login_preparation(web):
    # This release loads the theme script synchronously before the workspace bundle.
    # Extend only the complete station's private UI copy and keep the pinned upstream bytes.
    theme = web / "openscience-theme-preload.js"
    marker = b"\n// NexPoly isolated login preparation\n"
    original = theme.read_bytes().split(marker, 1)[0]
    if hashlib.sha256(original).hexdigest() != "72fdb9ad513c9411991c08261cb2b461d8b76f045946f83f335ab7610194582c":
        raise ValueError("Unrecognized OpenScience UI release for login preparation")
    script = original + marker + (OPS / "login-ready.js").read_bytes()
    if theme.read_bytes() != script:
        write_atomic(theme, script, 0o644)


def secret(path, *, pg=False):
    if not path.exists():
        file(path, secrets.token_urlsafe(40) + "\n", 0o444 if pg else 0o600)
    return path.read_text().strip()


def mount(src, dst, writable=False):
    return ["--mount", f"type=bind,src={src},dst={dst}" + ("" if writable else ",readonly")]


def wait(check, subject, timeout=45):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            if check():
                return
        except (OSError, subprocess.CalledProcessError):
            pass
        time.sleep(0.25)
    raise RuntimeError(f"{subject} did not become ready")


def launch(stack, directory, name, args, **kw):
    log = stack.enter_context((directory / (name + ".log")).open("w"))
    p = subprocess.Popen(args, stdout=log, stderr=subprocess.STDOUT, **kw)

    def stop():
        if p.poll() is None:
            p.terminate()
            try:
                p.wait(18)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()

    stack.callback(stop)
    return p


def container(stack, *args):
    cid = run("docker", "run", "-d", "--pull=never", "--network", "none", *args)

    def stop():
        subprocess.run(["docker", "stop", "-t", "8", cid], check=False, stdout=subprocess.DEVNULL)
        subprocess.run(["docker", "rm", cid], check=False, stdout=subprocess.DEVNULL)

    stack.callback(stop)
    return cid


ADAPTER_IMAGES = {
    "polytao": "sha256:72eca12668d3ee9d03969d2711c750067431c26c31f95811eb9ec5c3ec7d862d",
    "retrosynthesis": "sha256:afc71c6ba92bb8595d177f04c33fb01dcf26ad9d40f9f6c19dc67c536e0fa5ed",
}


def workspace_overlay(args, state, transport):
    # A busy workspace may survive a development stack shutdown. Keep the exact
    # bind sources addressable on the next run, independently of other services.
    cache = state / "workspace-overlays"
    cache.mkdir(mode=0o700, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache) as tmp:
        code = Path(tmp) / "code"
        model_options = {"model_id": DEEPSEEK_ID} if getattr(args, "m4_deepseek_config", None) else {}
        if getattr(args, "m4_local_instruct_gpu", None):
            model_options["model_id"] = INSTRUCT_MODEL
        if getattr(args, "m4_local_cpus", None) or getattr(args, "m4_deepseek_capacity_dir", None):
            model_options["queued_model"] = True
            if getattr(args, "m4_public_prefix", False):
                model_options["cache_public"] = True
        if getattr(args, "capacity_twenty", False) and os.environ.get("OPENSCIENCE_M6_FRESH_SESSION_LIST") == "1":
            model_options["fresh_session_list"] = True
        runpy.run_path(str(ROOT / "ops/openscience-m3-dev/workspace.py"))["prepare"](
            code, args.registry, args.m3_adapters, args.m4, args.verify_retries,
            **model_options,
        )
        signature = hashlib.sha256(json.dumps([args.m3_gateway_image, args.m3_adapters, args.m4]).encode())
        sources = {path.name: hashlib.sha256(path.read_bytes()).digest() for path in sorted(code.iterdir())}
        for name, digest in sources.items():
            signature.update(name.encode() + b"\0" + digest)
        overlay = cache / signature.hexdigest()
        overlay.mkdir(mode=0o700, exist_ok=True)
        target = overlay / "code"
        if not target.exists():
            code.rename(target)
        elif {p.name: hashlib.sha256(p.read_bytes()).digest() for p in target.iterdir()} != sources:
            raise RuntimeError("Retained workspace code differs from the reviewed development template")
    # Host AF_UNIX paths are length-limited. Docker mounts the persistent real paths.
    (transport / "m3").symlink_to(overlay, target_is_directory=True)
    return overlay


def start_deepseek_egress(stack, logs, transport, source):
    config = json.loads(read_private_path(source))
    provider = config.get("provider", {}).get("deepseek-api", {})
    options = provider.get("options", {})
    key = options.get("apiKey")
    if (options.get("baseURL") != DEEPSEEK_ORIGIN or DEEPSEEK_ID not in provider.get("models", {})
            or provider.get("npm") not in {"@ai-sdk/openai", "@ai-sdk/openai-compatible"}
            or not isinstance(key, str) or not re.fullmatch(r"[!-~]{1,1024}", key)
            or any(c in key for c in "{}")):
        raise ValueError("Expected the approved DeepSeek development provider")
    key_file = transport / "deepseek-key"
    file(key_file, key)
    egress = transport / "deepseek-egress"
    egress.mkdir(mode=0o700)
    endpoint = egress / "upstream.sock"
    process = launch(stack, logs, "deepseek-egress", [
        sys.executable, str(ROOT / "scripts/openscience_m4_deepseek_egress.py"), str(endpoint),
    ])
    wait(lambda: process.poll() is None and endpoint.is_socket(), "private DeepSeek egress socket", 5)
    return [*mount(egress, "/m4egress"), *mount(key_file, "/m4-upstream-key"),
            "-e", "M4_DEEPSEEK_KEY_FILE=/m4-upstream-key"]


def attachment_matches(row, overlay):
    if row["state"] == "recycled":
        return True
    def mounts(container_id):
        inspected = json.loads(run("docker", "container", "inspect", "--format", "{{json .Mounts}}", container_id))
        return {item["Destination"]: item for item in inspected}

    if row.get("fixture_id"):
        model = mounts(row["fixture_id"]).get("/m3-model.py")
        if (model or {}).get("Source") != (str(overlay / "code/model.py") if overlay else None):
            return False
    if not row["container_id"]:
        return row["state"] == "fixture_only" and bool(row["fixture_id"])
    attached = mounts(row["container_id"])
    if row.get("environment") == "deploy-m6":
        volume = attached.get(MOUNT, {})
        bind_source = row.get("direct_source") or row.get("nfs_client_source")
        if bind_source:
            if (volume.get("Type"), volume.get("Source"), volume.get("Propagation"), volume.get("RW")) != (
                    "bind", bind_source, "rprivate", True):
                return False
        elif volume.get("Type") != "volume" or volume.get("Name") != row["volume"]:
            return False
    sources = {dest: item["Source"] for dest, item in attached.items()}
    if overlay is None:
        return "/m3-code" not in sources and "/m3-peer" not in sources
    return (sources.get("/m3-code") == str(overlay / "code")
            and sources.get("/m3-peer") == str(overlay / row["workspace"]))


def shutdown_targets(retained, scoped):
    """Owners recycled at shutdown: every owner of a scoped stack, otherwise owners with
    no backend at startup, including one left with only a residual companion."""
    return {user: row["volume"] for user, row in retained.items()
            if scoped or row["state"] in ("recycled", "fixture_only")}


def recycle_workspaces(targets, attempt, grace_seconds=20):
    pending = dict(targets)
    deadline = time.monotonic() + grace_seconds
    reasons = {}
    while pending:
        for user, volume in list(pending.items()):
            try:
                row = attempt(user)
                if row["volume"] != volume:
                    reasons[user] = "volume mismatch"
                    continue
                # State describes the backend; a reason can still defer removal of its companion.
                if row["state"] == "recycled" and not row.get("reason"):
                    del pending[user]
                    continue
                reasons[user] = row.get("reason", row["state"])
            except (OSError, subprocess.SubprocessError, ValueError, KeyError) as error:
                reasons[user] = str(error)
        if not pending:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            detail = ", ".join(f"{u}: {reasons[u]}" for u in pending)
            raise RuntimeError("Workspace shutdown incomplete. Private volumes and workspace mounts retained; "
                               f"restart this development stack with the same configuration ({detail}).")
        time.sleep(min(1, remaining))


def start_adapters(stack, state, transport, api_socket, cred, deploy, verify, *, member_snapshot=None, capacity_flag=None):
    endpoints, evidence = {}, {}
    for name, image in ADAPTER_IMAGES.items():
        ipc = transport / ("m3-" + name)
        ipc.mkdir(mode=0o700)
        journal = state / "m3-adapters" / name
        journal.mkdir(mode=0o700, parents=True, exist_ok=True)
        ingress = cred / ("m3-" + name + "-ingress")
        secret(ingress)
        verification = []
        if verify:
            evidence[name] = str(ipc / "retry.json")
            verification = [
                "-e",
                "M3_ADAPTER_VERIFY_DROP_RECEIPT=1",
                "-e",
                "M3_ADAPTER_VERIFY_EVIDENCE=/ipc/retry.json",
                "-e",
                "M3_ADAPTER_SUBMITS_PER_MINUTE=1",
            ]
        cid = container(
            stack,
            "--label",
            "org.nexpoly.m2.deployment=" + deploy,
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--tmpfs",
            "/tmp:rw,nosuid,size=32m",
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "--memory",
            "384m",
            "--cpus",
            "1",
            *mount(ipc, "/ipc", True),
            *mount(journal, "/journal", True),
            *mount(api_socket, "/authority"),
            *mount(ROOT / "backend", "/app/backend"),
            *mount(ROOT / "task_usage", "/app/task_usage"),
            *mount(ingress, "/ingress"),
            *mount(cred / ("m3-" + name + "-service"), "/service"),
            "-e",
            "M3_ADAPTER=" + name,
            "-e",
            "M3_ADAPTER_INGRESS_FILE=/ingress",
            "-e",
            "M3_ADAPTER_AUTHORITY_FILE=/service",
            "-e",
            "M3_AUTHORITY_SOCKET=/authority/auth.sock",
            "-e",
            "M3_ADAPTER_STATE_DIR=/journal",
            "-e",
            "PYTHONPATH=/app/backend:/app",
            "-e",
            "PYTHONDONTWRITEBYTECODE=1",
            *(["-e", f"OPENSCIENCE_M6_{capacity_flag.upper()}=1"] if capacity_flag else []),
            *([*mount(member_snapshot, "/candidate-members.json"),
               "-e", "OPENSCIENCE_M2_ENVIRONMENT=deploy-m6",
               "-e", "OPENSCIENCE_CANDIDATE_MEMBERS_FILE=/candidate-members.json"]
              if member_snapshot else []),
            *verification,
            "--entrypoint",
            "python",
            image,
            "-m",
            "uvicorn",
            "app.auth.openscience_m3_adapters:create_app",
            "--factory",
            "--uds",
            "/ipc/adapter.sock",
            "--no-access-log",
            "--no-proxy-headers",
        )

        def ready():
            if run("docker", "inspect", "--format", "{{.State.Running}}", cid) != "true":
                raise RuntimeError(f"Private {name} adapter exited during startup")
            return (ipc / "adapter.sock").is_socket()

        wait(ready, name + " scoped adapter")
        endpoints[name] = {"socket": str(ipc / "adapter.sock"), "ingress_file": str(ingress)}
    return endpoints, evidence


def require_quota_workspaces(rows, environment="dev-m1", users=("test-user-a", "test-user-b")):
    expected = {(environment, user) for user in users}
    if len(expected) < 2 or len(rows) != len(expected) or {(r.get("environment"), r.get("user_id")) for r in rows} != expected:
        raise RuntimeError("Expected the selected candidate's registered quota workspaces")
    backend = rows[0].get("storage_backend")
    if backend != NFS_BACKEND and not (backend == DIRECT_BACKEND and environment == "deploy-m6" and len(rows) == 21):
        raise RuntimeError("Expected the selected candidate's enforced storage provider")
    for row in rows:
        # list/status reads the owner, actual filesystem and enforced kernel
        # policy. A requested tier or an unverified Docker volume label cannot
        # enable mutation controls on a standard development workspace.
        policy = row.get("quota")
        if (row.get("storage_backend") != backend or not isinstance(policy, dict)
                or type(row.get("uid")) is not int or policy.get("uid") != row["uid"]
                or policy.get("accounting") is not True or policy.get("enforced") is not True
                or policy.get("hard_bytes") != 2_000_000_000):
            raise RuntimeError("All quota workspaces need a verified owner and enforced 2,000,000,000-byte limit")


def deployment_workspaces(root, deployment, members, *, attest_storage):
    """Inspect both registered Docker pairs without requiring both volumes to be online on resume."""
    with locked_registry(root, False, operation="list") as registry:
        registry.check_format()
        if registry.data["deployment"] != deployment or registry.data["format"] not in (4, 5, 7):
            raise ValueError("Expected this candidate's claimed quota registry")
        candidate_roster(registry.data.get("candidate_owners"), {"environment": "deploy-m6", "members": members})
        found = set()
        rows = []
        for ws in registry.bindings():
            validate_quota_binding(ws.quota_binding, local=False)
            if ws.nfs:
                slot = ws.nfs["slot"]
                run_id = ws.nfs["run_id"]
                if (not re.fullmatch(r"[0-9a-f]{12}", run_id)
                        or ws.volume != f"nexpoly-m5-{run_id}-{slot}"
                        or ws.quota_binding["mount"] != f"{pilot_module('quota_nfs').GUEST_ROOT}/{slot}"):
                    raise ValueError("Deployment workspace differs from its registered NFS slot")
            if attest_storage:
                row = ws.state()
            else:
                backend = ws.resource("backend")
                row = dict(environment=ws.env, user_id=ws.user, workspace=ws.row["id"], volume=ws.volume,
                           state=backend["state"] if backend else "recycled", container_id=backend["id"] if backend else None)
            if ws.direct:
                row["direct_source"] = ws.direct["source"]
                if not attest_storage and backend:
                    ws.quota_status()
                    ws.verify_live_quota_mount(backend)
            if ws.nfs and ws.nfs.get("per_account"):
                row["nfs_client_source"] = str(pilot_module("quota_nfs").namespace_mount(ws.nfs, ws.quota_binding)[0])
                if not attest_storage and backend:
                    ws.verify_live_quota_mount(backend)
            fixture = ws.resource("fixture")
            if row["container_id"]:
                if row["state"] not in KNOWN_STATES:
                    raise RuntimeError("Deployment backend is in an unknown state")
                found.add((ws.row["id"], "backend"))
            if fixture:
                if fixture["state"] not in KNOWN_STATES:
                    raise RuntimeError("Deployment fixture is in an unknown state")
                found.add((ws.row["id"], "fixture"))
                if not row["container_id"]:
                    row["state"] = "fixture_only"
            row["fixture_id"] = fixture["id"] if fixture else None
            rows.append(row)
        if registry.resident_roles() != found:
            raise RuntimeError("Deployment has a resident container outside the registered pairs")
        if attest_storage:
            require_quota_workspaces(rows, "deploy-m6", [m["workspace_user_id"] for m in members])
        return rows


def platform_server_tls(state, hosts):
    """Issue a server leaf so desktop browsers can trust the local station CA."""
    ca, ca_key = state / "tls.crt", state / "tls.key"
    chain, key = state / "portal-chain.pem", state / "portal-server.key"
    quiet = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    if chain.exists() and key.exists():
        valid_chain = all(subprocess.run(args, **quiet).returncode == 0 for args in [
            ["openssl", "x509", "-in", chain, "-noout", "-checkend", "86400"],
            *(["openssl", "verify", "-CAfile", ca, "-verify_hostname", host, "-purpose", "sslserver", chain] for host in hosts),
        ])
        if valid_chain:
            public = subprocess.run(["openssl", "pkey", "-in", key, "-pubout"], capture_output=True)
            expected = subprocess.check_output(["openssl", "x509", "-in", chain, "-noout", "-pubkey"])
            if public.returncode == 0 and public.stdout == expected:
                return chain, key
    with tempfile.TemporaryDirectory(dir=state) as temporary:
        work = Path(temporary)
        leaf = work / "leaf.pem"
        (work / "extensions").write_text("basicConstraints=critical,CA:FALSE\n"
            "keyUsage=critical,digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n"
            "subjectAltName=" + ",".join("DNS:" + host for host in hosts) + "\n")
        subprocess.run(["openssl", "req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=" + hosts[0],
                        "-keyout", work / "key", "-out", work / "request"], check=True, **quiet)
        subprocess.run(["openssl", "x509", "-req", "-in", work / "request", "-CA", ca, "-CAkey", ca_key,
                        "-set_serial", str(secrets.randbits(127) + 1), "-days", "29", "-sha256",
                        "-extfile", work / "extensions", "-out", leaf], check=True, **quiet)
        for host in hosts:
            subprocess.run(["openssl", "verify", "-CAfile", ca, "-purpose", "sslserver", "-verify_hostname", host, leaf],
                           check=True, **quiet)
        write_atomic(key, (work / "key").read_bytes(), 0o600)
        write_atomic(chain, leaf.read_bytes() + ca.read_bytes(), 0o600)
    return chain, key


def local_model_placement(cpu_list):
    """Use one logical sibling per physical core in a single host NUMA domain."""
    if not re.fullmatch(r"[0-9]+(?:,[0-9]+)*", cpu_list):
        raise ValueError("Provide a comma-separated list of physical CPU IDs for local inference")
    cpus = [int(part) for part in cpu_list.split(",")]
    if not 1 <= len(cpus) <= 32 or not set(cpus) <= os.sched_getaffinity(0):
        raise ValueError("Local model CPU set exceeds the permitted host cores")
    nodes, cores = set(), set()
    for cpu in cpus:
        root = Path(f"/sys/devices/system/cpu/cpu{cpu}")
        (node,) = root.glob("node[0-9]*")
        nodes.add(int(node.name[4:]))
        cores.add(((root / "topology/physical_package_id").read_text().strip(),
                   (root / "topology/core_id").read_text().strip()))
    if len(nodes) != 1 or len(cores) != len(cpus):
        raise ValueError("Local inference needs distinct physical cores within one NUMA node")
    return {"cpus": ",".join(map(str, cpus)), "threads": len(cpus), "numa": nodes.pop()}


def capacity_trial_pg_connections(environment, capacity_twenty, platform):
    if os.environ.get("OPENSCIENCE_M6_PG_CAPACITY_TRIAL") != "1":
        return None
    if environment != "deploy-m6" or not capacity_twenty or not platform:
        raise ValueError("The PostgreSQL capacity trial requires the complete twenty-workspace deploy-m6 platform")
    return 160


def capacity_rf_slots(environment, capacity_twenty, gateway):
    """One startup value for the isolated assistant FIFO and its native RF pool."""
    raw = os.environ.get("OPENSCIENCE_M6_RF_SLOTS")
    if raw is None:
        return None
    if environment != "deploy-m6" or not capacity_twenty or not gateway:
        raise ValueError("RF slots require the twenty-workspace deploy-m6 native gateway")
    if not re.fullmatch(r"[2-8]", raw):
        raise ValueError("OPENSCIENCE_M6_RF_SLOTS must be an integer from 2 to 8")
    return int(raw)


def instruct_gpu_options(gpu, placement, weights):
    if not placement or not re.fullmatch(r"GPU-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", gpu):
        raise ValueError("The Instruct worker requires the dedicated local queue and one full NVIDIA GPU UUID")
    if hashlib.sha256((weights / "asset_manifest.json").read_bytes()).hexdigest() != INSTRUCT_MANIFEST_SHA256:
        raise ValueError("The Instruct worker requires its pinned local release")
    return ["--gpus", f"device={gpu}", "-e", f"NVIDIA_VISIBLE_DEVICES={gpu}", "-e", "NVIDIA_DRIVER_CAPABILITIES=compute,utility",
            "-e", "CUDA_VISIBLE_DEVICES=0", "-e", f"M4_LOCAL_MODEL={INSTRUCT_MODEL}"]


def deepseek_capacity(args):
    directory = getattr(args, "m4_deepseek_capacity_dir", None)
    budget = getattr(args, "m4_deepseek_daily_budget", None)
    if directory is None:
        if budget is not None:
            raise ValueError("A dedicated model budget requires the DeepSeek capacity trial")
        return None
    if (args.environment != "deploy-m6" or not args.capacity_twenty or not args.platform_dir
            or not args.m4 or not args.m4_deepseek_config or args.verify_retries):
        raise ValueError("The DeepSeek capacity trial requires the complete twenty-workspace station")
    if (not directory.is_absolute() or directory.resolve(strict=True) != directory
            or not re.fullmatch(r"[A-Za-z0-9_./-]+", str(directory))
            or not directory.is_dir() or directory.stat().st_uid != os.getuid()
            or stat.S_IMODE(directory.stat().st_mode) != 0o700):
        raise ValueError("Expected an owner-only 0700 DeepSeek capacity directory")
    path = directory / "streams"
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_size > 3 or not re.fullmatch(rb"(?:3|5|10|20|30)\n?", path.read_bytes())):
        raise ValueError("Expected a private 0600 streams file containing 3, 5, 10, 20 or 30")
    return path


AUTH_POOL_SHA256 = "2e44329155c410b5e8666372db44276a8b1ebd8c90f1c3026ebba40d4bc81063"


def authority_pool_wheel(capacity_file, pg_max_connections):
    source = os.environ.get("OPENSCIENCE_M6_AUTH_POOL_WHEEL")
    if not source:
        return None
    if not capacity_file or pg_max_connections != 160:
        raise ValueError("Authority pooling requires the twenty-owner DeepSeek station with PG160")
    path = Path(source)
    if not path.is_absolute() or path.resolve(strict=True) != path or not path.is_file():
        raise ValueError("Expected the pinned psycopg-pool wheel")
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != AUTH_POOL_SHA256:
        raise ValueError("Expected the pinned psycopg-pool 3.3.0 wheel")
    return data


def m3_entitlement_policy(capacity_platform=None):
    policy = json.loads((ROOT / "config/examples/entitlements-example-v1.json").read_bytes())
    policy["version"] = "dev-m1-adapters-v1"
    policy["tiers"]["member"]["pools"].update(generation=50, chemistry_small=50)
    if capacity_platform is not None:
        # The portal API and the assistant's native RF service debit the same
        # monthly ledger. Only accept the dedicated station's bounded variation.
        portal = json.loads(read_private_path(capacity_platform / "policy.json"))
        limit = portal["tiers"]["member"]["pools"]["chemistry_small"]
        if portal["version"] == "capacity20-deepseek-direct-1215-rf-v2":
            # This station keeps its existing monthly debits and all historical
            # operations. The immutable ledger also limits retained rows per owner.
            if type(limit) is not int or limit != 256 or type(portal["operation_max_rows"]) is not int:
                raise ValueError("Unexpected capacity station RF quota")
            policy["operation_max_rows"] = 320
        elif type(limit) is not int or not 50 <= limit <= 200:
            raise ValueError("Unexpected capacity station chemistry quota")
        policy["version"] = portal["version"]
        policy["tiers"]["member"]["pools"]["chemistry_small"] = limit
        if portal != policy:
            raise ValueError("Unexpected changes to the capacity station entitlement policy")
    return policy


def run_stack(args, stack):
    environment = args.environment
    capacity_five = getattr(args, "capacity_five", False)
    capacity_ten = getattr(args, "capacity_ten", False)
    capacity_twenty = getattr(args, "capacity_twenty", False)
    rf_slots = capacity_rf_slots(environment, capacity_twenty, getattr(args, "m3_gateway_image", None))
    prepared_station = capacity_ten or capacity_twenty
    platform = getattr(args, "platform_dir", None)
    pg_max_connections = capacity_trial_pg_connections(environment, capacity_twenty, platform)
    if platform is not None:
        if (not capacity_twenty or not platform.is_absolute() or platform.resolve(strict=True) != platform
                or not re.fullmatch(r"[A-Za-z0-9_./-]+", str(platform))
                or len(os.fsencode(platform / "ipc/server.sock")) >= 108
                or platform.stat().st_uid != os.getuid() or platform.stat().st_mode & 0o077):
            raise ValueError("The complete platform requires an owner-private twenty-workspace platform directory")
        if not (platform / "www/index.html").is_file():
            raise ValueError("Build the isolated NexPoly frontend in the platform directory before launch")
    capacity_file = deepseek_capacity(args)
    pool_wheel = authority_pool_wheel(capacity_file, pg_max_connections)
    placement = None
    if getattr(args, "m4_local_cpus", None):
        if not platform or not args.m4 or args.m4_deepseek_config or args.verify_retries:
            raise ValueError("The model queue requires the complete dedicated station with local Qwen")
        placement = local_model_placement(args.m4_local_cpus)
    gpu = getattr(args, "m4_local_instruct_gpu", None)
    device_args = instruct_gpu_options(gpu, placement, args.m4_weights) if gpu else ["-e", "CUDA_VISIBLE_DEVICES="]
    cache_public = getattr(args, "m4_public_prefix", False)
    batch_size = getattr(args, "m4_local_batch_size", 1)
    if batch_size not in (1, 2, 3) or (batch_size > 1 and not gpu):
        raise ValueError("Local microbatching requires the dedicated Instruct GPU")
    if cache_public and not placement:
        raise ValueError("The public prefix requires the dedicated local model queue")
    profile = candidate_profile(environment, capacity_five, capacity_ten, capacity_twenty)
    capacity_flag = None
    if capacity_five:
        capacity_flag = "capacity_five"
    elif capacity_ten:
        capacity_flag = "capacity_ten"
    elif capacity_twenty:
        capacity_flag = "capacity_twenty"
    database = candidate_database(environment)
    members = candidate_members(environment, args.candidate_members, capacity_five=capacity_five,
                                capacity_ten=capacity_ten, capacity_twenty=capacity_twenty)
    slots = CANDIDATE_ROLES[:len(members)]
    users = {m["workspace_user_id"] for m in members}
    node = shutil.which("node")
    if environment == "deploy-m6":
        version = tuple(map(int, run(node, "-p", "process.versions.node").split("."))) if node else ()
        if not ((20, 19, 0) <= version < (21, 0, 0) or version >= (22, 12, 0)):
            raise ValueError("Vite requires Node 20.19+ on 20.x or Node 22.12+ in the candidate launcher PATH")
    parent, agent = profile["parent"], profile["agent"]
    parent_url, agent_url = urlsplit(parent), urlsplit(agent)
    frontend_port, authority_port = profile["frontend_port"], profile["authority_port"]
    authority_url = f"http://127.0.0.1:{authority_port}"
    args.registry = args.registry.resolve(strict=True)
    local_engine()
    if environment == "dev-m6" and (args.m5_quota_files or args.m3_gateway_image or args.m4 or args.verify):
        raise ValueError("The second AC-22 site supports the independent workspace browser profile")
    if environment == "deploy-m6" and (args.verify_retries or
            (args.verify and (not (args.m3_gateway_image or args.m4) or args.m3_adapters))):
        raise ValueError("The deployment candidate supports the scoped gateway and model browser checks")
    registry = json.loads((args.registry / "registry.json").read_bytes())
    if capacity_flag:
        count = profile["member_count"]
        if registry["max_active"] != count - 1 or len(registry.get("candidate_owners", {})) != count:
            raise ValueError("Capacity profile differs from the registered workspace or overflow roster")
    if prepared_station:
        if registry.get("capacity") != (TWENTY_CAPACITY if capacity_twenty else TEN_CAPACITY):
            raise ValueError("This capacity profile requires its dedicated memory budget and shared-host reserves")
        media = registry.get("host_media", {})
        if set(media) != {f"{environment}/{user}" for user in users}:
            raise ValueError("Missing registered host media or overflow binding")
        # A fresh NFS claim is format 4 until its supervisor registers the disk watermark.
        if registry.get("format") == 7:
            if not capacity_twenty or set(registry.get("direct_storage", {})) != set(media):
                raise ValueError("Direct quota media require the twenty-owner capacity profile")
        elif registry.get("format") not in (4, 5) or set(registry.get("nfs_endpoints", {})) != set(media):
            raise ValueError("This capacity profile requires registered quota NFS media")
        check_headroom = check_twenty_host_headroom if capacity_twenty else check_ten_host_headroom
        check_headroom(*(pilot_module("quota_nfs").host_free_mib(pin) for pin in media.values()),
                       media_devices={pin["device"] for pin in media.values()})
    required = {f"{environment}/{user}" for user in users}
    if not required.issubset(registry["workspaces"]) or (environment != "dev-m1" and set(registry["workspaces"]) != required):
        raise ValueError("All workspace bindings must belong to the selected candidate environment")
    if args.m3_adapters and not args.m3_gateway_image:
        raise ValueError("--m3-adapters requires the reviewed --m3-gateway-image")
    if args.verify_retries and not args.m3_gateway_image:
        raise ValueError("--verify-retries requires the development M3 gateway")
    if args.verify:
        if args.verify.exists():
            raise FileExistsError(f"Choose a new verification output: {args.verify}")
        args.verify.parent.mkdir(parents=True, exist_ok=True)
    state = args.state_dir.resolve()
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    if state.stat().st_uid != os.getuid() or state.stat().st_mode & 0o077:
        raise ValueError("Use an owner-private M2 state directory (0700)")
    lock = stack.enter_context((state / "stack.lock").open("a"))
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    identifier = state / "deployment"
    identity_file = state / "candidate.json"
    expected_identity = {"environment": environment}
    if environment != "dev-m1":
        expected_identity["registry_deployment"] = UUID(registry["deployment"]).hex
    if environment == "deploy-m6":
        expected_identity["members_sha256"] = hashlib.sha256(json.dumps(members, sort_keys=True).encode()).hexdigest()
    stored_identity = json.loads(identity_file.read_bytes()) if identity_file.exists() else None
    initializing_identity = dict(expected_identity, authority_initializing=True)
    initializing = environment == "deploy-m6" and (stored_identity is None or stored_identity == initializing_identity)
    if identity_file.exists():
        if stored_identity != expected_identity and not (initializing and stored_identity == initializing_identity):
            raise ValueError("This state directory belongs to a different candidate")
    resume_authority = environment == "deploy-m6" and stored_identity == expected_identity
    if resume_authority and not identifier.exists():
        raise ValueError("Registered deployment authority identifier is missing")
    if environment == "deploy-m6":
        # An incomplete first enrollment retries both volumes. A completed site's
        # guarded resume also requires its original authority before the router starts.
        attest_storage = not resume_authority or bool(args.verify)
        deployment_workspaces(args.registry, expected_identity["registry_deployment"], members, attest_storage=attest_storage)
    if not identity_file.exists():
        if identifier.exists() and environment != "dev-m1":
            raise ValueError("Existing unmarked browser deployments belong to dev-m1")
        if not identifier.exists() and set(state.iterdir()) != {state / "stack.lock"}:
            raise ValueError("A new deployment requires an empty M2 state directory")
        write_atomic(identity_file, json.dumps(initializing_identity if initializing else expected_identity).encode(), 0o600)
    if not identifier.exists():
        if set(state.iterdir()) != {state / "stack.lock", identity_file}:
            raise ValueError("Incomplete candidate deployment identity")
        write_atomic(identifier, uuid4().hex.encode(), 0o600)
    deploy = UUID(identifier.read_text()).hex
    # Refuse port collisions before starting dependencies or claiming workspace lifecycles.
    ports = [parent_url.port, agent_url.port, authority_port]
    if platform is None:
        ports.append(frontend_port)
    for port in ports:
        with socket.socket() as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("127.0.0.1", port))
    transport = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="np-m2-", dir="/tmp" if prepared_station else None)))
    logs = state / "logs"
    logs.mkdir(exist_ok=True)
    pg_socket = (platform or transport) / "pg"
    api_socket = transport / "auth"
    # The full API retains this bind mount across native supervisor restarts.
    pg_socket.mkdir(mode=0o700, exist_ok=bool(platform))
    if pg_socket.is_symlink() or pg_socket.stat().st_uid != os.getuid():
        raise ValueError("Expected a local PostgreSQL socket directory owned by the site operator")
    pg_socket.chmod(0o1777)
    api_socket.mkdir(mode=0o700)
    web, cred = state / "ui", state / "credentials"
    cred.mkdir(mode=0o700, exist_ok=True)
    for name in ("admin", "api", "auth", "service", "router", *slots):
        secret(cred / name, pg=name == "admin")
    cert, key = state / "tls.crt", state / "tls.key"
    if (
        not cert.exists()
        or not key.exists()
        or subprocess.run(
            ["openssl", "x509", "-in", cert, "-checkend", "86400", "-noout"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).returncode
        != 0
    ):
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-days",
                "30",
                "-subj",
                "/CN=OpenScience M2 development",
                "-addext",
                f"subjectAltName=DNS:{parent_url.hostname},DNS:{agent_url.hostname}",
                "-keyout",
                key,
                "-out",
                cert,
            ],
            check=True,
            stderr=subprocess.DEVNULL,
        )
    if platform:
        cert, key = platform_server_tls(state, (parent_url.hostname, agent_url.hostname))
    if not web.exists():
        copy = transport / "ui"
        copy.mkdir()
        cid = run(
            "docker", "create", "--pull=never", "--network", "none", "--entrypoint", "/bin/true", UI_IMAGE
        )
        try:
            subprocess.run(["docker", "cp", cid + ":/usr/share/nginx/html/.", str(copy)], check=True)
            shutil.copytree(copy, state / "ui.partial", dirs_exist_ok=True)
            (state / "ui.partial").rename(web)
        finally:
            run("docker", "rm", cid)
    if platform:
        install_login_preparation(web)
    pg_volume = "nexpoly-m2-auth-" + deploy
    label = "org.nexpoly.m2.deployment"
    if not resume_authority:
        run("docker", "volume", "create", "--label", label + "=" + deploy, pg_volume)
    observed = run(
        "docker",
        "volume",
        "inspect",
        "--format",
        '{{index .Labels "' + label + '"}} {{.Driver}} {{json .Options}}',
        pg_volume,
    )
    if observed not in (deploy + " local null", deploy + " local {}"):
        raise RuntimeError("Unrelated PostgreSQL volume")
    hba = transport / "pg_hba.conf"
    file(hba, "local all all scram-sha-256\n", 0o444)
    pg = container(
        stack,
        "--label",
        label + "=" + deploy,
        "--memory",
        "6g" if platform else "2g" if capacity_twenty else "512m",
        *(["--memory-swap", "6g"] if platform else []),
        "--cpus",
        "24" if platform else "8" if capacity_twenty else "1",
        *mount(pg_socket, "/m2pg", True),
        *mount(cred / "admin", "/admin-pw"),
        *mount(hba, "/m2_hba.conf"),
        "--mount",
        f"type=volume,src={pg_volume},dst=/var/lib/postgresql/data",
        "-e",
        "POSTGRES_USER=m2_admin",
        "-e",
        "POSTGRES_DB=" + database,
        "-e",
        "POSTGRES_PASSWORD_FILE=/admin-pw",
        "-e",
        "PGHOST=/m2pg",
        "-e",
        "POSTGRES_INITDB_ARGS=--auth-local=scram-sha-256",
        *(["--entrypoint", "/bin/sh"] if resume_authority else []),
        PG_IMAGE,
        *(["-ec", 'test -s "$PGDATA/PG_VERSION" && test -s "$PGDATA/global/pg_control" || exit 1\n'
                  'exec docker-entrypoint.sh "$@"', "existing-postgres"] if resume_authority else []),
        "postgres",
        "-c",
        "listen_addresses=",
        "-c",
        "unix_socket_directories=/var/run/postgresql,/m2pg",
        "-c",
        "hba_file=/m2_hba.conf",
        *(["-c", f"max_connections={pg_max_connections}"] if pg_max_connections is not None else []),
    )

    def pg_ready():
        # The official entrypoint uses a temporary postmaster during init; wait for PID 1.
        if run("docker", "inspect", "--format", "{{.State.Running}}", pg) != "true":
            raise RuntimeError("Private PostgreSQL container exited during startup")
        return (
            run("docker", "exec", pg, "cat", "/proc/1/comm") == "postgres"
            and (pg_socket / ".s.PGSQL.5432").exists()
        )

    wait(pg_ready, "dedicated PostgreSQL", 90)
    pg_env = {
        **{k: v for k, v in os.environ.items() if not k.startswith("PG")},
        "PGPASSWORD": secret(cred / "admin"),
        "PGHOST": str(pg_socket),
        "PGUSER": "m2_admin",
    }
    if pg_max_connections is not None and run(
        "psql", "-XAt", "-d", "postgres", "-c", "SHOW max_connections", env=pg_env,
    ) != str(pg_max_connections):
        raise RuntimeError("The private PostgreSQL capacity trial did not start with the requested connection limit")
    if not run(
        "psql",
        "-XAt",
        "-d",
        "postgres",
        "-c",
        f"SELECT 1 FROM pg_database WHERE datname='{database}'",
        env=pg_env,
    ):
        if resume_authority:
            raise RuntimeError("Registered deployment authority database is missing")
        subprocess.run(["createdb", database], env=pg_env, check=True)

    def dsn(role):
        return f"host=/m2pg dbname={database} user=m2_" + role + " password=" + secret(cred / role)

    # The pilot has two distinct owners. Simultaneous cold handoffs can queue
    # behind each other while the manager serializes capacity reservations.
    startup_seconds = 2 * ensure_timeout_seconds(args.registry) + 5
    env = {
        "APP_POSTGRES_DSN": dsn("api"),
        "AUTH_POSTGRES_DSN": dsn("auth"),
        "APP_SERVICE_POSTGRES_DSN": dsn("service"),
        "PYTHONPATH": "/app/backend:/app",
        "PYTHONDONTWRITEBYTECODE": "1",
        "OPENSCIENCE_M2_ROUTER_TOKEN_FILE": "/m2key",
        "OPENSCIENCE_M2_PARENT_ORIGIN": parent,
        "OPENSCIENCE_M2_ENVIRONMENT": environment,
        "OPENSCIENCE_M2_AGENT_ORIGIN": agent,
        "OPENSCIENCE_M2_STARTUP_SECONDS": str(startup_seconds),
    }
    if args.m6_operator_id is not None:
        env["OPENSCIENCE_M6_OPERATOR_ID"] = str(args.m6_operator_id)
    if capacity_flag:
        env[f"OPENSCIENCE_M6_{capacity_flag.upper()}"] = "1"
    if prepared_station:
        env["OPENSCIENCE_M6_TEN_AUTH_MODE"] = os.environ.get(
            "OPENSCIENCE_M6_TEN_AUTH_MODE", "batch-reuse" if capacity_twenty else "startup")
    common = [
        "--label",
        label + "=" + deploy,
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--tmpfs",
        "/tmp:rw,nosuid,size=128m",
        "--memory",
        "6g" if args.m3_adapters else "2g",
        "--cpus",
        "8" if capacity_twenty else "2",
        "--user",
        f"{os.getuid()}:{os.getgid()}",
        *mount(ROOT / "backend", "/app/backend"),
        *mount(ROOT / "task_usage", "/app/task_usage"),
        *mount(pg_socket, "/m2pg"),
    ]

    m3_api, manager_env, tool_config = [], dict(os.environ), {}
    if capacity_twenty:
        manager_env.setdefault("OPENSCIENCE_M6_TEN_PROBE_CHANNEL", "1")
    member_snapshot = None
    if environment == "deploy-m6":
        member_snapshot = transport / "members.json"
        file(member_snapshot, json.dumps({"environment": environment, "members": members}))
        common += mount(member_snapshot, "/candidate-members.json")
        env["OPENSCIENCE_CANDIDATE_MEMBERS_FILE"] = "/candidate-members.json"
    if args.m5_quota_files:
        manager_env.pop("OPENSCIENCE_M3_OVERLAY", None)
    retry_evidence = None
    gateway = None
    if args.m3_gateway_image:
        base = "sha256:fb7fdd70e46d7544d0816f042bd0a4324cd7a6c1e86a4a4606031f5108199df0"
        image_id = args.m3_gateway_image
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
            raise ValueError("Pass the immutable image ID from the development gateway builder")

        def layers(image):
            return json.loads(
                run("docker", "image", "inspect", "--format", "{{json .RootFS.Layers}}", image)
            )

        expected = layers(base)
        if layers(image_id)[: len(expected)] != expected or image_id == base:
            raise ValueError("Expected a development gateway derived from the reviewed November image")
        if (
            run(
                "docker",
                "image",
                "inspect",
                "--format",
                '{{index .Config.Labels "org.nexpoly.purpose"}} {{index .Config.Labels "org.nexpoly.expected-base-image"}}',
                image_id,
            )
            != "openscience-per-user-development-gateway " + base
        ):
            raise ValueError("Expected the labeled M3 development gateway")
        model = args.m3_prediction_model.resolve(strict=True)
        if (
            model.name != "rf_Glass transition temperature_exp.pkl"
            or hashlib.sha256(model.read_bytes()).hexdigest() != M3_MODEL_SHA
        ):
            raise ValueError("Unexpected M3 development prediction model")
        for name in ("m3-ingress", "m3-gateway"):
            secret(cred / name)
        env.update(
            OPENSCIENCE_M3_GATEWAY_TOKEN_FILE="/m3key",
            USAGE_ENTITLEMENTS_ENABLED="true",
            USAGE_ENTITLEMENTS_ALLOW_EXAMPLE="true",
            USAGE_ENTITLEMENTS_POLICY_FILE="/m3policy.json",
            USAGE_METERING_ENABLED="true",
        )
        policy_data = m3_entitlement_policy(platform if capacity_file else None)
        if rf_slots is not None:
            # Queue in the router before granting delegation. The portal's
            # cookie-based HTTP queue is not applicable to delegated requests.
            env.update(RF_PREDICTION_NUMERIC_PROCESSES=str(rf_slots), RF_PREDICTION_SINGLE_ROW="1",
                       RF_PREDICTION_PARALLEL_METERING="1", RF_PREDICTION_TIMING="1",
                       OMP_NUM_THREADS="1", MKL_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1")
        policy = transport / "m3-policy.json"
        file(policy, json.dumps(policy_data), 0o444)
        common += mount(policy, "/m3policy.json")
        artifacts = state / "m3-artifacts"
        artifacts.mkdir(mode=0o700, exist_ok=True)
        m3_api = [
            *mount(cred / "m3-gateway", "/m3key"),
            *mount(model, "/m3model/" + model.name),
            *mount(ROOT / "workers/monomer_dft_worker", "/app/workers/monomer_dft_worker"),
            *mount(artifacts, "/m3artifacts", True),
        ]
        if args.m3_adapters:
            env.update(
                OPENSCIENCE_M3_ADAPTERS_ENABLED="1",
                OMP_NUM_THREADS="1",
                MKL_NUM_THREADS="1",
                OPENBLAS_NUM_THREADS="1",
                HF_HUB_OFFLINE="1",
                CUDA_VISIBLE_DEVICES="",
            )
            for name in ADAPTER_IMAGES:
                adapter_key = cred / ("m3-" + name + "-service")
                secret(adapter_key)
                dest = "/m3-" + name + "-key"
                m3_api.extend(mount(adapter_key, dest))
                env["M3_" + name.upper() + "_AUTHORITY_FILE"] = dest
            for name in ("polytao", "reactiont5-retrosynthesis"):
                m3_api.extend(mount(model.parent / name, "/m3adapter-models/" + name))
            m3_api.extend(
                mount(
                    model.parent.parent / "ASSET-MANIFEST.json",
                    "/m3adapter-models/ASSET-MANIFEST.json",
                )
            )
        peer_dir = transport / "gateway"
        peer_dir.mkdir()
        tool_config = {
            "ingress_file": str(cred / "m3-ingress"),
            "gateway_socket": str(peer_dir / "gateway.sock"),
        }
    if args.m3_gateway_image or args.m4:
        overlay = workspace_overlay(args, state, transport)
        generations = overlay / "generations"
        generations.mkdir(mode=0o755, exist_ok=True)
        generations.chmod(0o755)
        m3_api += mount(generations, "/m3generations")
        manager_env["OPENSCIENCE_M3_OVERLAY"] = str(overlay)
        tool_config["peer_sockets"] = {}
    if args.m4:
        worker_ipc = transport / "model-worker"
        worker_ipc.mkdir()
        model_receipts = state / "m4-model-receipts"
        model_receipts.mkdir(mode=0o700, exist_ok=True)
        m4_config = {
            "authority_socket": str(api_socket / "auth.sock"),
            "peer_sockets": tool_config["peer_sockets"],
        }
        for service in ("knowledge", "model"):
            path = cred / ("m4-" + service)
            secret(path)
            dest = "/m4-" + service + "-key"
            m3_api.extend(mount(path, dest))
            env["M4_" + service.upper() + "_KEY_FILE"] = dest
            m4_config[service + "_key_file"] = str(path)
        env.update(OPENSCIENCE_M4_ENABLED="1", M4_MODEL_SOCKET="/m4provider/model.sock")
        m3_api += mount(worker_ipc, "/m4provider")
        remote = getattr(args, "m4_deepseek_config", None)
        if remote:
            env["M4_EXTERNAL_MODEL"] = DEEPSEEK_ID
            worker_args = start_deepseek_egress(stack, logs, transport, remote)
            worker_module = "app.auth.openscience_m4_provider_deepseek:create_app"
            if capacity_file:
                # Bind the directory so an atomic replacement between idle waves is visible to both readers.
                m3_api += mount(capacity_file.parent, "/m4-capacity")
                env["M4_DEEPSEEK_CAPACITY_FILE"] = "/m4-capacity/streams"
                if args.m4_deepseek_daily_budget:
                    env["M4_DEEPSEEK_DAILY_BUDGET"] = str(args.m4_deepseek_daily_budget)
                m4_config.update(deepseek_capacity_file=str(capacity_file), stream_answers=True)
                worker_args += ["-e", "M4_DEEPSEEK_TIMING=1"]
                if os.environ.get("OPENSCIENCE_M4_DEEPSEEK_PROXY"):
                    env["M4_DEEPSEEK_PREPARE"] = "1"
                    worker_args += ["-e", "M4_DEEPSEEK_PREPARE=1"]
        else:
            worker_args = mount(args.m4_weights.resolve(strict=True), "/model")
            worker_module = "app.auth.openscience_m4_provider:create_app"
            if gpu:
                env["M4_LOCAL_MODEL"] = INSTRUCT_MODEL
        threads = placement["threads"] if placement else 4
        if placement:
            m4_config["local_queue_owners"] = len(members) - 1
            if gpu:
                m4_config.update(local_batch_size=batch_size, stream_answers=True)
                worker_args += ["-e", f"M4_LOCAL_BATCH_SIZE={batch_size}"]
            if cache_public:
                worker_args += mount(overlay / "code/public-research.txt", "/m4-public-research.txt")
                worker_args += ["-e", "M4_PUBLIC_RESEARCH_PREFIX=1"]
            worker_args += ["--cpuset-cpus", placement["cpus"], "--cpuset-mems", str(placement["numa"]),
                            "-e", "M4_LOCAL_MODEL_QUEUE=1", "-e", "OMP_PROC_BIND=close",
                            "-e", "OMP_PLACES=cores", "-e", "OMP_WAIT_POLICY=PASSIVE"]
        worker = container(
            stack,
            "--label",
            label + "=" + deploy,
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--tmpfs",
            "/tmp:rw,nosuid,size=64m",
            "--memory",
            "512m" if remote else "22g",
            "--memory-swap",
            "512m" if remote else "22g",
            "--cpus",
            str(threads),
            "--pids-limit",
            "128",
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            *mount(ROOT / "backend", "/app/backend"),
            *worker_args,
            *mount(worker_ipc, "/m4provider", True),
            *mount(model_receipts, "/m4receipts", True),
            "-e",
            "M4_MODEL_RECEIPTS=/m4receipts/receipts.sqlite",
            "-e",
            "PYTHONPATH=/app/backend",
            "-e",
            "PYTHONDONTWRITEBYTECODE=1",
            "-e",
            "HF_HUB_OFFLINE=1",
            *device_args,
            "-e",
            f"OMP_NUM_THREADS={threads}",
            "-e",
            f"MKL_NUM_THREADS={threads}",
            "-e",
            "OPENBLAS_NUM_THREADS=1",
            "-e",
            "TOKENIZERS_PARALLELISM=false",
            API_IMAGE,
            "python",
            "-m",
            "uvicorn",
            worker_module,
            "--factory",
            "--uds",
            "/m4provider/model.sock",
            "--no-access-log",
            "--no-proxy-headers",
        )

    def env_file(name, values):
        dest = transport / name
        file(dest, "".join(k + "=" + v + "\n" for k, v in values.items()))
        return ["--env-file", str(dest)]

    admin = {
        **env,
        "OPENSCIENCE_M2_ADMIN_DSN": dsn("admin"),
        **{f"OPENSCIENCE_M2_PASSWORD_{slot.upper()}_FILE": "/m2" + slot for slot in slots},
    }
    bootstrap = [
        "docker",
        "run",
        "--rm",
        "--pull=never",
        "--network",
        "none",
        *common,
        *mount(OPS / "m2_database.py", "/bootstrap-m2.py"),
        *(item for slot in slots for item in mount(cred / slot, "/m2" + slot)),
        *env_file("bootstrap.env", admin),
        API_IMAGE,
        "python",
    ]
    authority = None
    if args.recovery_authority_vm:
        from openscience_m6_recovery_authority import RecoveryAuthority
        authority = RecoveryAuthority(stack, args.recovery_authority_vm, transport, cred, ROOT, API_IMAGE)
    schema = [*bootstrap, "/bootstrap-m2.py"]
    seed = [*bootstrap, "-m", "app.auth.openscience_seed"]
    # A restart validates the old login and roster rows before applying schema
    # updates. Only first enrollment can create the default enabled bindings.
    for command in ([seed + ["--verify-existing"], schema] if resume_authority else [schema, seed]):
        if authority:
            authority.bootstrap(command)
        else:
            subprocess.run(command, check=True)
    if initializing:
        write_atomic(identity_file, json.dumps(expected_identity).encode(), 0o600)
    if args.m3_gateway_image:
        subprocess.run(
            [
                *bootstrap,
                "-m",
                "app.entitlement_cli",
                "install-policy",
                "--file",
                "/m3policy.json",
                "--allow-example",
                "--apply",
            ],
            check=True,
        )
        gateway = container(
            stack,
            "--label",
            label + "=" + deploy,
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "--memory",
            "384m",
            "--cpus",
            "1",
            *mount(peer_dir, "/ipc", True),
            *mount(api_socket, "/nexpoly"),
            *mount(cred / "m3-ingress", "/ingress"),
            *mount(cred / "m3-gateway", "/gw"),
            "-e",
            "OPENSCIENCE_M3_INGRESS_KEY_FILE=/ingress",
            "-e",
            "OPENSCIENCE_M3_GATEWAY_KEY_FILE=/gw",
            "-e",
            "OPENSCIENCE_M3_PARENT_ORIGIN=" + parent,
            args.m3_gateway_image,
        )
        wait(lambda: (peer_dir / "gateway.sock").is_socket(), "isolated capability gateway")
        if args.m3_adapters:
            tool_config["adapters"], adapter_evidence = start_adapters(
                stack, state, transport, api_socket, cred, deploy, args.verify or args.verify_retries,
                member_snapshot=member_snapshot, capacity_flag=capacity_flag,
            )
        if args.verify_retries or (args.verify and not args.m3_adapters and not args.m4):
            retry_evidence = transport / "retry.json"
            replay = transport / "retry.sock"
            launch(
                stack,
                logs,
                "m3-retry",
                [
                    node,
                    str(ROOT / "scripts/ci/openscience_m3_retry.mjs"),
                    "--listen",
                    str(replay),
                    "--upstream",
                    tool_config["gateway_socket"],
                    "--evidence",
                    str(retry_evidence),
                ],
            )
            wait(replay.is_socket, "private M3 retry verifier")
            tool_config["gateway_socket"] = str(replay)
    if pool_wheel:
        # Only this API borrows pooled connections. Use the bytes checked before
        # startup, never load an arbitrary directory in the authority's path.
        wheel = transport / "authority-pool.whl"
        write_atomic(wheel, pool_wheel, 0o600)
        m3_api += mount(wheel, "/authority-pool.whl")
        # 48 authority + 40 portal + 40 per-ticket sessions leaves 29 of
        # PG160's 157 application slots for native jobs and catalog checks.
        env.update(PYTHONPATH="/authority-pool.whl:" + env["PYTHONPATH"],
                   OPENSCIENCE_M6_AUTH_POOL="1", NEXPOLY_DB_POOL_ENABLED="1",
                   NEXPOLY_DB_POOL_AUTH_MAX="26", NEXPOLY_DB_POOL_APP_MAX="18",
                   NEXPOLY_DB_POOL_SERVICE_MAX="4", NEXPOLY_DB_POOL_TIMEOUT_SECONDS="2")
    api_args = [
        *common,
        *m3_api,
        *mount(cred / "router", "/m2key"),
        *mount(api_socket, "/ipc", True),
        *env_file("app.env", env),
        API_IMAGE,
        "python",
        "-m",
        "uvicorn",
        "app.auth.openscience_dev:app",
        "--uds",
        "/ipc/auth.sock",
        "--no-access-log",
        "--no-proxy-headers",
    ]
    api = authority.start_api(api_args) if authority else container(stack, *api_args)
    wait(lambda: (api_socket / "auth.sock").is_socket(), "M2 authority", 120 if rf_slots else 45)
    if environment == "deploy-m6":
        before = deployment_workspaces(args.registry, expected_identity["registry_deployment"], members,
                                       attest_storage=attest_storage)
    else:
        before = json.loads(run(sys.executable, str(MANAGER), "--state-dir", str(args.registry), "list"))["workspaces"]
        if args.m5_quota_files:
            require_quota_workspaces(before, environment, users)
    retained = {
        b["user_id"]: b
        for b in before
        if b["environment"] == environment and b["user_id"] in users
    }
    if set(retained) != users:
        raise RuntimeError(f"All {environment} workspace bindings are required")

    scoped = bool(args.m3_gateway_image or args.m4)
    if not all(attachment_matches(row, overlay if scoped else None) for row in retained.values()):
        raise RuntimeError("A running development workspace belongs to a different configuration; "
                           "resume its original stack and recycle it before switching.")
    if scoped:
        if (args.registry / "supervisor.sock").exists():
            raise RuntimeError("A scoped development workspace requires its own supervisor")
        for user, row in retained.items():
            directory = overlay / row["workspace"]
            directory.mkdir(mode=0o755, exist_ok=True)
            directory.chmod(0o755)
            peer = transport / "m3" / row["workspace"] / "tools.sock"
            if peer.is_socket() and not peer.is_symlink():
                # An abruptly terminated router may have left its socket inode.
                # A live listener, including an independently started one, keeps ownership.
                with socket.socket(socket.AF_UNIX) as probe:
                    try:
                        probe.connect(str(peer))
                    except ConnectionRefusedError:
                        peer.unlink()
                    else:
                        raise RuntimeError("The development workspace already has a live tool router")
            tool_config["peer_sockets"][user] = str(peer)

    targets = shutdown_targets(retained, scoped)

    def attempt_recycle(user):
        return json.loads(run(sys.executable, str(MANAGER), "--state-dir", str(args.registry),
                              "recycle", "--environment", environment, "--user-id", user, env=manager_env))

    stack.callback(recycle_workspaces, targets, attempt_recycle)
    socket_dir = args.registry
    if prepared_station:
        # Node also derives each workspace's transport/api path from this parent.
        # Keep the durable registry path for ownership, NFS claims and Docker binds.
        socket_dir = transport / "ws"
        socket_dir.symlink_to(args.registry, target_is_directory=True)
    supervisor_socket = socket_dir / "supervisor.sock"
    if not supervisor_socket.exists():
        launch(
            stack,
            logs,
            "supervisor",
            [
                sys.executable,
                str(ROOT / "scripts/openscience_per_user_service.py"),
                "--state-dir",
                str(args.registry),
                *(["--socket-dir", str(socket_dir)] if prepared_station else []),
            ],
            env=manager_env,
        )
        wait(supervisor_socket.is_socket, "M1 supervisor")
    config = {
        "listen_port": agent_url.port,
        "public_origin": agent,
        "parent_origins": [parent],
        "authority_url": authority_url,
        "service_token_file": str(cred / "router"),
        "supervisor_socket": str(supervisor_socket),
        "startup_timeout_seconds": startup_seconds,
        "ui_root": str(web),
        "environment": environment,
        "tls_key_file": str(key),
        "tls_cert_file": str(cert),
    }
    if args.m5_quota_files:
        config["quota_files"] = True
    if capacity_flag:
        config[capacity_flag] = True
    if capacity_twenty and os.environ.get("OPENSCIENCE_M6_FRESH_SESSION_LIST") == "1":
        config["chat_action_timing"] = True
    if capacity_twenty and os.environ.get("OPENSCIENCE_M6_EARLY_ENTRY_CHECK") == "1":
        config["phased_entry_check"] = True
    if pool_wheel:
        config["independent_entry_check"] = True
    if args.m4:
        config["m4"] = m4_config
    if args.m3_gateway_image:
        config["m3"] = tool_config
    if rf_slots is not None:
        config["rf_slots"] = rf_slots
    config_file = transport / "router.json"
    file(config_file, json.dumps(config))
    launch(stack, logs, "router", [node, str(OPS / "m2-router.mjs"), "--config", str(config_file)])
    if not platform:
        frontend = ROOT / "frontend"
        launch(
            stack,
            logs,
            "frontend",
            [
                node,
                str(frontend / "node_modules/vite/bin/vite.js"),
                "--host",
                "127.0.0.1",
                "--port",
                str(frontend_port),
                "--strictPort",
                "--mode",
                "m2",
            ],
            cwd=frontend,
            env={
                **os.environ,
                "OPENSCIENCE_M6_LOCAL_FONTS": "1" if args.candidate_browser else "0",
                "OPENSCIENCE_M2_VITE_CACHE": str(state / "vite-cache"),
                "VITE_OPENSCIENCE_PER_USER": "true",
                "VITE_OPENSCIENCE_REUSE_FRAME": "true" if prepared_station else "false",
                **({"VITE_OPENSCIENCE_LOGIN_PRELOAD_TRIAL": "true"} if capacity_twenty else {}),
                "VITE_OPENSCIENCE_EARLY_ENTRY_CHECK_TRIAL": "true" if config.get("phased_entry_check") else "false",
                "VITE_SERVER_MONITORING_ENABLED": "false",
                "VITE_OPENSCIENCE_ROUTER_URL": agent + "/",
                "DEV_PROXY_TARGET": authority_url,
                "VITE_API_BASE_URL": "/api/v1",
            },
        )
    conf = transport / "nginx.conf"
    policy = (f"style-src 'self' 'unsafe-inline'; font-src 'self' data:; "
              f"frame-src 'self' {agent}; form-action 'self' {agent}")
    candidate_headers = f'add_header Content-Security-Policy "{policy}" always;' if args.candidate_browser else ""
    upstreams = ""
    portal_locations = (
        f"location /api/ {{ proxy_pass http://unix:{api_socket}/auth.sock:; proxy_set_header Host $http_host; }}\n"
        f"location / {{ proxy_pass http://127.0.0.1:{frontend_port}; proxy_set_header Host 127.0.0.1; }}"
    )
    if platform:
        upstreams = (f"upstream workspace_authority {{ server unix:{api_socket}/auth.sock; }}\n"
                     f"upstream platform_api {{ server unix:{platform}/ipc/server.sock; }}\n"
                     "include /etc/nginx/mime.types; types { application/javascript mjs; }")
        portal_locations = f'root "{platform}/www"; include "{OPS}/platform-parent.nginx.inc";'
    worker_limits = "worker_rlimit_nofile 4096;" if platform else ""
    file(
        conf,
        f"""daemon off;
pid {transport}/nginx.pid;
error_log {logs}/nginx-error.log warn;
{worker_limits}
events {{ worker_connections {2048 if platform else 256}; }}
http {{
  {upstreams}
  access_log off;
  client_body_temp_path {transport}/body;
  proxy_temp_path {transport}/proxy;
  fastcgi_temp_path {transport}/fastcgi;
  uwsgi_temp_path {transport}/uwsgi;
  scgi_temp_path {transport}/scgi;
  server {{
    listen 127.0.0.1:{authority_port};
    location / {{ proxy_pass http://unix:{api_socket}/auth.sock:; }}
  }}
  server {{
    listen 127.0.0.1:{parent_url.port} ssl;
    server_name {parent_url.hostname};
    ssl_certificate {cert};
    ssl_certificate_key {key};
    {candidate_headers}
    {portal_locations}
    location /internal/ {{ return 404; }}
  }}
}}
""",
    )
    launch(stack, logs, "nginx", ["nginx", "-p", str(transport), "-c", str(conf)])
    loopback_http = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    wait(
        lambda: loopback_http.open(authority_url + "/api/v1/auth/session", timeout=2).status == 200,
        "login API via Unix socket",
    )
    if not platform:
        wait(
            lambda: loopback_http.open(f"http://127.0.0.1:{frontend_port}", timeout=2).status == 200, "NexPoly frontend"
        )

    def listening():
        with socket.create_connection(("127.0.0.1", agent_url.port), timeout=1):
            return True

    wait(listening, "HTTPS agent router")
    ready = {
        "state_dir": str(state),
        "registry": str(args.registry),
        "pg": pg,
        "api": api,
        "deployment": deploy,
        "environment": environment,
        "parent": parent,
        "agent": agent,
        "user_volumes": {k: v["volume"] for k, v in retained.items()},
        "startup_timeout_seconds": startup_seconds,
    }
    if environment == "deploy-m6":
        ready["members"] = members
    if capacity_flag:
        ready[capacity_flag] = True
    if rf_slots is not None:
        ready["rf_slots"] = rf_slots
    if platform:
        ready["platform_dir"] = str(platform)
        ready["platform_server_tls"] = True
    if pg_max_connections is not None:
        ready["pg_capacity_trial_max_connections"] = pg_max_connections
    if pool_wheel:
        ready["authority_pool"] = {"auth": 26, "app": 18, "service": 4, "entry_workers": 12}
    if authority:
        ready["api_engine"] = "recovery-authority-vm"
    if args.m5_quota_files:
        ready["quota_files"] = True
    if args.m6_operator_id is not None:
        ready["m6_operator_id"] = str(args.m6_operator_id)
    if args.m3_gateway_image:
        ready.update(gateway=gateway, gateway_image=args.m3_gateway_image)
        if args.m3_adapters:
            ready.update(
                adapter_images=ADAPTER_IMAGES,
                adapter_manifest_sha256=hashlib.sha256(
                    (model.parent.parent / "ASSET-MANIFEST.json").read_bytes()
                ).hexdigest(),
                adapter_retry_evidence=adapter_evidence,
            )
            if not args.m4:
                ready["model_manifest_sha256"] = ready["adapter_manifest_sha256"]
        if retry_evidence:
            ready["retry_evidence"] = str(retry_evidence)
    if args.m4:

        def model_ready():
            if run("docker", "inspect", "--format", "{{.State.Running}}", worker) != "true":
                raise RuntimeError("Private M4 model worker exited")
            return (worker_ipc / "model.sock").is_socket()

        wait(model_ready, "private M4 model worker", 180)
        ready.update(m4=True, model_image=API_IMAGE, model_id=env.get("M4_EXTERNAL_MODEL", env.get("M4_LOCAL_MODEL", "qwen2.5-7b")))
        if placement:
            ready["local_model_queue"] = {**placement, "owners": len(members) - 1, "streams": 1,
                                          "public_prefix": cache_public}
            if gpu:
                ready["local_model_queue"].update(device="cuda:0", gpu_uuid=gpu, streams=batch_size, stream_answers=True)
        if remote:
            if capacity_file:
                ready["deepseek_model_queue"] = {
                    "owners": len(members) - 1, "per_owner_streams": 2, "stream_answers": True,
                    "foreground_priority": True,
                    "capacity_file": str(capacity_file), "daily_budget": args.m4_deepseek_daily_budget or 131072,
                }
            route = {"model": DEEPSEEK_ID, "origin": DEEPSEEK_ORIGIN, "provider": "deepseek-api"}
            ready["model_route_sha256"] = hashlib.sha256(
                json.dumps(route, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
        else:
            ready["model_manifest_sha256"] = hashlib.sha256(
                (args.m4_weights / "asset_manifest.json").read_bytes()
            ).hexdigest()
    info = state / "running.json"
    file(info, json.dumps(ready))
    stack.callback(info.unlink, missing_ok=True)
    phase = "M4" if args.m4 else "M3" if args.m3_gateway_image else "M2"
    print(f"{phase} ready. Browser origins:", parent, agent, flush=True)
    if args.verify:
        subprocess.run(
            [
                node,
                str(
                    ROOT
                    / "scripts/ci"
                    / (
                        "verify_openscience_m4.mjs"
                        if args.m4
                        else "verify_openscience_m3_adapters.mjs"
                        if args.m3_adapters
                        else "verify_openscience_m3.mjs"
                        if args.m3_gateway_image
                        else "verify_openscience_m2_browser.mjs"
                    )
                ),
                "--state",
                str(state),
                "--output",
                str(args.verify),
            ],
            check=True,
        )
    else:
        while True:
            signal.pause()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--environment", choices=PROFILES, help="Use the named candidate and its local-only browser profile")
    parser.add_argument("--state-dir", type=Path)
    parser.add_argument("--registry", type=Path)
    parser.add_argument("--platform-dir", type=Path, help="Twenty-workspace platform directory with www/ and ipc/server.sock")
    parser.add_argument("--candidate-members", type=Path, help="Trusted account enrollment file for deploy-m6")
    capacity = parser.add_mutually_exclusive_group()
    capacity.add_argument("--capacity-five", action="store_true",
                        help="Use the separate loopback capacity profile for five active instances and one overflow owner")
    capacity.add_argument("--capacity-ten", action="store_true",
                          help="Use the isolated ten-active station with one overflow owner")
    capacity.add_argument("--capacity-twenty", action="store_true",
                          help="Use the isolated twenty-active interactive station with one overflow owner")
    parser.add_argument("--m5-quota-files", action="store_true",
                        help="Enable quota-aware files on verified dev-m1 NFS volumes, with the selected M3/M4 services")
    parser.add_argument("--m6-operator-id", type=UUID,
                        help="Restrict this development candidate to one already-eligible operator account UUID")
    parser.add_argument("--verify-retries", action="store_true",
                        help="Enable the private M3 tool-selection fixture and lost-receipt injectors during an acceptance drill")
    parser.add_argument(
        "--verify", type=Path,
        help="Run the selected M2/M3/M4 browser suite and stop. Use the coordinated M5 drills for quota and disk pressure.",
    )
    parser.add_argument(
        "--m3-gateway-image", help="Enable the six-tool M3 pilot with this reviewed derived image ID"
    )
    parser.add_argument(
        "--m3-prediction-model",
        type=Path,
        default=Path(
            "/data/lzq/nexpoly-assets/releases/ad19a4f1cb954b3ee6999b7157c798fd887ecd3fd7ae12e40ac20a97637575e2/model/rf_Glass transition temperature_exp.pkl"
        ),
    )
    parser.add_argument(
        "--m3-adapters",
        action="store_true",
        help="Enable private PolyTAO and retrosynthesis MCP adapters",
    )
    parser.add_argument(
        "--m4",
        action="store_true",
        help="Enable the isolated per-login model and private knowledge services",
    )
    parser.add_argument(
        "--m4-weights",
        type=Path,
        default=Path("/data/lzq/models/Qwen2.5-7B"),
        help="Local immutable Qwen2.5-7B release verified by the development worker",
    )
    parser.add_argument("--recovery-authority-vm", type=Path, help="Private loopback guest directory for the deploy-m6 recovery login API")
    parser.add_argument("--m4-local-cpus", default=os.environ.get("OPENSCIENCE_M4_LOCAL_CPUS"),
                        help="Dedicated NUMA-local physical CPU IDs for the twenty-member offline model queue")
    parser.add_argument("--m4-local-instruct-gpu", default=os.environ.get("OPENSCIENCE_M4_LOCAL_INSTRUCT_GPU"),
                        help="Opt in to the pinned Qwen2.5-7B-Instruct release on one NVIDIA GPU UUID, with the local queue")
    parser.add_argument("--m4-local-batch-size", type=int, choices=(1, 2, 3), default=1,
                        help="Maximum independent rows per physical Instruct GPU generation")
    parser.add_argument("--m4-public-prefix", action="store_true", default=os.environ.get("OPENSCIENCE_M4_PUBLIC_PREFIX") == "1",
                        help="Opt in to the immutable public Qwen research prefix after local quality validation")
    parser.add_argument("--m4-deepseek-config", type=Path,
                        help="Use the fixed DeepSeek Flash upstream from an owner-only development provider configuration")
    parser.add_argument("--m4-deepseek-capacity-dir", type=Path,
                        help="Enable the twenty-owner DeepSeek queue with a private streams file, replaced atomically; a new limit applies while busy")
    parser.add_argument("--m4-deepseek-daily-budget", type=int, choices=(131072, 262144, 524288),
                        help="Explicit per-owner UTC-day token budget for the dedicated DeepSeek capacity trial")
    args = parser.parse_args()
    if (args.capacity_five or args.capacity_ten or args.capacity_twenty) and (args.environment != "deploy-m6" or not args.state_dir or not args.registry
                               or not args.candidate_members or args.recovery_authority_vm or args.m6_operator_id
                               or any(p.resolve().is_relative_to(DEPLOY_ROOT.resolve())
                                      for p in (args.state_dir, args.registry, args.candidate_members))):
        parser.error("The capacity station requires its own explicit state, registry and enrollment outside deploy-m6")
    if args.m4_deepseek_config and not args.m4:
        parser.error("--m4-deepseek-config requires --m4")
    if args.recovery_authority_vm and (args.environment != "deploy-m6" or args.m4 or args.m3_gateway_image):
        parser.error("The split recovery authority supports only the deploy-m6 workspace recovery site")
    args.candidate_browser = args.environment is not None or args.m6_operator_id is not None
    args.environment = args.environment or "dev-m1"
    if args.environment == "deploy-m6":
        args.candidate_members = args.candidate_members or DEPLOY_ROOT / "members.json"
        args.state_dir = args.state_dir or DEPLOY_ROOT / "site"
        args.registry = args.registry or DEPLOY_ROOT / "ws"
        args.m5_quota_files = True
    else:
        if args.candidate_members:
            parser.error("--candidate-members applies only to deploy-m6")
        second = args.environment == "dev-m6"
        args.state_dir = args.state_dir or (SECOND_ROOT / "site" if second else DEFAULT / "nexpoly-openscience-m2-dev")
        args.registry = args.registry or (SECOND_ROOT / "ws" if second else REGISTRY)
    os.umask(0o077)

    def stop(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    with ExitStack() as stack:
        try:
            run_stack(args, stack)
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
