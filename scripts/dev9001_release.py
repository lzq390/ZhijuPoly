#!/usr/bin/env python3
"""Assemble and check a closed 9001 handover. Never run, reload or stop a service."""
from __future__ import annotations

import argparse
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "backend"), str(ROOT),
                str(ROOT / "ops/openscience-per-user-dev/dev9001")]

import build_dev9001_web as web
import dev9001_disk as disk
import dev9001_scope as scope
import edge
from app import dev9001_config as runtime
from release_controller import ReleaseError, validated_active_total
from task_usage.entitlement_policy import load_policy, policy_sha256
from task_usage.entitlements import dev9001_policy_version

ENV = "dev-9001"
DIRECT = "direct-no-backup"
SERVICES = {"backend", "worker", "edge", "supervisor", "router", "gateway", "m4"}
DOMAINS = {"database", "roles", "files", "objects", "jobs", "receipts", "config", "versions"}
INFLIGHT = {"rf_queued", "rf_running", "deliveries", "model_reservations", "delegations",
            "streams", "workspace_leases", "batch_tokens", "batch_unsettled", "worker_children",
            "worker_locks", "writers"}
SHA = re.compile("[a-f0-9]{64}")
IMAGE = re.compile("sha256:[a-f0-9]{64}")


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def fields(obj, required):
    require(isinstance(obj, dict) and set(obj) == set(required), "Unexpected or missing fields")


def digest(value):
    require(isinstance(value, str) and SHA.fullmatch(value) and value != "0" * 64, "Invalid SHA-256")
    return value


def unique(pairs):
    data = dict(pairs)
    require(len(pairs) == len(data), "Duplicate JSON key")
    return data


def read(path, expected):
    raw = runtime._private(path, 1024 * 1024)
    require(sha256(raw).hexdigest() == digest(expected), "Untrusted file")
    return raw


def document(path, expected):
    value = json.loads(read(path, expected), object_pairs_hook=unique)
    require(isinstance(value, dict), "Expected an object")
    return value


def http_mode(ticket):
    # An HTTP address alone cannot opt a release into plaintext.
    if "http_dev" in ticket:
        require(ticket["http_dev"] is True, "Invalid HTTP switch")
        return True
    return False


def origins(parent, agent, *, http_dev=False):
    pair = edge.validate_origins(parent, agent, http_dev=http_dev)
    require(not parent.endswith((".test:9001", ".invalid:9001", ".localhost:9001")), "Test site")
    return pair


def direct_mode(ticket):
    """Absence preserves the original checkpointed release contract."""
    if "update_mode" not in ticket:
        return False
    require(ticket["update_mode"] == DIRECT and ticket["environment"] == ENV
            and http_mode(ticket) and ticket["mode"] == "cpu"
            and type(ticket["existing_volumes"]) is int and ticket["existing_volumes"] == 21,
            "Direct update requires the existing 21-volume HTTP CPU site")
    origins(ticket["parent"], ticket["agent"], http_dev=True)
    return True


DIRECT_SERVICES = frozenset(("backend", "worker", "edge"))
DIRECT_TOOLS = frozenset("scripts/" + name + ".py" for name in (
    "dev9001_candidates", "dev9001_release", "dev9001_cutover", "dev9001_host",
    "dev9001_disk", "build_dev9001_web",
))


def image_services(ticket):
    return DIRECT_SERVICES if direct_mode(ticket) else SERVICES


def release_source(ticket):
    """Require a clean tree. An optional controller-only commit is pinned separately."""
    head = web.source_revision()
    require(not web.git("status", "--porcelain", "--untracked-files=normal"), "Dirty source")
    if "tool_revision" in ticket:
        require(direct_mode(ticket) and head == ticket["tool_revision"]
                and re.fullmatch("[a-f0-9]{40}", head), "Wrong direct controller")
        revision = ticket["revision"]
        require(re.fullmatch("[a-f0-9]{40}", revision)
                and web.git("rev-list", "--parents", "-n1", "HEAD").decode().split() == [head, revision],
                "Controller must directly follow the runtime revision")
        changes = web.git("diff", "--name-only", "--no-renames", "-z", revision, head).decode().split("\0")
        require(changes[-1] == "" and changes[:-1] and set(changes[:-1]) <= DIRECT_TOOLS,
                "Controller changed application files")
        return revision, web.git("rev-parse", "--verify", revision + "^{tree}").decode().strip()
    return head, web.git("rev-parse", "--verify", "HEAD^{tree}").decode().strip()


