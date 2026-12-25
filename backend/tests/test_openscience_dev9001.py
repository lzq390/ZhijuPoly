"""9001 login hints with the real auth router and an in-memory auth transport."""
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
import pytest

from app.auth.middleware import AuthenticationMiddleware
from app.auth.dev9001_origins import HTTP_COOKIE, HTTP_ORIGIN, HTTP_SWITCH, validate_origins
from app.auth.openscience_dev9001 import dev9001_config, dev9001_origins
from app.auth.router import router
from app.auth.settings import AuthSettings
from test_auth_production_http import IdentityFixture


PARENT = "https://app.dev.example:9001"
AGENT = "https://agent.dev.example:9001"
OWNER = "10000000-0000-0000-0000-000000000001"
HINT = "openscience.private"
SESSION = "/api/v1/auth/session"


@pytest.fixture
def settings(monkeypatch):
    monkeypatch.setenv("OPENSCIENCE_DEV9001_PARENT_ORIGIN", PARENT)
    monkeypatch.setenv("OPENSCIENCE_DEV9001_AGENT_ORIGIN", AGENT)
    return AuthSettings("unused", "unused", "unused", cookie_name="nexpoly_dev_9001",
                        allowed_origins=(PARENT,), runtime_environment="dev")


@pytest.mark.parametrize("agent", [
    "", PARENT, AGENT + "/", AGENT + "?x=1", AGENT + "#",
    "http://agent.dev.example:9001", "https://agent.dev.example:9000",
    "https://agent.dev.example:9011", "https://agent.dev.example:09001",
    "https://*.dev.example:9001", "https://agent.dev.other:9001",
    "https://user@agent.dev.example:9001", "https://agent..dev.example:9001",
    "https://agent.dev.example:9001\n",
])
def test_invalid_agent_profiles_are_closed(settings, monkeypatch, agent):
    monkeypatch.setenv("OPENSCIENCE_DEV9001_AGENT_ORIGIN", agent)
    assert dev9001_config(settings) is None


@pytest.mark.parametrize("changes", [
    {"runtime_environment": "prod"}, {"cookie_secure": False}, {"cookie_name": "nexpoly_session"},
    {"allowed_origins": (PARENT, AGENT)}, {"allowed_origins": (AGENT,)},
    {"cookie_name": "nexpoly_dev_session"}, {"cookie_name": "nexpoly_dev_another"},
])
def test_requires_exclusive_dev_settings(settings, changes):
    assert dev9001_config(settings) == (PARENT, AGENT)
    assert dev9001_config(replace(settings, **changes)) is None


def test_private_entry_uses_exact_request_origin(settings):
    host = (b"host", urlsplit(PARENT).netloc.encode())
    origin = (b"origin", PARENT.encode())

    def check(*headers, method="POST", scheme="https"):
        request = Request({"type": "http", "headers": list(headers), "scheme": scheme, "method": method})
        return dev9001_origins(request, settings)

    assert check(host, origin) == check(host, method="GET") == (PARENT, AGENT)
    assert check(host) is None
    assert check(host, origin, origin) is None
    assert check(host, host, origin) is None
    assert check(host, (b"origin", AGENT.encode()), method="GET") is None
    assert check((b"x-forwarded-host", host[1]), origin) is None
    assert check(host, origin, (b"x-forwarded-proto", b"https"), scheme="http") is None


class Bindings:
    def __init__(self):
        self.calls = []
        self.tier = "member"
        self.allowed_db = True
        self.binding = OWNER
        self.unavailable = False

    @contextmanager
    def connection(self):
        self.calls.append("auth")
        if self.unavailable:
            raise RuntimeError("unavailable-private-detail")
        yield self

    def resolve_access_tier(self, *, owner_user_id):
        return self.tier

    def execute(self, sql, params=None):
        if "statement_timeout" in sql:
            return
        if "current_database()" in sql:
            return SimpleNamespace(fetchone=lambda: {"allowed": self.allowed_db})
        assert "e.enabled" in sql and "b.enabled" in sql and "'dev-9001'" in sql
        assert "s.revoked_at IS NULL" in sql
        self.calls.append(params)
        return SimpleNamespace(fetchone=lambda: {"workspace_user_id": self.binding} if self.binding else None)


@pytest.fixture
def client(settings):
    app = FastAPI()
    auth = app.state.auth = IdentityFixture(settings)
    bindings = app.state.entitlement_repository = Bindings()
    auth.connection = bindings.connection
    app.include_router(router)
    app.add_middleware(AuthenticationMiddleware, auth_service=auth)
    with TestClient(app, base_url=PARENT) as browser:
        yield browser, bindings


def login(browser, username="fixture-a"):
    response = browser.post("/api/v1/auth/login", headers={"Origin": PARENT},
                            json={"username": username, "password": "unused"})
    assert response.status_code == 200
    assert "Secure" in response.headers["set-cookie"]
    return response.json()


def test_unconfigured_login_and_session_do_not_add_database_work(client, monkeypatch):
    browser, bindings = client
    monkeypatch.delenv("OPENSCIENCE_DEV9001_PARENT_ORIGIN")
    monkeypatch.delenv("OPENSCIENCE_DEV9001_AGENT_ORIGIN")
    assert HINT not in login(browser)["capabilities"]
    assert HINT not in browser.get(SESSION).json()["capabilities"]
    assert not bindings.calls


