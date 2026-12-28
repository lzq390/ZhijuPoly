"""Offline candidate plans use synthetic private files only."""

import io
import json
import os
import socket
import subprocess
import sys
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from types import SimpleNamespace
from uuid import UUID

import pytest
from psycopg.conninfo import make_conninfo

from scripts import dev9001_candidates as c
from scripts.tests import test_dev9001_release as f

h, r, s = c.h, c.r, c.scope


def write(path, data):
    raw = (data if isinstance(data, str) else json.dumps(data)).encode()
    path.write_bytes(raw)
    path.chmod(0o600)
    return sha256(raw).hexdigest()


@pytest.fixture
def stage(monkeypatch):
    def no_services(*args, **kwargs):
        pytest.fail("The offline planner contacted a service")

    for module, name in [(h, "docker"), (s, "run"), (s, "verify"), (r, "assemble"), (r, "image_ids")]:
        monkeypatch.setattr(module, name, no_services)
    monkeypatch.setattr(r.disk, "_require_operator", lambda: None)
    monkeypatch.setattr(r.web, "source_revision", lambda: f.REV)
    monkeypatch.setattr(r.web, "git", lambda cmd, *args: f.TREE.encode() if cmd == "rev-parse" else b"")

    def verify(path, parent, agent, pin, *, http_dev):
        assert path == root / "web" and parent == agent == ticket["parent"] and pin == f.PIN and http_dev

    monkeypatch.setattr(r.web, "verify", verify)
    with TemporaryDirectory(dir="/tmp") as temp:
        top = Path(temp)
        work, dev = top / "private", top / "dev"
        root = work / "release"
        inputs = root / "inputs"
        for path in (
            work,
            work / "separate",
            root,
            inputs,
            inputs / "assistant",
            root / "closed",
            root / "rollback",
            root / "control",
            root / "web",
        ):
            path.mkdir(mode=0o700)
        paths = {k: str(dev / k.split("/app/")[1]) for k in c.API_MOUNTS}
        all_paths = {
            **paths,
            "/app/backend": str(dev / "backend"),
            h.BATCH_DATA: str(dev / ".runtime/state/monomer-polymerization-batch"),
        }
        for path in all_paths.values():
            Path(path).mkdir(parents=True, exist_ok=True)
        mounts = [
            {"Type": "bind", "Destination": k, "Source": v, "RW": k not in paths} for k, v in all_paths.items()
        ]
        write(work / "legacy-api-mounts.json", mounts)
        base = {
            "project": s.PROJECT,
            "mode": "cpu",
            "schema_version": 2,
            "network_id": f.PIN,
            "revision": c.rollback_bridge.REVISION,
            "workbench_revision": r.web.ROLLBACK,
            "targets": {k: {"id": v, "image": "sha256:" + "e" * 64} for k, v in f.OLD.items()},
            "dependencies": {s.DB: {"id": f.DB}},
        }
        base["targets"][s.API]["mounts_sha256"] = s.check_mounts(s.API, mounts, dev, None)
        control = write(root / "control.json", {"user": "unit_control", "password": "private-control"})
        inv = {
            "scope": base,
            "actor": "unit",
            "dev_root": str(dev),
            "protected": {"9000": f.PIN, "9011": f.PIN},
            "database_oid": 123,
            "api_mounts": paths,
            "worker_login": "unit_service",
            "control_sha256": control,
            "ca_sha256": None,
        }
        ticket = f.ticket()
        ticket.update(
            parent="http://114.214.255.154:9001",
            agent="http://114.214.255.154:9001",
            http_dev=True,
            update_mode=r.DIRECT,
            scope_sha256=s.digest(base),
            images={k: ticket["images"][k] for k in ("backend", "worker", "edge")},
        )
        plan = {
            "environment": r.ENV,
            "deployment": "b" * 32,
            "backing_uuid": str(UUID(int=800)),
            "low_mib": 77824,
            "recover_mib": 81920,
            "max_active": 20,
            "owners": {
                k: {
                    "environment": r.ENV,
                    "user_id": str(UUID(int=100 + i)),
                    "workspace": f"{i:032x}",
                    "uid": 210000 + i,
                    "gid": 210000 + i,
                    "filesystem_uuid": v,
                }
                for i, (k, v) in enumerate(f.MEDIA.items())
            },
        }
        ticket["plan_sha256"] = write(inputs / "plan.json", plan)
        users = [v["user_id"] for v in plan["owners"].values()]
        policy = json.loads((r.ROOT / "config/examples/entitlements-example-v1.json").read_text())
        policy.update(example=False, version=r.dev9001_policy_version(owners=users[:-1], control=users[-1]))
        ticket["policy_file_sha256"] = write(inputs / "policy.json", policy)
        pkg = r.render_package(ticket, base, f.MEDIA, policy)
        for role, content in pkg["edge"].items():
            write(root / (role + ".conf"), content)
        for i, name in enumerate(h.API_INPUTS[2:]):
            write(inputs / name, str(i + 1) * 48 + "\n")
        dsns = {
            var: make_conninfo(
                dbname="nexpoly_dev",
                host="lab-postgres",
                port=5432,
                user="unit_" + name,
                password="private:" + name,
            )
            for name, var in c.runtime.DSNS.items()
        }
        write(inputs / "worker.pgpass", "lab-postgres:5432:nexpoly_dev:unit_service:private\\:service\n")
        pins = [
            write(root / "package.json", pkg),
            write(work / "inventory.partial.json", inv),
            write(work / "separate/api-dsns.json", dsns),
        ]
        yield SimpleNamespace(
            root=root,
            work=work,
            inv=inv,
            pkg=pkg,
            pins=pins,
            mounts=mounts,
            dsns=dsns,
            prepare=lambda: c.prepare(root, *pins),
        )


