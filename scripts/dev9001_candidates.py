"""Offline CLI and separately gated API for creating four stopped 9001 HTTP candidates."""

from __future__ import annotations

import argparse
import fcntl
import http.client
import json
import os
import re
import secrets
import socket
import struct
import sys
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dev9001_host as h
import dev9001_release as r
import rollback_bridge
from dev9001_cutover import save
from dev9001_release import require, runtime, scope
from psycopg.conninfo import conninfo_to_dict

API_MOUNTS = {"/app/model", "/app/database", "/app/backend/data"}
ATTEMPT = "com.nexpoly.dev9001.create"
ENGINE = "/v1.44/containers/"
SERVICE_DSN = runtime.DSNS["service"]
HEALTH = """import http.client,json,socket,sys
c=http.client.HTTPConnection("localhost", timeout=5)
c.sock=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
c.sock.settimeout(5)
c.sock.connect("/run/dev9001/platform.sock")
c.request("GET","/health",headers={"Host":%r,"X-Forwarded-Host":%r,"X-Forwarded-Proto":"http","X-Forwarded-Port":"9001"})
v=c.getresponse()
sys.exit(0 if v.status==200 and json.loads(v.read(65537))=={"status":"ok"} else 1)"""


@dataclass(frozen=True)
class Prepared:
    """A plan can be saved for review. The credentials stay in memory only."""

    raw: bytes = field(repr=False)
    _api: tuple[tuple[str, str], ...] = field(repr=False)
    _worker: str = field(repr=False)

    @property
    def plan(self):
        return json.loads(self.raw)

    def request(self, role):
        """For a separately gated local adapter only. Never log the returned body."""
        item = self.plan["templates"][role]
        body = item["body_template"]
        private = (
            dict(self._api) if role == h.NEW_API else ({SERVICE_DSN: self._worker} if role == h.NEW_WORKER else {})
        )
        r.fields(private, item["required_private_env"])
        body["Env"].extend(f"{key}={private[key]}" for key in sorted(private))
        return item["name"], body


def _package(root, package, base):
    ticket = package["release"]
    direct = r.direct_mode(ticket)
    r.fields(
        ticket,
        (
            "environment",
            "revision",
            "tree",
            "parent",
            "agent",
            "images",
            "scope_sha256",
            "mode",
            "web_sha256",
            "plan_sha256",
            "policy_file_sha256",
            "existing_volumes",
            "http_dev",
        )
        + (("update_mode",) if direct else ())
        + (("tool_revision",) if direct and "tool_revision" in ticket else ()),
    )
    require(
        r.http_mode(ticket)
        and ticket["environment"] == r.ENV
        and ticket["mode"] == "cpu"
        and ticket["existing_volumes"] == 21
        and type(ticket["existing_volumes"]) is int
        and base["mode"] == "cpu"
        and base["project"] == scope.PROJECT
        and base["schema_version"] == 2
        and scope.digest(base) == ticket["scope_sha256"],
        "Wrong candidate scope",
    )
    parent, agent = r.origins(ticket["parent"], ticket["agent"], http_dev=True)
    r.fields(ticket["images"], r.image_services(ticket))
    for image in ticket["images"].values():
        require(r.IMAGE.fullmatch(image) and r.digest(image[7:]), "Expected immutable images")
    require((ticket["revision"], ticket["tree"]) == r.release_source(ticket), "Source drift")
    r.verify_portals(root / "web", ticket)
    plan = r.read(root / "inputs/plan.json", ticket["plan_sha256"])
    require(len(plan) <= 65536, "Oversized roster")
    owners, control = runtime.read_roster(plan, ticket["plan_sha256"])
    media = {k: v["filesystem_uuid"] for k, v in json.loads(plan)["owners"].items()}
    reviewed = r.load_policy(r.document(root / "inputs/policy.json", ticket["policy_file_sha256"]))
    require(
        reviewed["example"] is False
        and reviewed["version"] == r.dev9001_policy_version(owners=owners, control=control),
        "Invalid roster policy",
    )
    require(
        scope.digest(package) == scope.digest(r.render_package(ticket, base, media, reviewed)),
        "Staged package differs from its inputs",
    )
    for name in (h.CLOSED, h.BACK):
        require(
            runtime._private(root / (name + ".conf"), 65536) == package["edge"][name].encode(),
            "Changed edge configuration",
        )
    old = base["targets"][scope.API]
    return rollback_bridge.contract(
        parent, agent, old["id"], old["image"], base["revision"], root / h.BACK / "platform.sock", http_dev=True
    )


