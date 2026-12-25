"""No Docker, inference, deployed registries or live peers."""
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import runpy
import socket
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import openscience_per_user_dev as manager

assistant = manager.pilot_module("dev9001_assistant")


@pytest.mark.parametrize("registry,options", [
    ({"image": "sha256:" + "f"*64}, {}), ({"format": 6}, {}), ({"dev9001": {"environment": "dev-m1"}}, {}),
    ({}, {"model_id": "qwen2.5-7b"}), ({}, {"queued_model": False}), ({}, {"m4": False}),
    ({}, {"verify_retries": True}),
])
def test_title_sharing_requires_pinned_instruct_profile(tmp_path, monkeypatch, registry, options):
    prepare = runpy.run_path(str(assistant.BUILDER))["prepare"]
    docker = Mock()
    monkeypatch.setitem(prepare.__globals__, "subprocess", docker)
    state = {"image": assistant.IMAGE, "format": 7, "dev9001": {"environment": "dev-9001"}}
    (tmp_path / "registry.json").write_text(json.dumps(state | registry))
    args = dict(m4=True, queued_model=True, model_id=assistant.MODEL, dev9001_titles=True)
    with pytest.raises(ValueError, match="pinned dev-9001"):
        prepare(tmp_path / "code", tmp_path, **(args | options))
    assert not docker.mock_calls


@pytest.mark.parametrize("model,enabled,first", [
    (assistant.MODEL, True, "summary"), (assistant.MODEL, False, "processor"),
    ("deepseek-v4-flash-agent", False, "summary"),
])
def test_title_patch_selects_only_opted_in_instruct_and_keeps_source_pin(tmp_path, monkeypatch, model, enabled, first):
    builder = runpy.run_path(str(assistant.BUILDER))
    prepare = builder["prepare"]
    assert builder["MESSAGE_SUMMARY"] == (
        "session/summary.ts", "43958339067b3c6007c302020d275709468bc7f051ea55b416e7c844eee71714")
    state = {"image": assistant.IMAGE, "format": 7, "dev9001": {"environment": "dev-9001"}}
    (tmp_path / "registry.json").write_text(json.dumps(state))
    docker = Mock()
    docker.check_output.return_value = "image-copy"

    def copy(args, **kwargs):
        if args[:2] == ["docker", "cp"]:
            assert args[2] == "image-copy:/app/backend/cli/src/session/" + first + ".ts"
            Path(args[3]).write_text("changed upstream source")

    docker.run.side_effect = copy
    monkeypatch.setitem(prepare.__globals__, "subprocess", docker)
    monkeypatch.setitem(prepare.__globals__, "SOURCES", {})  # Skip the unrelated server and prompt files.
    with pytest.raises(ValueError, match="Unrecognized M1 " + first):
        prepare(tmp_path / "code", tmp_path, m4=True, model_id=model, queued_model=True, dev9001_titles=enabled)


@pytest.fixture
def station(monkeypatch):
    monkeypatch.delenv("OPENSCIENCE_M3_OVERLAY", raising=False)
    monkeypatch.setenv("DEV9001_CHAIN_ASSISTANT", "1")
    monkeypatch.setattr(manager, "docker", Mock(return_value="private-container"))
    monkeypatch.setattr(manager.pilot_module("quota_web_files"), "mounts", lambda *_: {})
    # Keep the real provider configuration and replace the image extraction only.
    builder = runpy.run_path(str(assistant.BUILDER))

    def prepare(code, registry, **options):
        assert options == {"m4": True, "model_id": "qwen2.5-7b-instruct", "queued_model": True, "dev9001_titles": True}
        code.mkdir()
        code.chmod(0o755)
        for name in assistant.FILES | {"model.py"}:
            (code / name).write_bytes(b"fixture")
            (code / name).chmod(0o444)

    monkeypatch.setattr(assistant.runpy, "run_path", lambda _: dict(builder, prepare=prepare))
    with TemporaryDirectory(prefix="d9.", dir="/tmp") as folder:
        edge = Path(folder) / "edge"
        base = edge / "assistant"
        for path in (edge, base, edge / "workspaces"):
            path.mkdir(mode=0o700)
        (base / "generations").mkdir()
        (base / "generations").chmod(0o755)
        registry = manager.Registry(edge / "workspaces")
        owners = {role: dict(workspace=uuid4().hex, user_id=str(uuid4())) for role in "ab"}
        registry.data = dict(format=7, dev9001={"owners": owners}, image=assistant.IMAGE,
                             deployment=uuid4().hex, workspaces={}, candidate_owners=owners,
                             template_version=manager.VERSION)
        assistant.prepare(registry)
        pair = []
        for i, owner in enumerate(owners.values()):
            row = manager.new_row(owner["workspace"], 220000 + i, 1)
            row["authorized_generation"] = 1
            ws = manager.Workspace(registry, manager.DEV9001, owner["user_id"], row)
            ws.quota_binding = {"uid": row["uid"]}
            ws.direct = {"source": str(edge / owner["workspace"])}
            pair.append(ws)
        yield base, *pair


