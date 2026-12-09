"""Measure authenticated platform actions on an explicitly provisioned, socket-only test API.

No production targets are accepted. The stand-alone synthetic fixture uses capacity-test-00..49
and the seeded knowledge/polymer markers in the verification report. The station mode only
reads existing business data, using sessions issued by the isolated site's HTTPS authority.
"""

import argparse
import concurrent.futures
import http.client
import json
import math
import socket
import ssl
import threading
import time
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import urlsplit
from uuid import NAMESPACE_DNS, uuid4, uuid5

STATION_PROFILES = {10: "capacity_ten", 20: "capacity_twenty"}
READS = [
    "session",
    "subscription",
    "orders",
    "allowances",
    "operations",
    "usage_records",
    "library_list",
    "knowledge_sources",
]
FIXTURE_READS = READS + ["knowledge_search", "polymer_detail"]
BASE = "/api/v1/"
PATHS = {
    "login": "auth/login",
    "session": "auth/session",
    "subscription": "billing/subscription",
    "orders": "billing/orders",
    "allowances": "usage/entitlements",
    "operations": "usage/operations",
    "usage_records": "usage/records",
    "library_list": "structure-library/records",
    "knowledge_sources": "knowledge/sources",
    "knowledge_search": "knowledge/search",
    "polymer_detail": "polymer/1",
    "library_create": "structure-library/records",
    "library_detail": "structure-library/records/",
    "library_delete": "structure-library/records/",
    "logout": "auth/logout",
}


class LocalHTTP(http.client.HTTPConnection):
    def __init__(self, uds):
        super().__init__("localhost:5173", timeout=45)
        self.uds = str(uds)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.uds)


class StationLogin(http.client.HTTPSConnection):
    def __init__(self, state, origin):
        target = urlsplit(origin)
        super().__init__(
            target.hostname,
            target.port,
            timeout=45,
            context=ssl.create_default_context(cafile=str(state / "tls.crt")),
        )

    def connect(self):
        self.sock = self._context.wrap_socket(
            socket.create_connection(("127.0.0.1", self.port), self.timeout),
            server_hostname=self.host,
        )


