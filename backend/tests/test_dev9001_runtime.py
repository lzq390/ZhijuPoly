"""Offline checks for the single process, production-code development composition."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

from fastapi import FastAPI, Request
import httpx
import pytest

from app import dev9001_config as config, dev9001_runtime as server

BASE = Path(__file__).resolve().parents[2]
PARENT = "https://p.dev.example.org:9001"
AGENT = "https://a.dev.example.org:9001"


def settings():
    return {**config.REQUIRED, config.PARENT: PARENT, config.AGENT: AGENT, "ALLOWED_ORIGINS": PARENT,
            "USAGE_ENTITLEMENTS_POLICY_FILE": "/private/policy.json",
            **{key: f"dbname=nexpoly_dev host=lab-postgres user=tenant_{role}"
               for role, key in config.DSNS.items()}}


@pytest.mark.parametrize("change", [
    {"NEXPOLY_DEV9001_RUNTIME": "0"}, {"DEV9001_DISPOSABLE_CI": "1"}, {"NEXPOLY_DB_POOL_ENABLED": "0"},
    {"NEXPOLY_DB_POOL_AUTH_MAX": "16"}, {"RF_PREDICTION_QUEUE_CAPACITY": "13"}, {"WEB_CONCURRENCY": "2"},
    {"USAGE_ENTITLEMENTS_ALLOW_EXAMPLE": "true"}, {"FORWARDED_ALLOW_IPS": "*"},
    {"PI_POSTGRES_DSN": "dbname=wrong"}, {"LAB_DATA_POSTGRES_DSN": "dbname=wrong"},
    {"LAB_DATA_POSTGRES_DSN": ""}, {"NEXPOLY_DB_POOL_LAB_MAX": "8"},
    {"LAB_DATA_POSTGRES_DSN": "dbname=nexpoly_dev host=lab-postgres user=tenant_app"},
    {"LAB_DATA_POSTGRES_DSN": "dbname=nexpoly_dev host=lab-postgres user=tenant_auth"},
    {"LAB_DATA_POSTGRES_DSN": "dbname=nexpoly_dev host=lab-postgres user=tenant_service"},
    {"LAB_DATA_POSTGRES_DSN": "dbname=nexpoly_dev host=lab-postgres user=tenant_lab options=unsafe"},
    {"PI_POSTGRES_DSN": "dbname=nexpoly_dev host=lab-postgres user=tenant_lab"},
    {"APP_POSTGRES_DSN": "dbname=nexpoly_prod host=lab-postgres user=tenant_api"},
    {"APP_POSTGRES_DSN": "dbname=nexpoly_dev host=lab-postgres user=tenant_service"},
    {"AUTH_POSTGRES_DSN": "dbname=nexpoly_dev host=lab-postgres user=tenant_auth hostaddr=127.0.0.1"},
    {config.PARENT: "https://p.dev.test:9001", config.AGENT: "https://a.dev.test:9001",
     "ALLOWED_ORIGINS": "https://p.dev.test:9001"},
])
def test_environment_is_explicit_and_closed(change):
    assert config.validate_environment(settings()) == (PARENT, AGENT)
    with pytest.raises(ValueError):
        config.validate_environment({**settings(), **change})


def registry():
    owners = {role: dict(environment="dev-9001", user_id=str(uuid4()), workspace=uuid4().hex,
                         uid=210000+i, gid=210000+i, filesystem_uuid=str(uuid4()))
              for i, role in enumerate(config.ROLES)}
    return dict(environment="dev-9001", deployment=uuid4().hex, backing_uuid=str(uuid4()),
                low_mib=32768, recover_mib=36864, max_active=20, owners=owners)


def test_pinned_roster_and_control_cannot_be_substituted():
    data = registry()
    plan = json.dumps(data).encode()
    digest = sha256(plan).hexdigest()
    owners, control = config.read_roster(plan, digest)
    assert len(owners) == 20 and control not in owners
    with pytest.raises(ValueError):
        config.read_roster(plan + b" ", digest)
    data["owners"]["u"] = data["owners"]["a"]
    bad = json.dumps(data).encode()
    with pytest.raises(ValueError):
        config.read_roster(bad, sha256(bad).hexdigest())
    conn = Mock()
    result = conn.execute.return_value
    result.fetchone.return_value = {"valid": True}
    rows = [dict(environment="dev-9001", owner=o, workspace_user_id=o, is_control=o == control,
                 enabled=False) for o in [*owners, control]]
    result.fetchall.return_value = rows
    profile = config.RuntimeProfile(owners, b"r", b"g", b"m", PARENT, AGENT, control)
    server._check_bindings(conn, profile)
    rows[0]["is_control"], rows[-1]["is_control"] = True, False
    with pytest.raises(RuntimeError):
        server._check_bindings(conn, profile)


@pytest.mark.parametrize("dedicated", [False, True])
def test_native_composition_from_clean_interpreter(tmp_path, dedicated):
    # Do not inherit a runner's real service configuration, cached settings,
    # prior app.main import, worker pool or test-process authentication state.
    root = tmp_path.resolve()
    root.chmod(0o700)
    (root / "assistant").mkdir(mode=0o700)
    plan = json.dumps(registry()).encode()
    for name, raw in (("plan.json", plan), ("router.key", b"r"*43),
                      ("gateway.key", b"g"*43), ("assistant/model.key", b"m"*43)):
        (root / name).write_bytes(raw)
        (root / name).chmod(0o600)
    policy = json.loads((BASE / "config/examples/entitlements-example-v1.json").read_bytes())
    policy.update(example=False, version="unit-test-only")
    if dedicated:
        owners, control = config.read_roster(plan, sha256(plan).hexdigest())
        raw = json.dumps({"control": control, "owners": sorted(owners)}, sort_keys=True, separators=(",", ":"))
        policy["version"] = "dev9001-21-" + sha256(raw.encode()).hexdigest()[:48]
        for name, tier in policy["tiers"].items():
            tier["pools"] = {pool: 50 if (name, pool) == ("member", "chemistry_small") else 0
                             for pool in tier["pools"]}
    (root / "policy.json").write_text(json.dumps(policy))
    env = dict(settings(), PYTHONPATH=os.pathsep.join([str(BASE / "backend"), str(BASE)]),
               PYTHONDONTWRITEBYTECODE="1", HOME=str(root), PATH=os.environ["PATH"],
               OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1",
               NEXPOLY_DEV9001_REGISTRY_SHA256=sha256(plan).hexdigest(),
               USAGE_ENTITLEMENTS_POLICY_FILE=str(root / "policy.json"))
    code = """
