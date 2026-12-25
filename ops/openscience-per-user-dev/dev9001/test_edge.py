"""Offline TLS and HTTP checks using only temporary Unix sockets and fake services."""
from contextlib import contextmanager
from http.client import HTTPResponse
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import re
import socket
from socketserver import ThreadingUnixStreamServer
import ssl
import subprocess
import tempfile
import threading
import time
import unittest

from edge import BOOKMARKS, LEGACY_HOST, TICKET, VARIANTS, render
from test_rollback_bridge import LOGIN, TOKEN, rollback_socket

APP, AGENT = "app.dev.test", "agent.dev.test"
PARENT, WORKSPACE = f"https://{APP}:9001", f"https://{AGENT}:9001"
MONITOR = "/api/v1/server-monitoring"
EVENT = "/openscience-api/event"
CHAT = "/api/v1/assistant/workbench/chat/stream"
FILE = "/api/v1/knowledge/literature/doc/files/a/content?generation_id=g&snapshot_uid=s"


class Echo(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/health":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"status":"ok"}')
            return
        if self.path == LOGIN and self.headers.get("Origin") == f"http://{APP}:9001":
            self.send_response(200)
            self.send_header("Set-Cookie", f"nexpoly_dev_session={TOKEN}; HttpOnly; Max-Age=3600; Path=/; SameSite=lax")
            self.end_headers()
            self.wfile.write(self.rfile.read(int(self.headers["Content-Length"])))
            return
        if self.path in (EVENT, CHAT):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            self.wfile.write(b"data: first\n\n")
            if self.server.proceed.wait(4):
                self.wfile.write(b"data: last\n\n")
            return
        if self.path == FILE and self.headers.get("Range") == "bytes=2-4":
            self.send_response(206)
            self.send_header("Content-Range", "bytes 2-4/6")
            self.end_headers()
            self.wfile.write(b"cde")
            return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps({
            "service": Path(self.server.server_address).stem, "path": self.path, "method": self.command,
            "headers": {k.lower(): v for k, v in self.headers.items()},
            "body": self.rfile.read(int(self.headers.get("Content-Length", 0))).decode(),
        }).encode())

    do_POST = do_GET


