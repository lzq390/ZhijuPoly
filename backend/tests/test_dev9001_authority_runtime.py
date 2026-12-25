"""Dedicated authority assembly and live checks, with no network or database access."""
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import HTTPException, Request

from app import dev9001_config as config
from app.auth import openscience_delegation_dev as m3, openscience_dev9001 as dev
from app.auth.context import Identity, current_identity, is_service_context, service_context
from app.auth.dev9001_origins import HTTP_ORIGIN
from app.auth.openscience_m4_model import BASE
from app.auth.openscience_m4_tools import PREDICT, auto_prediction_scope, prediction_call


PARENT = "https://portal.dev.example.org:9001"
AGENT = "https://assistant.dev.example.org:9001"
TOOL = "predict_polymer_properties"
TG = "Glass transition temperature"
PREDICT_PATH = "/api/v1/predict"


@pytest.fixture
def runtime(monkeypatch, tmp_path):
    # Load through the real plan reader. The test domain and lab-postgres name
    # are data only. Any accidental connection is a test failure.
    import psycopg

    monkeypatch.setattr(psycopg, "connect", lambda *a, **kw: pytest.fail("Unexpected database access"))
    for key in list(os.environ):
        if key.startswith(("DEV9001_", "OPENSCIENCE_", "M3_", "M4_", "NEXPOLY_CAPACITY20_")):
            monkeypatch.delenv(key)
    for name in ("PI_POSTGRES_DSN", "LAB_DATA_POSTGRES_DSN"):
        monkeypatch.delenv(name, raising=False)
    root = tmp_path.resolve()
    monkeypatch.setattr(config, "ROOT", root)
    root.chmod(0o700)
    (root / "assistant").mkdir(mode=0o700)
    owners = {role: dict(environment="dev-9001", user_id=str(uuid4()), workspace=uuid4().hex,
                         uid=210000+i, gid=210000+i, filesystem_uuid=str(uuid4()))
              for i, role in enumerate(config.ROLES)}
    plan = json.dumps(dict(environment="dev-9001", deployment=uuid4().hex, backing_uuid=str(uuid4()),
                           low_mib=32768, recover_mib=36864, max_active=20, owners=owners)).encode()
    for name, raw in (("plan.json", plan), ("router.key", b"r"*43),
                      ("gateway.key", b"g"*43), ("assistant/model.key", b"m"*43)):
        (root / name).write_bytes(raw)
        (root / name).chmod(0o600)
    for name, value in {
        **config.REQUIRED, config.PARENT: PARENT, config.AGENT: AGENT, "ALLOWED_ORIGINS": PARENT,
        "NEXPOLY_DEV9001_REGISTRY_SHA256": sha256(plan).hexdigest(),
        "USAGE_ENTITLEMENTS_POLICY_FILE": "/run/dev9001/policy.json",
        **{name: f"dbname=nexpoly_dev host=lab-postgres user=dev_{role}" for role, name in config.DSNS.items()},
    }.items():
        monkeypatch.setenv(name, value)
    profile = config.load_profile()
    spec = spec_from_file_location("private_runtime_authority", Path(dev.__file__).with_name("openscience_dev.py"))
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, profile


def test_only_the_explicit_profile_installs_private_assistant(runtime):
    module, profile = runtime
    assert module.app is None
    for options in ({}, {"assistant_ci": True}):
        with pytest.raises(ValueError):
            module.create_app(**options)
    app = module.create_runtime_authority(profile)
    paths = {r.path for r in app.routes}
    assert paths == {"/api/v1/openscience/workspace-ticket", *module.INTERNAL_ROUTES, m3.ISSUE, m3.EXCHANGE,
                     BASE + "/v1/chat/completions", BASE + "/v1/responses", BASE + "/usage"}
    assert app.state.dev9001_runtime and not getattr(app.state, "assistant_ci", False)
    authority = app.state.openscience_m3
    assert authority.runtime and authority.workspaces == profile.owners
    assert set(authority.keys) == {"gateway"}
    for altered in (replace(profile, gateway_key=profile.router_key),
                    replace(profile, control=next(iter(profile.owners))),
                    replace(profile, owners=frozenset()),
                    replace(profile, agent=PARENT)):
        with pytest.raises(ValueError):
            module.create_runtime_authority(altered)