def test_offline_assistant_requires_both_gates_and_fixed_image(station, monkeypatch):
    base, a, _ = station
    assert a.m3_root() == base
    monkeypatch.delenv("DEV9001_CHAIN_ASSISTANT")
    with pytest.raises(manager.Problem, match="enrollment"):
        a.m3_root()
    digest = a.registry.data.pop("dev9001_assistant")
    assert a.m3_root() is None
    assert a.m3_overlay() == ({}, {})
    monkeypatch.setenv("DEV9001_CHAIN_ASSISTANT", "1")
    with pytest.raises(manager.Problem, match="enrollment"):
        a.m3_root()
    a.registry.data.update(dev9001_assistant=digest, image="sha256:" + "a" * 64)
    with pytest.raises(ValueError, match="fixed image"):
        a.m3_root()
    monkeypatch.setenv("OPENSCIENCE_M3_OVERLAY", "/legacy")
    with pytest.raises(manager.Problem, match="legacy"):
        a.m3_root()


def test_scoped_model_and_private_readonly_peer(station):
    base, a, b = station
    overlay, companion = a.m3_overlay()
    assert overlay["/app/backend/cli/src/session/summary.ts"] == overlay["/m3-code"] / "summary.ts"
    peer = base / "peers" / a.row["id"]
    assert overlay["/m3-peer"] == peer != b.m3_overlay()[0]["/m3-peer"]
    assert not companion and not (overlay["/m3-code"] / "model.py").exists()
    config = json.loads(a.config_file(overlay).read_text())
    assert config["model"] == config["small_model"] == "m4local/qwen2.5-7b-instruct"
    assert config["default_agent"] == "research" and not config["mcp"]
    assert set(config["provider"]) == {"m4local", "m4local-responses"}
    assert config["permission"]["mcp"] == {"*": "deny", "capability_gateway_predict_polymer_properties": "allow"}
    with pytest.raises(FileNotFoundError):
        a.create_fixture()
    assert not list((base / "generations").iterdir())
    # An unconnected filesystem socket exercises mode checks without a listener.
    with socket.socket(socket.AF_UNIX) as sock:
        path = peer / "tools.sock"
        sock.bind(str(path))
        path.chmod(0o600)
        with pytest.raises(ValueError):
            a.create_fixture()
        path.chmod(0o666)
        fixture = a.create_fixture()
        relay = manager.docker.call_args.args
        assert relay[-len(manager.DEV9001_RELAY):] == tuple(manager.DEV9001_RELAY)
        assert not any("/fixture.py" in x or "/m3-" in x for x in relay)
        a.create_backend(*fixture)
        backend = manager.docker.call_args.args
        assert a.bind(peer, "/m3-peer") in backend
        assert "OPENSCIENCE_CONFIG=/m3-code/config.json" in backend
        assert a.bind(overlay["/m3-code"] / "config.json", "/m1-config.json") in backend
        assert all(b.row["id"] not in x and "generations" not in x for x in backend)