def verify_portals(bundles, ticket):
    extra = {"runtime_revision": ticket["revision"]} if "tool_revision" in ticket else {}
    web.verify(bundles, ticket["parent"], ticket["agent"], digest(ticket["web_sha256"]),
               http_dev=http_mode(ticket), **extra)


def image_ids(images, revision, tree, *, direct=False):
    fields(images, DIRECT_SERVICES if direct else SERVICES)
    # Multiple services can use the very same image. Do not resolve tags or pull.
    require(all(isinstance(x, str) and IMAGE.fullmatch(x) for x in images.values()), "Mutable image")
    fmt = ('{{.Id}} {{index .Config.Labels "org.opencontainers.image.revision"}} '
           '{{index .Config.Labels "com.nexpoly.source.tree"}}')
    for image in sorted(set(images.values())):
        row = scope.run("docker", "--host", "unix:///var/run/docker.sock",
                        "image", "inspect", "--format", fmt, image).strip()
        require(row == f"{image} {revision} {tree}", "Local image differs from release")


def assemble(ticket, dev_root, bundles, plan, policy):
    http_dev = http_mode(ticket)
    direct = direct_mode(ticket)
    fields(ticket, ("environment", "revision", "tree", "parent", "agent", "images", "scope_sha256",
                    "mode", "web_sha256", "plan_sha256", "policy_file_sha256", "existing_volumes")
           + (("http_dev",) if http_dev else ()) + (("update_mode",) if direct else ())
           + (("tool_revision",) if direct and "tool_revision" in ticket else ()))
    parent, agent = origins(ticket["parent"], ticket["agent"], http_dev=http_dev)
    require(ticket["environment"] == ENV and ticket["mode"] in ("gpu", "cpu"), "Wrong target")
    require(type(ticket["existing_volumes"]) is int and ticket["existing_volumes"] in (0, 21),
            "Unknown original storage")
    rev, tree = release_source(ticket)
    require((rev, tree) == (ticket["revision"], ticket["tree"]), "Unpinned source")
    live = scope.verify(dev_root, digest(ticket["scope_sha256"]), mode=ticket["mode"])
    image_ids(ticket["images"], rev, tree, direct=direct)
    verify_portals(bundles, ticket)
    # The plan has to identify A-T and the distinct, permanently closed control.
    roster = read(plan, ticket["plan_sha256"])
    require(len(roster) <= 65536, "Oversized roster")
    owners, control = runtime.read_roster(roster, ticket["plan_sha256"])
    media = {role: v["filesystem_uuid"] for role, v in json.loads(roster)["owners"].items()}
    reviewed = load_policy(document(policy, ticket["policy_file_sha256"]))
    require(reviewed["example"] is False, "Example policy")
    require(reviewed["version"] == dev9001_policy_version(owners=owners, control=control),
            "Policy differs from the 9001 roster or control")
    require(live == scope.verify(dev_root, ticket["scope_sha256"], mode=ticket["mode"]), "Baseline drift")
    return render_package(ticket, live, media, reviewed)


