#!/usr/bin/env python3
"""Serve only the private rollback platform.sock for the frozen 9001 API."""
from __future__ import annotations

import argparse
import asyncio
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import socket
import stat
import subprocess
import sys
from urllib.parse import unquote_to_bytes

import httpcore
import uvicorn

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "backend"), str(ROOT / "scripts")]
from app.auth.dev9001_origins import HTTP_COOKIE, HTTP_ORIGIN, validate_origins
import dev9001_scope as scope

REVISION = "3cbec96aebe90a3490160fa20bce0b4b1d949755"
HOST, PORT = "127.0.0.1", 18000
PUBLIC = b"nexpoly_dev_9001"
LEGACY = b"nexpoly_dev_session"
LOGIN = {"/api/v1/auth/login": 200, "/api/v1/auth/register": 201}
TOKEN = rb"[a-zA-Z0-9_-]{43}"
SET_COOKIE = LEGACY + rb"=(" + TOKEN + rb"); HttpOnly; Max-Age=([1-9][0-9]{0,9}); Path=/; SameSite=lax"

# No generic proxy, credential forwarding, client-controlled callbacks or CORS.
REQUEST = frozenset(b"""accept accept-encoding accept-language content-type content-length
    range if-range if-match if-none-match if-modified-since if-unmodified-since
    idempotency-key x-usage-operation-id x-csrf-token x-session-context x-request-id
    user-agent last-event-id""".split())
RESPONSE = frozenset(b"""accept-ranges content-disposition content-encoding content-language
    content-length content-range content-type etag last-modified retry-after vary
    x-request-id x-content-type-options x-accel-buffering x-usage-legacy-cache
    x-usage-operation-id x-usage-replayed x-usage-request-id x-usage-state""".split())


