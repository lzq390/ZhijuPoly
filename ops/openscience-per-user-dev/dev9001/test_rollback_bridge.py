"""Offline compatibility checks. All test listeners and upstreams are private UDS."""
import asyncio
from contextlib import asynccontextmanager, contextmanager, redirect_stdout
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import httpcore

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import rollback_bridge as bridge


PARENT = "https://app.dev.test:9001"
AGENT = "https://agent.dev.test:9001"
API = "a" * 64
IMAGE = "sha256:" + "f" * 64
TOKEN = "T" * 43
HEADERS = [(b"host", b"app.dev.test:9001"), (b"x-forwarded-proto", b"https")]
LOGIN = "/api/v1/auth/login"


def args(path):
    return ["--parent", PARENT, "--agent", AGENT, "--api-id", API, "--image-id", IMAGE,
            "--revision", bridge.REVISION, "--socket", str(path)]


def inspected():
    return {"id": API, "image": IMAGE, "composeImage": IMAGE, "revision": bridge.REVISION,
            "service": "backend", "project": "nexpoly_dev", "name": "/nexpoly_dev-backend-1",
            "privileged": False, "mode": "nexpoly_dev_default", "networks": 1, "status": "running",
            "health": "healthy", "ports": {"8000/tcp": [{"HostIp": "127.0.0.1", "HostPort": "18000"}]},
            "flags": [*bridge.FLAGS, *bridge.OPTIONAL, None], "started": "2026-01-01T00:00:00Z", "restarts": 0}


@contextmanager
def rollback_socket(root):
    with tempfile.TemporaryDirectory(dir=root) as directory:
        path = Path(directory) / "platform.sock"
        with subprocess.Popen([sys.executable, "-IB", __file__, str(root / "platform.sock"), str(path)]) as child:
            try:
                for _ in range(300):
                    if child.poll() is not None:
                        raise RuntimeError("Bridge failed to start")
                    if path.is_socket():
                        break
                    time.sleep(0.01)
                if not path.is_socket() or stat.S_IMODE(path.stat().st_mode) != 0o600:
                    raise RuntimeError("Bridge unavailable")
                yield path
            finally:
                child.terminate()
                child.wait(timeout=10)
        if child.returncode != 0 or path.exists():
            raise RuntimeError("Bridge did not shut down cleanly")