@pytest.mark.parametrize("key, value", [
    ("NEXPOLY_DEV9001_RUNTIME", "0"), ("OPENSCIENCE_M2_ENVIRONMENT", "dev-m1"),
    ("DEV9001_DISPOSABLE_CI", "1"), ("DEV9001_CHAIN_MIXED", "1"),
    ("OPENSCIENCE_M3_GATEWAY_TOKEN_FILE", "/exchange/gateway.key"),
    ("OPENSCIENCE_M2_ADMIN_DSN", "unexpected"), ("OPENSCIENCE_M4_ENABLED", "1"),
    ("M4_LOCAL_MODEL", "other"), ("M4_EXTERNAL_MODEL", "another"),
    ("M4_MODEL_SOCKET", "/tmp/m4.sock"), ("M4_KNOWLEDGE_KEY_FILE", "/tmp/key"),
    ("AUTH_POSTGRES_DSN", "dbname=nexpoly_dev host=lab-postgres user=postgres"),
    ("AUTH_POSTGRES_DSN", "dbname=nexpoly_dev9001_test host=/m2pg user=m2_auth"),
    ("APP_SERVICE_POSTGRES_DSN", "dbname=nexpoly_dev host=lab-postgres user=dev_auth"),
    ("AUTH_COOKIE_SECURE", "false"),
])
def test_runtime_factory_rejects_drift_after_profile_load(runtime, monkeypatch, key, value):
    module, profile = runtime
    monkeypatch.setenv(key, value)
    with pytest.raises(ValueError):
        module.create_runtime_authority(profile)


def test_http_exchange_binds_the_ticket_to_the_present_login(runtime, monkeypatch):
    import hmac

    module, tls_profile = runtime
    module.Redeem.model_rebuild(_types_namespace=vars(module))
    ticket = dict(ticket="T" * 43, handoff_id=uuid4(), parent_origin=PARENT, agent_origin=AGENT)
    tls = module.create_runtime_authority(tls_profile)
    tls_redeem = next(r.endpoint for r in tls.routes if r.name == "redeem")
    for value in ("a" * 64, None):
        with pytest.raises(HTTPException, match="HTTP session binding"):
            tls_redeem(module.Redeem(**ticket, http_session_hash=value))

    for key, value in {**config.required_settings(http_dev=True), "ALLOWED_ORIGINS": HTTP_ORIGIN,
                       config.PARENT: HTTP_ORIGIN, config.AGENT: HTTP_ORIGIN}.items():
        monkeypatch.setenv(key, value)
    profile = config.load_profile()
    assert profile.parent == profile.agent == HTTP_ORIGIN
    with pytest.raises(ValueError):
        module.create_runtime_authority(tls_profile)
    monkeypatch.setattr(module, "runtime_postgres_connection", lambda _: nullcontext(object()))
    monkeypatch.setattr(module, "resolve_billing_membership", lambda *a, **kw: dict(tier="member", paid_until=None))
    app = module.create_runtime_authority(profile)
    owner, login = next(iter(profile.owners)), uuid4()
    token = "P" * 43
    session_hash = hmac.digest(token.encode(), b"nexpoly/dev9001/http/session/v1", "sha256")
    assert app.state.auth._session_hash(token) == session_hash
    now = datetime.now(timezone.utc)
    handoff = dict(parent_origin=HTTP_ORIGIN, agent_origin=HTTP_ORIGIN, owner_id=owner,
                   workspace_user_id=owner, login_id=login, revoked_at=None, issued_at=now, handoff_id=ticket["handoff_id"])
    consumed = []

    def query(sql, args=()):
        if "FROM openscience_m2.handoffs" in sql:
            result = handoff
        elif "UPDATE openscience_m2.handoffs" in sql:
            consumed.append(args)
            result = {"handoff_id": handoff["handoff_id"]}
        elif "pg_has_role" in sql:
            result = {"allowed": True}
        elif "FROM auth.sessions" in sql:
            assert "s.token_hash=%s" in sql and "FOR SHARE OF u,s" in sql and args[:2] == (login, owner)
            result = (dict(login_issued_at=now, checked_at=now, expires_at=now + timedelta(minutes=1))
                      if args[2] == session_hash else None)
        else:
            assert "lock_workspace" in sql
            result = {"binding": owner}
        return Mock(**{"fetchone.return_value": result})

    conn = Mock()
    conn.execute.side_effect = query
    monkeypatch.setattr(app.state.auth, "connection", lambda: nullcontext(conn))
    redeem = next(r.endpoint for r in app.routes if r.name == "redeem")
    ticket.update(parent_origin=HTTP_ORIGIN, agent_origin=HTTP_ORIGIN)
    with pytest.raises(HTTPException, match="HTTP session binding"):
        redeem(module.Redeem(**ticket))
    with pytest.raises(ValueError):
        module.Redeem(**ticket, http_session_hash="0" * 63)
    with pytest.raises(HTTPException, match="Login is no longer active"):
        redeem(module.Redeem(**ticket, http_session_hash="a" * 64))
    assert not consumed
    response = redeem(module.Redeem(**ticket, http_session_hash=session_hash.hex()))
    assert len(consumed) == 1 and json.loads(response.body)["session_id"] == str(login)
    assert session_hash.hex().encode() not in response.body