def contract(parent, agent, api_id, image_id, revision, socket_path, *, http_dev=False):
    parent, agent = validate_origins(parent, agent, http_dev=http_dev)
    path = Path(socket_path)
    if (not re.fullmatch(r"[0-9a-f]{64}", api_id) or not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id)
            or api_id == "0" * 64 or image_id == "sha256:" + "0" * 64
            or revision != REVISION or not path.is_absolute() or path.name != "platform.sock"
            or str(path) != str(socket_path) or path.anchor != "/" or ".." in path.parts
            or len(os.fsencode(path)) > 107 or "\0" in str(path)):
        raise ValueError("Expected the frozen development backend and a private platform.sock")
    return {"schema": 1, "environment": "dev-9001", "parent": parent, "agent": agent,
            "api_id": api_id, "image_id": image_id, "revision": revision, "socket": str(path),
            "upstream": f"http://{HOST}:{PORT}", "cookie": HTTP_COOKIE if http_dev else PUBLIC.decode(),
            "legacy_cookie": LEGACY.decode(),
            "adapter_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}


# Docker prints only allowed values, never arbitrary environment or health logs.
FLAGS = ("AUTH_COOKIE_SECURE=false", "AUTH_COOKIE_NAME=" + LEGACY.decode(), "GPU_BROKER_ENVIRONMENT=dev",
         "DEPLOYMENT_DRAIN_ENABLED=true")
OPTIONAL = ("AUTH_PROD_HTTP_ENABLED=false", "AUTH_ISOLATED_AB_SESSION_POLICY=", "AUTH_ISOLATED_ACCEPTANCE_POLICY=")
NAMES = [x.partition("=")[0] for x in FLAGS + OPTIONAL] + ["NEXPOLY_DEV9001_RUNTIME", "OPENSCIENCE_M2_ENVIRONMENT"]
INSPECT = scope.INSPECT[:-1] + ""","flags":[{{range .Config.Env}}{{if eq (index (split . "=") 0) KEYS}}
{{if eq . VALUES}}{{json .}},{{else}}"invalid",{{end}}{{end}}{{end}}null]}""".replace("\n", "").replace(
    "KEYS", " ".join(map(json.dumps, NAMES))).replace("VALUES", " ".join(map(json.dumps, FLAGS + OPTIONAL)))


def generation(spec):
    row = json.loads(scope.run("/usr/bin/docker", "--host", "unix:///var/run/docker.sock", "container", "inspect",
                               "--format", INSPECT, spec["api_id"]))
    flags = row["flags"][:-1]
    if not (row["id"] == spec["api_id"] and row["image"] == row["composeImage"] == spec["image_id"]
            and row["revision"] == spec["revision"] and row["service"] == scope.API
            and row["project"] == scope.PROJECT and row["name"] == f"/{scope.PROJECT}-{scope.API}-1"
            and row["privileged"] is False and row["mode"] == scope.NETWORK and row["networks"] == 1
            and row["ports"] == scope.PORTS[scope.API] and row["status"] == "running" and row["health"] == "healthy"
            and type(row["restarts"]) is int and re.fullmatch(r"[0-9T:.-]+Z", row["started"])
            and row["flags"][-1:] == [None] and len(set(flags)) == len(flags)
            and set(FLAGS) <= set(flags) <= set(FLAGS + OPTIONAL)):
        raise ValueError("Unverified rollback target")
    return row["started"], row["restarts"]


class PinnedBackend(httpcore.AnyIOBackend):
    """Check each newly connected peer *before* any HTTP bytes are sent."""
    def __init__(self, spec, started):
        super().__init__()
        self.spec, self.started = spec, started

    async def connect_tcp(self, host, port, **kwargs):
        if (host, port) != (HOST, PORT):
            raise ValueError("Invalid legacy endpoint")
        stream = await super().connect_tcp(host, port, **kwargs)
        try:
            if await asyncio.to_thread(generation, self.spec) != self.started:
                raise ValueError("Legacy API restarted")
            return stream
        except BaseException:
            await stream.aclose()
            raise


class Rejected(Exception):
    pass


def request_headers(request, origin):
    path, raw, method = request["path"], request["raw_path"], request["method"]
    if (not (path.startswith("/api/v1/") or (path == "/health" and method == "GET"))
            or path.startswith(("/api/v1/openscience", "/api/v1/server-monitoring", "/api/v1/internal", "/api/v1/mcp"))
            or not raw.startswith((b"/api/v1/", b"/health")) or unquote_to_bytes(raw) != path.encode()
            or re.search(rb"%(?:2[fF]|5[cC])", raw) or re.search(r"[\\%?#\x00-\x1f\x7f]|//", path)
            or set(path.split("/")) & {".", ".."}):
        raise Rejected(404)
    if method not in {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}:
        raise Rejected(405)
    fields = {}
    for name, value in request["headers"]:
        key = name.lower()
        if key in fields:
            raise Rejected(400)
        fields[key] = value
    http_dev = origin == HTTP_ORIGIN.encode()
    public = HTTP_COOKIE.encode() if http_dev else PUBLIC
    protocol = b"http" if http_dev else b"https"
    host = origin.removeprefix(protocol + b"://")
    if (fields.get(b"host") != host or fields.get(b"x-forwarded-proto") != protocol
            or fields.get(b"x-forwarded-host", None if http_dev else host) != host
            or fields.get(b"x-forwarded-port", None if http_dev else b"9001") != b"9001"
            or b"forwarded" in fields):
        raise Rejected(421)
    if (fields.get(b"origin", origin) != origin
            or (method not in {"GET", "HEAD", "OPTIONS"} and b"origin" not in fields)
            or fields.get(b"sec-fetch-site", b"same-origin") not in {b"same-origin", b"none"}):
        raise Rejected(403)

    headers = {k: v for k, v in fields.items() if k in REQUEST}
    headers.update({b"host": host, b"x-forwarded-proto": protocol, b"x-forwarded-host": host,
                    b"x-forwarded-port": b"9001"})
    if b"origin" in fields:
        # Legacy development_http_enabled compares Origin with http:// + the actual Host.
        headers[b"origin"] = b"http://" + host
    for part in fields.get(b"cookie", b"").split(b";"):
        key, _, token = part.strip().partition(b"=")
        if key.strip() == public:
            if key != public or b"cookie" in headers or not re.fullmatch(TOKEN, token):
                raise Rejected(400)
            headers[b"cookie"] = LEGACY + b"=" + token
    return headers


def response_headers(request, response, *, http_dev=False):
    # Fail closed on a changed session format or a redirect, including redirects
    # to the former shared workspace. Only the old login/register issue cookies.
    if 300 <= response.status < 400 and response.status != 304:
        raise Rejected(502)
    headers = [(k.lower(), v) for k, v in response.headers if k.lower() in RESPONSE]
    cookies = [v for k, v in response.headers if k.lower() == b"set-cookie"]
    login = request["method"] == "POST" and LOGIN.get(request["path"]) == response.status
    if login or cookies:
        match = re.fullmatch(SET_COOKIE, cookies[0]) if login and len(cookies) == 1 else None
        if not match:
            raise Rejected(502)
        token, seconds = match.groups()
        name = HTTP_COOKIE.encode() if http_dev else PUBLIC
        flags = b"; Path=/; SameSite=Lax" + (b"" if http_dev else b"; Secure")
        headers.append((b"set-cookie", name + b"=" + token + b"; HttpOnly; Max-Age=" + seconds + flags))
    return [*headers, (b"cache-control", b"private, no-store")]


class Bridge:
    def __init__(self, parent, pool):
        self.origin, self.pool = parent.encode("ascii"), pool

    async def __call__(self, request, receive, send):
        started = False
        try:
            headers = request_headers(request, self.origin)
            query = request["query_string"]
            target = request["raw_path"] + (b"?" + query if query else b"")
            url = httpcore.URL(scheme=b"http", host=HOST.encode(), port=PORT, target=target)
            sent = asyncio.Event()

            async def body():
                while True:
                    message = await receive()
                    if message["type"] == "http.disconnect":
                        raise ConnectionAbortedError
                    yield message.get("body", b"")
                    if not message.get("more_body"):
                        sent.set()
                        return

            async def forward():
                nonlocal started
                payload = body()
                if (headers.get(b"content-length", b"0") == b"0"
                        and not any(k.lower() == b"transfer-encoding" for k, _ in request["headers"])):
                    payload = None
                    sent.set()
                async with self.pool.stream(request["method"], url, headers=headers, content=payload,
                        extensions={"timeout": {"connect": 10, "read": 3600, "write": 3600, "pool": 10}}) as response:
                    outgoing = response_headers(request, response, http_dev=self.origin == HTTP_ORIGIN.encode())
                    started = True
                    await send({"type": "http.response.start", "status": response.status, "headers": outgoing})
                    async for chunk in response.aiter_stream():
                        await send({"type": "http.response.body", "body": chunk, "more_body": True})
                    await send({"type": "http.response.body", "body": b""})

            async def disconnected():
                await sent.wait()  # a single consumer of receive(), including streamed uploads
                while (await receive())["type"] != "http.disconnect":
                    pass

            tasks = [asyncio.create_task(forward()), asyncio.create_task(disconnected())]
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            return
        except Rejected as exc:
            status = exc.args[0]
        except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError,
                httpcore.NetworkError, httpcore.TimeoutException, httpcore.ProtocolError):
            if started:
                raise  # abort an incomplete stream, never synthesize successful EOF
            status = 502
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"cache-control", b"private, no-store")]})
        await send({"type": "http.response.body", "body": b""})