class Actor:
    def __init__(self, args, index, name, owner, password):
        self.args, self.index, self.name, self.owner = args, index, name, owner
        self.password = password
        self.headers = {
            "Origin": args.station_origin if args.station else "http://localhost:5173"
        }
        self.record = None
        self.marker = ""

    def call(self, route):
        method, path, body, expected = "GET", BASE + PATHS[route], None, 200
        if route == "login":
            method, body = "POST", {"username": self.name, "password": self.password}
        elif route == "knowledge_search":
            method, body = "POST", {"query": "capacityneedle", "top_k": 5}
        elif route == "library_create":
            self.record = None
            self.marker = f"capacity-{self.index}-{uuid4().hex}"
            body = {
                "name": self.marker,
                "smiles": "C",
                "ket": {
                    "root": {"nodes": [{"$ref": "m"}]},
                    "m": {"type": "molecule", "atoms": [{"label": "C"}], "bonds": []},
                },
                "editor_version": "capacity-test",
                "client_request_id": str(uuid4()),
            }
            method, expected = "POST", 201
        elif route in ("library_delete", "library_detail"):
            if not self.record:
                return 0, "missing_current_record"
            path += self.record
            if route == "library_delete":
                method, expected = "DELETE", 204
        elif route == "logout":
            method, expected = "POST", 204
        conn = (
            StationLogin(self.args.station, self.headers["Origin"])
            if self.args.station and route in ("login", "logout")
            else LocalHTTP(self.args.socket)
        )
        status = 0
        try:
            headers = {**self.headers, "Content-Type": "application/json"}
            conn.request(method, path, json.dumps(body) if body else None, headers)
            response = conn.getresponse()
            status = response.status
            raw = response.read()
            if status != expected:
                return status, "http_status"
            j = json.loads(raw) if raw else {}
            if route == "login":
                cookie = SimpleCookie(response.getheader("Set-Cookie"))
                if not self.identity(j) or len(cookie) != 1 or not j.get("csrf_token"):
                    return status, "login_identity"
                self.headers.update(
                    {
                        "Cookie": "; ".join(
                            k + "=" + v.value for k, v in cookie.items()
                        ),
                        "X-Session-Context": j["session_id"],
                        "X-CSRF-Token": j["csrf_token"],
                    }
                )
            elif route == "library_create" and j.get("name") == self.marker:
                self.record = j.get("id")
                if not self.record:
                    return status, "record_id"
            elif (
                route == "library_list"
                and not self.args.station
                and self.record is None
            ):
                return status, "missing_current_record"
            elif not self.valid(route, j):
                return status, "business_result"
            if route == "library_delete":
                self.record = None
            return status, ""
        finally:
            conn.close()

    def identity(self, j):
        return (
            j["authenticated"]
            and j["user"]["id"] == self.owner
            and j["user"]["username"] == self.name
            and j.get("account_type") == "member"
        )

    def valid(self, route, j):
        if route == "session":
            return (
                self.identity(j)
                and j["session_id"] == self.headers["X-Session-Context"]
            )
        if route == "subscription":
            return j.get("account_type") == "member" and bool(j.get("server_time"))
        if route == "allowances":
            return j.get("mode") in ("configured", "example") and bool(j.get("pools"))
        if route == "operations":
            return isinstance(j.get("items"), list) and isinstance(
                j.get("has_more"), bool
            )
        if route in ("orders", "usage_records"):
            return isinstance(j.get("items"), list)
        if route == "library_list":
            items = j["items"]
            if not isinstance(items, list):
                return False
            if self.args.station:
                return True
            return any(
                item["id"] == self.record and item["name"] == self.marker
                for item in items
            ) and all(
                item["name"].startswith(f"capacity-{self.index}-") for item in items
            )
        if route == "knowledge_sources":
            return any(
                s["data_source"] == "legacy"
                and s["ready"]
                and (self.args.station or s["total"] == 2000)
                for s in j["sources"]
            )
        if route == "knowledge_search":
            return (
                j.get("total") == 50
                and len(j["results"]) == 5
                and all(r["source_file"] == "capacity-fixture" for r in j["results"])
            )
        if route == "polymer_detail":
            return j.get("polymer_name") == "capacity polypropylene" and any(
                row["property_name"] == "density" and row["property_value_num"] == 0.9
                for row in j["properties"]["other"]
            )
        if route == "library_detail":
            return (
                j.get("id") == self.record
                and j.get("name") == self.marker
                and j.get("canonical_smiles") == "C"
            )
        return route in ("library_delete", "logout") and j == {}


def measure(actor, route, barrier=None):
    if barrier:
        barrier.wait(timeout=60)
    start = time.monotonic()
    stamp = time.time()
    try:
        code, error = actor.call(route)
    except (
        http.client.HTTPException,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AssertionError,
    ) as exc:
        code, error = 0, type(exc).__name__
    return {
        "actor": actor.index,
        "op": route,
        "start": round(stamp, 4),
        "ms": round((time.monotonic() - start) * 1000, 2),
        "status": code,
        "error": error,
    }


def wave(actors, routes):
    barrier = threading.Barrier(len(actors))
    with concurrent.futures.ThreadPoolExecutor(len(actors)) as pool:
        futures = [
            pool.submit(measure, a, route, barrier)
            for a, route in zip(actors, routes, strict=True)
        ]
        return [f.result() for f in futures]


def summary(samples):
    rows = {}
    for route in sorted({r["op"] for r in samples} | {"all"}):
        selected = [r for r in samples if route == "all" or r["op"] == route]
        ordered = sorted(r["ms"] for r in selected if not r["error"])
        codes = {}
        for r in selected:
            key = str(r["status"]) + ("/" + r["error"] if r["error"] else "")
            codes[key] = codes.get(key, 0) + 1
        rows[route] = {
            "planned": len(selected),
            "ok": len(ordered),
            "results": codes,
            "p95_success_ms": ordered[math.ceil(len(ordered) * 0.95) - 1]
            if ordered
            else None,
            "max_success_ms": ordered[-1] if ordered else None,
        }
    return rows