def _inventory(root, inv, legacy_mounts):
    # Only the two values produced *after* review and creation are absent.
    r.fields(
        inv,
        (
            "scope",
            "protected",
            "dev_root",
            "database_oid",
            "control_sha256",
            "ca_sha256",
            "actor",
            "api_mounts",
            "worker_login",
        ),
    )
    r.fields(inv["protected"], ("9000", "9011"))
    r.fields(inv["api_mounts"], API_MOUNTS)
    base = inv["scope"]
    r.fields(base["targets"], scope.TARGETS)
    r.fields(base["dependencies"], (scope.DB,))
    ids = {r.digest(row["id"]) for row in [*base["targets"].values(), base["dependencies"][scope.DB]]}
    require(
        len(ids) == 4
        and inv["ca_sha256"] is None
        and type(inv["database_oid"]) is int
        and 0 < inv["database_oid"] < 2**32
        and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}", inv["actor"]),
        "Invalid source inventory",
    )
    for pin in (*inv["protected"].values(), base["network_id"], inv["control_sha256"]):
        r.digest(pin)
    dev = Path(inv["dev_root"])
    require(dev.is_dir() and dev.resolve(strict=True) == dev, "Invalid development root")
    if legacy_mounts is None:
        legacy_mounts = json.loads(
            runtime._private(root.parent / "legacy-api-mounts.json", 65536), object_pairs_hook=r.unique
        )
    require(
        scope.check_mounts(scope.API, legacy_mounts, dev, None) == base["targets"][scope.API]["mounts_sha256"],
        "Unpinned API mounts",
    )
    sources = {m["Destination"]: m["Source"] for m in legacy_mounts if not m["RW"]}
    require(all(sources.get(k) == v for k, v in inv["api_mounts"].items()), "Changed API sources")
    for item in [*inv["api_mounts"].values(), dev / ".runtime/state/monomer-polymerization-batch"]:
        path = Path(item)
        require(
            path.is_dir() and not root.parent.is_relative_to(path) and not path.is_relative_to(root.parent),
            "Unsafe application mount",
        )


def _credentials(root, inv, api, dsns_sha256):
    dsns = r.document(root.parent / "separate/api-dsns.json", dsns_sha256)
    r.fields(dsns, runtime.DSNS.values())
    runtime.validate_environment({**api, **dsns})
    control = r.document(root / "control.json", inv["control_sha256"])
    r.fields(control, ("user", "password"))
    identities = [control]
    for value in dsns.values():
        opts = conninfo_to_dict(value)
        require(
            not set(opts) - {"user", "password", "host", "port", "dbname", "sslmode"}
            and not any(ch in value for ch in "\0\n\r"),
            "Invalid connection options",
        )
        identities.append(opts)
    require(
        len({x["user"] for x in identities}) == len({x["password"] for x in identities}) == 5
        and all(
            re.fullmatch("[a-z_][a-z0-9_]{0,62}", x["user"])
            and not x["user"].startswith(("pg_", "m2_"))
            and x["user"] not in ("postgres", "nexpoly_dev", "nexpoly_api", "nexpoly_service", "nexpoly_auth")
            and isinstance(x["password"], str)
            and x["password"]
            for x in identities
        ),
        "Expected five separate logins",
    )
    worker = conninfo_to_dict(dsns[SERVICE_DSN])
    require(worker["user"] == inv["worker_login"], "Wrong Worker login")
    password = worker["password"].replace("\\", "\\\\").replace(":", "\\:")
    line = f"lab-postgres:5432:nexpoly_dev:{worker['user']}:{password}\n"
    require(runtime._private(root / "inputs/worker.pgpass", 65536) == line.encode(), "Invalid Worker passfile")
    keys = [runtime._private(root / "inputs" / name, 257).removesuffix(b"\n") for name in h.API_INPUTS[2:]]
    require(
        len(set(keys)) == 3 and all(re.fullmatch(rb"[a-zA-Z0-9_-]{32,256}", key) for key in keys),
        "Invalid service credentials",
    )
    # A change in any secret invalidates the reviewed offline plan. Avoid
    # publishing per-password digests or embedding secret values in it.
    inputs_sha256 = sha256(dsns_sha256.encode() + b"\0" + b"\0".join(keys)).hexdigest()
    return tuple(dsns.items()), inputs_sha256


