#!/usr/bin/env python3
"""Switch only the pinned, closed dev-9001 stack. Default is a read-only inspection."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dev9001_release as r
from dev9001_host import BACK, CLOSED, NEW_API, NEW_WORKER, Host, SERVICES, private_dir
from dev9001_release import require, scope

OLD = set(scope.TARGETS)
NEW = {CLOSED, NEW_API, NEW_WORKER}
ROLLBACK = {BACK, scope.API, scope.BATCH}
ACTIONS = {
    "drain-old": ("original", "old-draining"),
    "freeze-old": ("old-draining", "old-off"),
    "deploy": ("old-off", "new-held"),
    "resume-new": ("new-held", "new-live"),
    "drain-new": ("new-live", "new-draining"),
    "freeze-new": ("new-draining", "new-off"),
    "L2": ("new-off", "rollback-held"),
    "resume-old": ("rollback-held", "rollback-live"),
    "drain-rollback": ("rollback-live", "rollback-draining"),
}
DIRECT_START_BYTES = 1024**3
START = {"deploy": (NEW_API, NEW_WORKER, CLOSED), "L2": (scope.API, scope.BATCH, BACK)}
STOP = {"freeze-old": (scope.FRONTEND, scope.BATCH, scope.API), "freeze-new": (CLOSED, NEW_WORKER, NEW_API)}
REDRAIN = {"drain-new": ("new-held", "resume-new"), "drain-rollback": ("rollback-held", "resume-old")}


def validate(inventory, package):
    base, ticket = inventory["scope"], package["release"]
    required = {"scope", "protected", "dev_root", "database_oid", "control_sha256", "ca_sha256",
                "package_sha256", "actor", "api_mounts", "candidates", "worker_login"}
    if r.direct_mode(ticket):
        required.add("candidate_plan_sha256")
        r.digest(inventory.get("candidate_plan_sha256"))
    r.fields(inventory, required)
    r.fields(inventory["protected"], {"9000", "9011"})
    r.fields(inventory["candidates"], SERVICES)
    r.fields(base["targets"], OLD)
    r.fields(base["dependencies"], {scope.DB})
    require(re.fullmatch("[a-z_][a-z0-9_]{0,62}", inventory["worker_login"])
            and inventory["worker_login"] not in ("postgres", "nexpoly_dev", "m2_admin")
            and type(inventory["database_oid"]) is int and 0 < inventory["database_oid"] < 2**32
            and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}", inventory["actor"]), "Control identity")
    if r.http_mode(ticket):
        r.origins(ticket["parent"], ticket["agent"], http_dev=True)
        require(inventory["ca_sha256"] is None, "HTTP cannot use a TLS inventory")
    else:
        r.digest(inventory["ca_sha256"])
    for pin in (*inventory["protected"].values(), inventory["control_sha256"],
                inventory["package_sha256"]):
        r.digest(pin)
    require(package["environment"] == ticket["environment"] == r.ENV and package["default"] == CLOSED
            and package["gpu_granted"] is False and package["activation_permitted"] is False
            and base["mode"] == ticket["mode"] == "cpu" and base["project"] == scope.PROJECT
            and ticket["scope_sha256"] == scope.digest(base)
            and package["old"]["targets"] == {k: v["id"] for k, v in base["targets"].items()}
            and package["old"]["observe_only"] == {scope.DB: base["dependencies"][scope.DB]["id"]}
            and package["old"]["network_id"] == base["network_id"], "Package does not match the CPU site")
    ids = [*package["old"]["targets"].values(), *package["old"]["observe_only"].values(),
           *inventory["candidates"].values()]
    require(len(set(map(r.digest, ids))) == 8, "Reused target")


def running(rows, *, parking=False, rollback=False):
    require(set(rows) == OLD | NEW | {BACK}, "Incomplete inventory")
    result = {}
    for role, row in rows.items():
        require(row["status"] in ("created", "exited", "running"), "Unstable service")
        if row["status"] == "running":
            require(row["health"] == "healthy" or (role in (BACK, CLOSED) and row["health"] is None)
                    or (parking and role in (CLOSED, NEW_WORKER))
                    or (rollback and role in (BACK, scope.BATCH)),
                    "Service not healthy")
            result[role] = row["started"]
    require(len(result.keys() & {scope.API, NEW_API}) <= 1
            and len(result.keys() & {scope.BATCH, NEW_WORKER}) <= 1
            and len(result.keys() & {scope.FRONTEND, CLOSED, BACK}) <= 1, "Overlapping owners")
    return result


def authorize(approval, action, state, receipt_pin, inventory_pin):
    keys = {"action", "state_sha256", "inventory_sha256", "receipt_sha256", "expires"}
    if "update_mode" in state:
        keys.add("update_mode")
        require(approval.get("update_mode") == state["update_mode"] == r.DIRECT, "Wrong update mode")
    r.fields(approval, keys)
    require(action in ACTIONS and approval["action"] == action
            and approval["state_sha256"] == scope.digest(state)
            and approval["inventory_sha256"] == inventory_pin
            and approval["receipt_sha256"] == receipt_pin
            and (action in START) == (receipt_pin is not None), "Wrong transition authorization")
    check_time(approval)


def check_time(approval):
    require(type(approval["expires"]) is int and time.time() < approval["expires"] <= time.time() + 900,
            "Approval expired or too long")


def save(path, state):
    # Only the complete prior or next checkpoint can survive a crash.
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.write(json.dumps(state, sort_keys=True).encode())
        tmp.flush()
        os.fsync(tmp.fileno())
    os.replace(tmp.name, path)
    fd = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def inspect_services(host, state=None):
    rows = host.containers()
    # An exited candidate is absent from the live set but may already have
    # written to the shared database. Check until the first deployment.
    if r.direct_mode(host.release) and (state is None or state["phase"] in ("original", "old-draining")
                                        or (state["phase"] == "old-off" and not state["pending"])):
        require(all(rows[k]["status"] == "created" and rows[k]["started"] == "0001-01-01T00:00:00Z"
                    for k in SERVICES), "Candidate has already started")
    return rows


def initial(host, inventory_pin):
    live = running(inspect_services(host))
    require(live == {k: v["started"] for k, v in host.base["targets"].items()}, "Wrong initial state")
    state = {"inventory_sha256": inventory_pin, "phase": "original", "running": live, "pending": None,
             "drain": None, "history": []}
    if r.direct_mode(host.release):
        state["update_mode"] = r.DIRECT
    return state


def direct_checkpoint(receipt, receipt_pin):
    require(receipt["operation"] == "deploy" and receipt["update_mode"] == r.DIRECT,
            "Wrong direct update receipt")
    return {"receipt_sha256": r.digest(receipt_pin), "observed_us": receipt["observed_us"],
            "generations": {k: v["generation"] for k, v in receipt["volumes"].items()}}


def check_mode(state, ticket, *, closing=False, directory=None):
    if r.direct_mode(ticket):
        require(state.get("update_mode") == r.DIRECT and not {"B0", "B1"} & state.keys(),
                "Expected direct checkpoint")
        # Never reopen writes from an incomplete journal. Re-draining a live
        # service and parking it must still be possible after a failed start.
        if closing:
            return
        pending = state["pending"] or {}
        starting = pending.get("action") == "deploy"
        before_deploy = state["phase"] == "old-off" and pending.get("action") not in ("deploy", "freeze-new")
        if state["phase"] in ("original", "old-draining") or before_deploy:
            require("direct_deploy" not in state, "Unexpected earlier direct update")
            return
        prior = state.get("direct_deploy")
        r.fields(prior, {"receipt_sha256", "observed_us", "generations"})
        r.fields(prior["generations"], r.runtime.ROLES)
        require(type(prior["observed_us"]) is int and 0 < prior["observed_us"] <= time.time_ns() // 1000
                and all(type(g) is int and g >= 0 for g in prior["generations"].values()),
                "Incomplete direct update checkpoint")
        pins = ([pending["receipt_sha256"]] if starting else
                [event["receipt_sha256"] for event in state["history"]
                 if event.get("action") == "deploy" or event.get("interrupted") == "deploy"])
        require(pins == [r.digest(prior["receipt_sha256"])], "Direct update receipt changed")
        if directory is not None:
            receipt = r.document(directory / "deploy.json", prior["receipt_sha256"])
            require(prior == direct_checkpoint(receipt, prior["receipt_sha256"]),
                    "Direct update checkpoint differs from receipt")
    else:
        require("update_mode" not in state and "direct_deploy" not in state, "Unexpected direct checkpoint")


def owned(status, host, expected, *, idle=True):
    require(status["active_jobs_schema_version"] == 5, "Unexpected status schema")
    count = r.validated_active_total(status, set())
    drain = status["drain"]
    require(drain["enabled"] is True and drain["activated_by"] == host.inventory["actor"]
            and drain["release_sha"] == host.release["revision"] and drain["activated_at"] and drain["updated_at"]
            and (expected is None or drain == expected) and (not idle or count == 0), "Drain or work changed")
    return drain


def handover(action, host, state, receipt):
    handoff = r.handover(action, host.package, host.inventory["package_sha256"], receipt)
    require(receipt["actor"] == host.inventory["actor"]
            and scope.digest(receipt["status"]) == state["status_sha256"], "Unrelated drain receipt")
    if r.direct_mode(host.release):
        require(receipt["database_oid"] == host.inventory["database_oid"]
                and state["frozen_us"] <= receipt["observed_us"] <= time.time_ns() // 1000,
                "Direct update database or freeze changed")
        if action == "L2":
            prior = state["direct_deploy"]
            require(receipt["deploy_receipt_sha256"] == prior["receipt_sha256"]
                    and receipt["observed_us"] > prior["observed_us"]
                    and all(row["generation"] >= prior["generations"][role]
                            for role, row in receipt["volumes"].items()), "Unrelated direct update or older media")
    else:
        kind = "B0" if action == "deploy" else "B1"
        require(state["frozen_us"] <= receipt[kind]["cutoff"] <= time.time_ns() // 1000, "Wrong backup epoch")
        if action == "L2":
            require(state["B0"] == scope.digest(receipt["B0"]), "Unrelated B0 or adapter")
    if action == "L2":
        require(handoff["legacy_socket_check_sha256"] == scope.digest(host.bridge), "Unrelated B0 or adapter")


def execute(host, state, action, approval, receipt, receipt_pin, persist, *, capacity=None):
    check_mode(state, host.release, closing=action in REDRAIN or action == "freeze-new")
    before, after = ACTIONS[action]
    # A healthy new API may be parked under its original drain, even if the
    # portal failed smoke checks. L2 still needs a fresh handover.
    pending = (state["pending"] or {}).get("action")
    park = action == "freeze-new" and state["phase"] in ("new-held", "old-off") and (
        pending in ("deploy", "freeze-new") or (pending is None and state["phase"] == "new-held"))
    attempt = {"action": action, "receipt_sha256": receipt_pin}
    interrupted = action in REDRAIN and REDRAIN[action] == (state["phase"], pending)
    require((state["phase"] == before and state["pending"] in (None, attempt)) or park or interrupted,
            "Unexpected phase or pending action")
    host.preflight(state["phase"] == "original")
    actor = host.inventory["actor"]
    if action in START:
        handover(action, host, state, receipt)
        if action == "deploy":
            if r.direct_mode(host.release):
                state["direct_deploy"] = direct_checkpoint(receipt, receipt_pin)
            else:
                state["B0"] = scope.digest(receipt["B0"])

    def observe():
        rows = inspect_services(host, state)
        # A failed worker/edge may already have exited. A different start
        # time or a missing API still blocks all recovery operations.
        if action in REDRAIN or action == "freeze-new":
            for role in ((BACK, scope.BATCH) if action == "drain-rollback" else (CLOSED, NEW_WORKER)):
                if rows[role]["status"] == "exited" and role in state["running"]:
                    require(rows[role]["started"] == state["running"][role], "Unrelated exit")
                    # A deliberate stop is reconciled by its own checkpoint.
                    if role != state.get("changing", {}).get("role"):
                        del state["running"][role]
        return running(rows, parking=action in ("drain-new", "freeze-new"),
                       rollback=action == "drain-rollback")

    def check():
        require(observe() == state["running"], "Startup generation or service set changed")
        if capacity is None:
            r.disk.admit(data_bytes=0)
        else:
            capacity.check()
        check_time(approval)

    def change(role, start):
        check()
        if not start and role not in state["running"]:
            # A same-generation exit can occur between status() and check().
            return
        host.fence(state["drain"], closed=action != "freeze-old")
        if role in (scope.BATCH, NEW_WORKER) and start:
            host.worker_stopped()
        state["changing"] = {"role": role, "start": start}
        persist(state)
        if capacity is not None:
            capacity.check(remaining_docker_bytes=DIRECT_START_BYTES)
        check_time(approval)
        host.change(role, start)
        current = observe()
        wanted = dict(state["running"])
        if start:
            wanted[role] = current[role]
        else:
            del wanted[role]
        require(current == wanted, "Unconfirmed container transition")
        state["running"] = current
        del state["changing"]
        persist(state)

    if step := state.get("changing"):
        # A client timeout is not proof of failure. Accept only the exact
        # checkpoint or the single intended transition, never another restart.
        role = step["role"]
        require(state["pending"] == attempt or (park and pending == "deploy" and step["start"]
                and role in (CLOSED, NEW_WORKER)), "Finish the pending step first")
        actual = observe()
        expected = dict(state["running"])
        if step["start"]:
            if role in actual:
                expected[role] = actual[role]
        elif role not in actual:
            del expected[role]
        require(actual == expected, "Other service changed")
        host.fence(state["drain"], closed=action != "freeze-old")
        state["running"] = actual
        del state["changing"]
        persist(state)
    if park and pending == "deploy":
        require(NEW_API in state["running"], "Missing status authority")
        if r.direct_mode(host.release):
            state["history"].append({"interrupted": "deploy", "receipt_sha256": state["pending"]["receipt_sha256"]})
    check()
    if interrupted:
        # Resume may have committed before the worker lost its heartbeat.
        # Persist the new pending action and its starting row together. A
        # restart must never mistake the resume COMMIT for a drain COMMIT.
        txn = state.pop("transaction", None)
        live = host.current_drain()
        if live == state["drain"] and (not txn or txn["before"] == live):
            state["transaction"] = {"before": live, "after": live}
        else:
            require(txn and state["drain"] == txn["before"] and live == txn["after"]
                    and live["enabled"] is False, "Unrelated write resumption")
            state.update(drain=None, opened=live)
        state["history"].append({"interrupted": pending, "row_sha256": scope.digest(live)})
        state["phase"] = before
    state["pending"] = attempt
    persist(state)

    def checkpoint(old, new):
        if action in REDRAIN:
            require(old == state["opened"], "Write control changed before re-drain")
        state["transaction"] = {"before": old, "after": new}
        persist(state)
        if capacity is not None:
            capacity.check(remaining_docker_bytes=DIRECT_START_BYTES)
        check_time(approval)

    committed = False
    if txn := state.get("transaction"):
        current = host.current_drain()
        require(current in (txn["before"], txn["after"]), "Unknown control transaction")
        committed = current == txn["after"]
    if action.startswith("drain-"):
        api = NEW_API if action == "drain-new" else scope.API
        if not committed:
            status = host.status(api)
            require(status["active_jobs_schema_version"] == 5 and status["drain"]["enabled"] is False,
                    "Existing maintenance")
            r.validated_active_total(status, set())
            if action in REDRAIN:
                require(status["drain"] == state["opened"], "Unexpected open epoch")
            check()
            host.fence(None, action="drain", actor=actor, checkpoint=checkpoint)
        state["drain"] = owned(host.status(api), host, state["transaction"]["after"], idle=False)
        state.pop("opened", None)
    elif action in STOP:
        edge, worker, api = STOP[action]
        require((api in state["running"] or (not state["running"] and "status_sha256" in state))
                and state["running"].keys() <= set(STOP[action]),
                "Missing API or unexpected writer")
        for role in (edge, worker, api):
            if role in state["running"]:
                status = host.status(api)
                owned(status, host, state["drain"])
                if role == api:
                    host.worker_stopped()
                    state["status"] = status
                    state["status_sha256"] = scope.digest(status)
                change(role, False)
        state["frozen_us"] = time.time_ns() // 1000
    elif action in START:
        api, worker, edge = START[action]
        require(state["running"].keys() <= set(START[action]), "Unexpected writer")
        for role in (api, worker, edge):
            starting = role not in state["running"]
            if starting and role != api:
                owned(host.status(api), host, state["drain"])
            if starting and role == edge:
                host.worker_ready(worker)
            if role == BACK:
                # Recheck even when reconciling an interrupted edge start.
                # The old API cannot enforce the dedicated quota.
                check()
                host.rollback_accounts()
                if starting:
                    check()
                    host.fence(state["drain"], closed=True)
                    if capacity is not None:
                        capacity.check(remaining_docker_bytes=DIRECT_START_BYTES)
                    check_time(approval)
                    host.bridge_up(start=not state.get("bridge"))
                    state["bridge"] = scope.digest(host.bridge)
                    persist(state)
            if starting:
                change(role, True)
        host.smoke(edge)
        owned(host.status(api), host, state["drain"])
    else:
        api, worker, edge = START["deploy" if action == "resume-new" else "L2"]
        require(state["running"].keys() == {api, worker, edge}, "Incomplete release")
        host.smoke(edge)
        if not committed:
            owned(host.status(api), host, state["drain"])
        if action == "resume-old":
            host.rollback_accounts()
        if not committed:
            check()
            host.fence(state["drain"], action="resume", closed=True, checkpoint=checkpoint)
        state["drain"] = None
        require(host.status(api)["drain"] == state["transaction"]["after"]
                and state["transaction"]["after"]["enabled"] is False, "Unconfirmed write resumption")
        state["opened"] = state["transaction"]["after"]
        host.worker_ready(worker, resumed=True)
    check()
    host.fence(state["drain"], closed=after not in ("old-draining", "old-off"))
    state.pop("transaction", None)
    state["history"].append({**attempt, "at_us": time.time_ns() // 1000, "approval": scope.digest(approval)})
    state.update(phase=after, pending=None)
    persist(state)


def lock_path():
    runtime = Path(f"/run/user/{os.getuid()}")
    private_dir(runtime)
    return runtime / "nexpoly-dev9001-cutover.lock"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--inventory-sha256", required=True)
    parser.add_argument("--apply", choices=tuple(ACTIONS))
    parser.add_argument("--approval-sha256")
    args = parser.parse_args(argv)
    root = args.directory
    try:
        os.umask(0o077)
        require(bool(args.apply) == bool(args.approval_sha256), "Explicit action and approval required")
        private_dir(root)
        inv = r.document(root / "inventory.json", args.inventory_sha256)
        package = r.document(root / "package.json", inv["package_sha256"])
        validate(inv, package)
        host = Host(root, inv, package)
        path = root / "state.json"
        with os.fdopen(os.open(lock_path(), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            state = (json.loads(r.runtime._private(path, 65536), object_pairs_hook=r.unique)
                     if os.path.lexists(path) else initial(host, args.inventory_sha256))
            require(state["inventory_sha256"] == args.inventory_sha256, "Wrong inventory")
            # Never let a changed credential or missing plan block re-draining
            # the new site or parking it. Forward transitions require the seal.
            if r.direct_mode(host.release) and args.apply in (None, "drain-old", "freeze-old", "deploy", "resume-new"):
                from dev9001_candidates import verify_handoff
                verify_handoff(root, inv, package, require_created=state["phase"] in ("original", "old-draining"))
            check_mode(state, package["release"], closing=args.apply in REDRAIN or args.apply == "freeze-new",
                       directory=root)
            if args.apply:
                approval = r.document(root / "approval.json", args.approval_sha256)
                pin = approval["receipt_sha256"]
                authorize(approval, args.apply, state, pin, args.inventory_sha256)
                receipt = r.document(root / (args.apply + ".json"), pin) if pin else None
                params = (host, state, args.apply, approval, receipt, pin, lambda s: save(path, s))
                # Keep the emergency stop path independent of startup headroom.
                if r.direct_mode(host.release) and (args.apply in START or args.apply.startswith("resume-")):
                    with r.disk.monitor_direct(host.release, docker_bytes=DIRECT_START_BYTES) as capacity:
                        execute(*params, capacity=capacity)
                else:
                    execute(*params)
            else:
                host.preflight(state["phase"] == "original")
                if state["pending"]:
                    print(json.dumps({"pending": state["pending"], "state_sha256": scope.digest(state),
                                      "writes_blocked": host.current_drain()["enabled"],
                                      "requires_reconciliation": True}, sort_keys=True))
                    return 1
                require(running(inspect_services(host, state)) == state["running"], "State drift")
                host.fence(state["drain"], closed=state["phase"] not in ("original", "old-draining", "old-off"))
            print(json.dumps({"phase": state["phase"], "pending": state["pending"],
                              "update_mode": state.get("update_mode", "checkpointed"),
                              "state_sha256": scope.digest(state), "applied": args.apply,
                              "legacy_socket_check_sha256": scope.digest(host.bridge)}, sort_keys=True))
        return 0
    except Exception:
        # SQL, Docker stderr, environment values and the receipt may be sensitive.
        print("9001 transition unconfirmed. Check the checkpoint, drain and service identities. "
              "Do not assume traffic resumed or any step was undone.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
