"""Receive disk alerts in a durable inbox bound to one deployment."""

import argparse
from contextlib import closing
from datetime import datetime, timezone
import http.client
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import socket
import socketserver
import sqlite3
import stat
import sys
from urllib.parse import quote, unquote
from uuid import UUID, uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent))

CANDIDATE = Path.home() / ".local/state/nexpoly-m6-deploy-01"
SOCKET = f"/run/user/{os.getuid()}/nexpoly-deploy-m6-oncall.sock"
ROUTE = "/receipts/"
MAX_EVENT = 16384
DEV = "dev-9001"
DEV_STATUS = "/dev-9001/identity"
DEV_POST = "/dev-9001/watermark"


def dev9001_target(root, registry):
    """Derive the only allowed listener before the first watermark is installed."""
    from dev9001_registry import validate, watermark

    profile = registry["dev9001"]
    owners = validate(profile)
    if registry.get("format") != 7:
        raise ValueError("Register the dev-9001 source volumes before the inbox")
    claim = registry["native_claim"]
    path = root / "host-watermark/oncall.sock"
    if (
        registry["candidate_owners"] != owners
        or ("disk_watermark" in registry and registry["disk_watermark"] != watermark(profile))
        or set(registry["direct_storage"]) != {DEV + "/" + row["user_id"] for row in owners.values()}
        or claim["phase"] != "src" or claim["deployment"] != registry["deployment"]
        or registry["deployment"] != profile["deployment"]
        or claim["filesystem_uuids"] != {r: row["filesystem_uuid"] for r, row in profile["owners"].items()}
        or not root.is_absolute() or len(os.fsencode(path)) >= 108
    ):
        raise ValueError("Expected the registered dev-9001 direct source workspaces")
    return dict(environment=DEV, deployment=profile["deployment"],
                filesystem_uuid=profile["backing_uuid"], socket=str(path))


def dev9001_directory(root, *, create=False):
    directory = root / "host-watermark"
    for path in (root, directory):
        if create and path == directory:
            path.mkdir(mode=0o700, exist_ok=True)
        info = path.lstat()
        if (path.resolve(strict=True) != path or not stat.S_ISDIR(info.st_mode)
                or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700):
            raise ValueError("Expected private dev-9001 registry and monitor directories")
    if create:
        (directory / "oncall").mkdir(mode=0o700, exist_ok=True)
    return directory


def confirm_dev9001(root, target):
    directory = dev9001_directory(root)
    path = directory / "oncall.sock"
    if target["socket"] != str(path) or target["environment"] != DEV:
        raise ValueError("Expected the private dev-9001 oncall socket")
    info = path.lstat()
    if (not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) != 0o600):
        raise ValueError("Expected a private dev-9001 oncall listener (0600)")
    with socket.socket(socket.AF_UNIX) as peer:
        peer.settimeout(2)
        peer.connect(str(path))
        conn = http.client.HTTPConnection("localhost")
        conn.sock = peer
        try:
            conn.request("GET", DEV_STATUS)
            with conn.getresponse() as response:
                body = response.read(1025)
                expected = {k: target[k] for k in ("environment", "deployment", "filesystem_uuid")}
                if response.status != 200 or len(body) > 1024 or json.loads(body) != expected:
                    raise ValueError("The dev-9001 inbox did not confirm this deployment and disk")
        except http.client.HTTPException as exc:
            raise ValueError("The dev-9001 inbox is unavailable") from exc
        finally:
            conn.close()