def test_grant_is_per_owner_rotated_and_retired_even_if_token_is_lost(station):
    base, a, b = station
    grants = base / "generations"
    for workspace in (a, b):
        workspace.secret_dir.mkdir(parents=True)
        workspace.rotate_credential()
        digest = sha256((workspace.secret_dir / "token").read_bytes()).hexdigest()
        assistant.verify_grant(base, workspace.user, workspace.row, digest)
    old = (grants / a.user).read_bytes()
    other = (grants / b.user).read_bytes()
    a.rotate_credential()
    assert (grants / a.user).read_bytes() not in (old, other)
    with pytest.raises(ValueError, match="generation"):
        assistant.verify_grant(base, a.user, a.row, old.decode())
    (a.secret_dir / "token").unlink()
    a.retire_generation(residual=True)
    assert not (grants / a.user).exists() and (grants / b.user).read_bytes() == other
    manager.write_atomic(grants / a.user, other, 0o444)
    with pytest.raises(manager.Problem, match="another workspace"):
        a.rotate_credential()
    assert (grants / a.user).read_bytes() == other


@pytest.mark.parametrize("changed", ["config", "peer", "marker"])
def test_reject_config_drift_and_cross_owner_aliases(station, changed):
    base, a, b = station
    if changed == "config":
        manager.write_atomic(a.registry.root / "assistant-code/config.json", b"{}", 0o444)
        with pytest.raises(ValueError, match="changed"):
            a.m3_overlay()
    elif changed == "peer":
        peers = base / "peers"
        (peers / a.row["id"]).rmdir()
        (peers / a.row["id"]).symlink_to(peers / b.row["id"])
        with pytest.raises(ValueError):
            a.m3_overlay()
    else:
        grants = base / "generations"
        (grants / a.user).symlink_to(grants / b.user)
        with pytest.raises(manager.Problem, match="marker"):
            a.rotate_credential()


@pytest.fixture
def worker(monkeypatch):
    chain = Path(__file__).resolve().parents[1] / "ci/dev9001_chain"
    monkeypatch.syspath_prepend(str(chain))
    return runpy.run_path(str(chain / "assistant.py"))


def test_cancellation_evidence_requires_exact_foreground(worker):
    verify = worker["verify_interruption"]
    foreground, title = "a"*16, "b"*16
    pg = {"candidates": [foreground, title]}
    browser = {"request": foreground}
    line = f"local_model_finished request={foreground} cancelled=True elapsed_ms=430 eos=False first_text_ms=60"
    verify(pg, browser, line)
    for invalid in ("", line.replace(foreground, title), line.replace("False", "True"),
                    line.replace("True", "False"), line+"\n"+line):
        with pytest.raises(RuntimeError):
            verify(pg, browser, invalid)
    for invalid in ({"candidates": [title]}, {"candidates": []}, {"candidates": [foreground]*2}):
        with pytest.raises(ValueError):
            verify(invalid, browser, line)


def test_private_worker_exchange_rejects_links_and_exposed_proofs(worker, tmp_path):
    read = worker["private_bytes"]
    proof = tmp_path / "proof"
    proof.write_bytes(b"data")
    proof.chmod(0o600)
    assert read(proof) == b"data"
    with pytest.raises(ValueError):
        read(proof, 3)
    proof.chmod(0o640)
    with pytest.raises(ValueError):
        read(proof)
    proof.chmod(0o600)
    link = tmp_path / "other"
    link.symlink_to(proof)
    with pytest.raises(OSError):
        read(link)
    link.unlink()
    os.link(proof, link)
    with pytest.raises(ValueError):
        read(proof)


def test_gpu_rejects_existing_consumers_and_partial_ids(worker, monkeypatch):
    select = worker["selected_gpu"]
    device = "GPU-" + str(uuid4())
    probe = Mock(side_effect=[device+", 42000, 0", "2345", device+", 100, 0", "",
                              device+", 44000, 10", "", device+", 42000, 0", ""])
    monkeypatch.setitem(select.__globals__, "run", probe)
    for invalid in ("0", device[:12], device+"-extra"):
        with pytest.raises(ValueError):
            select(invalid)
    probe.assert_not_called()
    for _ in range(3):
        with pytest.raises(RuntimeError):
            select(device)
    assert select(device) == device