def test_hint_follows_binding_on_each_login_and_session_refresh(client):
    browser, bindings = client
    assert browser.get(SESSION).json()["capabilities"][HINT] is False
    assert not bindings.calls
    first = login(browser)
    assert first["capabilities"][HINT] is True
    assert bindings.calls == ["auth", (OWNER, first["session_id"])]
    assert browser.get(SESSION).json()["capabilities"][HINT] is True
    bindings.binding = None
    assert browser.get(SESSION).json()["capabilities"][HINT] is False
    bindings.binding = OWNER
    assert login(browser, "fixture-b")["capabilities"][HINT] is False


def test_tier_password_and_incomplete_profile_do_not_query_bindings(client, monkeypatch):
    browser, bindings = client
    bindings.tier = "free"
    assert login(browser)["capabilities"][HINT] is False
    bindings.tier = "member"
    session = next(iter(browser.app.state.auth.sessions.values()))
    session["must_change_password"] = True
    assert browser.get(SESSION).json()["capabilities"][HINT] is False
    session["must_change_password"] = False
    monkeypatch.delenv("OPENSCIENCE_DEV9001_AGENT_ORIGIN")
    assert browser.get(SESSION).json()["capabilities"][HINT] is False
    assert not bindings.calls


def test_wrong_database_or_binding_failure_preserves_platform_login(client, caplog):
    browser, bindings = client
    bindings.allowed_db = False
    assert login(browser)["capabilities"][HINT] is False
    assert bindings.calls == ["auth"]
    bindings.allowed_db, bindings.unavailable = True, True
    for result in (login(browser), browser.get(SESSION).json()):
        assert result["authenticated"] and result["account_type"] == "member"
        assert result["capabilities"]["openscience.use"] is True
        assert result["capabilities"][HINT] is False
    assert "unavailable-private-detail" not in caplog.text


def test_authority_origin_size_limit(settings, monkeypatch):
    # The ticket body has a 256-character limit, including scheme and port.
    domain = ".".join(["a" * 60] * 3 + ["b" * 58])
    parent, agent = (f"https://{name}.{domain}:9001" for name in ("app", "agent"))
    monkeypatch.setenv("OPENSCIENCE_DEV9001_PARENT_ORIGIN", parent)
    monkeypatch.setenv("OPENSCIENCE_DEV9001_AGENT_ORIGIN", agent)
    assert dev9001_config(replace(settings, allowed_origins=(parent,))) is None


def test_only_exact_unix_proxy_contract_can_supply_https(settings):
    host = urlsplit(PARENT).netloc.encode()
    headers = [(b"host", host), (b"origin", PARENT.encode()), (b"x-forwarded-host", host),
               (b"x-forwarded-port", b"9001"), (b"x-forwarded-proto", b"https")]

    def check(values, **scope):
        return dev9001_origins(Request({"type": "http", "scheme": "http", "method": "POST",
                                        "headers": values, **scope}), settings)

    local = {"client": None, "server": None}
    assert check(headers, **local) == (PARENT, AGENT)
    assert check(headers) is None
    assert check(headers, client=("127.0.0.1", 1), server=None) is None
    assert check(headers, server=("127.0.0.1", 9001), client=None) is None
    assert check(headers + [(b"forwarded", b"proto=https")], **local) is None
    for i in range(len(headers)):
        assert check(headers[:i] + headers[i + 1:], **local) is None
        assert check(headers + [headers[i]], **local) is None
        assert check(headers[:i] + [(headers[i][0], b"wrong")] + headers[i + 1:], **local) is None


def test_unix_edge_preserves_auth_limiter_identity(settings):
    from app.auth.openscience_dev9001 import authentication_peer

    host = urlsplit(PARENT).netloc.encode()
    edge = [(b"host", host), (b"origin", PARENT.encode()), (b"x-forwarded-host", host),
            (b"x-forwarded-port", b"9001"), (b"x-forwarded-proto", b"https")]

    def peer(real, forwarded, extra=(), client=None):
        headers = [*edge, (b"x-real-ip", real), (b"x-forwarded-for", forwarded), *extra]
        return authentication_peer(Request({"type": "http", "scheme": "http", "method": "POST",
                                             "client": client, "server": None, "headers": headers}), settings)

    for address in (b"192.0.2.1", b"192.0.2.2", b"2001:db8::2"):
        assert peer(address, address) == address.decode()
        assert peer(address, address, client=("127.0.0.1", 1234)) == "127.0.0.1"
        assert peer(address, address, [(b"x-real-ip", address)]) == "unknown"
        assert peer(address, b"192.0.2.3") == "unknown"
    assert peer(b"bad", b"bad") == "unknown"


