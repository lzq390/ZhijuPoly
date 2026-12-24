"""Offline checks for the single process, production-code development composition."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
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


def test_native_composition_from_clean_interpreter(tmp_path):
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
    assert portal.state.usage_collector is private.state.usage_collector
    assert portal.state.entitlement_repository is private.state.entitlement_repository
    assert private.state.openscience_m4 and private.state.openscience_m3
    assert len(portal.routes) > 100
    for app in (portal, private):
        app.build_middleware_stack()
        assert sum(r.path == '/api/v1/predict' for r in app.routes) == 1
    assert not any(r.path.startswith('/api/v1/auth/') for r in private.routes)
    assert not any('/internal/openscience/' in r.path for r in portal.routes)
asyncio.run(build())
"""
    subprocess.run([sys.executable, "-c", code], cwd=BASE, env=env, timeout=60, check=True)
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