def test_http_assistant_cannot_start_gpu_even_on_a_free_card(worker, monkeypatch, tmp_path):
    monkeypatch.setenv("DEV9001_CHAIN_HTTP", "1")
    probe = Mock()
    monkeypatch.setitem(worker["provider"].__wrapped__.__globals__, "run", probe)
    with pytest.raises(ValueError, match="Local model disabled"):
        with worker["provider"](tmp_path, "GPU-" + str(uuid4()), tmp_path, False):
            pytest.fail("Unexpected local provider")
    probe.assert_not_called()
    assert not list(tmp_path.iterdir())


@pytest.fixture
def recall_audit(request, tmp_path):
    from scripts.tests.test_dev9001_chain import SOURCE, authority

    twenty = getattr(request, "param", False)
    tg = authority(None, twenty=twenty, assistant=True, source=SOURCE.with_name("tg.py"))
    tg.os.environ["DEV9001_CHAIN_HTTP"] = "1"
    n = tg.COUNT
    owners = [uuid4() for _ in range(21 if twenty else 2)]
    usage = [(uuid4(), uuid4(), value) for value in tg.ASSISTANT_TG_C[:n]]
    proof = dict(members=[], retained=[], cancelled={}, revoked={}, running_cancelled={})
    rows, delegates = [], {}

    def chat(i, key):
        item = dict(session="ses_" + key, turn="msg_" + key)
        if key not in ("cancelled", "revoked"):
            model(i, item["session"], item["turn"])
        return item

    actors = [(uuid4(), uuid4().hex) for _ in range(n)]

    def model(i, session, turn):
        login, generation = actors[i]
        rows.append((uuid4(), owners[i], login, sha256(generation.encode()).hexdigest(), session,
                     turn, "actual", 70, 9, 80, str(owners[i]), "dev-9001"))

    for i in range(n):
        op, req, value = usage[i]
        prediction = chat(i, "tg" + str(i))
        plain = chat(i, "chat" + str(i))
        member = dict(**prediction, call="call_" + str(i), tg_sha256=sha256(f"{value:.6f}".encode()).hexdigest(),
                      chat_session=plain["session"], chat_turn=plain["turn"], recall_session=f"ses_memory{i}",
                      recall_turns=[f"msg_{i}_{j}" for j in range(3)])
        proof["members"].append(member)
        args = json.dumps({"properties": [tg.PROPERTY], "smiles": "*" + "C"*(i+2) + "*"}, separators=(",", ":"))
        delegates[owners[i]] = (*actors[i], member["session"], member["turn"], member["call"],
                                sha256(args.encode()).hexdigest(), op, req)
    for j in (0, 1, 2, 0):  # An extra title receipt for the first turn must not count twice.
        for i, member in enumerate(proof["members"]):
            model(i, member["recall_session"], member["recall_turns"][j])
    proof["retained"] = [chat(i, f"held{i}") for i in range(1, 3 if twenty else 2)]
    for key in ("cancelled", "revoked", "running_cancelled"):
        proof[key] = chat(int(key == "running_cancelled"), key)

    def query(sql, params=()):
        result = Mock()
        if "current_database()" in sql:
            result.fetchone.return_value = (tg.DATABASE, "m2_admin", None, "/m2pg")
        elif "SELECT count(*) FROM openscience_m3.operations" in sql:
            result.fetchone.return_value = (n, 2*n, n, 2*n, 2*n)
        elif "FROM openscience_m3.operations o" in sql:
            result.fetchall.return_value = [delegates[params[0]]]
        else:
            assert "FROM openscience_m4.model_requests ORDER BY created_at,request_id" in sql
            result.fetchall.return_value = rows
        return result

    conn = Mock()
    conn.execute.side_effect = query
    tg.policy = lambda: {}
    tg.prediction_usage = lambda *_: usage
    path = tmp_path / "receipts.sqlite"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE receipts(request_id TEXT PRIMARY KEY, input_tokens INTEGER, output_tokens INTEGER)")
        db.executemany("INSERT INTO receipts VALUES(?,?,?)", [(str(r[0]), r[7], r[8]) for r in rows])
    tg.sqlite3 = SimpleNamespace(connect=lambda *a, **kw: sqlite3.connect(path.as_uri() + "?mode=ro", uri=True))
    return SimpleNamespace(proof=proof, rows=rows, path=path, delegates=delegates,
                           verify=lambda: tg.verify_assistant(conn, owners, proof))