def test_portal_rechecks_live_owner_login_binding_and_membership(runtime, monkeypatch):
    module, profile = runtime
    owner, login = next(iter(profile.owners)), str(uuid4())
    actor = Identity(owner, login)
    now = datetime.now(timezone.utc)
    member = dict(tier="member", paid_until=None)
    state = dict(allowed=True, binding=owner, member=member,
                 session=dict(login_issued_at=now, checked_at=now, expires_at=now+timedelta(minutes=1)))
    auth, api = Mock(), object()

    def query(sql, args=()):
        if "pg_has_role" in sql:
            value = {"allowed": state["allowed"]}
        elif "FROM auth.sessions" in sql:
            assert args == (UUID(login), owner)
            assert "s.revoked_at IS NULL" in sql and "FOR SHARE OF u,s" in sql and "u.status='active'" in sql
            value = state["session"]
        else:
            assert "lock_workspace" in sql and args == ("dev-9001", owner)
            value = {"binding": state["binding"]}
        return Mock(**{"fetchone.return_value": value})

    def checkout(dsn):
        assert "dev_app" in dsn and current_identity().user_id == owner and not is_service_context()
        return nullcontext(api)

    def membership(connection, *, owner_user_id):
        assert connection is api and owner_user_id == owner
        return state["member"]

    auth.execute.side_effect = query
    monkeypatch.setattr(module, "runtime_postgres_connection", checkout)
    monkeypatch.setattr(module, "resolve_billing_membership", membership)
    app = module.create_runtime_authority(profile)
    monkeypatch.setattr(app.state.auth, "connection", lambda: nullcontext(auth))
    check = app.state.check_dev9001_portal
    with service_context():
        for invalid in (Identity(profile.control, login), Identity(owner),
                        replace(actor, must_change_password=True), None):
            assert not check(invalid)
        auth.execute.assert_not_called()
        assert check(actor) and is_service_context()
        for name, bad in (("allowed", False), ("session", None), ("binding", None),
                          ("binding", profile.control), ("member", None),
                          ("member", dict(tier="free", paid_until=None)),
                          ("member", dict(tier="member", paid_until=now-timedelta(seconds=2)))):
            original, state[name] = state[name], bad
            assert not check(actor) and is_service_context()
            state[name] = original
        assert check(actor)
        auth.execute.side_effect = RuntimeError("authorization unavailable")
        assert not check(actor)