@pytest.fixture
def authority_environment(settings, monkeypatch):
    # The CI shard provides a separate ledger DB to the M4 tests. A 9001
    # authority must never inherit that DSN, even when both suites run together.
    monkeypatch.delenv("OPENSCIENCE_M4_MODEL_TEST_DSN", raising=False)
    for key, value in {
        "GPU_BROKER_ENVIRONMENT": "dev", "ALLOWED_ORIGINS": PARENT,
        "AUTH_COOKIE_NAME": settings.cookie_name, "AUTH_COOKIE_SECURE": "true",
        "APP_POSTGRES_DSN": "dbname=nexpoly_dev host=lab-postgres user=dev_api",
        "AUTH_POSTGRES_DSN": "dbname=nexpoly_dev host=lab-postgres user=dev_auth",
        "APP_SERVICE_POSTGRES_DSN": "dbname=nexpoly_dev host=lab-postgres user=dev_service",
    }.items():
        monkeypatch.setenv(key, value)


@pytest.mark.parametrize("key,value", [
    ("AUTH_POSTGRES_DSN", "dbname=nexpoly_dev host=lab-postgres user=dev_api"),
    ("AUTH_POSTGRES_DSN", "dbname=nexpoly_dev host=lab-postgres user=nexpoly_dev"),
    ("AUTH_POSTGRES_DSN", "dbname=nexpoly_dev host=lab-postgres user=dev_auth port=5555"),
    ("AUTH_POSTGRES_DSN", "dbname=nexpoly_dev host=lab-postgres user=dev_auth hostaddr=127.0.0.1"),
    ("AUTH_POSTGRES_DSN", "dbname=nexpoly_dev host=another-db user=dev_auth"),
    ("AUTH_POSTGRES_DSN", "dbname=nexpoly_prod host=lab-postgres user=dev_auth"),
    ("AUTH_POSTGRES_DSN", "dbname=nexpoly_dev9001_test host=/m2pg user=m2_auth"),
    ("GPU_BROKER_ENVIRONMENT", "prod"), ("OPENSCIENCE_M4_ENABLED", "1"),
    ("OPENSCIENCE_M4_MODEL_TEST_DSN", "dbname=m4_model_test"),
    ("AUTH_COOKIE_NAME", "nexpoly_session"), ("OPENSCIENCE_M2_ADMIN_DSN", "admin"),
    ("OPENSCIENCE_M2_PASSWORD_A_FILE", "seed"), ("OPENSCIENCE_M3_GATEWAY_TOKEN_FILE", "credential"),
])
def test_authority_excludes_mixed_targets_and_fixture_modes(authority_environment, monkeypatch, key, value):
    from app.auth.openscience_dev9001 import authority_settings

    assert authority_settings()[1:] == (PARENT, AGENT)
    monkeypatch.setenv(key, value)
    with pytest.raises(ValueError):
        authority_settings()


@pytest.fixture
def assistant_environment(authority_environment, monkeypatch):
    for name, value in {
        "AUTH_POSTGRES_DSN": "dbname=nexpoly_dev9001_test host=/m2pg user=m2_auth",
        "APP_POSTGRES_DSN": "dbname=nexpoly_dev9001_test host=/m2pg user=m2_api",
        "APP_SERVICE_POSTGRES_DSN": "dbname=nexpoly_dev9001_test host=/m2pg user=m2_service",
        "DEV9001_CHAIN_ASSISTANT": "1", "DEV9001_DISPOSABLE_CI": "1", "DEV9001_CHAIN_TG": "1",
        "M4_LOCAL_MODEL": "qwen2.5-7b-instruct", "OPENSCIENCE_M2_ENVIRONMENT": "dev-9001",
        "ALLOWED_ORIGINS": "https://app.dev.test:9001",
        "OPENSCIENCE_DEV9001_PARENT_ORIGIN": "https://app.dev.test:9001",
        "OPENSCIENCE_DEV9001_AGENT_ORIGIN": "https://agent.dev.test:9001",
        "OPENSCIENCE_M2_ROUTER_TOKEN_FILE": "/exchange/key",
    }.items():
        monkeypatch.setenv(name, value)


@pytest.fixture
def http_settings(assistant_environment, monkeypatch):
    from app.auth.openscience_dev9001 import authority_settings

    for name, value in {
        HTTP_SWITCH: "1", "AUTH_COOKIE_NAME": HTTP_COOKIE, "AUTH_COOKIE_SECURE": "false",
        "ALLOWED_ORIGINS": HTTP_ORIGIN, "OPENSCIENCE_DEV9001_PARENT_ORIGIN": HTTP_ORIGIN,
        "OPENSCIENCE_DEV9001_AGENT_ORIGIN": HTTP_ORIGIN,
    }.items():
        monkeypatch.setenv(name, value)
    settings, parent, agent = authority_settings()
    assert settings.dev9001_http and not settings.development_http_enabled
    assert parent == agent == HTTP_ORIGIN
    return settings