def actors_for(args):
    if args.station:
        stack = json.loads((args.station / "running.json").read_text())
        profiles = Path(__file__).resolve().parents[2] / "backend/app/auth/openscience_candidates.json"
        key = STATION_PROFILES[args.clients]
        profile = json.loads(profiles.read_text())["deploy-m6"][key]
        if (stack.get(key) is not True or stack["parent"] != profile["parent"]
                or len(stack["members"]) != profile["member_count"]):
            raise ValueError("Unexpected authority")
        args.station_origin = profile["parent"]
        return [
            Actor(
                args,
                i,
                m["username"],
                m["user_id"],
                (args.station / "credentials" / chr(ord("a") + i)).read_text().strip(),
            )
            for i, m in enumerate(stack["members"][:args.clients])
        ]
    password = args.password_file.read_text().strip()
    actors = []
    for index in range(args.clients):
        name = f"capacity-test-{index:02d}"
        owner = str(uuid5(NAMESPACE_DNS, name + ".capacity.test"))
        actors.append(Actor(args, index, name, owner, password))
    return actors


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--socket", required=True, type=Path)
    p.add_argument("--output", required=True, type=Path)
    access = p.add_mutually_exclusive_group(required=True)
    access.add_argument("--station", type=Path)
    access.add_argument("--password-file", type=Path)
    p.add_argument("--clients", type=int, choices=(1, 10, 20, 25, 50), default=10)
    p.add_argument("--period-seconds", type=float, default=0.6,
                   help="Minimum interval between the starts of one station member's business reads")
    p.add_argument("--passes", type=int, default=3)
    p.add_argument("--ready", type=Path)
    p.add_argument("--stop", type=Path)
    args = p.parse_args()
    if args.output.exists() or not args.socket.is_socket() or args.passes < 1:
        p.error("Expected a new output, active Unix socket and a positive pass count")
    if args.station and (not args.ready or not args.stop or args.clients not in STATION_PROFILES
                         or not math.isfinite(args.period_seconds) or args.period_seconds <= 0):
        p.error("Station series needs a supported station size, positive period and ready/stop markers")
    actors = actors_for(args)
    phases = {}

    def save(phase, rows):
        data = phases.setdefault(phase, {"samples": []})
        data["samples"].extend(rows)
        data["summary"] = summary(data["samples"])
        temp = args.output.with_suffix(".partial")
        temp.write_text(
            json.dumps(
                {"clients": len(actors), "phases": phases}, separators=(",", ":")
            )
        )
        temp.replace(args.output)

    # For the mixed campaign establish the station's ordinary browser-equivalent login via TLS.
    # The 50-user burst may legitimately encounter the existing peer rate limit. Keep failed
    # requests in the login result; establish missing credentials serially for the module test.
    login = wave(actors, ["login"] * len(actors))
    save("login", login)
    failed = [a for a, row in zip(actors, login) if row["error"]]
    if failed:
        retries = [measure(a, "login") for a in failed]
        save("login_recovery", retries)
        if any(r["error"] for r in retries):
            raise RuntimeError("Cannot establish all planned member sessions")
    if args.station:
        checks = [measure(actors[0], route) for route in READS]
        save("route_preflight", checks)
        if any(r["error"] for r in checks):
            raise RuntimeError("Shared DB route preflight failed")
        start = time.monotonic()
        period = args.period_seconds

        # Each independent session has at most one action in flight.
        def workload(a):
            index = a.index
            time.sleep(period * index / len(actors))
            while not args.stop.exists() and time.monotonic() - start < 600:
                lap = time.monotonic()
                yield measure(a, READS[index % len(READS)])
                index += 1
                time.sleep(max(0, period - (time.monotonic() - lap)))

        with concurrent.futures.ThreadPoolExecutor(len(actors)) as pool:
            futures = [pool.submit(list, workload(a)) for a in actors]
            args.ready.touch(exist_ok=False)
            samples = [r for f in futures for r in f.result()]
        save("traffic", samples)
    else:
        for _ in range(args.passes):
            for route in ("library_create", "library_detail"):
                save("writes_and_readback", wave(actors, [route] * len(actors)))
            for off in range(len(FIXTURE_READS)):
                routes = [
                    FIXTURE_READS[(i + off) % len(FIXTURE_READS)]
                    for i in range(len(actors))
                ]
                save("reads", wave(actors, routes))
            save("writes_and_readback", wave(actors, ["library_delete"] * len(actors)))
    save("logout", wave(actors, ["logout"] * len(actors)))


if __name__ == "__main__":
    main()