def _projection(role, name, body, cid, flags):
    conf = body["HostConfig"]
    mounts = [
        {
            "Type": m["Type"],
            "Source": m["Source"],
            "Destination": m["Target"],
            "RW": not m["ReadOnly"],
            "Propagation": m["BindOptions"]["Propagation"],
        }
        for m in conf["Mounts"]
    ]
    return {
        "id": cid,
        "image": body["Image"],
        "role": body["Labels"]["com.nexpoly.dev9001.role"],
        "pin": body["Labels"]["com.nexpoly.dev9001.package"],
        "name": "/" + name,
        "user": body["User"],
        "invalid": False,
        "command_ok": body["Entrypoint"] + body["Cmd"] == h.COMMAND[role],
        "restarts": 0,
        "drop": conf["CapDrop"],
        "flags": [v for v in body["Env"] if v.split("=", 1)[0] in flags] + [None],
        "tmpfs": conf["Tmpfs"],
        "checks": bool(body["Healthcheck"]),
        "pg_extra": "",
        "mode": conf["NetworkMode"],
        "ports": conf["PortBindings"],
        "nets": {},
        "live": {},
        "status": "created",
        "mounts": mounts,
    }


def test_engine_payloads_match_host_projection_and_keep_credentials_private(stage):
    prepared = stage.prepare()
    plan = prepared.plan
    assert not plan["created"] and not plan["started"] and not plan["can_submit"]
    assert all(
        word not in prepared.raw for word in (b"private:", b"private-control", b"unit_service", b"password=")
    )
    assert set(plan["templates"]) == set(h.SERVICES)
    inv = dict(
        stage.inv, package_sha256=stage.pins[0], candidates={k: str(i) * 64 for i, k in enumerate(h.SERVICES, 5)}
    )
    assert plan["legacy_socket_check_sha256"] == s.digest(h.Host(stage.root, inv, stage.pkg).bridge)
    for role in h.SERVICES:
        name, body = prepared.request(role)
        conf = body["HostConfig"]
        flags = h.flags(role, stage.pkg, inv)
        env = dict(arg.split("=", 1) for arg in body["Env"])
        assert len(env) == len(body["Env"])
        assert env == ({**flags, **stage.dsns} if role == h.NEW_API else flags)
        assert not conf["Privileged"] and conf["ReadonlyRootfs"] and conf["LogConfig"]["Type"] == "none"
        assert conf["RestartPolicy"] == {"Name": "no"} and not conf["Devices"] and not conf["DeviceRequests"]
        assert env["NVIDIA_VISIBLE_DEVICES"] == "void" and not env["CUDA_VISIBLE_DEVICES"]
        assert not any(m["Source"].endswith("control.json") for m in conf["Mounts"])
        row = _projection(role, name, body, inv["candidates"][role], flags)
        mounts = row["mounts"]
        assert h.check_candidate(row, role, inv, stage.pkg, stage.root) == "created"
        check = body["Healthcheck"]["Test"]
        if role == h.NEW_API:
            assert "/run/dev9001/platform.sock" in check[-1] and "/health" in check[-1]
            compile(check[-1], "healthcheck", "exec")
        elif role == h.NEW_WORKER:
            assert check == ["CMD", *h.COMMAND[role], "--healthcheck"] and "password" not in env[c.SERVICE_DSN]
        else:
            assert check == ["NONE"] and "tls" not in str(mounts)
        plan["templates"][role]["body_template"]["Image"] = "changed"
        assert prepared.request(role) == (name, body)