import asyncio, os, psycopg
from pathlib import Path
from app import dev9001_runtime as runtime, dev9001_config as config
from app.services import prediction_queue
def forbidden(*args, **kwargs):
    raise AssertionError("offline assembly touched database")
psycopg.connect = forbidden
config.ROOT = Path(os.environ["HOME"])
async def build():
    profile = config.load_profile()
    portal, private = runtime.compose(profile)
    assert portal.state.mixed_gate is private.state.mixed_gate
    assert portal.state.mixed_gate.queue is prediction_queue.prediction_queue
    assert portal.state.dev9001_owners == profile.owners
    assert portal.state.settings.lab_data_postgres_dsn == os.environ["LAB_DATA_POSTGRES_DSN"]
    assert portal.state.settings.lab_data_postgres_dsn != portal.state.settings.app_postgres_dsn
    assert portal.state.inflight_api_writes is private.state.inflight_api_writes
    status = runtime.maintenance_status(portal)
    assert status.state is portal.state
    assert [route.path for route in status.routes] == ["/internal/deployment/status"]
    status.build_middleware_stack()
    assert portal.state.usage_collector is private.state.usage_collector
    assert portal.state.entitlement_repository is private.state.entitlement_repository
    from app.entitlement_middleware import EntitlementAccessMiddleware
    layers = [m.kwargs for app in (portal, private) for m in app.user_middleware
              if m.cls is EntitlementAccessMiddleware]
    assert len(layers) == 2
    assert layers[0]["rate_guard"] is layers[1]["rate_guard"]
    assert layers[0]["quota"] is layers[1]["quota"]
    assert layers[0]["quota"].owners == profile.owners
    assert layers[0]["quota"].control == profile.control
    assert private.state.openscience_m4 and private.state.openscience_m3
    assert len(portal.routes) > 100
    for app in (portal, private):
        app.build_middleware_stack()
        assert sum(r.path == '/api/v1/predict' for r in app.routes) == 1
    assert not any(r.path.startswith('/api/v1/auth/') for r in private.routes)
    assert not any('/internal/openscience/' in r.path for r in portal.routes)
