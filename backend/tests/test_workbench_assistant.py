from __future__ import annotations

import asyncio
from contextlib import ExitStack
from io import BytesIO
import json
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from PIL import Image
import pytest

from app.auth.context import Identity, current_owner_id, user_context
from app.models import WorkbenchAssistantRequest
from app.routers import assistant as routes
from app.services import workbench_assistant as workbench
from app.services.assistant_completion import current_completion_evidence, mark_assistant_result
from app.services.workbench_chemistry import (
    CanvasChemistryError, parse_canvas_structure, parse_structure, structure_facts, validate_candidate,
)
from app.task_control import admission
from test_assistant_entitlements import Repository


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr("app.task_control._start_checker", lambda _: True)
    app = FastAPI()
    app.state.settings = SimpleNamespace(assistant_api_key="fixture", assistant_base_url="https://fixture.test/v1",
                                         assistant_model="fixture", assistant_image_max_bytes=50000,
                                         assistant_transport="responses")
    app.include_router(routes.router)
    with user_context(Identity("11111111-1111-1111-1111-111111111111")), TestClient(app) as client:
        yield client


def request_body(smiles="*CC(C)*"):
    return {"messages": [{"role": "user", "content": "把侧链甲基改成羟基"}], "page_context": {
        "type": "structure_workbench", "version": 1, "captured_at": "2026-12-09T12:00:00+08:00",
        "action_context_revision": "rev-2", "structure": {"smiles": smiles, "canvas_dirty": False,
        "editor_ready": True, "view_mode": "2d", "busy": False, "draft_state": "synced"}}}


def proposal(**fields):
    return workbench.Decision.model_validate({
        "kind": "set_structure", "message": "将侧链甲基替换为羟基。", "evidence": "把侧链甲基改成羟基",
        "smiles": "*CC(O)*", "edit_scope": "local_edit", "edit_site": "[CH3]", "target": None, **fields})


def test_conservative_edit_returns_one_revision_bound_draft():
    body = WorkbenchAssistantRequest.model_validate(request_body())
    event, result = workbench._action(proposal(), body.page_context, parse_structure("*CC(C)*"),
                                      body.messages[-1].content)
    assert event == "action_proposal"
    assert result["basis_revision"] == "rev-2" and result["requires_confirmation"]
    assert result["operations"] == [{"type": "set_structure", "smiles": "*CC(*)O"}]
    assert len(result["proposal_id"]) == 32


@pytest.mark.parametrize("source,target,site", [
    ("CC(O)CCO", "CC(N)CCO", "[OH1]"),                 # two non-equivalent hydroxyl sites
    ("*CC(C)*", "*CCO", "[CH3]"),                      # lost chain attachment
    ("Cl[C@H](F)CCO", "Cl[C@@H](F)CCN", "[OH1]"),    # inverted stereo
    ("F/C=C/CCO", "F/C=C\\CCN", "[OH1]"),             # changed alkene geometry
    ("CCCO", "NNO", "[OH1]"),                         # discarded the structure outside the site
    ("CCO", "CC(Cl)N", "[OH1]"),                       # two new bonds at a single attachment
    ("NCCO", "CNCCCl", "[OH1]"),                       # modified the opposite terminal nitrogen
    ("CC(O)CCl", "FC(N)CCl", "[OH1]"),                 # changed a second substituent
    ("C(Cl)CCC(O)C", "ClC1CCC1(N)C", "[OH1]"),         # added a ring bond between retained atoms
    ("NCCO", "[NH3+]CCCl", "[OH1]"),                  # changed charge away from the cut
    ("[13CH3]CO", "CCN", "[OH1]"),                    # lost an isotope outside the cut
    ("*CC(C)*", "*CC(*)C", "[CH3]"),                   # equivalent result
    ("CCO", "CCN name", "[OH1]"),                     # RDKit's optional name field is not SMILES
    ("*CC(*)C", "*CC(*)O |$star_e;;;star_e;$|", "[CH3]"),  # candidate CX is never accepted
])
def test_rejects_unsafe_or_ambiguous_edit(source, target, site):
    with pytest.raises(CanvasChemistryError):
        validate_candidate(target, parse_structure(source), edit_site=site, local_edit=True)