def test_api_health_on_disposable_uds_uses_same_headers_as_host(stage):
    # Run the actual command against a test peer, never the host or a real portal.
    _, body = stage.prepare().request(h.NEW_API)
    test = body["Healthcheck"]["Test"]
    assert test[:4] == ["CMD", "python", "-IB", "-c"]
    path = stage.work / "mock.sock"
    probe = test[4].replace("/run/dev9001/platform.sock", str(path))
    requests = []
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(path))
        listener.settimeout(5)
        listener.listen()

        def answer():
            for status, payload in [(200, b'{"status":"ok"}'), (200, b"{}"), (503, b'{"status":"ok"}')]:
                conn, _ = listener.accept()
                with conn:
                    conn.settimeout(5)
                    with conn.makefile("rb") as stream:
                        headers = []
                        while line := stream.readline():
                            if line == b"\r\n":
                                break
                            headers.append(line)
                        requests.append(b"".join(headers))
                    conn.sendall(
                        f"HTTP/1.1 {status} result\r\nContent-Length: {len(payload)}\r\n\r\n".encode() + payload
                    )

        server = Thread(target=answer, daemon=True)
        server.start()
        for code in (0, 1, 1):
            result = subprocess.run(
                [sys.executable, "-IB", "-c", probe], check=False, capture_output=True, timeout=8
            )
            assert result.returncode == code and not result.stdout and not result.stderr
        server.join(5)
        assert not server.is_alive() and len(requests) == 3
    for request in requests:
        assert request.startswith(b"GET /health HTTP/1.1\r\n")
        assert b"Host: 114.214.255.154:9001\r\n" in request
        assert b"X-Forwarded-Host: 114.214.255.154:9001\r\n" in request
        assert b"X-Forwarded-Proto: http\r\n" in request and b"X-Forwarded-Port: 9001\r\n" in request


@pytest.mark.parametrize(
    "changed",
    [
        "package",
        "images",
        "old-api",
        "input",
        "config",
        "directory",
        "state",
        "login",
        "password",
        "worker",
        "pgpass",
        "mount",
        "source",
        "key",
        "symlink",
        "hardlink",
    ],
)
def test_fail_closed_even_if_outer_document_is_repinned(stage, changed):
    a = stage
    if changed == "package":
        a.pkg["environment_fragments"]["backend"]["PGOPTIONS"] = "bad"
    elif changed == "images":
        a.pkg["release"]["images"]["backend"] = "latest"
    elif changed == "old-api":
        a.inv["scope"]["targets"][s.API]["id"] = "9" * 64
    elif changed == "input":
        write(a.root / "inputs/plan.json", {})
    elif changed == "config":
        write(a.root / "closed.conf", "untrusted")
    elif changed == "directory":
        (a.root / "control").chmod(0o755)
    elif changed == "state":
        write(a.root / "state.json", {})
    elif changed == "login":
        a.dsns[c.runtime.DSNS["lab"]] += " user=unit_control"
    elif changed == "password":
        a.dsns[c.runtime.DSNS["app"]] += " password=private-control"
    elif changed == "worker":
        a.inv["worker_login"] = "foreign"
    elif changed == "pgpass":
        write(a.root / "inputs/worker.pgpass", "*:*:*:*:example\n")
    elif changed == "mount":
        a.inv["api_mounts"]["/app/model"] = str(a.root)
    elif changed == "source":
        write(a.work / "legacy-api-mounts.json", a.mounts[1:])
    elif changed == "key":
        write(a.root / "inputs/router.key", "2" * 48 + "\n")
    elif changed == "symlink":
        p = a.root / "inputs/worker.pgpass"
        p.rename(a.work / "other")
        p.symlink_to(a.work / "other")
    elif changed == "hardlink":
        os.link(a.root / "control.json", a.work / "other")
    a.pins[:] = [
        write(a.root / "package.json", a.pkg),
        write(a.work / "inventory.partial.json", a.inv),
        write(a.work / "separate/api-dsns.json", a.dsns),
    ]
    with pytest.raises((ValueError, s.ScopeError)):
        a.prepare()