def test_ordinary_member_can_predict_but_cannot_acquire_a_workspace(runtime, monkeypatch):
    module, profile = runtime
    actor = Identity(str(uuid4()), str(uuid4()))
    now = datetime.now(timezone.utc)
    session = dict(login_issued_at=now, checked_at=now, expires_at=now+timedelta(minutes=1))
    membership = Mock(return_value=dict(tier="member", paid_until=None))
    monkeypatch.setattr(module, "runtime_postgres_connection", lambda _: nullcontext(object()))
    monkeypatch.setattr(module, "resolve_billing_membership", membership)
    app = module.create_runtime_authority(profile)
    conn = Mock()
    monkeypatch.setattr(app.state.auth, "connection", lambda: nullcontext(conn))
    check = app.state.check_dev9001_portal

    def recheck(login, mapping):
        conn.execute.return_value.fetchone.side_effect = [dict(allowed=True), login, mapping]
        return check(actor)

    assert recheck(session, None)
    query, arguments = conn.execute.call_args.args
    assert "FROM openscience_m2.workspace_bindings" in query and "enabled" not in query
    assert arguments == ("dev-9001", actor.user_id, actor.user_id)
    assert membership.call_args.kwargs["owner_user_id"] == actor.user_id
    assert not recheck(session, {"unexpected": True})
    assert not recheck(None, None)
    membership.return_value = dict(tier="free", paid_until=None)
    assert not recheck(session, None)
    # Neither missing workspace privilege nor a pilot revocation can fall
    # through to the ordinary branch on ticket/handoff authorization.
    membership.return_value = dict(tier="member", paid_until=None)
    inspect = app.state.openscience_m3.inspect_handoff
    for owner in (actor.user_id, profile.control):
        row = dict(owner_id=owner, login_id=actor.session_id, revoked_at=None,
                   parent_origin=PARENT, agent_origin=AGENT)
        with pytest.raises(HTTPException, match="outside the development plan"):
            inspect(conn, row)


def test_control_never_gets_a_preload_hint(runtime, monkeypatch):
    module, profile = runtime
    app = module.create_runtime_authority(profile)
    app.state.dev9001_owners = profile.owners
    request = Request({"type": "http", "app": app})
    session = dict(user_id=profile.control, session_id=str(uuid4()), must_change_password=False)
    hint = {"openscience.use": True}
    monkeypatch.setattr(app.state.auth, "connection", Mock(side_effect=AssertionError("Unexpected query")))
    dev.add_preload_hint(request, session, hint)
    assert hint["openscience.private"] is False
    app.state.auth.connection.assert_not_called()


def operation_row(profile, args):
    raw = json.dumps(args, sort_keys=True, separators=(",", ":")).encode()
    digest = sha256(raw).hexdigest()
    owner = next(iter(profile.owners))
    return raw, dict(owner_id=owner, login_id=uuid4(), operation_id=uuid4(), workspace_user_id=owner,
                     tool=TOOL, job_id=None, arguments_sha256=digest, method="POST", path=PREDICT_PATH, query="",
                     request_sha256=digest, workspace_generation="a"*64, native_key=None, handoff_id=uuid4())