def _mounts(root, role, inv):
    if role in (h.CLOSED, h.BACK):
        paths = {
            "/run/dev9001": root / role,
            "/srv/dev9001/www": root / "web",
            "/etc/nginx/nginx.conf": root / (role + ".conf"),
        }
        writable = set()
    else:
        paths = {h.BATCH_DATA: Path(inv["dev_root"]) / ".runtime/state/monomer-polymerization-batch"}
        writable = {h.BATCH_DATA}
        if role == h.NEW_API:
            paths.update({"/run/dev9001": root / h.CLOSED, "/run/dev9001-control": root / "control"})
            writable.update(("/run/dev9001", "/run/dev9001-control"))
            paths.update({"/run/dev9001/" + name: root / "inputs" / name for name in h.API_INPUTS})
            paths.update(inv["api_mounts"])
        else:
            paths.update({"/run/" + name: root / "inputs" / name for name in ("worker.pgpass", "policy.json")})
    return [
        {
            "Type": "bind",
            "Source": str(source),
            "Target": target,
            "ReadOnly": target not in writable,
            "BindOptions": {"Propagation": "rprivate"},
        }
        for target, source in paths.items()
    ]


def _template(root, role, inv, package, pin):
    edge = role in (h.CLOSED, h.BACK)
    private = (
        sorted(runtime.DSNS.values()) if role == h.NEW_API else ([SERVICE_DSN] if role == h.NEW_WORKER else [])
    )
    env = h.flags(role, package, inv)
    command = h.COMMAND[role]
    labels = {"com.nexpoly.dev9001.role": role, "com.nexpoly.dev9001.package": pin}
    host = {
        "Runtime": "runc",
        "IpcMode": "private",
        "NetworkMode": "bridge" if edge else scope.NETWORK,
        "Mounts": _mounts(root, role, inv),
        "Tmpfs": {"/tmp": "rw,nosuid,nodev,size=256m,mode=1777"},
        "LogConfig": {"Type": "none", "Config": {}},
        "PortBindings": h.HTTPS if edge else {},
        "ReadonlyRootfs": True,
        "CapDrop": ["ALL"],
        "Devices": [],
        "DeviceRequests": [],
        "Privileged": False,
        "RestartPolicy": {"Name": "no"},
        "PublishAllPorts": False,
        "AutoRemove": False,
    }
    body = {
        "Image": package["release"]["images"][h.SERVICES[role]],
        "User": f"{os.getuid()}:{os.getgid()}",
        "Entrypoint": command[:1],
        "Cmd": command[1:],
        "Labels": labels,
        "HostConfig": host,
        "ExposedPorts": {"9001/tcp": {}} if edge else {},
        "Env": sorted(f"{k}={v}" for k, v in env.items() if k not in private),
    }
    if edge:
        body["Healthcheck"] = {"Test": ["NONE"]}
    else:
        name = urlsplit(package["release"]["parent"]).netloc
        test = ["python", "-IB", "-c", HEALTH % (name, name)] if role == h.NEW_API else command + ["--healthcheck"]
        body["WorkingDir"] = "/app/backend"
        body["Healthcheck"] = {
            "Test": ["CMD", *test],
            "Interval": 10_000_000_000,
            "Retries": 6,
            "StartPeriod": 30_000_000_000,
            "Timeout": 8_000_000_000,
        }
    return {"name": "dev9001-" + pin[:12] + "-" + role, "required_private_env": private, "body_template": body}