def test_review_hash_tracks_private_inputs_without_exposing_them(stage):
    before = stage.prepare()
    replacement = "X" * 48
    write(stage.root / "inputs/router.key", replacement + "\n")
    after = stage.prepare()
    assert before.raw != after.raw and replacement.encode() not in after.raw
    assert before.plan["templates"] == after.plan["templates"]
    assert c.prepare(stage.root, *stage.pins, legacy_mounts=stage.mounts).raw == after.raw


def test_cli_private_plan_is_explicit_create_only_and_errors_do_not_echo_input(stage, capsys):
    args = [
        "--directory",
        str(stage.root),
        "--package-sha256",
        stage.pins[0],
        "--inventory-sha256",
        stage.pins[1],
        "--dsns-sha256",
        stage.pins[2],
    ]
    target = stage.work / "candidate-plan.json"
    assert c.main(args) == 0 and not target.exists()
    assert c.main(args + ["--write-plan"]) == 0
    raw = target.read_bytes()
    assert target.stat().st_mode & 0o777 == 0o600
    assert c.main(args + ["--write-plan"]) == 1 and raw == target.read_bytes()
    args[-1] = write(stage.work / "separate/api-dsns.json", '{"private-secret":1,"private-secret":2}')
    assert c.main(args) == 1
    out, err = capsys.readouterr()
    assert "private" not in out and "private-secret" not in err and "private:" not in err
    assert json.loads(out.splitlines()[0])["plan_sha256"] == sha256(raw).hexdigest()


@pytest.fixture
def engine(stage, monkeypatch):
    sim = SimpleNamespace(names={}, inspect={}, posts=[], gates=[], fail=None, changed=None)
    sim.pin = sha256(stage.prepare().raw).hexdigest()
    sim.journal = stage.work / "candidate-create.json"

    def images(values, revision, tree, *, direct):
        assert direct and set(values) == {"backend", "worker", "edge"}
        assert (revision, tree) == (f.REV, f.TREE)
        if sim.changed == "image":
            raise ValueError("image changed")

    def docker(*args):
        if args[:2] == ("image", "inspect"):
            return "bad" if sim.changed == "volume" else "ok"
        assert args[:4] == ("ps", "--all", "--no-trunc", "--filter")
        assert args[4].startswith("name=^/") and args[4].endswith("$")
        return sim.names.get(args[4][7:-1], "")

    def engine_call(identifier, body=None):
        if body is None:
            return sim.inspect[identifier]
        assert identifier not in sim.names
        role = body["Labels"]["com.nexpoly.dev9001.role"]
        assert json.loads(sim.journal.read_bytes())["pending"] == role
        assert sim.gates[-1] == role
        cid = str(len(sim.posts) + 5) * 64
        sim.posts.append(role)
        sim.names[identifier] = cid
        sim.inspect[cid] = {
            "Id": cid,
            "Image": body["Image"],
            "Name": "/" + identifier,
            "Config": body,
            "State": {"Status": "created", "Running": False, "Pid": 0, "StartedAt": "0001-01-01T00:00:00Z"},
            "NetworkSettings": {"Ports": {}},
        }
        if sim.fail == role:
            raise TimeoutError
        return {"Id": cid, "Warnings": []}

    def inspect(role, cid, expected):
        row = sim.inspect[cid]
        assert c.SERVICE_DSN not in expected
        return _projection(role, row["Name"][1:], row["Config"], cid, expected)

    def gate(role):
        sim.gates.append(role)
        return True

    sim.gate = gate
    sim.create = lambda: c.create(stage.root, *stage.pins, sim.pin, gate=sim.gate)
    monkeypatch.setattr(h, "docker", docker)
    monkeypatch.setattr(h, "protected", lambda: {} if sim.changed == "protected" else stage.inv["protected"])
    monkeypatch.setattr(s, "verify", lambda *a, **kw: {} if sim.changed == "site" else stage.inv["scope"])
    monkeypatch.setattr(r, "image_ids", images)
    monkeypatch.setattr(h, "inspect_candidate", inspect)
    monkeypatch.setattr(c, "_engine", engine_call)
    return sim