@pytest.mark.parametrize("key,value", [
    (HTTP_SWITCH, "0"), (HTTP_SWITCH, "true"), ("AUTH_COOKIE_NAME", "nexpoly_dev_9001"),
    ("AUTH_COOKIE_SECURE", "true"), ("AUTH_PROD_HTTP_ENABLED", "true"),
    ("AUTH_DEV_HTTP_ORIGINS", HTTP_ORIGIN), ("FORWARDED_ALLOW_IPS", "*"),
    ("GPU_BROKER_ENVIRONMENT", "prod"), ("ALLOWED_ORIGINS", HTTP_ORIGIN + "," + PARENT),
    ("OPENSCIENCE_DEV9001_PARENT_ORIGIN", HTTP_ORIGIN + "/"),
    ("OPENSCIENCE_DEV9001_AGENT_ORIGIN", HTTP_ORIGIN.replace("9001", "9011")),
])
def test_http_development_is_exact_and_opt_in(http_settings, monkeypatch, key, value):
    from app.auth.openscience_dev9001 import authority_settings

    with pytest.raises(ValueError):
        validate_origins(HTTP_ORIGIN, HTTP_ORIGIN)
    with pytest.raises(ValueError):
        validate_origins(PARENT, AGENT, http_dev=True)
    monkeypatch.setenv(key, value)
    with pytest.raises(ValueError):
        authority_settings()


def test_http_platform_exact_edge_cookie_preload_and_csrf(http_settings):
    from app.auth.service import AuthService, csrf_token

    app = FastAPI()
    auth = app.state.auth = IdentityFixture(http_settings)
    bindings = app.state.entitlement_repository = Bindings()
    auth.connection = bindings.connection
    login_fixture = auth.login
    token = "P" * 43

    def issue(*args, **kwargs):
        session, key = login_fixture(*args, **kwargs)
        auth.sessions[token] = auth.sessions.pop(key)
        return session, token

    auth.login = issue
    app.include_router(router)
    app.add_middleware(AuthenticationMiddleware, auth_service=auth)
    host = urlsplit(HTTP_ORIGIN).netloc
    edge = {"X-Forwarded-Host": host, "X-Forwarded-Port": "9001", "X-Forwarded-Proto": "http"}
    login_path = "/api/v1/auth/login"
    body = {"username": "fixture-a", "password": "unused"}

    async def socket(scope, receive, send):
        await app({**scope, "client": None, "server": None}, receive, send)

    assert TestClient(app, base_url=HTTP_ORIGIN).get(SESSION, headers=edge).status_code == 403
    with TestClient(socket, base_url=HTTP_ORIGIN, headers=edge) as browser:
        for bad in ({}, {"Origin": "null"}, {"Origin": PARENT}, {"Origin": HTTP_ORIGIN, "Host": "other:9001"},
                    {"Origin": HTTP_ORIGIN, "X-Forwarded-Proto": "https"}, {"Origin": HTTP_ORIGIN, "Forwarded": "x"}):
            assert browser.post(login_path, json=body, headers=bad).status_code == 403
        assert auth.login_calls == 0
        response = browser.post(login_path, json=body, headers={"Origin": HTTP_ORIGIN})
        assert response.status_code == 200 and response.json()["capabilities"][HINT]
        cookie = response.headers["set-cookie"]
        assert cookie.startswith(HTTP_COOKIE + "=") and "HttpOnly" in cookie and "Secure" not in cookie
        assert "Path=/" in cookie and "Domain=" not in cookie and "SameSite=lax" in cookie
        assert browser.get(SESSION).json()["capabilities"][HINT]
        current = f"{HTTP_COOKIE}={token}"
        assert browser.get(SESSION, headers={"Cookie": f"nexpoly_dev_session=old; {current}"}).status_code == 200
        assert browser.get(SESSION, headers={"Cookie": f"{current}; {current}"}).status_code == 400
        assert browser.get(SESSION, headers={"Origin": HTTP_ORIGIN.replace("9001", "9000")}).status_code == 403
        logout = "/api/v1/auth/logout"
        headers = {"Origin": HTTP_ORIGIN, "X-Session-Context": "session-1"}
        assert browser.post(logout, headers=headers).status_code == 403
        headers["X-CSRF-Token"] = csrf_token(token)
        assert browser.post(logout, headers={**headers, "X-Session-Context": "stale"}).status_code == 409
        assert browser.post(logout, headers=headers).status_code == 204
        assert not browser.get(SESSION).json()["authenticated"]
    legacy = AuthSettings("unused", "unused", "unused")
    assert AuthService(legacy)._session_hash(token) != AuthService(http_settings)._session_hash(token)


@pytest.mark.parametrize("variable,value", [
    ("DEV9001_CHAIN_ASSISTANT", "true"), ("DEV9001_DISPOSABLE_CI", "0"), ("DEV9001_CHAIN_TG", "0"),
    ("OPENSCIENCE_M2_ROUTER_TOKEN_FILE", "/tmp/key"), ("OPENSCIENCE_M2_ENVIRONMENT", "dev-m1"),
    ("M4_EXTERNAL_MODEL", "another"), ("M4_MODEL_SOCKET", "/tmp/model.sock"),
    ("M4_LOCAL_MODEL", "another"), ("M4_KNOWLEDGE_KEY_FILE", "/tmp/k"),
    ("OPENSCIENCE_M3_ADAPTERS_ENABLED", "1"), ("OPENSCIENCE_M4_ENABLED", "1"),
])
def test_assistant_requires_dedicated_offline_mode(assistant_environment, monkeypatch, variable, value):
    from app.auth.openscience_dev9001 import authority_settings

    assert authority_settings()[1] == "https://app.dev.test:9001"
    monkeypatch.setenv(variable, value)
    with pytest.raises(ValueError):
        authority_settings()