def render_package(ticket, live, media, reviewed):
    """Render verified inputs without host I/O. Host preflight still calls assemble."""
    parent, agent = ticket["parent"], ticket["agent"]
    http_dev = http_mode(ticket)
    old = {k: live["targets"][k]["id"] for k in scope.TARGETS}
    dependency = live["dependencies"][scope.DB]["id"]
    require(len({dependency, *old.values()}) == 4, "Shared target")
    base = {"NEXPOLY_DEV9001_RUNTIME": "1"}
    registry = {**base, "NEXPOLY_DEV9001_REGISTRY_SHA256": ticket["plan_sha256"]}
    sites = {runtime.PARENT: parent, runtime.AGENT: agent}
    if http_dev:
        sites["OPENSCIENCE_DEV9001_HTTP"] = "1"
    cpu = {"NVIDIA_VISIBLE_DEVICES": "void", "CUDA_VISIBLE_DEVICES": ""}
    return {
        "environment": ENV, "release": ticket, "default": "closed", "live_changes": False,
        "media_sha256": scope.digest(media), "policy_sha256": policy_sha256(reviewed),
        "gpu_granted": False, "activation_permitted": False,
        "old": {"targets": old, "observe_only": {scope.DB: dependency}, "revision": live["revision"],
                "workbench": live["workbench_revision"], "network_id": live["network_id"]},
        "edge": {v: edge.render(parent, agent, v, http_dev=http_dev) for v in ("closed", "rollback")},
        "router": {**({"http_dev": True} if http_dev else {}), "environment": ENV, "enabled": True, "quota_files": True, "assistant": True,
                   "mixed_gate": True, "startup_timeout_seconds": 30, "public_origin": agent,
                   "parent_origins": [parent], "ui_root": "/srv/dev9001/assistant-ui",
                   "socket_dir": "/run/dev9001", "registry_json": "/run/dev9001/plan.json",
                   "service_token_file": "/run/dev9001/router.key",
                   "supervisor_socket": "/run/dev9001/workspaces/supervisor.sock"},
        # No DSNs, keys, per-owner rows, device grants or inherited launcher environment.
        "environment_fragments": {
            "backend": {**runtime.required_settings(http_dev=http_dev), **sites, **registry, **cpu, "ALLOWED_ORIGINS": parent},
            "worker": dict(cpu), "edge": dict(cpu),
            "supervisor": {**cpu, **registry, **({"NEXPOLY_DEV9001_ADMISSION_PROBE": "1"} if http_dev else {})},
            "router": {**cpu, **registry, **sites},
            "gateway": {**base, **sites, **cpu, "OPENSCIENCE_M3_AUTH_SOCKET": "/run/dev9001/authority.sock",
                        "OPENSCIENCE_M3_GATEWAY_SOCKET": "/run/dev9001/assistant/gateway/gateway.sock",
                        "OPENSCIENCE_M3_INGRESS_KEY_FILE": "/run/dev9001/assistant/ingress.key",
                        "OPENSCIENCE_M3_GATEWAY_KEY_FILE": "/run/dev9001/gateway.key"},
            "m4": {**base, **cpu, "M4_LOCAL_MODEL": runtime.MODEL, "M4_LOCAL_MODEL_QUEUE": "1",
                   "M4_LOCAL_BATCH_SIZE": "2", "M4_PUBLIC_RESEARCH_PREFIX": "1",
                   "M4_MODEL_RECEIPTS": "/m4receipts/receipts.sqlite",
                   "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"},
        },
    }


def backup(row, kind, package):
    revision = package["release"]["revision"]
    fields(row, ("kind", "revision", "cutoff", "domains", "volumes"))
    require(row["kind"] == kind and row["revision"] == revision, "Backup target mismatch")
    cutoff = row["cutoff"]
    require(type(cutoff) is int and cutoff > 0, "Expected a positive cutoff in UTC microseconds")
    fields(row["domains"], DOMAINS)
    volumes = row["volumes"]
    if kind == "B0" and package["release"]["existing_volumes"] == 0:
        require(volumes == {}, "Unexpected original volumes")
    else:
        fields(volumes, runtime.ROLES)
    media = set()
    for item in volumes.values():
        fields(item, ("cutoff", "sha256", "filesystem_uuid", "generation"))
        uuid = item["filesystem_uuid"]
        require(runtime._uuid(uuid) and uuid not in media, "Repeated or invalid medium")
        media.add(uuid)
        require(type(item["generation"]) is int and item["generation"] >= 0, "Invalid generation")
    if media:
        require(scope.digest({k: item["filesystem_uuid"] for k, item in volumes.items()})
                == package["media_sha256"], "Volume does not match its registered owner")
    for item in row["domains"].values():
        fields(item, ("cutoff", "sha256"))
    for item in [*row["domains"].values(), *volumes.values()]:
        require(type(item["cutoff"]) is int and item["cutoff"] == cutoff, "Split cutoff")
        digest(item["sha256"])