def prepare(directory: Path, package_sha256: str, inventory_sha256: str, dsns_sha256: str, *, legacy_mounts=None):
    """Validate the trusted stage output and private inputs without opening any service."""
    r.disk._require_operator()
    for path in (
        directory.parent,
        directory,
        directory.parent / "separate",
        directory / "inputs",
        directory / "inputs/assistant",
        directory / "control",
        directory / h.CLOSED,
        directory / h.BACK,
    ):
        h.private_dir(path)
    require(
        not directory.is_relative_to(r.ROOT)
        and len(os.fsencode(directory / "control/status.sock")) <= 107
        and not any(os.path.lexists(directory / p) for p in ("inventory.json", "state.json")),
        "Expected a new private release",
    )
    for name in ("control", h.CLOSED, h.BACK):
        require(not any((directory / name).iterdir()), "Expected empty socket directories")
    package = r.document(directory / "package.json", package_sha256)
    inv = r.document(directory.parent / "inventory.partial.json", inventory_sha256)
    _inventory(directory, inv, legacy_mounts)
    bridge = _package(directory, package, inv["scope"])
    dsns, inputs_sha256 = _credentials(directory, inv, h.flags(h.NEW_API, package, inv), dsns_sha256)
    templates = {role: _template(directory, role, inv, package, package_sha256) for role in h.SERVICES}
    plan = {
        "environment": r.ENV,
        "package_sha256": package_sha256,
        "partial_inventory_sha256": inventory_sha256,
        "legacy_socket_check_sha256": scope.digest(bridge),
        "private_inputs_sha256": inputs_sha256,
        "templates": templates,
        "can_submit": False,
        "created": False,
        "started": False,
    }
    raw = (json.dumps(plan, sort_keys=True, indent=2) + "\n").encode()
    return Prepared(raw, dsns, h.flags(h.NEW_WORKER, package, inv)[SERVICE_DSN])