asyncio.run(build())
"""
    run = subprocess.run([sys.executable, "-c", code], cwd=BASE, env=env, timeout=60,
                         check=dedicated, capture_output=not dedicated)
    if not dedicated:
        assert run.returncode and b"Dedicated policy does not match the development registry" in run.stderr
    blocked = subprocess.run([sys.executable, "-c", "import app.main"], cwd=BASE, env=env,
                             timeout=60, capture_output=True)
    assert blocked.returncode and b"python -m app.dev9001_runtime" in blocked.stderr


def test_reserved_socket_does_not_unlink_another_owner():
    with TemporaryDirectory(dir="/tmp") as folder:
        path = Path(folder) / "test.sock"
        with server.listener(path):
            with pytest.raises(OSError), server.listener(path):
                pytest.fail("replaced an occupied socket")
            path.unlink()
            path.write_bytes(b"replacement")
        assert path.read_bytes() == b"replacement"


@pytest.mark.asyncio
async def test_two_real_unix_listeners_enter_and_exit_both_lifespans():
    events = []

    @asynccontextmanager
    async def lifetime(app):
        events.append("start-" + app.title)
        try:
            yield
        finally:
            events.append("end-" + app.title)

    async def who(request: Request):
        assert request.client is None and request.scope["server"] is None
        return request.app.title

    apps = [FastAPI(title=name, lifespan=lifetime) for name in ("portal", "authority")]
    for app in apps:
        app.add_api_route("/who", who)
    stop = asyncio.Event()
    with TemporaryDirectory(dir="/tmp") as folder:
        a, b = [Path(folder) / (app.title + ".sock") for app in apps]
        with server.listener(a) as left, server.listener(b) as right:
            task = asyncio.create_task(server.serve(apps, [left, right], stop))
            try:
                for path, expected in zip((a, b), apps):
                    transport = httpx.AsyncHTTPTransport(uds=str(path), retries=4)
                    async with httpx.AsyncClient(transport=transport) as client:
                        response = await client.get("http://private/who", headers={"X-Forwarded-For": "1.2.3.4"})
                        assert response.json() == expected.title
                assert events == ["start-portal", "start-authority"]
            finally:
                stop.set()
                await asyncio.wait_for(task, timeout=5)
        assert not a.exists() and not b.exists()
    assert events == ["start-portal", "start-authority", "end-authority", "end-portal"]


@pytest.mark.asyncio
async def test_maintenance_status_private_uds_tracks_live_portal_writes(monkeypatch):
    from app import postgres_pool
    from app.auth import context
    from app.deployment_drain_middleware import DeploymentDrainMiddleware
    from app.postgres_database import runtime_postgres_connection
    from app.services import deployment_control as control, predictor

    endpoint = "/internal/deployment/status"
    portal, authority = FastAPI(), FastAPI()
    auth = SimpleNamespace(service_dsn="service-db", application_dsn="app-db")
    state = portal.state
    state.auth = SimpleNamespace(settings=auth)
    state.settings = SimpleNamespace(app_postgres_dsn="app-db", deployment_drain_enabled=True, model_dir_path="offline")
    state.deployment_control_connection_factory = runtime_postgres_connection
    state.inflight_api_writes = authority.state.inflight_api_writes = control.InflightApiWriteTracker()
    for name in ("conditional_generation", "reverse_design", "polytao", "retrosynthesis"):
        setattr(state, name + "_job_manager", SimpleNamespace(active_jobs=0, active_executions=0))
    state.gpu_runtime_registry = SimpleNamespace(active_inferences=0, waiting_inferences=0)
    portal.add_middleware(DeploymentDrainMiddleware)
    entered, release = asyncio.Event(), asyncio.Event()

    @portal.middleware("http")
    async def signed_in(request, call_next):
        with context.user_context(context.Identity(str(uuid4())), auth):
            return await call_next(request)

    @portal.post("/api/write")
    async def write():
        entered.set()
        await release.wait()

    # Keep the native service context, DSN selection, drain reader and all
    # process counters. Only replace the database and model/worker startup.
    conn = Mock()
    conn.execute.return_value.fetchone.return_value = dict(drain_enabled=False, reason=None, release_sha=None,
        activated_at=None, activated_by=None, updated_at=datetime.now(timezone.utc))
    checkouts = []

    @contextmanager
    def connection(role, dsn):
        assert context.database_settings() is auth
        assert context.is_service_context() == (role == "service")
        assert (context.current_owner_id(required=False) is None) == (role == "service")
        checkouts.append((role, dsn))
        yield conn

    persistent = dict.fromkeys(("monomer_md", "online_knowledge", "monomer_dft",
                                "polymerization_batch", "polymer_md", "retrosynthesis"), 0)
    monkeypatch.setattr(postgres_pool, "runtime_connection", connection)
    monkeypatch.setattr(control, "count_active_postgres_jobs", lambda _: control.ActiveJobSummary(persistent, 5))
    monkeypatch.setattr(predictor, "get_available_properties", lambda _: predictor.PROPERTY_MODELS)
    monkeypatch.setattr(config, "load_profile", object)
    monkeypatch.setattr(server, "compose", lambda _: (portal, authority))
    monkeypatch.setattr(server, "check_database", lambda _: None)
    monkeypatch.setattr(server, "close_runtime_pools", lambda: None)
    loop = asyncio.get_running_loop()
    for name in ("add_signal_handler", "remove_signal_handler"):
        monkeypatch.setattr(loop, name, lambda *_: None)
    serve = server.serve

    def client(path):
        return httpx.AsyncClient(base_url="http://maintenance",
                                 transport=httpx.AsyncHTTPTransport(uds=str(path), retries=4))

    async def exercise(apps, sockets, stop):
        assert apps[2].state is state
        assert [s.getsockname() for s in sockets] == [str(root / "platform.sock"),
            str(root / "authority.sock"), str(directory / "status.sock")]
        # Simulate a TCP peer without opening any TCP listener.
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=apps[2])) as tcp:
            assert (await tcp.get("http://maintenance" + endpoint)).status_code == 403
        task = asyncio.create_task(serve(apps, sockets, stop))
        try:
            async with client(directory / "status.sock") as status, client(root / "platform.sock") as public:
                for name in ("Host", "Forwarded", "X-Forwarded-For", "X-Forwarded-Proto", "X-Forwarded-Port",
                             "X-Forwarded-Host", "X-Forwarded-Prefix", "X-Real-IP"):
                    assert (await status.get(endpoint, headers={name: "untrusted"})).status_code == 403
                for path in (endpoint + "/", "/internal/deployment/monomer-md-canary", "/health",
                             "/docs", "/openapi.json", "/api/v1/auth/session"):
                    assert (await status.get(path)).status_code == 404
                assert (await status.post(endpoint)).status_code == 405
                assert not checkouts
                pending = asyncio.create_task(public.post("/api/write"))
                try:
                    await asyncio.wait_for(entered.wait(), timeout=3)
                    summary = (await status.get(endpoint)).json()
                    assert summary["active_jobs_schema_version"] == 5 and len(summary["active_jobs"]) == 13
                    assert summary["active_jobs"]["inflight_api_writes"] == summary["active_total"] == 1
                    assert checkouts == [("app", "app-db"), ("service", "service-db")]
                finally:
                    release.set()
                    await pending
                assert (await status.get(endpoint)).json()["active_total"] == 0
                state.gpu_runtime_registry.waiting_inferences = 2
                assert (await status.get(endpoint)).json()["active_jobs"]["gpu_waiting"] == 2
                del state.gpu_runtime_registry
                assert (await status.get(endpoint)).status_code == 503
        finally:
            stop.set()
            await asyncio.wait_for(task, timeout=5)

    monkeypatch.setattr(server, "serve", exercise)
    with TemporaryDirectory(dir="/tmp") as folder:
        root = Path(folder)
        directory = root / "control"
        directory.mkdir(mode=0o700)
        monkeypatch.setattr(config, "ROOT", root)
        monkeypatch.setattr(server, "Path", lambda path: directory if path == "/run/dev9001-control" else Path(path))
        directory.chmod(0o750)
        monkeypatch.delenv("NEXPOLY_DEV9001_STATUS_SOCKET", raising=False)
        await server.run(check_only=True)  # Optional and disabled outside the dedicated cutover.
        monkeypatch.setenv("NEXPOLY_DEV9001_STATUS_SOCKET", "1")
        with pytest.raises(RuntimeError, match="control directory"):
            await server.run()
        directory.chmod(0o700)
        await server.run()
        assert not list(root.rglob("*.sock"))


@pytest.mark.asyncio
async def test_shutdown_finishes_cancelled_requests_before_releasing_workers(monkeypatch):
    cleanup = asyncio.Event()
    stop = asyncio.Event()
    exits = []

    @asynccontextmanager
    async def lifetime(app):
        yield
        exits.append(cleanup.is_set())

    async def request():
        try:
            await asyncio.Future()
        finally:
            await asyncio.sleep(0.02)
            cleanup.set()

    async def force_shutdown(self, sockets):
        if sockets[0] == "platform":
            pending = asyncio.create_task(request())
            self.server_state.tasks.add(pending)
            await asyncio.sleep(0)
            pending.cancel()
            stop.set()
        else:
            await stop.wait()

    monkeypatch.setattr(server._Server, "serve", force_shutdown)
    apps = [FastAPI(lifespan=lifetime) for _ in range(2)]
    await asyncio.wait_for(server.serve(apps, ["platform", "authority"], stop), 2)
    assert exits == [True, True]