def stopped(receipt, revision):
    status = receipt["status"]
    require(status["active_jobs_schema_version"] == 5 and validated_active_total(status, set()) == 0,
            "Pending or unknown platform work")
    drain = status["drain"]
    require(drain["enabled"] is True and drain["release_sha"] == revision
            and drain["activated_by"] == receipt["actor"] and isinstance(receipt["actor"], str)
            and receipt["actor"].strip(), "Wrong drain owner")
    fields(receipt["inflight"], INFLIGHT)
    require(all(type(v) is int and v == 0 for v in receipt["inflight"].values()), "Outstanding writers")


def direct_evidence(operation, package, receipt):
    """Bind a stopped site to its database and media without claiming recoverability."""
    common = {"environment", "operation", "package_sha256", "scope_sha256", "actor", "status",
              "inflight", "all_closed", "update_mode", "database_id", "database_oid",
              "observed_us", "volumes"}
    extra = ({"old_targets"} if operation == "deploy" else
             {"deploy_receipt_sha256", "compatible", "new_writers_stopped", "legacy_api_id",
              "rollback_web_sha256", "legacy_socket_check_sha256", "accept_cpu_degradation"})
    fields(receipt, common | extra)
    require(receipt["update_mode"] == DIRECT and receipt["database_id"] == package["old"]["observe_only"][scope.DB]
            and type(receipt["database_oid"]) is int and 0 < receipt["database_oid"] < 2**32
            and type(receipt["observed_us"]) is int and receipt["observed_us"] > 0,
            "Invalid direct update evidence")
    if operation == "L2":
        digest(receipt["deploy_receipt_sha256"])
    volumes = receipt["volumes"]
    fields(volumes, runtime.ROLES)
    media = {}
    for role, item in volumes.items():
        fields(item, {"filesystem_uuid", "generation"})
        uuid = item["filesystem_uuid"]
        require(runtime._uuid(uuid) and uuid not in media.values()
                and type(item["generation"]) is int and item["generation"] >= 0,
                "Invalid direct update volume")
        media[role] = uuid
    require(scope.digest(media) == package["media_sha256"], "Direct update storage changed")