def _engine(identifier, body=None):
    """The only mutating route is create. Never send credentials in arguments, errors or logs."""
    if body is None:
        method, path, expected = "GET", ENGINE + r.digest(identifier) + "/json", 200
    else:
        require(
            re.fullmatch(r"dev9001-[0-9a-f]{12}-(new-api|new-worker|closed|rollback)", identifier),
            "Unexpected candidate name",
        )
        method, path, expected = "POST", ENGINE + "create?name=" + identifier, 201
    conn = http.client.HTTPConnection("localhost", timeout=30)
    conn.set_debuglevel(0)
    conn.auto_open = False
    try:
        conn.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        conn.sock.settimeout(30)
        conn.sock.connect("/var/run/docker.sock")
        _, uid, _ = struct.unpack("3i", conn.sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        require(uid == 0, "Unexpected engine")
        data = json.dumps(body).encode() if body is not None else None
        conn.request(method, path, body=data, headers={"Content-Type": "application/json", "Connection": "close"})
        with conn.getresponse() as response:
            require(response.status == expected, "Unexpected engine response")
            raw = response.read(1024 * 1024 + 1)
            require(len(raw) <= 1024 * 1024, "Oversize response")
            return json.loads(raw, object_pairs_hook=r.unique)
    except Exception:  # noqa: BLE001 - engine diagnostics can include private input.
        raise RuntimeError("Unconfirmed candidate operation. Reconcile the private journal.") from None
    finally:
        conn.close()


def _find(name):
    # A matching name alone never authorizes adopting or replacing a container.
    output = h.docker("ps", "--all", "--no-trunc", "--filter", f"name=^/{name}$", "--format", "{{.ID}}")
    return r.digest(output) if output else None


def _created(directory, inv, package, prepared, journal, role, cid):
    name, body = prepared.request(role)
    current = _engine(cid)
    config = current["Config"]
    state = current["State"]
    require(
        current["Id"] == cid
        and current["Name"] == "/" + name
        and current["Image"] == body["Image"]
        and config["Labels"].get(ATTEMPT) == journal["attempt"]
        and state["Status"] == "created"
        and state["Running"] is False
        and state["Pid"] == 0
        and state["StartedAt"] == "0001-01-01T00:00:00Z"
        and not current["NetworkSettings"].get("Ports")
        and not config.get("Volumes")
        and all(config["Healthcheck"].get(k) == v for k, v in body["Healthcheck"].items()),
        "Unexpected candidate identity, health command or state",
    )
    # Compare protected values in memory only. No Docker CLI argument receives a DSN.
    flags = h.flags(role, package, inv)
    flags.pop(SERVICE_DSN, None)
    keys = set(runtime.DSNS.values()) | set(flags)
    actual = [value for value in config["Env"] if value.split("=", 1)[0] in keys]
    require(sorted(actual) == sorted(body["Env"]), "Candidate environment changed")
    row = h.inspect_candidate(role, cid, flags)
    if role == h.NEW_WORKER:
        row["flags"] = [v for v in actual if v.startswith(SERVICE_DSN + "=")] + row["flags"]
    inventory = {**inv, "package_sha256": prepared.plan["package_sha256"], "candidates": {role: cid}}
    require(
        h.check_candidate(row, role, inventory, package, directory) == "created" and not row["live"],
        "Candidate must remain unpublished and stopped",
    )


def _checkpoint(path, plan_sha256):
    if not os.path.lexists(path):
        return {
            "plan_sha256": plan_sha256,
            "attempt": secrets.token_hex(32),
            "ids": {},
            "pending": None,
            "pending_id": None,
        }
    state = json.loads(runtime._private(path, 4096), object_pairs_hook=r.unique)
    # Warnings may contain private input. Retain only a durable refusal, even
    # when an otherwise valid container is found under the pending name.
    require("engine_warning" not in state, "Engine warning requires independent review")
    r.fields(state, {"plan_sha256", "attempt", "ids", "pending", "pending_id"})
    ids = state["ids"]
    roles = list(h.SERVICES)
    require(
        state["plan_sha256"] == plan_sha256
        and r.digest(state["attempt"])
        and isinstance(ids, dict)
        and set(ids) == set(roles[: len(ids)])
        and len({r.digest(v) for v in ids.values()}) == len(ids)
        and (
            state["pending_id"] is None or (state["pending"] and r.digest(state["pending_id"]) not in ids.values())
        )
        and (state["pending"] is None or state["pending"] in roles[len(ids) : len(ids) + 1]),
        "Unexpected creation journal",
    )
    return state


def create(
    directory: Path, package_sha256: str, inventory_sha256: str, dsns_sha256: str, plan_sha256: str, *, gate
):
    """Create only, under the caller's active disk monitor. Return verified role-to-ID bindings."""
    r.disk._require_operator()
    h.private_dir(directory.parent)
    require(callable(gate) and r.digest(plan_sha256), "Expected a live capacity guard and pinned plan")
    fd = os.open(directory.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = directory.parent / "candidate-create.json"
        state = _checkpoint(path, plan_sha256)
        ids = state["ids"]
        inv = r.document(directory.parent / "inventory.partial.json", inventory_sha256)
        package = r.document(directory / "package.json", package_sha256)
        ticket = package["release"]
        require(r.direct_mode(ticket), "Creation requires the fixed direct-mode HTTP site")
        old = {*package["old"]["targets"].values(), *package["old"]["observe_only"].values()}

        def review():
            try:
                result = prepare(directory, package_sha256, inventory_sha256, dsns_sha256)
            except Exception:  # noqa: BLE001 - input errors may contain a DSN.
                raise ValueError("Candidate inputs failed revalidation") from None
            require(sha256(result.raw).hexdigest() == plan_sha256, "Candidate plan changed")
            require(
                scope.verify(Path(inv["dev_root"]), ticket["scope_sha256"], mode="cpu") == inv["scope"],
                "Legacy stack changed",
            )
            r.image_ids(ticket["images"], ticket["revision"], ticket["tree"], direct=True)
            for image in sorted(set(ticket["images"].values())):
                # Image-declared volumes could allocate anonymous persistent storage on create.
                check = '{{if or (index .Config "Volumes") (index .Config.Labels "com.docker.compose.project")}}bad{{else}}ok{{end}}'
                require(h.docker("image", "inspect", "--format", check, image) == "ok", "Unsafe image defaults")
            require(h.protected() == inv["protected"], "Protected identity changed")
            return result

        for index, role in enumerate(h.SERVICES):
            prepared = review()
            if index == 0:
                for item_role, item in prepared.plan["templates"].items():
                    if state["pending"] != item_role:
                        require(_find(item["name"]) == ids.get(item_role), "Name occupied or former ID missing")
            name, body = prepared.request(role)
            cid = _find(name)
            if state["pending"] != role:
                require(cid == ids.get(role), "Candidate name changed")
            elif state["pending_id"] is not None:
                require(cid == state["pending_id"], "Unverified candidate ID changed")
            require(gate(role) is True, "Capacity guard did not approve this step")
            require(
                not any(os.path.lexists(directory / p) for p in ("inventory.json", "state.json")),
                "Final inventory or cutover state already exists",
            )
            if cid is None:
                state["pending"] = role
                save(path, state)
                body["Labels"][ATTEMPT] = state["attempt"]
                response = _engine(name, body)
                cid = r.digest(response["Id"])
                state["pending_id"] = cid
                if response.get("Warnings"):
                    state["engine_warning"] = True
                save(path, state)
                require(not response.get("Warnings"), "Unconfirmed create with engine warnings")
            require(cid not in old and cid not in {v for k, v in ids.items() if k != role}, "Reused identity")
            _created(directory, inv, package, prepared, state, role, cid)
            if role not in ids:
                ids[role] = cid
                state.update(pending=None, pending_id=None)
                save(path, state)
            require(gate(role) is True, "Capacity guard failed after candidate operation")
        prepared = review()
        for role, cid in ids.items():
            _created(directory, inv, package, prepared, state, role, cid)
        r.fields(ids, h.SERVICES)
        return dict(ids)
    finally:
        os.close(fd)


def create_monitored(directory: Path, package_sha256: str, inventory_sha256: str, dsns_sha256: str, plan_sha256: str):
    """Reserve a planning allowance for four metadata-only requests. Never start any of them."""
    ticket = r.document(directory / "package.json", package_sha256)["release"]
    require(r.direct_mode(ticket), "Expected a direct HTTP release")
    with r.disk.monitor_direct(ticket, docker_bytes=1024**3) as monitor:
        def gate(role):
            require(role in h.SERVICES, "Unexpected container")
            monitor.check(remaining_docker_bytes=1024**3)
            return True

        ids = create(directory, package_sha256, inventory_sha256, dsns_sha256, plan_sha256, gate=gate)
    return ids, monitor.report()


def verify_handoff(directory: Path, inventory, package, *, require_created):
    """Check the reviewed plan after precreation, without sending any new requests to create."""
    plan_pin = r.digest(inventory["candidate_plan_sha256"])
    raw = r.read(directory.parent / "candidate-plan.json", plan_pin)
    plan = json.loads(raw, object_pairs_hook=r.unique)
    partial = r.document(directory.parent / "inventory.partial.json", plan["partial_inventory_sha256"])
    state = _checkpoint(directory.parent / "candidate-create.json", plan_pin)
    require(
        r.direct_mode(package["release"])
        and state["pending"] is None
        and state["ids"] == inventory["candidates"]
        and inventory == {
            **partial,
            "package_sha256": plan["package_sha256"],
            "candidate_plan_sha256": plan_pin,
            "candidates": state["ids"],
        },
        "Candidate handoff changed",
    )
    # Rebind the current DSNs to the plan's aggregate seal. _credentials
    # also compares the whole Worker passfile to the service DSN.
    try:
        private = runtime._private(directory.parent / "separate/api-dsns.json", 1024 * 1024)
        dsns, seal = _credentials(directory, partial, h.flags(h.NEW_API, package, partial), sha256(private).hexdigest())
        require(seal == plan["private_inputs_sha256"], "Private input mismatch")
    except Exception:  # noqa: BLE001 - malformed connection strings must not escape.
        raise ValueError("Changed candidate credentials") from None
    if require_created:
        prepared = Prepared(raw, dsns, h.flags(h.NEW_WORKER, package, partial)[SERVICE_DSN])
        for role, cid in state["ids"].items():
            _created(directory, partial, package, prepared, state, role, cid)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--directory", required=True, type=Path)
    for name in ("package", "inventory", "dsns"):
        parser.add_argument("--" + name + "-sha256", required=True)
    parser.add_argument("--write-plan", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = prepare(args.directory, args.package_sha256, args.inventory_sha256, args.dsns_sha256)
        if args.write_plan:
            path = args.directory.parent / "candidate-plan.json"
            with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600), "wb") as out:
                out.write(result.raw)
                out.flush()
                os.fsync(out.fileno())
        print(
            json.dumps(
                {
                    "plan_sha256": sha256(result.raw).hexdigest(),
                    "roles": sorted(h.SERVICES),
                    "written": args.write_plan,
                    "created": False,
                    "started": False,
                }
            )
        )
        return 0
    except Exception:  # noqa: BLE001 - DSN and validation errors may include credentials.
        print("Candidate preparation failed. Verify the pinned package and private inputs.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