class Compatibility(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "platform.sock"
        self.spec = bridge.contract(PARENT, AGENT, API, IMAGE, bridge.REVISION, self.path)

    def test_contract(self):
        for key, bad in (("parent", AGENT), ("agent", "http://agent.dev.test:9001"),
                         ("image_id", "latest"), ("revision", "b" * 40), ("api_id", "a" * 12),
                         ("socket_path", "platform.sock"), ("socket_path", "/../tmp/platform.sock"),
                         ("socket_path", "/run/authority.sock")):
            with self.subTest(key=key, bad=bad), self.assertRaises(ValueError):
                values = dict(parent=PARENT, agent=AGENT, image_id=IMAGE, revision=bridge.REVISION,
                              api_id=API, socket_path=self.path)
                bridge.contract(**{**values, key: bad})
        output = io.StringIO()
        with patch.object(bridge.scope, "run", return_value=json.dumps(inspected())) as run, \
                patch.object(os, "geteuid", return_value=1001), redirect_stdout(output):
            self.assertEqual(bridge.main([*args(self.path), "--check-only"]), 0)
        run.assert_called_once_with("/usr/bin/docker", "--host", "unix:///var/run/docker.sock", "container", "inspect",
                                    "--format", bridge.INSPECT, API)
        self.assertEqual(json.loads(output.getvalue()),
                         {"legacy_socket_check_sha256": bridge.scope.digest(self.spec), "contract": self.spec})
        self.assertFalse(self.path.exists())

    def test_identity(self):
        for change in ({"name": "/other"}, {"id": "f" * 64}, {"image": "other"}, {"status": "exited"},
                       {"revision": "b" * 40}, {"privileged": True}, {"health": "starting"}, {"network": "foreign",
                       "networks": 2}, {"ports": {"8000/tcp": [{"HostIp": "0.0.0.0", "HostPort": "18000"}]}},
                       {"flags": ["invalid", *bridge.FLAGS, None]}, {"flags": [*bridge.FLAGS, *bridge.FLAGS, None]},
                       {"flags": [*bridge.FLAGS[1:], None]}):
            with self.subTest(change=change), self.assertRaises(ValueError), \
                    patch.object(bridge.scope, "run", return_value=json.dumps({**inspected(), **change})):
                bridge.generation(self.spec)

    def test_check_before_first_byte(self):
        peer = AsyncMock()
        backend = bridge.PinnedBackend(self.spec, ("frozen", 0))
        with patch.object(httpcore.AnyIOBackend, "connect_tcp", return_value=peer) as connect, \
                patch.object(bridge, "generation", return_value=("restarted", 1)):
            with self.assertRaises(ValueError):
                asyncio.run(backend.connect_tcp("127.0.0.1", 9011))
            connect.assert_not_called()
            with self.assertRaises(ValueError):
                asyncio.run(backend.connect_tcp("127.0.0.1", 18000))
            peer.aclose.assert_awaited_once()
            peer.write.assert_not_called()

    def test_listener_identity(self):
        self.path.parent.chmod(0o750)
        with self.assertRaises(ValueError), bridge.listener(self.path):
            self.fail()
        self.path.parent.chmod(0o700)
        with bridge.listener(self.path):
            with self.assertRaises(OSError), bridge.listener(self.path):
                self.fail()
            self.path.unlink()
            self.path.write_text("replacement")
        self.assertEqual(self.path.read_text(), "replacement")

    def test_disconnect_cancels_upstream(self):
        async def run():
            opened, closed = asyncio.Event(), asyncio.Event()

            @asynccontextmanager
            async def stream(*_, **kwargs):
                opened.set()
                try:
                    await asyncio.Future()
                    yield
                finally:
                    closed.set()

            async def receive():
                await opened.wait()
                return {"type": "http.disconnect"}

            request = {"method": "GET", "path": "/health", "raw_path": b"/health",
                       "headers": HEADERS, "query_string": b""}
            send = AsyncMock()
            app = bridge.Bridge(PARENT, SimpleNamespace(stream=stream))
            await asyncio.wait_for(app(request, receive, send), timeout=2)
            self.assertTrue(closed.is_set())
            send.assert_not_called()

        asyncio.run(run())

    def test_reject_ambiguous_requests(self):
        for extra in ([(b"origin", b"http://app.dev.test:9001")], [(b"origin", AGENT.encode())],
                      [(b"origin", b"null")], [(b"origin", PARENT.encode())] * 2,
                      [(b"host", b"app.dev.test:9001")], [(b"x-forwarded-host", b"other")],
                      [(b"x-forwarded-port", b"9000")], [(b"sec-fetch-site", b"same-site")],
                      [(b"cookie", b"nexpoly_dev_9001=malformed")], [(b"x-session-context", b"other")] * 2):
            with self.subTest(extra=extra), self.assertRaises(bridge.Rejected):
                bridge.request_headers({"path": LOGIN, "raw_path": LOGIN.encode(),
                    "headers": [*HEADERS, *extra], "method": "GET"}, PARENT.encode())
        for route in ("/internal/deployment", "/api/v1/openscience/t", "/api/v1/a/../internal",
                      "/api/v1/server-monitoring/access", "//api/v1/login", "/api/v1/mcp", "/openscience-api/"):
            with self.subTest(route=route), self.assertRaises(bridge.Rejected):
                bridge.request_headers({"path": route, "raw_path": route.encode(),
                                        "headers": HEADERS, "method": "GET"}, PARENT.encode())

    def test_no_redirect_or_unexpected_cookie(self):
        raw = b"nexpoly_dev_session=" + TOKEN.encode() + b"; HttpOnly; Max-Age=900; Path=/; SameSite=lax"
        req = {"method": "POST", "path": LOGIN}
        cookie = lambda value: (b"Set-Cookie", value)
        for response in (httpcore.Response(307, headers=[(b"Location", b"http://localhost:9011/")]),
                         httpcore.Response(200), httpcore.Response(403, headers=[cookie(raw)]),
                         httpcore.Response(200, headers=[cookie(raw), cookie(raw)]),
                         httpcore.Response(200, headers=[cookie(raw + b"; Domain=.dev.test")])):
            with self.assertRaises(bridge.Rejected):
                bridge.response_headers(req, response)
        value = bridge.response_headers({"method": "POST", "path": "/api/v1/auth/register"},
                                        httpcore.Response(201, headers=[cookie(raw)]))
        self.assertIn(b"Secure", dict(value)[b"set-cookie"])

    def test_opt_in_http_uses_exact_edge_headers_and_dedicated_session(self):
        origin = "http://114.214.255.154:9001"
        host = b"114.214.255.154:9001"
        args = origin, origin, API, IMAGE, bridge.REVISION, self.path
        with self.assertRaises(ValueError):
            bridge.contract(*args)
        spec = bridge.contract(*args, http_dev=True)
        self.assertEqual(spec["cookie"], "nexpoly_dev_9001_http")
        current = b"nexpoly_dev_9001_http=" + TOKEN.encode()
        legacy = b"nexpoly_dev_session=" + TOKEN.encode()
        headers = {b"host": host, b"origin": origin.encode(), b"x-forwarded-proto": b"http",
                   b"x-forwarded-port": b"9001", b"x-forwarded-host": host,
                   b"cookie": current + b"; nexpoly_dev_9001=ignored; nexpoly_dev_session=ignored"}
        request = dict(method="POST", path=LOGIN, raw_path=LOGIN.encode(), headers=list(headers.items()))
        sent = bridge.request_headers(request, origin.encode())
        self.assertEqual(sent[b"cookie"], legacy)
        self.assertEqual(sent[b"origin"], origin.encode())
        for bad in ({b"origin": b"http://114.214.255.154:9000"}, {b"x-forwarded-proto": b"https"},
                    {b"cookie": current + b"; " + current}, {b"x-forwarded-host": b"another:9001"}):
            with self.assertRaises(bridge.Rejected):
                bridge.request_headers(dict(request, headers=list({**headers, **bad}.items())), origin.encode())
        raw = legacy + b"; HttpOnly; Max-Age=900; Path=/; SameSite=lax"
        response = httpcore.Response(200, headers=[(b"Set-Cookie", raw)])
        result = bridge.response_headers(request, response, http_dev=True)
        self.assertEqual(dict(result)[b"set-cookie"], current + b"; HttpOnly; Max-Age=900; Path=/; SameSite=Lax")

    def test_native_development_auth_checks_context_csrf_and_revocation(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from app.auth.context import Identity, current_owner_id
        from app.auth.middleware import AuthenticationMiddleware
        from app.auth.service import csrf_token
        from app.auth.settings import AuthSettings

        sessions = {TOKEN: {"session_id": "A", "must_change_password": False}}
        user_id = "00000000-0000-0000-0000-000000000002"
        auth = SimpleNamespace(settings=AuthSettings("unused", "unused", "unused",
            runtime_environment="dev", cookie_secure=False, cookie_name="nexpoly_dev_session"),
            resolve=sessions.get, assert_application_ready=lambda: None, identity=lambda _: Identity(user_id))
        app = FastAPI()
        app.add_middleware(AuthenticationMiddleware, auth_service=auth)
        path = "/api/v1/test/write"

        @app.post(path)
        def write():
            return current_owner_id()

        req = {"method": "POST", "path": path, "raw_path": path.encode(), "headers": [*HEADERS,
               (b"origin", PARENT.encode()), (b"cookie", b"nexpoly_dev_9001=" + TOKEN.encode()),
               (b"x-session-context", b"A"), (b"x-csrf-token", csrf_token(TOKEN).encode())]}
        converted = bridge.request_headers(req, PARENT.encode())
        headers = {k.decode(): v.decode() for k, v in converted.items()}
        with TestClient(app) as client:
            self.assertEqual(client.post(path, headers=headers).json(), user_id)
            for key, value, expected in (("origin", PARENT, 403), ("x-session-context", "B", 409),
                                         ("x-csrf-token", "bad", 403)):
                self.assertEqual(client.post(path, headers={**headers, key: value}).status_code, expected)
            sessions.clear()
            self.assertEqual(client.post(path, headers=headers).status_code, 401)


if __name__ == "__main__":
    # Exercise the actual CLI and post-connect check without Docker or TCP.
    async def local(self, host, port, **kwargs):
        if (host, port) != ("127.0.0.1", 18000):
            raise RuntimeError("unexpected route")
        return await self.connect_unix_socket(sys.argv[1])

    with patch.object(bridge.scope, "run", return_value=json.dumps(inspected())), \
            patch.object(httpcore.AnyIOBackend, "connect_tcp", local):
        sys.exit(bridge.main(args(sys.argv[2])))