def test_rdkit_evidence_uses_specific_structure():
    assert structure_facts(parse_structure("CCO"))["functional_group_matches"]["醇羟基"] == 1
    polymer = structure_facts(parse_structure("*CC*"))
    assert polymer["attachment_points"] == 2 and "molecular_weight" not in polymer


@pytest.mark.parametrize("source,target,site", [
    ("CCO", "CCN", "[OH1]"), ("NCCO", "NCCCl", "[OH1]"),
    ("CC(O)CCl", "CC(N)CCl", "[OH1]"), ("CCO", "CC", "[OH1]"),
    ("NCCO.[Cl-]", "NCCCl.[Cl-]", "[OH1]"),
    ("Cl[C@H](F)CCO", "Cl[C@H](F)CCN", "[OH1]"),
    ("F/C=C/CCO", "F/C=C/CCN", "[OH1]"),
    ("*CC(*)C |$star_e;;;star_e;$|", "*CC(*)O", "[CH3]"),
])
def test_allows_edits_confined_to_declared_site(source, target, site):
    result = validate_candidate(target, parse_canvas_structure(source), edit_site=site, local_edit=True)
    assert result == structure_facts(parse_structure(target))["canonical_smiles"]


def test_ketcher_context_routes_with_derived_facts_and_proposes(monkeypatch):
    raw = request_body("*CC(*)C |$star_e;;;star_e;$|")
    body = WorkbenchAssistantRequest.model_validate(raw)
    settings = SimpleNamespace(assistant_api_key="fixture", assistant_base_url="https://test/", assistant_model="model")
    monkeypatch.setattr(workbench, "create_openai_client", lambda **_: SimpleNamespace(close=lambda: None))
    def classify(client, model, messages):
        snapshot = messages[-1]["content"][-1]["text"]
        assert '"canonical_smiles": "*CC(*)C"' in snapshot and '"attachment_points": 2' in snapshot
        assert "star_e" not in snapshot
        return proposal()
    monkeypatch.setattr(workbench, "_classify", classify)
    events = list(workbench.workbench_events(body, [], settings))
    assert [kind for kind, _ in events] == ["stage", "action_proposal", "done"]
    assert events[1][1]["operations"] == [{"type": "set_structure", "smiles": "*CC(*)O"}]
    hydroxy = structure_facts(parse_canvas_structure("*CC(*)O |$star_e;;;star_e;$|"))
    assert hydroxy["functional_group_matches"]["醇羟基"] == 1 and hydroxy["attachment_points"] == 2


def test_other_canvas_annotations_are_read_only_and_never_forwarded():
    source = parse_canvas_structure("CCO |$;;private_label$|")
    facts = structure_facts(source)
    assert facts["extended_annotations_omitted"] and "private_label" not in str(facts)
    with pytest.raises(CanvasChemistryError):
        validate_candidate("CCN", source)
    with pytest.raises(CanvasChemistryError):
        validate_candidate("CCN", source, edit_site="[OH1]", local_edit=True)


@pytest.mark.parametrize("raw", [
    "CCO |$star_e;;$|", "*C |$;;;star_e$|", "*C |$star_e;$| name",
    "*C |$star_e;$|\nother", "CCO |garbage|", "CCO molecule-name",
])
def test_rejects_malformed_or_misplaced_canvas_annotations(raw):
    with pytest.raises(CanvasChemistryError):
        parse_canvas_structure(raw)


@pytest.mark.parametrize("field,value", [("canvas_dirty", True), ("draft_state", "pending"),
                                         ("editor_ready", False), ("busy", True), ("view_mode", "3d")])
def test_unsynchronized_context_never_authorizes_structure_draft(field, value):
    raw = request_body()
    raw["page_context"]["structure"][field] = value
    body = WorkbenchAssistantRequest.model_validate(raw)
    with pytest.raises(CanvasChemistryError):
        workbench._action(proposal(), body.page_context, parse_structure("*CC(C)*"), body.messages[-1].content)