def test_direct_creation_uses_only_stopped_candidates_and_idempotent_journal(engine):
    ids = engine.create()
    assert list(ids) == engine.posts == list(h.SERVICES)
    assert engine.gates == [role for role in h.SERVICES for _ in range(2)]
    assert engine.journal.stat().st_mode & 0o777 == 0o600
    raw = engine.journal.read_bytes()
    assert b"private:" not in raw and b"password" not in raw and b"unit_" not in raw
    assert json.loads(raw)["ids"] == ids and json.loads(raw)["pending"] is None
    assert engine.create() == ids
    assert engine.posts == list(h.SERVICES) and raw == engine.journal.read_bytes()


def test_engine_warning_cannot_be_cleared_by_retry(engine, monkeypatch):
    send = c._engine

    def warn(name, body=None):
        result = send(name, body)
        if body is not None:
            result["Warnings"] = ["private:do-not-store"]
        return result

    monkeypatch.setattr(c, "_engine", warn)
    for _ in range(2):
        with pytest.raises(ValueError, match="warning"):
            engine.create()
    assert engine.posts == [h.NEW_API]
    raw = engine.journal.read_bytes()
    assert json.loads(raw)["engine_warning"] is True and b"do-not-store" not in raw


@pytest.mark.parametrize("change", ["key", "worker", "dsns", "plan", "partial", "journal", "exited"])
def test_direct_handoff_detects_drift_before_drain(stage, engine, change):
    plan = stage.work / "candidate-plan.json"
    write(plan, stage.prepare().raw.decode())
    ids = engine.create()
    inventory = {**stage.inv, "candidates": ids, "package_sha256": stage.pins[0], "candidate_plan_sha256": engine.pin}
    write(stage.root / "inventory.json", inventory)
    c.verify_handoff(stage.root, inventory, stage.pkg, require_created=True)
    if change == "key":
        write(stage.root / "inputs/router.key", "Z" * 48 + "\n")
    elif change == "worker":
        write(stage.root / "inputs/worker.pgpass", "private:wrong\n")
    elif change == "dsns":
        write(stage.work / "separate/api-dsns.json", {"invalid": "private:wrong"})
    elif change == "plan":
        write(plan, {})
    elif change == "partial":
        write(stage.work / "inventory.partial.json", {})
    elif change == "journal":
        engine.journal.unlink()
    else:
        engine.inspect[ids[h.NEW_WORKER]]["State"]["Status"] = "exited"
    with pytest.raises(ValueError) as exc:
        c.verify_handoff(stage.root, inventory, stage.pkg, require_created=True)
    assert "private:" not in str(exc.value) and engine.posts == list(h.SERVICES)


@pytest.mark.parametrize("reason", ["site", "protected", "image", "volume", "name", "gate", "plan", "mode"])
def test_refuse_unreviewed_or_unmonitored_create(stage, engine, reason):
    engine.changed = reason
    if reason == "name":
        engine.names[stage.prepare().request(h.BACK)[0]] = "a" * 64
    elif reason == "gate":
        engine.gate = lambda role: None
    elif reason == "plan":
        engine.pin = "a" * 64
    elif reason == "mode":
        del stage.pkg["release"]["update_mode"]
        stage.pins[0] = write(stage.root / "package.json", stage.pkg)
    with pytest.raises(ValueError):
        engine.create()
    assert not engine.posts and not engine.journal.exists()