@contextmanager
def listener(path):
    info = path.parent.stat()
    if (path.parent.resolve(strict=True) != path.parent or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise ValueError("Private socket directory required")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        mask = os.umask(0o177)
        try:
            sock.bind(str(path))  # never unlink an existing endpoint
        finally:
            os.umask(mask)
        bound = path.lstat()
        try:
            # Queue early executor health probes while Uvicorn builds the loop.
            sock.listen(128)
            yield sock
        finally:
            if os.path.lexists(path) and os.path.samestat(path.lstat(), bound):
                path.unlink()


async def serve(path, parent, backend):
    with listener(path) as sock:
        async with httpcore.AsyncConnectionPool(network_backend=backend, max_connections=64,
                                                keepalive_expiry=4) as pool:
            config = uvicorn.Config(Bridge(parent, pool), proxy_headers=False, access_log=False,
                                    log_level="critical", http="h11", ws="none", lifespan="off",
                                    timeout_graceful_shutdown=15, limit_concurrency=128)
            await uvicorn.Server(config).serve(sockets=[sock])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("parent", "agent", "api-id", "image-id", "revision", "socket"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--check-only", action="store_true")
    parser.add_argument("--http-dev", action="store_true")
    args = parser.parse_args(argv)
    try:
        spec = contract(args.parent, args.agent, args.api_id, args.image_id, args.revision, args.socket,
                        http_dev=args.http_dev)
        if not os.geteuid():
            raise ValueError("Run as the development user")
        started = generation(spec)
        if args.check_only:
            print(json.dumps({"contract": spec, "legacy_socket_check_sha256": scope.digest(spec)}, sort_keys=True))
            return 0
        # Uvicorn re-raises the original signal after graceful shutdown. Allow
        # the listener context to release only its own inode on SIGTERM.
        previous = signal.signal(signal.SIGTERM, lambda *_: None)
        try:
            asyncio.run(serve(Path(args.socket), args.parent, PinnedBackend(spec, started)))
        finally:
            signal.signal(signal.SIGTERM, previous)
        return 0
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError):
        print("Cannot verify or serve the pinned 9001 rollback target", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