def test_delegation_accepts_the_current_tg_structure_once_and_keeps_fixture_restriction(runtime, monkeypatch):
    module, profile = runtime
    app = module.create_runtime_authority(profile)
    authority = app.state.openscience_m3
    structure = "*OC(=O)c1ccc(CC*)cc1"
    scope = auto_prediction_scope([{"role": "user", "content": f"Predict Tg for SMILES {structure}"}])
    call = prediction_call(json.dumps(dict(name=PREDICT, arguments=dict(smiles="$current", properties=[TG]))),
                           current_structure=True, scope=scope)
    args = json.loads(call["arguments"])
    assert args == dict(smiles=structure, properties=[TG])
    raw, row = operation_row(profile, args)
    conn = Mock()
    monkeypatch.setattr(app.state.auth, "connection", lambda: nullcontext(conn))
    monkeypatch.setattr(authority, "lookup", Mock(return_value=(row, 2**40)))
    fixture = m3.Delegations(app.state.auth, AGENT, profile.gateway_key, None,
                             environment="dev-9001", workspaces=profile.owners)
    assert not fixture._permitted_structure(structure) and fixture._permitted_structure("*CC*")
    for changed in (dict(smiles="*CC*"), dict(properties=["Density"]), dict(extra="x")):
        altered = json.dumps({**args, **changed}).encode()
        with pytest.raises(HTTPException, match="approved arguments"):
            authority.claim(b"token", "POST", PREDICT_PATH, "", sha256(altered).hexdigest(), "gateway", altered)
    conn.execute.assert_not_called()
    conn.execute.return_value.fetchone.side_effect = [dict(used_at=True), None]
    identity, *_ = authority.claim(b"token", "POST", PREDICT_PATH, "", row["request_sha256"], "gateway", raw)
    assert identity == Identity(row["owner_id"], str(row["login_id"]), str(row["operation_id"]))
    with pytest.raises(HTTPException, match="consumed"):
        authority.claim(b"token", "POST", PREDICT_PATH, "", row["request_sha256"], "gateway", raw)


def test_exchange_consumes_gateway_capability_in_same_transaction(runtime, monkeypatch):
    module, profile = runtime
    app = module.create_runtime_authority(profile)
    authority = app.state.openscience_m3
    conn = Mock()
    monkeypatch.setattr(app.state.auth, "connection", lambda: nullcontext(conn))
    _, row = operation_row(profile, dict(smiles="*CO*", properties=[TG]))
    monkeypatch.setattr(authority, "checked_operation", Mock(return_value=(row, 2**40)))
    body = m3.Exchange(operation_token="x"*43, tool=TOOL, arguments_sha256=row["arguments_sha256"],
                       method="POST", path=PREDICT_PATH, request_sha256=row["request_sha256"])
    conn.execute.return_value.fetchone.side_effect = [dict(used_at=True), None]
    assert authority.exchange(body)["operation_id"] == str(row["operation_id"])
    with pytest.raises(HTTPException, match="consumed"):
        authority.exchange(body)
    assert [args.args[0].strip().split()[0] for args in conn.execute.call_args_list] == ["UPDATE", "INSERT", "UPDATE"]