@pytest.mark.parametrize("drift", [None, "label", "login", "running", "port", "health", "rw", "started", "inputs"])
def test_interrupted_create_reconciles_only_the_exact_candidate(engine, stage, drift):
    engine.fail = h.NEW_API
    with pytest.raises(TimeoutError):
        engine.create()
    assert json.loads(engine.journal.read_bytes())["pending"] == h.NEW_API
    engine.fail = None
    if drift is None:
        assert set(engine.create()) == set(h.SERVICES)
        assert engine.posts == list(h.SERVICES)
        return
    current = engine.inspect["5" * 64]
    config = current["Config"]
    if drift == "label":
        config["Labels"][c.ATTEMPT] = "a" * 64
    elif drift == "login":
        config["Env"].append(c.SERVICE_DSN + "=private:changed")
    elif drift == "running":
        current["State"]["Running"] = True
    elif drift == "port":
        current["NetworkSettings"]["Ports"] = h.HTTPS
    elif drift == "health":
        config["Healthcheck"]["Test"] = ["NONE"]
    elif drift == "rw":
        config["HostConfig"]["Mounts"][0]["ReadOnly"] = True
    elif drift == "started":
        current["State"]["StartedAt"] = "2026-12-28T00:00:00Z"
    elif drift == "inputs":
        write(stage.root / "inputs/router.key", "B" * 48 + "\n")
    with pytest.raises(ValueError) as exc:
        engine.create()
    assert "private:" not in str(exc.value) and engine.posts == [h.NEW_API]


def test_post_create_gate_failure_stops_next_operation_and_prevents_replacement(engine):
    def gate(role):
        engine.gates.append(role)
        return len(engine.gates) != 2

    engine.gate = gate
    with pytest.raises(ValueError, match="after"):
        engine.create()
    assert engine.posts == [h.NEW_API]
    assert json.loads(engine.journal.read_bytes())["ids"] == {h.NEW_API: "5" * 64}
    engine.names.clear()
    with pytest.raises(ValueError):
        engine.create()
    assert engine.posts == [h.NEW_API]


def test_engine_uses_pinned_local_socket_and_no_alternate_endpoints(monkeypatch):
    sent = []
    target = []
    reply = [b'HTTP/1.1 201 Created\r\nConnection: close\r\n\r\n{"Id":"unit"}']
    sock = SimpleNamespace(
        settimeout=lambda _: None,
        connect=target.append,
        getsockopt=lambda *_: c.struct.pack("3i", 1, 0, 0),
        sendall=sent.append,
        makefile=lambda _: io.BytesIO(reply[0]),
        close=lambda: None,
    )
    monkeypatch.setattr(c.socket, "socket", lambda *a: sock)
    name = "dev9001-" + "a" * 12 + "-new-api"
    assert c._engine(name, {"Env": ["private:synthetic"]}) == {"Id": "unit"}
    assert sent[0].startswith(b"POST /v1.44/containers/create?name=" + name.encode() + b" HTTP/")
    assert b"private:" not in sent[0] and b"private:" in sent[1]
    assert target == ["/var/run/docker.sock"]
    with pytest.raises(ValueError):
        c._engine(name + "/start", {})
    reply[0] = b"HTTP/1.1 409 Conflict\r\nConnection: close\r\n\r\nprivate:synthetic"
    with pytest.raises(RuntimeError) as exc:
        c._engine(name, {})
    assert "synthetic" not in str(exc.value)
    sock.getsockopt = lambda *_: c.struct.pack("3i", 1, 1001, 1001)
    sent.clear()
    with pytest.raises(RuntimeError):
        c._engine(name, {})
    assert not sent


@pytest.mark.parametrize("file", ["inventory.json", "state.json"])
def test_final_handover_during_capacity_check_prevents_create(stage, engine, file):
    def gate(role):
        write(stage.root / file, {})
        return True

    engine.gate = gate
    with pytest.raises(ValueError, match="already exists"):
        engine.create()
    assert not engine.posts and not engine.journal.exists()