def handover(operation, package, trusted, receipt):
    """Validate independently frozen evidence. Never infer a live grant from a receipt."""
    require(package["environment"] == ENV and package["default"] == "closed", "Invalid package")
    release = package["release"]
    http_dev = http_mode(release)
    parent, agent = origins(release["parent"], release["agent"], http_dev=http_dev)
    require(release["environment"] == ENV and release["mode"] in ("cpu", "gpu"), "Wrong environment")
    revision = release["revision"]
    require(re.fullmatch("[a-f0-9]{40}", revision), "Invalid release identity")
    result = {"operation": operation, "package_sha256": digest(trusted), "resume": False,
              "activation_permitted": False, "live_changes": False, "revision": revision}
    # Neither a broken model nor a missing backup may prevent an emergency closure.
    if operation == "L1":
        return {**result, "edge": edge.render(parent, agent, "closed", http_dev=http_dev), "authorization": "revoke-and-verify"}
    direct = direct_mode(release)
    if direct:
        result.update(update_mode=DIRECT, restore_database=False, backup_available=False)
    if operation == "L3":
        if direct:
            return {**result, "maintenance": True, "preserve": "live-data", "restore": "unavailable"}
        return {**result, "maintenance": True, "preserve": "B1", "restore": "independent-target-only"}
    require(operation in ("deploy", "L2"), "Unknown operation")
    require(receipt["environment"] == ENV and receipt["package_sha256"] == trusted
            and receipt["operation"] == operation, "Mismatched handover")
    stopped(receipt, revision)
    if direct:
        direct_evidence(operation, package, receipt)
    else:
        require("update_mode" not in receipt, "Wrong update mode")
        b0 = receipt["B0"]
        backup(b0, "B0", package)
    require(receipt["all_closed"] is True and receipt["scope_sha256"] == release["scope_sha256"],
            "Unverified access state or baseline")
    old = package["old"]["targets"]
    fields(old, scope.TARGETS)
    fields(package["old"]["observe_only"], {scope.DB})
    ids = [digest(old[k]) for k in (scope.API, scope.BATCH, scope.FRONTEND)]
    require(len(set(ids)) == 3 and digest(package["old"]["observe_only"][scope.DB]) not in ids,
            "Invalid recovery scope")
    if operation == "deploy":
        require(receipt["old_targets"] == package["old"]["targets"], "Old identity mismatch")
        return {**result, "maintenance": True, "old_targets": receipt["old_targets"],
                "edge": edge.render(parent, agent, "closed", http_dev=http_dev), "variant": "closed"}
    if not direct:
        b1 = receipt["B1"]
        backup(b1, "B1", package)
        require(b1["cutoff"] > b0["cutoff"] and receipt["parent_b0_sha256"] == scope.digest(b0),
                "B1 must follow its own B0")
        for role, before in b0["volumes"].items():
            after = b1["volumes"][role]
            require(after["filesystem_uuid"] == before["filesystem_uuid"]
                    and after["generation"] >= before["generation"], "Media change or generation regression")
    require(receipt["compatible"] is True and receipt["new_writers_stopped"] is True,
            "Keep maintenance for incompatible data or outstanding writers")
    degraded = release["mode"] == "cpu"
    require(not degraded or receipt.get("accept_cpu_degradation") is True, "Cannot assume GPU parity")
    # Legacy Vite points to the shared assistant. Keep it stopped. The rollback
    # portal still needs a verified adapter from platform.sock to the old API.
    require(receipt["rollback_web_sha256"] == digest(release["web_sha256"])
            and receipt["legacy_api_id"] == old[scope.API], "Mismatched legacy endpoint")
    adapter = digest(receipt["legacy_socket_check_sha256"])
    return {**result, "maintenance": True, "preserve": "live-data" if direct else "B1", "restore_database": False,
            "legacy_start_order": ids[:2], "keep_stopped": old[scope.FRONTEND],
            "cpu_degraded": degraded, "variant": "rollback", "legacy_socket_check_sha256": adapter,
            "edge": edge.render(parent, agent, "rollback", http_dev=http_dev)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    sub = parser.add_subparsers(dest="operation", required=True)
    prepare = sub.add_parser("stage", allow_abbrev=False)
    for flag in ("ticket", "dev-root", "web", "plan", "policy"):
        prepare.add_argument("--" + flag, type=Path, required=True)
    prepare.add_argument("--ticket-sha256", required=True)
    for operation in ("deploy", "L1", "L2", "L3"):
        action = sub.add_parser(operation, allow_abbrev=False)
        action.add_argument("--package", type=Path, required=True)
        action.add_argument("--package-sha256", required=True)
        if operation in ("deploy", "L2"):
            action.add_argument("--receipt", type=Path, required=True)
            action.add_argument("--receipt-sha256", required=True)
    args = parser.parse_args(argv)
    try:
        if args.operation == "stage":
            disk.admit(data_bytes=0)
            value = assemble(document(args.ticket, args.ticket_sha256), args.dev_root, args.web,
                             args.plan, args.policy)
        else:
            package = document(args.package, args.package_sha256)
            receipt = document(args.receipt, args.receipt_sha256) if hasattr(args, "receipt") else None
            value = handover(args.operation, package, args.package_sha256, receipt)
        print(json.dumps(value, sort_keys=True))
        return 0
    except (ValueError, TypeError, KeyError, AttributeError, OSError, RecursionError, ReleaseError,
            disk.DiskError, scope.ScopeError, subprocess.SubprocessError):
        print("9001 handover blocked. Keep the existing access and write fences.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