@pytest.mark.asyncio
async def test_runtime_requires_unix_listener_and_checks_cancellation(runtime, monkeypatch):
    module, profile = runtime
    app = module.create_runtime_authority(profile)
    authority = app.state.openscience_m3
    _, row = operation_row(profile, dict(smiles="*CO*", properties=[TG]))
    conn = Mock()
    monkeypatch.setattr(app.state.auth, "connection", lambda: nullcontext(conn))
    monkeypatch.setattr(authority, "lookup", Mock(return_value=(row, 2**40)))
    monkeypatch.setattr(authority, "live_handoff", Mock(return_value={"handoff_id": str(row["handoff_id"])}))
    body = dict(action="cancel", operation_token="x"*43, operation_id=str(row["operation_id"]),
                agent_session="y"*43, agent_origin=AGENT)
    headers = {"Authorization": "Bearer " + profile.router_key.decode()}

    async def uds(scope, receive, send):
        await app({**scope, "client": None, "server": None}, receive, send)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=AGENT) as tcp:
        assert (await tcp.post(m3.ISSUE, headers=headers, json=body)).status_code == 403
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=uds), base_url=AGENT) as client:
        assert (await client.post(m3.ISSUE, json=body)).status_code == 403
        assert (await client.post(PREDICT_PATH, json={})).status_code == 403
        assert (await client.post(m3.ISSUE, headers=headers, json=body)).status_code == 409
        gate = app.state.mixed_gate = SimpleNamespace(cancel_assistant=Mock(return_value=True))
        wrong = {**body, "operation_id": str(uuid4())}
        assert (await client.post(m3.ISSUE, headers=headers, json=wrong)).status_code == 403
        gate.cancel_assistant.assert_not_called()
        conn.execute.assert_not_called()
        conn.execute.return_value.fetchone.side_effect = [{"operation_id": row["operation_id"]}, None]
        assert (await client.post(m3.ISSUE, headers=headers, json=body)).json() == {"state": "cancelled"}
        gate.cancel_assistant.assert_called_once_with(
            Identity(row["owner_id"], str(row["login_id"]), str(row["operation_id"])))
        isolation, gateway, lock, native = conn.execute.call_args_list
        assert "READ COMMITTED" in isolation.args[0]
        assert "audience='capability-gateway'" in gateway.args[0]
        assert gateway.args[1] == (m3.token_hash(body["operation_token"]), row["operation_id"])
        assert "FOR UPDATE" in lock.args[0] and lock.args[1] == (row["operation_id"],)
        assert "audience='nexpoly-native' AND used_at IS NULL" in native.args[0]
        assert native.args[1] == (row["operation_id"],)


@pytest.mark.asyncio
async def test_running_prediction_keeps_grant_and_cancellation_waits_for_commit(runtime, monkeypatch):
    module, profile = runtime
    app = module.create_runtime_authority(profile)
    actor = Identity(next(iter(profile.owners)), str(uuid4()), str(uuid4()))
    monkeypatch.setattr(app.state.openscience_m3, "cancellation_identity", lambda _: actor)
    conn = Mock()

    @contextmanager
    def lost_commit():
        yield conn
        raise HTTPException(503, "Commit not confirmed")

    monkeypatch.setattr(app.state.auth, "connection", lost_commit)
    gate = app.state.mixed_gate = SimpleNamespace(cancel_assistant=Mock(return_value=False))
    body = dict(action="cancel", operation_token="x"*43, operation_id=actor.request_id,
                agent_session="y"*43, agent_origin=AGENT)
    headers = {"Authorization": "Bearer " + profile.router_key.decode()}

    async def uds(scope, receive, send):
        await app({**scope, "client": None, "server": None}, receive, send)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=uds), base_url=AGENT) as client:
        assert (await client.post(m3.ISSUE, headers=headers, json=body)).status_code == 409
        conn.execute.assert_not_called()
        gate.cancel_assistant.return_value = True
        conn.execute.return_value.fetchone.side_effect = [{"operation_id": UUID(actor.request_id)}, None]
        assert (await client.post(m3.ISSUE, headers=headers, json=body)).status_code == 503
        assert conn.execute.call_count == 4


@pytest.mark.parametrize("receipt", [None, 200])
def test_empty_gate_cannot_confirm_cancel_after_native_claim(runtime, monkeypatch, receipt):
    module, profile = runtime
    app = module.create_runtime_authority(profile)
    conn = Mock()
    monkeypatch.setattr(app.state.auth, "connection", lambda: nullcontext(conn))
    body = m3.CancelPrediction(action="cancel", operation_token="x"*43, operation_id=uuid4(),
                               agent_session="y"*43, agent_origin=AGENT)
    conn.execute.return_value.fetchone.side_effect = [
        {"operation_id": body.operation_id}, {"used_at": datetime.now(timezone.utc), "response_status": receipt},
    ]
    with pytest.raises(HTTPException, match="Prediction not queued"):
        app.state.openscience_m3.retire_prediction(body, local_request=False)
    assert conn.execute.call_count == 3