@pytest.mark.parametrize("recall_audit", [False, True], indirect=True)
def test_http_recall_turns_reconcile_each_owner_and_all_worker_requests(recall_audit):
    report, candidates = recall_audit.verify()
    assert report["recall_turns"] == 3 * len(recall_audit.proof["members"])
    assert report["provider_matched"] == report["model_requests"] == len(recall_audit.rows)
    assert len(candidates) == 1


@pytest.mark.parametrize("change", ["missing", "missing_turns", "short", "invalid", "duplicate", "reordered", "foreign",
                                    "reused_session", "other_session", "reused_turn"])
def test_http_recall_rejects_mismatched_browser_proof(recall_audit, change):
    a, b = recall_audit.proof["members"]
    turns = a["recall_turns"]
    if change == "missing":
        del a["recall_session"]
    elif change == "missing_turns":
        del a["recall_turns"]
    elif change == "short":
        turns.pop()
    elif change == "invalid":
        turns[1] = None
    elif change == "duplicate":
        turns[1] = turns[0]
    elif change == "reordered":
        turns.reverse()
    elif change == "foreign":
        a["recall_turns"], b["recall_turns"] = b["recall_turns"], turns
    elif change == "reused_session":
        a["recall_session"] = a["session"]
    elif change == "other_session":
        a["recall_session"], b["recall_session"] = b["recall_session"], a["recall_session"]
    else:
        turns[-1] = b["turn"]
    with pytest.raises(RuntimeError):
        recall_audit.verify()


@pytest.mark.parametrize("field", [0, 1], ids=["login", "generation"])
def test_http_recall_rejects_shared_instance_even_when_pg_rows_agree(recall_audit, field):
    a, b = recall_audit.delegates
    record = list(recall_audit.delegates[b])
    record[field] = recall_audit.delegates[a][field]
    recall_audit.delegates[b] = tuple(record)
    column = 2 + field
    value = next(row[column] for row in recall_audit.rows if row[1] == a)
    for i, row in enumerate(recall_audit.rows):
        if row[1] == b:
            recall_audit.rows[i] = (*row[:column], value, *row[column+1:])
    with pytest.raises(RuntimeError, match="Shared assistant"):
        recall_audit.verify()


@pytest.mark.parametrize("change", ["missing", "extra", "duplicate", "provider", "alias", "zero",
                                    "owner", "login", "generation", "workspace", "session", "turn", "state"])
def test_http_recall_rejects_ledger_drift(recall_audit, change):
    rows = recall_audit.rows
    i = next(i for i, row in enumerate(rows) if row[5] == "msg_0_1")
    row, other = rows[i:i+2]
    key = str(row[0])
    with closing(sqlite3.connect(recall_audit.path)) as db, db:
        if change == "missing":
            rows.pop(i)
            db.execute("DELETE FROM receipts WHERE request_id=?", (key,))
        elif change == "extra":
            db.execute("INSERT INTO receipts VALUES(?,?,?)", (str(uuid4()), 70, 9))
        elif change == "duplicate":
            rows.append(row)
        elif change == "provider":
            db.execute("UPDATE receipts SET output_tokens=8 WHERE request_id=?", (key,))
        elif change == "alias":
            db.execute("INSERT INTO receipts VALUES(?,?,?)", (row[0].hex, 70, 9))
        elif change == "zero":
            rows[i] = (*row[:8], 0, *row[9:])
            db.execute("UPDATE receipts SET output_tokens=0 WHERE request_id=?", (key,))
        elif change == "owner":
            rows[i] = (row[0], *other[1:4], *row[4:10], *other[10:])
        else:
            j = {"login": 2, "generation": 3, "session": 4, "turn": 5, "state": 6, "workspace": 10}[change]
            rows[i] = (*row[:j], "estimated" if change == "state" else other[j], *row[j+1:])
    with pytest.raises(RuntimeError):
        recall_audit.verify()