def test_navigation_and_action_are_grounded_in_latest_turn():
    body = WorkbenchAssistantRequest.model_validate(request_body())
    decision = proposal(kind="navigation", edit_scope=None, edit_site=None, smiles=None, target="databaseQuery",
                        evidence="打开数据库", message="打开数据库查询。")
    with pytest.raises(CanvasChemistryError):
        workbench._action(decision, body.page_context, None, body.messages[-1].content)
    name, data = workbench._action(decision, body.page_context, None, "请打开数据库查询")
    assert name == "navigation" and data["target"] == "databaseQuery" and data["basis_revision"] == "rev-2"


def test_context_off_streams_model_text_without_routing_or_canvas(monkeypatch):
    closed = []
    client = SimpleNamespace(close=lambda: closed.append(True))
    monkeypatch.setattr(workbench, "create_openai_client", lambda **args: client)
    monkeypatch.setattr(workbench, "_classify", lambda *a: pytest.fail("unexpected routing"))
    def chunks(_, **kwargs):
        assert "只读画布" not in str(kwargs["messages"])
        yield "回"
        yield "答"
    monkeypatch.setattr(workbench, "stream_responses_text", chunks)
    body = WorkbenchAssistantRequest.model_validate({"messages": [{"role": "user", "content": "你好"}]})
    settings = SimpleNamespace(assistant_api_key="fixture", assistant_base_url="https://test/", assistant_model="model")
    events = list(workbench.workbench_events(body, [], settings))
    assert [data["content"] for kind, data in events if kind == "token"] == ["回", "答"]
    assert events[-1] == ("done", {"message": "回答"}) and closed == [True]


def test_status_text_images_and_early_errors(client, monkeypatch):
    calls = []
    def stream(body, images, settings):
        calls.append([source for source, _ in images])
        yield "token", {"content": "token"}
        yield "done", {"message": "token"}
    monkeypatch.setattr(routes, "workbench_events", stream)
    base = "/api/v1/assistant/workbench"
    status = client.get(base + "/status").json()
    assert status["configured"] and status["image"]["max_files"] == 2 and "api_key" not in status
    body = WorkbenchAssistantRequest.model_validate(request_body())
    response = client.post(base + "/chat/stream", json=body.model_dump(mode="json"))
    assert response.status_code == 200 and "event: done" in response.text
    png = BytesIO()
    Image.new("RGB", (16, 16)).save(png, "PNG")
    image = ("image.png", png.getvalue(), "image/png")
    files = [("canvas_image", image), ("image", image)]
    out = client.post(base + "/chat/image-stream", data={"payload": body.model_dump_json()}, files=files)
    assert out.status_code == 200 and "event: done" in out.text
    assert calls == [[], ["canvas", "user"]]
    for invalid, form in [
        (files, body.model_copy(update={"page_context": None}).model_dump_json()),
        (files + [("image", image)], body.model_dump_json()),
        ([("image", ("bad.png", b"\x89PNG\r\n\x1a\ntruncated", "image/png"))], body.model_dump_json()),
    ]:
        assert client.post(base + "/chat/image-stream", data={"payload": form}, files=invalid).status_code == 422
    assert calls == [[], ["canvas", "user"]]


@pytest.fixture
def metered(client, monkeypatch):
    monkeypatch.setenv("USAGE_ENTITLEMENTS_ENABLED", "true")
    policy = Path(__file__).resolve().parents[2] / "config/examples/entitlements-example-v1.json"
    client.app.state.entitlement_policy = json.loads(policy.read_text())
    client.app.state.entitlement_repository = Repository()
    return client.app.state.entitlement_repository