class Edge(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory(dir="/tmp")
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name)
        # CI may extract Ubuntu's Nginx package privately, without installing
        # a daemon. Use the matching MIME table, never a path from a request.
        mime = Path(os.environ.get("DEV9001_TEST_MIME_TYPES", "/etc/nginx/mime.types"))
        (cls.root / "mime.types").write_bytes(mime.read_bytes())
        tls = cls.root / "tls"
        tls.mkdir()
        cert = tls / "fullchain.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", f"/CN={APP}", "-addext", f"subjectAltName=DNS:{APP},DNS:{AGENT}",
                        "-keyout", tls / "key.pem", "-out", cert], check=True, stderr=subprocess.PIPE)
        cls.ctx = ssl.create_default_context(cafile=cert)
        cls.proceed = threading.Event()
        for name in ("platform", "authority", "router", "monitoring"):
            service = ThreadingUnixStreamServer(str(cls.root / f"{name}.sock"), Echo)
            service.proceed = cls.proceed
            cls.addClassCleanup(service.server_close)
            cls.addClassCleanup(service.shutdown)
            threading.Thread(target=service.serve_forever, args=(0.05,), daemon=True).start()

    @contextmanager
    def nginx(self, variant="isolated", monitoring=False, *, platform=None, http_dev=False):
        site = self.root / variant
        assets = site / "assets/ketcher/v1"
        assets.mkdir(parents=True, exist_ok=True)
        (assets / "sample.js").write_text("verified")
        (site / "index.html").write_text(variant)
        pair = ("http://" + LEGACY_HOST,)*2 if http_dev else (PARENT, WORKSPACE)
        config = render(*pair, variant, monitoring=monitoring, http_dev=http_dev)
        self.assertEqual(config.count("listen 9001 ssl"), 0 if http_dev else 3)
        self.assertNotRegex(config, r"proxy_pass (?!http://unix:/run/dev9001/)")
        if platform:
            config = config.replace("/run/dev9001/platform.sock", str(platform))
        listener = self.root / "edge.sock"
        listener.unlink(missing_ok=True)
        config = (config.replace("/tmp/dev9001", f"{self.root}/temp").replace("/run/dev9001", str(self.root))
                  .replace("/etc/nginx/mime.types", str(self.root / "mime.types"))
                  .replace("/srv/dev9001/www", str(self.root)).replace("listen 9001 ", f"listen unix:{listener} "))
        self.assertEqual(re.findall(r"\blisten (\S+)", config), [f"unix:{listener}"] * (1 if http_dev else 3))
        path = self.root / "nginx.conf"
        path.write_text(config)
        cmd = ["nginx", "-e", "stderr", "-p", str(self.root), "-c", str(path)]
        subprocess.run([*cmd, "-t", "-q"], check=True)
        with subprocess.Popen([*cmd, "-g", "daemon off; master_process off;"]) as proc:
            try:
                for _ in range(200):
                    self.assertIsNone(proc.poll())
                    if listener.exists():
                        break
                    time.sleep(0.01)
                self.assertTrue(listener.exists())
                yield
            finally:
                proc.terminate()

    @contextmanager
    def request(self, path, *, sni=APP, host=None, method="GET", headers=None, body=""):
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(2)
            sock.connect(str(self.root / "edge.sock"))
            with (self.ctx.wrap_socket(sock, server_hostname=sni) if sni else sock) as client:
                lines = [f"{method} {path} HTTP/1.1", f"Host: {host or sni + ':9001'}",
                         "Connection: close", f"Content-Length: {len(body)}"]
                lines.extend(f"{k}: {v}" for k, v in (headers or {}).items())
                client.sendall("\r\n".join([*lines, "", body]).encode())
                with HTTPResponse(client, method=method) as response:
                    response.begin()
                    yield response

    def fetch(self, path, expected=200, **kwargs):
        with self.request(path, **kwargs) as response:
            self.assertEqual(response.status, expected, path)
            return response.headers, response.read()

    def test_origin_pair_and_variant(self):
        for agent in (PARENT, "https://agent.other.test:9001", WORKSPACE + "/", WORKSPACE + "\n"):
            with self.assertRaises(ValueError):
                render(PARENT, agent)
        with self.assertRaises(ValueError):
            render(PARENT, WORKSPACE, "../isolated")
        self.assertNotIn("authority.sock", render(PARENT, WORKSPACE))

    def test_http_ip_only(self):
        origin = "http://" + LEGACY_HOST
        for bad in (PARENT, origin+"/", origin+"0", origin.replace("9001", "9000")):
            with self.assertRaises(ValueError):
                render(origin, bad, http_dev=True)
        with self.assertRaises(ValueError):
            render(origin, origin)
        for variant in VARIANTS:
            with self.nginx(variant, http_dev=True):
                params = dict(sni=None, host=LEGACY_HOST)
                self.assertEqual(self.fetch("/", **params)[1], variant.encode())
                self.fetch("/", 421, sni=None, host="114.214.255.154:9000")
                self.fetch("/api/v1/auth/login", 403, method="POST", headers={"Origin": PARENT}, **params)
                for path in ("/internal/xyz", "/mcp", "/_nexpoly/status", "/openscience-api/session"):
                    self.fetch(path, 404, **params)
                session = "nexpoly_dev_9001_http=" + "a"*43
                self.fetch("/api/v1/auth/session", 400, headers={"Cookie": session+"; other=x; "+session}, **params)
                data = json.loads(self.fetch("/api/v1/auth/session", headers={
                    "Cookie":"other=no; "+session, "X-Forwarded-Proto":"https"}, **params)[1])
                self.assertEqual(data["headers"]["cookie"], session)
                self.assertEqual(data["headers"]["x-forwarded-proto"], "http")
                self.assertEqual(data["service"], "platform")
                status = 200 if variant == "isolated" else 404
                _, reply = self.fetch("/assistant/_nexpoly/status", status, **params)
                if status == 200:
                    self.assertEqual(json.loads(reply)["service"], "router")
                self.fetch(TICKET, status, method="POST", headers={"Origin": origin}, **params)

    def test_sni_host_and_private_paths(self):
        with self.nginx():
            with self.assertRaisesRegex(ssl.SSLError, "UNRECOGNIZED_NAME"):
                self.fetch("/", sni="unknown.dev.test")
            for sni, other in ((APP, AGENT), (AGENT, APP)):
                for host in (other + ":9001", sni + ":443", sni, "unknown.dev.test:9001"):
                    self.fetch("/", 421, sni=sni, host=host)
                for path in ("/internal", "/internal/check", "/mcp", "/mcp/"):
                    self.fetch(path, 404, sni=sni)
            self.fetch("/_nexpoly/auth/exchange", 404, method="POST")
            self.fetch(TICKET, 404, sni=AGENT, method="POST")
            self.fetch("/api/v1/auth/session", 404, sni=AGENT)

    def test_bookmarks_cover_portal_routes(self):
        # Keep the allowlist explicit. A new page must be reviewed before the
        # plaintext entry will recognize it, and old links must stay covered.
        frontend = Path(__file__).resolve().parents[3] / "frontend"
        pages = {"index.html"}
        for source in ("src/routing.ts", "shared/canvas-routes.ts"):
            pages.update(re.findall(r"""['"]/([a-z-]+(?:/[a-z-]+)*)['"]""", (frontend / source).read_text()))
        self.assertEqual(pages, set(BOOKMARKS))

    def test_original_http_bookmarks_only(self):
        for variant in VARIANTS:
            with self.subTest(variant=variant), self.nginx(variant):
                for path in ("", *BOOKMARKS):
                    headers, _ = self.fetch("/" + path, 302, sni=None, host=LEGACY_HOST,
                                            headers={"Cookie": "old=unused", "X-Forwarded-Host": "evil.test"})
                    self.assertEqual(headers["Location"], PARENT + "/" + path + "#")
                    self.assertEqual(headers["Cache-Control"], "no-store")
                    self.assertEqual(headers["Referrer-Policy"], "no-referrer")
                    self.assertNotIn("Set-Cookie", headers)
                headers, _ = self.fetch("/monomer-md-simulation/", 302, sni=None,
                                        host=LEGACY_HOST, method="HEAD")
                self.assertEqual(headers["Location"], PARENT + "/monomer-md-simulation#")
                job = "a" * 32
                uid = "08ce20bf-9fdd-4418-bd71-27d974f63d0f"
                for task in ("/monomer-md-simulation?job=" + job, "/monomer-dft?job=" + uid,
                             "/md-simulation?job=" + uid, "/monomer-polymerization?mode=single",
                             "/monomer-polymerization?mode=batch&job_id=" + job,
                             "/monomer-polymerization?job_id=" + job + "&mode=batch"):
                    headers, _ = self.fetch(task, 302, sni=None, host=LEGACY_HOST)
                    self.assertEqual(headers["Location"], PARENT + task + "#")
                headers, _ = self.fetch("/knowledge?q=sensitive&term=private", 302, sni=None, host=LEGACY_HOST)
                self.assertEqual(headers["Location"], PARENT + "/knowledge#")
                for path, options in (
                    ("/", {"method": "POST"}), ("/", {"body": "test"}),
                    ("/", {"headers": {"Authorization": "Bearer unused"}}),
                    ("/", {"headers": {"Upgrade": "websocket"}}),
                    ("/?token=private", {}), ("/database?next=//other", {}), ("//other", {}),
                    ("/monomer-md-simulation?job=" + job + "&token=private", {}),
                    ("/knowledge?q=test&token=private", {}),
                    ("/monomer-dft?job=" + uid + "&job=" + uid, {}),
                    ("/monomer-polymerization?mode=batch%0d%0a", {}),
                    ("/monomer-md-simulation?job=//other", {}),
                    ("/%64atabase", {}), ("/health", {}), (LOGIN, {}), (TICKET, {}),
                    ("/_nexpoly/auth/exchange", {}), ("/internal/check", {}), ("/assets/file.js", {}),
                    ("http://other.test/", {}),
                ):
                    headers, _ = self.fetch(path, 400, sni=None, host=LEGACY_HOST, **options)
                    self.assertNotIn("Location", headers)
                for host in (LEGACY_HOST.split(":")[0], "114.214.255.154:9000", APP + ":9001",
                             AGENT + ":9001", "other.test:9001"):
                    self.fetch("/", 400, sni=None, host=host)
                self.fetch("/", 421, host=LEGACY_HOST)

    def test_routing_and_forwarded_headers(self):
        with self.nginx():
            for sni, path, service in ((APP, "/api/v1/auth/login", "platform"), (APP, TICKET, "authority"),
                                       (AGENT, "/_nexpoly/auth/exchange", "router")):
                headers = {"Origin": PARENT, "Cookie": "test=value", "X-Session-Context": "context",
                           "Forwarded": "for=bogus", "X-Forwarded-For": "bogus", "X-Real-IP": "bogus",
                           "X-Forwarded-Host": "bogus", "X-Forwarded-Proto": "http", "X-Forwarded-Port": "80",
                           "X-Forwarded-Prefix": "bogus", "X-OpenScience-Delegation": "bogus"}
                _, data = self.fetch(path, sni=sni, method="POST", body="test", headers=headers)
                result = json.loads(data)
                self.assertEqual([result[k] for k in ("service", "path", "method", "body")], [service, path, "POST", "test"])
                incoming = result["headers"]
                self.assertNotIn("bogus", data.decode())
                for key in ("origin", "cookie", "x-session-context"):
                    self.assertEqual(incoming[key], headers[key.title()])
                self.assertEqual(incoming["host"], sni + ":9001")
                self.assertEqual(incoming["x-forwarded-host"], incoming["host"])
                self.assertEqual(incoming["x-forwarded-proto"], "https")
                self.assertEqual(incoming["x-forwarded-port"], "9001")
            _, session = self.fetch("/api/v1/auth/session")
            self.assertNotIn("origin", json.loads(session)["headers"])
            self.fetch(TICKET, 405)
            for path in (TICKET + "/", TICKET + "?extra", TICKET.replace("ticket", "%74icket")):
                self.fetch(path, 404, method="POST")
            self.fetch(MONITOR + "/access", 404)

    def test_stream_and_range(self):
        with self.nginx():
            for path, sni, method in ((EVENT, AGENT, "GET"), (CHAT, APP, "POST")):
                self.proceed.clear()
                with self.request(path, sni=sni, method=method) as stream:
                    self.assertEqual(stream.headers["X-Accel-Buffering"], "no")
                    self.assertEqual(stream.readline(), b"data: first\n")
                    self.proceed.set()
                    self.assertEqual(stream.read(), b"\ndata: last\n\n")
            headers, data = self.fetch(FILE, 206, headers={"Range": "bytes=2-4"})
            self.assertEqual((headers["Content-Range"], data), ("bytes 2-4/6", b"cde"))

    def test_static_and_monitoring(self):
        with self.nginx(monitoring=True):
            headers, data = self.fetch("/library")
            self.assertEqual((headers["Cache-Control"], data), ("no-store", b"isolated"))
            self.assertIn(WORKSPACE, headers["Content-Security-Policy"])
            self.assertNotIn("ETag", headers)
            for path in ("/", "/index.html", "/structure-workbench"):
                current, body = self.fetch(path, headers={"If-Modified-Since": headers["Last-Modified"]})
                self.assertEqual((current["Cache-Control"], body), ("no-store", b"isolated"))
                self.assertNotIn("ETag", current)
            headers, data = self.fetch("/assets/ketcher/v1/retry/2/sample.js")
            self.assertIn("immutable", headers["Cache-Control"])
            self.assertEqual(data, b"verified")
            self.fetch("/assets/missing.js", 404)
            for read in ("access", "snapshot", "history", "gpu-tasks"):
                _, body = self.fetch(f"{MONITOR}/{read}")
                self.assertEqual(json.loads(body)["service"], "monitoring")
            self.fetch(MONITOR + "/access", 405, method="POST")
            self.fetch(MONITOR + "/unknown", 404)

    def test_closed_and_rollback(self):
        for variant in ("closed", "rollback"):
            with self.nginx(variant):
                headers, data = self.fetch("/")
                self.assertNotIn(WORKSPACE, headers["Content-Security-Policy"])
                self.assertEqual(data.decode(), variant)
                self.fetch(TICKET, 404, method="POST")
                self.fetch("/", 404, sni=AGENT)
                self.fetch("/_nexpoly/auth/exchange", 404, sni=AGENT, method="POST")
                _, session = self.fetch("/api/v1/auth/session")
                self.assertEqual(json.loads(session)["service"], "platform")

    def test_rollback_legacy_session(self):
        from dev9001_host import request

        with rollback_socket(self.root) as path:
            self.assertEqual(request("/health", APP + ":9001", uds=path), {"status": "ok"})
            with self.nginx("rollback", platform=path):
                self.check_rollback_session()

    def check_rollback_session(self):
        self.assertEqual(self.fetch("/health")[1], b'{"status":"ok"}')
        self.fetch(TICKET, 404, method="POST")
        self.fetch("/", 404, sni=AGENT)
        for headers in ({}, {"Origin": WORKSPACE}, {"Origin": "http://" + APP + ":9001"},
                        {"Origin": PARENT, "origin": PARENT}):
            self.fetch(LOGIN, 403 if len(headers) < 2 else 400, method="POST", headers=headers)
        headers, body = self.fetch(LOGIN, method="POST", headers={"Origin": PARENT}, body="test")
        self.assertEqual(body, b"test")
        cookie = f"nexpoly_dev_9001={TOKEN}"
        self.assertEqual(headers.get_all("Set-Cookie"),
                         [cookie + "; HttpOnly; Max-Age=3600; Path=/; SameSite=Lax; Secure"])
        auth = {"Origin": PARENT, "Cookie": cookie + "; nexpoly_dev_session=other; unrelated=unknown",
                "X-Session-Context": "session-a", "X-CSRF-Token": "csrf-a", "X-Usage-Operation-ID": "usage-a",
                "Idempotency-Key": "write-a", "Authorization": "do-not-forward"}
        _, data = self.fetch("/api/v1/test/write?value=a%2Fb", method="POST", headers=auth, body="write")
        write = json.loads(data)
        self.assertEqual((write["path"], write["body"]), ("/api/v1/test/write?value=a%2Fb", "write"))
        got = write["headers"]
        self.assertEqual(got["origin"], "http://" + got["host"])
        self.assertEqual(got["cookie"], f"nexpoly_dev_session={TOKEN}")
        self.assertNotIn("authorization", got)
        for key in ("X-CSRF-Token", "X-Session-Context", "Idempotency-Key", "X-Usage-Operation-ID"):
            self.assertEqual(got[key.lower()], auth[key])
        self.fetch("/api/v1/auth/session", 400, headers={"Cookie": cookie + "; " + cookie})
        _, anonymous = self.fetch("/api/v1/auth/session", headers={"Cookie": f"nexpoly_dev_session={TOKEN}"})
        self.assertNotIn("cookie", json.loads(anonymous)["headers"])
        self.proceed.clear()
        with self.request(CHAT, method="POST", headers=auth) as stream:
            self.assertEqual(stream.readline(), b"data: first\n")
            self.proceed.set()
            self.assertEqual(stream.read(), b"\ndata: last\n\n")
        h, data = self.fetch(FILE, 206, headers={**auth, "Range": "bytes=2-4"})
        self.assertEqual((h["Content-Range"], data), ("bytes 2-4/6", b"cde"))


if __name__ == "__main__":
    unittest.main()