def inbox_path(root, *, dev9001=False):
    directory = root / "oncall"
    info = directory.lstat()
    if (
        info.st_uid != os.getuid()
        or not stat.S_ISDIR(info.st_mode)
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise ValueError("Expected a private oncall directory (0700)")
    db = directory / ("dev9001-receipts.sqlite3" if dev9001 else "receipts.sqlite3")
    try:
        info = db.lstat()
    except FileNotFoundError:
        return db
    if (
        info.st_uid != os.getuid()
        or not stat.S_ISREG(info.st_mode)
        or (dev9001 and info.st_nlink != 1)
        or stat.S_IMODE(info.st_mode) != 0o600
    ):
        raise ValueError("Expected a private regular receipt database (0600)")
    return db


def initialize(root, *, dev9001=False):
    if dev9001:
        target = dev9001_target(root, json.loads((root / "registry.json").read_bytes()))
        database = inbox_path(dev9001_directory(root, create=True), dev9001=True)
        return initialize_database(database, target["deployment"], target["filesystem_uuid"], DEV)
    registry = json.loads((root / "ws/registry.json").read_bytes())
    deploy = registry["deployment"]
    fs = registry["disk_watermark"]["filesystem_uuid"]
    owners = registry["candidate_owners"]
    claim = registry["native_claim"]
    if (
        registry["format"] not in (5, 7)
        or (registry["format"] == 7 and (len(owners) != 21 or len(registry.get("direct_storage", {})) != 21))
        or not (2 <= len(owners) <= 11 or len(owners) == 21) or sorted(owners) != list("abcdefghijklmnopqrstu"[:len(owners)])
        or any(row["environment"] != "deploy-m6" for row in owners.values())
        or claim["phase"] != "src"
        or claim["deployment"] != deploy
        or UUID(deploy).hex != deploy
        or str(UUID(fs)) != fs
    ):
        raise ValueError(
            "Expected the enrolled deploy-m6 source deployment and target disk"
        )
    return initialize_database(inbox_path(root), deploy, fs, "deploy-m6")


def initialize_database(database, deploy, fs, environment):
    fd = os.open(database, os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    os.close(fd)
    with closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "CREATE TABLE IF NOT EXISTS identity (slot INTEGER PRIMARY KEY CHECK(slot=1), "
            "deployment TEXT NOT NULL, filesystem_uuid TEXT NOT NULL)"
        )
        db.execute("INSERT OR IGNORE INTO identity VALUES (1,?,?)", (deploy, fs))
        if db.execute(
            "SELECT deployment,filesystem_uuid FROM identity WHERE slot=1"
        ).fetchone() != (deploy, fs):
            raise ValueError("Inbox already belongs to another deployment or disk")
        db.execute(
            "CREATE TABLE IF NOT EXISTS receipts (event_id TEXT PRIMARY KEY, receipt_id TEXT UNIQUE NOT NULL, "
            "received_at TEXT NOT NULL, event TEXT NOT NULL)"
        )
    return {
        "environment": environment,
        "deployment": deploy,
        "filesystem_uuid": fs,
        "database": str(database),
    }


class Conflict(ValueError):
    pass


def receive(db, identity, key, event, *, environment="deploy-m6"):
    if not isinstance(event, dict):
        raise ValueError("Expected a transition")
    deployment, fs = identity
    seq = event.get("sequence")
    notifications = {"low": "firing", "normal": "resolved", "unavailable": "degraded"}
    if (
        type(seq) is not int
        or seq < 1
        or environment not in ("deploy-m6", DEV)
        or event.get("environment") != environment
        or event.get("deployment") != deployment
        or event.get("filesystem_uuid") != fs
        or key != event.get("id")
        or key != (f"{DEV}:" if environment == DEV else "") + f"{deployment}:{fs}:{seq}"
        or event.get("state") not in notifications
        or event.get("notification") != notifications[event["state"]]
    ):
        raise ValueError("Event differs from the bound target or its idempotency key")
    body = json.dumps(event, allow_nan=False, sort_keys=True, separators=(",", ":"))
    with db:
        db.execute("BEGIN IMMEDIATE")
        old = db.execute(
            "SELECT event FROM receipts WHERE event_id=?", (key,)
        ).fetchone()
        if old:
            if old[0] != body:
                raise Conflict("Event ID has different content")
            return
        receipt_id = uuid4().hex
        received = datetime.now(timezone.utc).isoformat()
        db.execute(
            "INSERT INTO receipts VALUES (?,?,?,?)", (key, receipt_id, received, body)
        )
    print(
        json.dumps(
            {
                "environment": environment,
                "event_id": key,
                "notification": event["notification"],
                "receipt_id": receipt_id,
                "received_at": received,
            }
        ),
        flush=True,
    )


def receipt(row):
    return {"receipt_id": row[0], "received_at": row[1], "event": json.loads(row[2])}


class Inbox(BaseHTTPRequestHandler):
    timeout = 3

    def reply(self, status, data):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        environment = getattr(self.server, "environment", "deploy-m6")
        if self.path != (DEV_POST if environment == DEV else "/watermark"):
            return self.reply(404, {"error": "unknown_route"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_EVENT or self.headers.get("Transfer-Encoding"):
                return self.reply(400, {"error": "invalid_event_size"})
            body = self.rfile.read(length)
            if len(body) != length:
                return self.reply(400, {"error": "incomplete_event"})
            key = self.headers.get("Idempotency-Key")
            receive(self.server.db, self.server.identity, key, json.loads(body), environment=environment)
        except Conflict:
            return self.reply(409, {"error": "event_content_conflict"})
        except (TypeError, ValueError, RecursionError):
            return self.reply(400, {"error": "invalid_event"})
        except sqlite3.Error:
            return self.reply(503, {"error": "receipt_store_unavailable"})
        self.reply(200, {"id": key})

    def do_GET(self):
        if self.path == DEV_STATUS and getattr(self.server, "environment", None) == DEV:
            deployment, fs = self.server.identity
            return self.reply(200, dict(environment=DEV, deployment=deployment, filesystem_uuid=fs))
        fields = "SELECT receipt_id,received_at,event FROM receipts"
        if self.path == "/receipts":
            rows = self.server.db.execute(fields + " ORDER BY rowid DESC LIMIT 32")
            return self.reply(200, {"receipts": [receipt(row) for row in rows]})
        if self.path.startswith(ROUTE):
            row = self.server.db.execute(
                fields + " WHERE event_id=?", (unquote(self.path[len(ROUTE) :]),)
            ).fetchone()
            if row:
                return self.reply(200, receipt(row))
        self.reply(404, {"error": "receipt_not_found"})

    def log_message(self, *_):
        pass  # New committed receipts are logged once by receive().


def serve(root, socket_path=None, *, dev9001=False):
    if dev9001:
        target = dev9001_target(root, json.loads((root / "registry.json").read_bytes()))
        socket_path = target["socket"]
        root = dev9001_directory(root)
    else:
        socket_path = SOCKET if socket_path is None else socket_path
    if (
        os.environ.get("LISTEN_PID") != str(os.getpid())
        or os.environ.get("LISTEN_FDS") != "1"
    ):
        raise ValueError("Run through the dedicated systemd socket unit")
    with socket.socket(fileno=3) as listener:
        if (
            listener.family != socket.AF_UNIX
            or listener.getsockname() != socket_path
            or not listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)
        ):
            raise ValueError("Unexpected oncall listener")
        database = inbox_path(root, dev9001=dev9001)
        with closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True)) as db:
            db.execute("PRAGMA synchronous=FULL")
            identity = db.execute(
                "SELECT deployment,filesystem_uuid FROM identity WHERE slot=1"
            ).fetchone()
            if identity is None:
                raise ValueError("Initialize receiver identity before accepting alerts")
            if dev9001 and identity != (target["deployment"], target["filesystem_uuid"]):
                raise ValueError("The inbox belongs to another dev-9001 deployment or disk")
            # systemd owns the socket name across service restarts.
            with socketserver.UnixStreamServer(
                socket_path, Inbox, bind_and_activate=False
            ) as server:
                server.socket.close()
                server.socket = listener
                server.db = db
                server.identity = identity
                server.environment = DEV if dev9001 else "deploy-m6"
                server.serve_forever()