def test_assistant_refuses_live_development_target(authority_environment, monkeypatch):
    from app.auth.openscience_dev9001 import authority_settings

    monkeypatch.setenv("DEV9001_CHAIN_ASSISTANT", "1")
    with pytest.raises(ValueError):
        authority_settings()


def test_assistant_generation_is_strict_and_rechecked(tmp_path, monkeypatch):
    from app.auth import openscience_dev9001 as dev
    from app.auth.openscience_delegation_dev import Delegations

    monkeypatch.setattr(dev, "Path", lambda _: tmp_path)
    service = Delegations(None, AGENT, b"gateway", None, environment="dev-9001", workspaces={OWNER})
    old = "a" * 64
    current = "b" * 64
    marker = tmp_path / OWNER
    assert not service.current_generation(OWNER, old)
    marker.write_text(old)
    marker.chmod(0o444)
    assert service.current_generation(OWNER, old)
    assert not service.current_generation("unbound", old)
    marker.unlink()
    marker.write_text(current)
    marker.chmod(0o444)
    assert not service.current_generation(OWNER, old)
    assert service.current_generation(OWNER, current)
    marker.rename(tmp_path / "copy")
    marker.symlink_to(tmp_path / "copy")
    assert not service.current_generation(OWNER, current)
    marker.unlink()
    marker.write_text(current + "\n")
    marker.chmod(0o444)
    assert not service.current_generation(OWNER, current)