@pytest.mark.parametrize("transport", ["chat_completions", None])
def test_workbench_requires_explicit_responses_before_reserving_or_calling(client, metered, monkeypatch, transport):
    settings = client.app.state.settings
    if transport is None:
        del settings.assistant_transport
    else:
        settings.assistant_transport = transport
    monkeypatch.setattr(routes, "workbench_events", lambda *_: pytest.fail("unexpected provider dispatch"))
    base = "/api/v1/assistant/workbench"
    assert client.get(base + "/status").json()["configured"] is False
    png = BytesIO()
    Image.new("RGB", (8, 8)).save(png, "PNG")
    text = client.post(base + "/chat/stream", json=request_body(), headers={"Idempotency-Key": "unavailable-text"})
    image = client.post(base + "/chat/image-stream", data={"payload": json.dumps(request_body())},
                        files={"image": ("sample.png", png.getvalue(), "image/png")},
                        headers={"Idempotency-Key": "unavailable-image"})
    assert text.status_code == image.status_code == 503
    assert not metered.rows and not metered.calls


def test_workbench_existing_receipt_survives_transport_change(client, metered, monkeypatch):
    def answer(*_):
        mark_assistant_result(local_result=True)
        yield "done", {"message": "saved"}

    monkeypatch.setattr(routes, "workbench_events", answer)
    url = "/api/v1/assistant/workbench/chat/stream"
    headers = {"Idempotency-Key": "saved-answer"}
    first = client.post(url, json=request_body(), headers=headers)
    assert first.status_code == 200 and "event: done" in first.text
    op_id = first.headers["x-usage-operation-id"]
    assert metered.rows[op_id]["state"] == "succeeded"
    calls = list(metered.calls)
    client.app.state.settings.assistant_transport = "chat_completions"
    monkeypatch.setattr(routes, "workbench_events", lambda *_: pytest.fail("replay must not dispatch"))
    replay = client.post(url, json=request_body(), headers=headers)
    assert replay.status_code == 200 and replay.headers["x-usage-operation-id"] == op_id
    assert "event: done" in replay.text and "saved" in replay.text
    assert metered.calls == calls


@pytest.mark.parametrize("same_owner", [True, False])
def test_capacity_release_replays_without_redispatch_and_fresh_turn_charges_once(client, metered, monkeypatch, same_owner):
    calls = []

    def answer(*_):
        calls.append(current_owner_id())
        mark_assistant_result(local_result=True)
        yield "done", {"message": "ok"}

    def ask(key):
        return client.post("/api/v1/assistant/workbench/chat/stream", json=request_body(),
                           headers={"Idempotency-Key": key})

    monkeypatch.setattr(routes, "workbench_events", answer)
    with ExitStack() as busy:
        owners = [current_owner_id()] if same_owner else ["22222222-2222-2222-2222-222222222222",
                                                         "33333333-3333-3333-3333-333333333333"]
        for owner in owners:
            busy.enter_context(admission("ai", owner_user_id=owner))
        blocked = ask("busy-turn")
    op_id = blocked.headers["x-usage-operation-id"]
    assert metered.rows[op_id]["state"] == "released" and metered.rows[op_id]["qualified"] is False
    replay = ask("busy-turn")
    assert replay.headers["x-usage-operation-id"] == op_id and not calls
    for response in (blocked, replay):
        assert response.status_code == 200 and "event: error" in response.text
        event = json.loads(response.text.split("event: error\ndata: ")[1])
        assert event["code"] == "workbench_capacity_released" and event["operation_id"] == op_id
    fresh = ask("fresh-turn")
    assert "event: done" in fresh.text and "event: done" in ask("fresh-turn").text
    assert calls == [current_owner_id()]
    assert [op["qualified"] for op in metered.rows.values()] == [False, True]


@pytest.mark.parametrize("attempted", [False, True])
def test_late_429_never_certifies_capacity_release(client, metered, monkeypatch, attempted):
    def late_failure(*_):
        yield "stage", {"code": "composing_answer"}
        if attempted:
            current_completion_evidence().begin_provider("answer")
        raise HTTPException(429, {"code": "channel_capacity"})

    monkeypatch.setattr(routes, "workbench_events", late_failure)
    headers = {"Idempotency-Key": "late-failure"}
    url = "/api/v1/assistant/workbench/chat/stream"
    first = client.post(url, json=request_body(), headers=headers)
    assert "admission_error" in first.text and "workbench_capacity_released" not in first.text
    row = metered.rows[first.headers["x-usage-operation-id"]]
    assert row["state"] == ("unknown" if attempted else "released")
    replay = client.post(url, json=request_body(), headers=headers)
    assert "workbench_capacity_released" not in replay.text
    assert replay.status_code == (409 if attempted else 200)