def lookup(event_id, socket_path=None):
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(5)
        sock.connect(SOCKET if socket_path is None else socket_path)
        conn = http.client.HTTPConnection("localhost")
        conn.sock = sock
        try:
            path = (
                ROUTE + quote(event_id, safe="")
                if event_id is not None
                else "/receipts"
            )
            conn.request("GET", path)
            with conn.getresponse() as response:
                data = json.load(response)
                if response.status != 200:
                    raise ValueError(data["error"])
                return data
        finally:
            conn.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, help="Private candidate workspace root")
    parser.add_argument("--socket", help="Unix listener for this candidate")
    parser.add_argument("--dev9001-registry", type=Path, help="Use this dev-9001 registry's dedicated inbox")
    tasks = parser.add_subparsers(dest="action", required=True)
    for name in ("init", "serve", "latest"):
        tasks.add_parser(name)
    tasks.add_parser("query").add_argument("event_id")
    args = parser.parse_args()
    os.umask(0o077)
    if args.dev9001_registry is not None:
        if args.root is not None or args.socket is not None:
            parser.error("Do not mix a dev-9001 registry with legacy listener options")
        root = args.dev9001_registry
        if args.action == "serve":
            return serve(root, dev9001=True)
        if args.action == "init":
            value = initialize(root, dev9001=True)
        else:
            target = dev9001_target(root, json.loads((root / "registry.json").read_bytes()))
            confirm_dev9001(root, target)
            value = lookup(getattr(args, "event_id", None), target["socket"])
        print(json.dumps(value))
        return
    if args.root is None:
        args.root = CANDIDATE
    if args.socket is None:
        args.socket = SOCKET
    if args.action == "serve":
        serve(args.root, args.socket)
    else:
        value = (
            initialize(args.root)
            if args.action == "init"
            else lookup(getattr(args, "event_id", None), args.socket)
        )
        print(json.dumps(value))


if __name__ == "__main__":
    try:
        main()
    except (sqlite3.Error, ValueError, OSError) as exc:
        sys.exit(str(exc))