@pytest.fixture
def isolated_authority(assistant_environment, monkeypatch):
    import importlib.util
    from pathlib import Path
    from app.auth import openscience_dev9001 as dev
    # Load the module's default app only in this test namespace. No shared
    # authority, database connection, model or listener is initialized.
    original = Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes", lambda p: b"r"*43 if str(p) == "/exchange/key" else original(p))
    monkeypatch.setattr(dev, "assistant_credentials", lambda *_: (b"g"*43, b"m"*43, frozenset({OWNER})))
    spec = importlib.util.spec_from_file_location("isolated_9001_authority",
                                                  Path(dev.__file__).with_name("openscience_dev.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_assistant_installs_only_private_model_and_delegation_routes(isolated_authority, monkeypatch):
    from app.auth.openscience_delegation_dev import ISSUE, EXCHANGE
    from app.auth.openscience_m4_model import BASE
    from fastapi import HTTPException
    from app.postgres_database import runtime_postgres_connection

    module = isolated_authority
    switches = ("DEV9001_DISPOSABLE_CI", "DEV9001_CHAIN_TWENTY", "DEV9001_CHAIN_MIXED",
                "DEV9001_CHAIN_CATALOG", "DEV9001_CHAIN_POOLED", "NEXPOLY_DB_POOL_ENABLED")
    with monkeypatch.context() as profile:
        for key in switches:
            profile.setenv(key, "1")
        choose = module._membership_connection
        assert choose(platform_login=True, assistant_ci=True) is runtime_postgres_connection
        for platform, assistant in ((False, True), (True, False), (False, False)):
            assert choose(platform_login=platform, assistant_ci=assistant) is module.timing.owner_connection
        for key in switches:
            profile.delenv(key)
            assert choose(platform_login=True, assistant_ci=True) is module.timing.owner_connection
            profile.setenv(key, "1")
    ordinary = {r.path for r in module.app.routes}
    assert ordinary == {"/api/v1/openscience/workspace-ticket", *module.INTERNAL_ROUTES}
    app = module.create_app(assistant_ci=True)
    assert {r.path for r in app.routes} - ordinary == {
        ISSUE, EXCHANGE, BASE + "/usage", BASE + "/v1/chat/completions", BASE + "/v1/responses"}
    for tool in ("polymerize_monomers", "dft_job_submit", "get_polytao_capabilities"):
        with pytest.raises(HTTPException) as exc:
            app.state.openscience_m3.issue(SimpleNamespace(tool=tool))
        assert exc.value.status_code == 403
    monkeypatch.delenv("DEV9001_CHAIN_ASSISTANT")
    with pytest.raises(ValueError):
        module.create_app(assistant_ci=True)


def test_assistant_native_claim_checks_arguments_and_blocks_revoked_delivery():
    from contextlib import nullcontext
    import hashlib
    import json
    from unittest.mock import Mock
    from uuid import uuid4
    from fastapi import HTTPException
    from app.auth.openscience_delegation_dev import Delegations

    conn = Mock()
    auth = SimpleNamespace(connection=lambda: nullcontext(conn))
    service = Delegations(auth, AGENT, b"gateway", None, environment="dev-9001", workspaces={OWNER})
    args = {"smiles": "*CC*", "properties": ["Glass transition temperature"]}
    raw = json.dumps(args, sort_keys=True, separators=(",", ":")).encode()
    path = "/api/v1/predict"
    digest = hashlib.sha256(raw).hexdigest()
    row = dict(owner_id=OWNER, login_id=uuid4(), operation_id=uuid4(), workspace_user_id=OWNER,
               tool="predict_polymer_properties", arguments_sha256=digest, method="POST", path=path,
               query="", request_sha256=digest, workspace_generation="a"*64, native_key=None)
    service.lookup = Mock(return_value=(row, 100))
    for changes in ({"smiles": "*CCC*"}, {"properties": ["Density"]}, {"owner": OWNER}):
        altered = json.dumps({**args, **changes}).encode()
        row["request_sha256"] = hashlib.sha256(altered).hexdigest()
        with pytest.raises(HTTPException) as exc:
            service.claim(b"test", "POST", path, "", row["request_sha256"], "gateway", altered)
        assert exc.value.status_code == 403
    conn.execute.assert_not_called()
    row["request_sha256"] = digest
    identity, *_ = service.claim(b"test", "POST", path, "", digest, "gateway", raw)
    assert identity.user_id == OWNER and service.can_deliver(b"test")
    service.lookup.side_effect = HTTPException(401)
    assert not service.can_deliver(b"test")


def test_assistant_model_principal_rechecks_generation_and_handoff(monkeypatch):
    from contextlib import nullcontext
    from hashlib import sha256
    from unittest.mock import Mock
    from uuid import uuid4
    from fastapi import HTTPException
    from app.auth import openscience_dev9001 as dev, openscience_m4_dev, openscience_m4_model

    install = Mock()
    monkeypatch.setattr(openscience_m4_model, "install_model", install)
    conn = Mock()
    auth = SimpleNamespace(connection=lambda: nullcontext(conn))
    inspect = Mock(return_value=dict(workspace_user_id=OWNER, valid_until=2**40))
    key, marker = b"m"*43, "a"*64
    monkeypatch.setattr(dev, "generation", lambda owner: marker if owner == OWNER else None)
    openscience_m4_dev.install(FastAPI(), auth, AGENT, PARENT, inspect, environment="dev-9001",
                               workspaces={OWNER}, model_key=key)
    principal = install.call_args.args[1]
    headers = [(b"authorization", b"Bearer " + key), (b"x-m4-handoff", b"z"*43),
               (b"x-m4-generation", marker.encode()), (b"x-m4-turn-expires-ms", b"3000000000000"),
               (b"x-m4-session", b"ses_test"), (b"x-m4-turn", b"msg_test"), (b"x-m4-request", str(uuid4()).encode())]
    request = Request({"type": "http", "headers": headers, "path": openscience_m4_model.BASE + "/v1/responses"})
    handoff = {"handoff_id": uuid4()}
    conn.execute.return_value.fetchone.side_effect = [handoff, True, handoff, None, handoff, True]
    current = principal(request)
    assert current["workspace_generation_fingerprint"] == sha256(marker.encode()).hexdigest()
    assert current["scope"] == "model.invoke"
    with pytest.raises(HTTPException) as revoked:
        principal(request)
    assert revoked.value.status_code == 401
    marker = "b"*64
    with pytest.raises(HTTPException) as rotated:
        principal(request)
    assert rotated.value.status_code == 401
    headers.append((b"cookie", b"invalid"))
    with pytest.raises(HTTPException) as mixed:
        principal(Request({**request.scope, "headers": headers}))
    assert mixed.value.status_code == 403


@pytest.mark.parametrize("n", range(2, 22))
def test_local_tool_reference_resolves_only_the_current_explicit_input(n):
    import json
    from app.auth.openscience_m4_model import prepare_model_request, INSTRUCT_MODEL
    from app.auth.openscience_m4_tools import PREDICT, prediction_call
    tg = "Glass transition temperature"
    structure = "*" + "C" * n + "*"
    question = f'Predict {tg} for SMILES "{structure}".'
    tool = {"type": "function", "function": {"name": PREDICT, "parameters": {"type": "object"}}}
    body = {"model": INSTRUCT_MODEL, "tools": [tool], "messages": [
        {"role": "user", "content": "Predict Tg for SMILES *OCCO*."},
        {"role": "assistant", "content": "Please confirm."},
        {"role": "user", "content": question},
    ]}
    work, scope = prepare_model_request(body, "chat.completions", INSTRUCT_MODEL, current_structure=True)
    assert work["messages"][-1]["content"] == question
    assert work["tools"][0]["function"]["parameters"]["properties"]["smiles"]["enum"] == ["$current"]
    assert not work["force_function"]
    args = {"smiles": "$current", "properties": [tg]}
    def generated(**changes):
        return json.dumps({"name": PREDICT, "arguments": {**args, **changes}})

    exact = prediction_call(generated(), scope=scope, current_structure=True)
    assert json.loads(exact["arguments"]) == {"smiles": structure, "properties": [tg]}
    assert prediction_call(generated(), scope=scope) is None
    assert prediction_call(generated(), current_structure=True) is None
    assert prediction_call(generated(), scope=scope, forced=True, current_structure=True) is None
    for bad in [dict(smiles="*OCCO*"), dict(smiles="$previous"), dict(properties=["Density"]),
                dict(properties=[tg, tg]), dict(owner="test")]:
        assert prediction_call(generated(**bad), scope=scope, current_structure=True) is None
    # A plain answer cannot acquire tool authority.
    assert prediction_call("Tg?", scope=scope, current_structure=True) is None
    other, _ = prepare_model_request(body, "chat.completions", INSTRUCT_MODEL)
    assert other["tools"] == [tool]


@pytest.mark.parametrize("protocol", ["chat.completions", "responses"])
def test_short_tg_prompt_advertises_only_the_current_reference(protocol):
    import json
    from app.auth.openscience_m4_model import INSTRUCT_MODEL, prepare_model_request
    from app.auth.openscience_m4_tools import PREDICT, prediction_call

    structure = "*OC(=O)c1ccc(CC*)cc1"
    prompt = f"Predict Tg for SMILES {structure}"
    function = {"name": PREDICT, "parameters": {"type": "object"}}
    messages = [{"role": "user", "content": prompt}]
    if protocol == "responses":
        body = {"model": INSTRUCT_MODEL, "input": messages, "tools": [{"type": "function", **function}]}
    else:
        body = {"model": INSTRUCT_MODEL, "messages": messages,
                "tools": [{"type": "function", "function": function}]}
    work, scope = prepare_model_request(body, protocol, INSTRUCT_MODEL, current_structure=True)
    assert not work["force_function"] and work["messages"][-1]["content"] == prompt
    offered = work["tools"][0]["function"]
    assert "$current" in offered["description"] and structure not in json.dumps(offered)
    args = {"smiles": structure, "properties": ["Glass transition temperature"]}
    echoed = json.dumps({"name": PREDICT, "arguments": args})
    assert prediction_call(echoed, scope=scope, current_structure=True) is None
    resolved = prediction_call(echoed.replace(structure, "$current"), scope=scope, current_structure=True)
    assert resolved["name"] == PREDICT and json.loads(resolved["arguments"]) == args


@pytest.mark.parametrize("question", [
    "Predict Tg for *CC* and *CCC*.", "Predict Tg for this polymer.",
    "Predict Density for *CC*.", "Predict Tg for *CC* and $current.",
])
def test_local_reference_rejects_ambiguous_or_inherited_inputs(question):
    from fastapi import HTTPException
    from app.auth.openscience_m4_tools import current_structure_tool, auto_prediction_scope
    messages = [{"role": "user", "content": "Predict Tg for *OCCO*."}, {"role": "user", "content": question}]
    with pytest.raises(HTTPException):
        current_structure_tool(messages, auto_prediction_scope(messages))


def test_login_queue_does_not_exhaust_rf_threads(settings, monkeypatch):
    """Blocked logins wait outside AnyIO's shared worker pool."""
    import asyncio
    import threading
    from anyio import CapacityLimiter, to_thread
    from fastapi import Response
    from app.auth import router as routes

    def verify(name, password, peer, *, isolated_origin):
        assert not isolated_origin and password == "test-password"
        entered.set()
        assert release.wait(5)
        return {"session_max_age": 60}, name

    async def exercise():
        shared = to_thread.current_default_thread_limiter()
        old_limit = shared.total_tokens
        shared.total_tokens = 2
        gate = CapacityLimiter(1)
        auth = SimpleNamespace(settings=settings, login=verify)
        state = SimpleNamespace(auth=auth, login_limiter=gate)
        request = Request({"type":"http", "app":SimpleNamespace(state=state), "method":"POST",
                           "scheme":"https", "headers":[], "client":("127.0.0.1", 42100)})
        jobs = [asyncio.create_task(routes.login(routes.LoginBody(username=name, password="test-password"),
                                                 request, Response())) for name in ("one", "two", "three")]
        try:
            async with asyncio.timeout(3):
                while not entered.is_set() or gate.statistics().tasks_waiting != 2:
                    await asyncio.sleep(.01)
                assert shared.borrowed_tokens == 1
                assert await to_thread.run_sync(lambda: "RF ready") == "RF ready"
                jobs[1].cancel()
                with pytest.raises(asyncio.CancelledError):
                    await jobs[1]
                assert gate.statistics().tasks_waiting == 1
        finally:
            release.set()
            results = await asyncio.gather(*jobs, return_exceptions=True)
            shared.total_tokens = old_limit
        assert results[0] == "one" and results[2] == "three"
        assert gate.borrowed_tokens == 0

    entered, release = threading.Event(), threading.Event()
    monkeypatch.setattr(routes, "_account_response", lambda request, session, token: token)
    asyncio.run(exercise())


@pytest.fixture
def live_billing():
    from contextlib import nullcontext
    from unittest.mock import Mock
    from task_usage.entitlement_access import accepted_release_ledgers

    cursor = Mock()
    connection = Mock()
    connection.cursor.return_value = nullcontext(cursor)
    contract = dict(actor=OWNER, tiers="usage_entitlements.owner_entitlements", ledger="governance.schema_migrations",
                    n=2, protected=True, releases=accepted_release_ledgers()[-1])
    return connection, cursor, contract


@pytest.mark.parametrize("change", [
    "prebilling", "unknown", "checksum", "tiers", "ledger", "actor", "n", "protected", "releases"
])
def test_pooled_membership_rejects_unsafe_contract_before_owner_read(live_billing, change):
    from task_usage.entitlement_access import EntitlementPolicyError, resolve_billing_membership

    connection, cursor, contract = live_billing
    if change == "prebilling":
        contract["releases"] = contract["releases"][:-2]
    elif change == "unknown":
        contract["releases"].append({"version": "0027_unreviewed", "checksum": "a"*64})
    elif change == "checksum":
        contract["releases"][0]["checksum"] = "a"*64
    else:
        contract[change] = None
    cursor.fetchone.return_value = contract
    with pytest.raises(EntitlementPolicyError):
        resolve_billing_membership(connection, owner_user_id=OWNER)
    cursor.execute.assert_called_once()
    sql = cursor.execute.call_args.args[0]
    assert "FROM billing.accounts" not in sql
    assert "ORDER BY entry.version" in sql and "version,checksum" in sql and "relforcerowsecurity" in sql


def test_pooled_grant_reads_exact_ledger_then_live_tier_with_expiry(isolated_authority, live_billing, monkeypatch):
    from contextlib import nullcontext
    from datetime import datetime, timedelta, timezone
    from unittest.mock import Mock
    from uuid import uuid4
    from fastapi import HTTPException
    from app.auth.context import current_owner_id, is_service_context, service_context
    from task_usage.entitlement_access import EntitlementPolicyError, accepted_release_ledgers

    module = isolated_authority
    connection, cursor, contract = live_billing
    for key in ("DEV9001_CHAIN_TWENTY", "DEV9001_CHAIN_MIXED", "DEV9001_CHAIN_CATALOG",
                "DEV9001_CHAIN_POOLED", "NEXPOLY_DB_POOL_ENABLED"):
        monkeypatch.setenv(key, "1")

    def checkout(dsn):
        assert "m2_api" in dsn and current_owner_id() == OWNER and not is_service_context()
        return nullcontext(connection)

    monkeypatch.setattr(module, "runtime_postgres_connection", checkout)
    app = module.create_app(assistant_ci=True)
    inspect = app.state.openscience_m3.inspect_handoff
    auth = Mock()
    now = datetime.now(timezone.utc)
    paid = now + timedelta(seconds=12)
    session = dict(login_issued_at=now, checked_at=now, expires_at=now + timedelta(minutes=5))
    handoff = dict(revoked_at=None, owner_id=OWNER, login_id=uuid4(), workspace_user_id=OWNER,
                   issued_at=now, handoff_id=uuid4())

    def grant(row):
        auth.execute.side_effect = [Mock(**{"fetchone.return_value": value})
                                    for value in ({"allowed": True}, session, {"binding": OWNER})]
        cursor.reset_mock()
        cursor.fetchone.side_effect = [contract, row]
        with service_context():
            try:
                return inspect(auth, handoff)
            finally:
                assert is_service_context()
                assert cursor.execute.call_count == 2
                sql, params = cursor.execute.call_args.args
                assert params == (OWNER,) and "s.paid_through>clock_timestamp()" in sql
                assert "override_tier IS NOT NULL" in sql and "a.legacy_member" in sql and "AS paid_until" in sql

    assert grant(dict(tier="member", paid_until=paid))["valid_until"] == paid.timestamp()
    contract["releases"] = accepted_release_ledgers()[-2]
    assert grant(dict(tier="member", paid_until=None))["valid_until"] == now.timestamp() + 30
    session["expires_at"] = now + timedelta(seconds=6)
    assert grant(dict(tier="member", paid_until=paid))["valid_until"] == session["expires_at"].timestamp()
    for revoked in (None, dict(tier="free", paid_until=paid)):
        with pytest.raises(HTTPException) as denied:
            grant(revoked)
        assert denied.value.status_code == 403
    with pytest.raises(EntitlementPolicyError):
        grant(dict(tier="invalid", paid_until=None))


def test_unpooled_grant_keeps_original_access_and_expiry_reads(isolated_authority, monkeypatch):
    from contextlib import nullcontext
    from datetime import datetime, timedelta, timezone
    from unittest.mock import Mock
    from uuid import uuid4

    module = isolated_authority
    monkeypatch.delenv("DEV9001_CHAIN_POOLED", raising=False)
    previous = Mock(return_value="member")
    monkeypatch.setattr(module, "resolve_access_tier", previous)
    monkeypatch.setattr(module, "resolve_billing_membership", Mock(side_effect=AssertionError))
    auth, owner_db = Mock(), Mock()
    monkeypatch.setattr(module.timing, "owner_connection", lambda dsn: nullcontext(owner_db))
    inspect = module.create_app(assistant_ci=True).state.openscience_m3.inspect_handoff
    now = datetime.now(timezone.utc)
    paid = now + timedelta(seconds=10)
    session = dict(login_issued_at=now, checked_at=now, expires_at=now + timedelta(minutes=2))
    auth.execute.side_effect = [Mock(**{"fetchone.return_value": value})
                                for value in ({"allowed": True}, session, {"binding": OWNER})]
    owner_db.execute.return_value.fetchone.return_value = {"paid_until": paid}
    row = dict(revoked_at=None, owner_id=OWNER, login_id=uuid4(), workspace_user_id=OWNER,
               issued_at=now, handoff_id=uuid4())
    assert inspect(auth, row)["valid_until"] == paid.timestamp()
    previous.assert_called_once_with(owner_db, owner_user_id=OWNER)
    owner_db.execute.assert_called_once()