def test_capacity_without_metering_preserves_original_retry(client, monkeypatch):
    monkeypatch.delenv("USAGE_ENTITLEMENTS_ENABLED", raising=False)
    with admission("ai"):
        response = client.post("/api/v1/assistant/workbench/chat/stream", json=request_body())
    assert "admission_error" in response.text and "workbench_capacity_released" not in response.text


def test_workbench_image_quota_checks_run_off_loop_and_bind_image_source(client, metered, monkeypatch):
    # Real admission uses synchronous PostgreSQL. Both the first reservation and
    # replay lookup must leave the event loop free for other owners.
    lookup = metered.lookup
    checks = []

    def checked_lookup(**kwargs):
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        checks.append((current_owner_id(), loop))
        return lookup(**kwargs)

    monkeypatch.setattr(metered, "lookup", checked_lookup)
    monkeypatch.setattr(workbench, "create_openai_client", lambda **_: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(workbench, "_classify", lambda *_: proposal())
    image = BytesIO()
    Image.new("RGB", (8, 8)).save(image, "PNG")

    def post(source):
        return client.post("/api/v1/assistant/workbench/chat/image-stream",
                           headers={"Idempotency-Key": "image-turn-1"},
                           data={"payload": json.dumps(request_body())},
                           files={source: ("canvas.png", image.getvalue(), "image/png")})

    first = post("canvas_image")
    assert first.status_code == 200 and "event: action_proposal" in first.text
    replay = post("canvas_image")
    assert replay.status_code == 200 and replay.headers["x-usage-operation-id"] == first.headers["x-usage-operation-id"]
    assert post("image").status_code == 409
    assert checks and set(checks) == {(current_owner_id(), None)}
    assert [name for name, _ in metered.calls] == ["reserve", "begin_dispatch", "claim_running", "settle"]


def test_workbench_replay_is_per_owner_and_preserves_proposal(client, metered, monkeypatch):
    owners = []

    def classify(*_):
        owners.append(current_owner_id())
        # JSON text may contain a literal Unicode line separator. It is data,
        # not a new SSE field.
        return proposal(message="预览\u2028修改")

    monkeypatch.setattr(workbench, "create_openai_client", lambda **_: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(workbench, "_classify", classify)
    url = "/api/v1/assistant/workbench/chat/stream"
    headers = {"Idempotency-Key": "same-workbench-turn"}
    assert client.post(url, json=request_body()).status_code == 400
    first_owner = current_owner_id()
    second_owner = "22222222-2222-2222-2222-222222222222"
    first = client.post(url, json=request_body(), headers=headers)
    with user_context(Identity(second_owner)):
        second = client.post(url, json=request_body(), headers=headers)
    replay = client.post(url, json=request_body(), headers=headers)
    assert [first.status_code, second.status_code, replay.status_code] == [200, 200, 200]
    assert owners == [first_owner, second_owner]
    first_id = first.headers["x-usage-operation-id"]
    second_id = second.headers["x-usage-operation-id"]
    assert first_id != second_id and replay.headers["x-usage-operation-id"] == first_id
    for owner, op_id, response in ((first_owner, first_id, first), (second_owner, second_id, second)):
        row = metered.rows[op_id]
        assert (row["owner_user_id"], row["module"], row["state"]) == (owner, "assistant", "succeeded")
        event, = row["result_json"]["events"]
        assert event["event"] == "action_proposal" and event["payload"]["basis_revision"] == "rev-2"
        assert event["payload"]["proposal_id"] in response.text
        assert (event["payload"]["proposal_id"] in replay.text) == (owner == first_owner)
    assert [name for name, _ in metered.calls].count("settle") == 2