def test_known_but_unverified_id_cannot_disappear_or_be_replaced(engine, monkeypatch):
    inspect = h.inspect_candidate

    def changed(role, cid, expected):
        row = inspect(role, cid, expected)
        row["invalid"] = True
        return row

    monkeypatch.setattr(h, "inspect_candidate", changed)
    with pytest.raises(ValueError, match="configuration"):
        engine.create()
    state = json.loads(engine.journal.read_bytes())
    assert state["pending_id"] == "5" * 64 and state["pending"] == h.NEW_API and not state["ids"]
    name = next(iter(engine.names))
    monkeypatch.setattr(h, "inspect_candidate", inspect)
    engine.names.clear()
    with pytest.raises(ValueError, match="ID changed"):
        engine.create()
    engine.names[name] = "6" * 64
    with pytest.raises(ValueError, match="ID changed"):
        engine.create()
    assert engine.posts == [h.NEW_API]
    engine.names[name] = "5" * 64
    assert set(engine.create()) == set(h.SERVICES)
    assert engine.posts == list(h.SERVICES)


def test_direct_controller_checks_runtime_and_portals_separately(stage, monkeypatch):
    tool = "d" * 40
    seen = []
    ticket = stage.pkg["release"]
    ticket["tool_revision"] = tool
    stage.pins[0] = write(stage.root / "package.json", stage.pkg)

    def source(command, *args):
        if command == "rev-list":
            return f"{tool} {f.REV}".encode()
        if command == "diff":
            return b"scripts/dev9001_candidates.py\x00"
        if command == "rev-parse":
            assert args[-1] == f.REV + "^{tree}"
            return f.TREE.encode()
        assert command == "status"
        return b""

    monkeypatch.setattr(r.web, "source_revision", lambda: tool)
    monkeypatch.setattr(r.web, "git", source)
    monkeypatch.setattr(r.web, "verify", lambda *a, **kw: seen.append(kw))
    assert stage.prepare().plan["package_sha256"] == stage.pins[0]
    assert seen == [{"runtime_revision": f.REV, "http_dev": True}]
    ticket["tool_revision"] = "c" * 40
    stage.pins[0] = write(stage.root / "package.json", stage.pkg)
    with pytest.raises(ValueError):
        stage.prepare()


def test_monitored_create_stops_before_second_engine_request(stage, engine, monkeypatch):
    from contextlib import contextmanager

    samples = []
    create = c.create

    def traced(*args, gate):
        def checked(role):
            approved = gate(role)
            engine.gates.append(role)
            return approved

        return create(*args, gate=checked)

    monkeypatch.setattr(c, "create", traced)

    def check(*, remaining_docker_bytes):
        samples.append(remaining_docker_bytes)
        if len(samples) == 3:
            raise r.disk.DiskError("simulated drop")

    @contextmanager
    def monitor(ticket, *, docker_bytes):
        assert r.direct_mode(ticket) and docker_bytes == 1024**3
        yield SimpleNamespace(check=check, report=lambda: {"samples": len(samples)})

    monkeypatch.setattr(r.disk, "monitor_direct", monitor)
    with pytest.raises(r.disk.DiskError, match="simulated drop"):
        c.create_monitored(stage.root, *stage.pins, engine.pin)
    assert engine.posts == [h.NEW_API]
    ids, report = c.create_monitored(stage.root, *stage.pins, engine.pin)
    assert set(ids) == set(h.SERVICES) and engine.posts == list(h.SERVICES)
    assert samples == [1024**3] * (3 + 2 * len(ids)) and report["samples"] == len(samples)


@pytest.mark.parametrize("changed", [b"backend/app/auth.py", b"frontend/src/App.tsx", b"scripts/new.py", b""])
def test_separate_controller_rejects_unreviewed_or_missing_changes(stage, monkeypatch, changed):
    tool = "d" * 40
    ticket = {**stage.pkg["release"], "tool_revision": tool}
    monkeypatch.setattr(r.web, "source_revision", lambda: tool)
    monkeypatch.setattr(
        r.web,
        "git",
        lambda op, *_: {"status": b"", "rev-list": f"{tool} {f.REV}".encode(), "diff": changed + b"\x00"}[op],
    )
    with pytest.raises(ValueError, match="application files"):
        r.release_source(ticket)
