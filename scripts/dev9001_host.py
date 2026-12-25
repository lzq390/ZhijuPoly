"""Local adapters for the 9001 switch. No Compose operations, image import or arbitrary hooks."""
from __future__ import annotations

from contextlib import contextmanager
from hashlib import sha256
import http.client
import json
import os
from pathlib import Path
import re
import socket
import stat
import struct
import subprocess
import sys
import time
from urllib.parse import urlsplit

import psycopg
from psycopg.rows import dict_row

import dev9001_release as r
from dev9001_release import require, scope
from app.services import deployment_control as control
from app.deployment_control_cli import _state_payload

NEW_API, NEW_WORKER, CLOSED, BACK = "new-api", "new-worker", "closed", "rollback"
SERVICES = {NEW_API: "backend", NEW_WORKER: "worker", CLOSED: "edge", BACK: "edge"}
NGINX = ["nginx", "-c", "/etc/nginx/nginx.conf", "-g", "daemon off;"]
COMMAND = {CLOSED: NGINX, BACK: NGINX, NEW_API: ["python", "-m", "app.dev9001_runtime"],
           NEW_WORKER: ["python", "-m", "app.monomer_polymerization_batch_worker"]}
HTTPS = {"9001/tcp": [{"HostIp": "0.0.0.0", "HostPort": "9001"}]}
BATCH_DATA = "/app/.runtime/monomer-polymerization-batch"
DOCKER = ("/usr/bin/docker", "--host", "unix:///var/run/docker.sock")
BRIDGE = r.ROOT / "ops/openscience-per-user-dev/dev9001/rollback_bridge.py"
API_INPUTS = ("plan.json", "policy.json", "router.key", "gateway.key", "assistant/model.key")
WORKER_LOCK = 785391204617  # polymerization_batch.repository in both pinned images
OLD_STATUS = """import http.client, sys
conn = http.client.HTTPConnection("127.0.0.1", 8000, timeout=6)
conn.request("GET", "/internal/deployment/status")
response = conn.getresponse()
if response.status != 200:
    sys.exit(1)
sys.stdout.buffer.write(response.read(65537))"""

# The frozen API already has the auth login. Keep that DSN in its container,
# and the plan identities off the command line, output and switch checkpoint.
OLD_ACCOUNTS = '''import json, os, socket, sys
import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row
sys.path.insert(0, "/app/backend")
from app.auth.schema import validate_runtime_role

ip, oid, owners = json.load(sys.stdin)
dsn = os.environ["AUTH_POSTGRES_DSN"]
args = conninfo_to_dict(dsn)
if (args.get("dbname") != "nexpoly_dev" or args.get("port", "5432") != "5432"
        or {"options", "service", "hostaddr"}.intersection(args)
        or not args.get("user") or not ip or socket.gethostbyname(args["host"]) != ip):
    sys.exit(1)
with psycopg.connect(dsn, hostaddr=ip, port=5432, row_factory=dict_row, connect_timeout=4,
        options="-c default_transaction_read_only=on -c search_path=pg_catalog -c row_security=off "
                "-c statement_timeout=5000 -c lock_timeout=1500") as conn:
    target = conn.execute("""SELECT current_database()='nexpoly_dev' AND oid=%s
        AND host(inet_server_addr())=%s AND inet_server_port()=5432
        AND current_user=session_user AND current_user=%s
        AND current_setting('transaction_read_only')='on' AND NOT pg_is_in_recovery() AS ok
        FROM pg_database WHERE datname=current_database()""", (oid, ip, args["user"])).fetchone()
    if not target or target["ok"] is not True:
        sys.exit(1)
    validate_runtime_role(conn, "nexpoly_auth")
    result = conn.execute("""SELECT count(*)=21 AND NOT EXISTS (
        SELECT FROM auth.sessions WHERE user_id=ANY(%s::uuid[])
            AND revoked_at IS NULL AND expires_at>statement_timestamp()) AS ok
        FROM auth.users WHERE user_id=ANY(%s::uuid[]) AND status='disabled' AND NOT is_system""",
        (owners, owners)).fetchone()
    if result["ok"] is not True:
        sys.exit(1)
print("frozen")'''


def command(*args, timeout=25, stdin=None):
    env = {"PATH": "/usr/bin:/bin", "HOME": str(Path.home()), "XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}"}
    return subprocess.run(args, input=stdin, check=True, capture_output=True, text=True, env=env, timeout=timeout).stdout.strip()


def docker(*args, **kwargs):
    return command(*DOCKER, *args, **kwargs)


def protected():
    hashes = {}
    for port in ("9000", "9011"):
        ident, = docker("ps", "--no-trunc", "--filter", "publish=" + port, "--format", "{{.ID}}").splitlines()
        row = docker("container", "inspect", "--format",
                     "{{.Id}} {{.Image}} {{.State.StartedAt}} {{.RestartCount}} {{.State.Status}}", r.digest(ident))
        require(row.startswith(ident + " ") and row.endswith(" running"), "Protected service unavailable")
        hashes[port] = sha256(row.encode()).hexdigest()
    return hashes


def private_dir(path):
    info = path.lstat()
    require(path == path.resolve(strict=True) and stat.S_ISDIR(info.st_mode)
            and info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700, "Expected private directory")


def flags(role, package, inventory):
    result = dict(package["environment_fragments"][SERVICES[role]])
    if role in (NEW_API, NEW_WORKER):
        # Preserve the frozen CPU feature set even when image defaults enable
        # models or submissions. The new stack enforces the dedicated policy
        # and completely hides NVIDIA devices from both processes.
        result.update(dict(item.split("=", 1) for item in scope.CPU_APPLICATION),
                      USAGE_ENTITLEMENTS_ENABLED="true",
                      MONOMER_POLYMERIZATION_BATCH_STORAGE_ROOT=BATCH_DATA)
    result.update(NVIDIA_VISIBLE_DEVICES="void", CUDA_VISIBLE_DEVICES="")
    if role == NEW_API:
        result["USAGE_ENTITLEMENTS_POLICY_FILE"] = "/run/dev9001/policy.json"
        result["NEXPOLY_DEV9001_STATUS_SOCKET"] = "1"
    if role == NEW_WORKER:
        result.update(USAGE_ENTITLEMENTS_POLICY_FILE="/run/policy.json",
                      APP_SERVICE_POSTGRES_DSN=f"host=lab-postgres dbname=nexpoly_dev user={inventory['worker_login']} port=5432",
                      PGPASSFILE="/run/worker.pgpass")
    return result


def projection(expected):
    # Docker never prints unknown values, DSNs, full labels or health logs.
    keys = " ".join(map(json.dumps, expected))
    values = " ".join(json.dumps(f"{k}={v}") for k, v in expected.items())
    return """{
    "id":{{json .Id}},"image":{{json .Image}},"name":{{json .Name}},"user":{{json .Config.User}},
    "role":{{json (index .Config.Labels "com.nexpoly.dev9001.role")}},
    "pin":{{json (index .Config.Labels "com.nexpoly.dev9001.package")}},
    "status":{{json .State.Status}},"health":{{with index .State "Health"}}{{json .Status}}{{else}}null{{end}},
    "started":{{json .State.StartedAt}},"restarts":{{.RestartCount}},
    "ports":{{json .HostConfig.PortBindings}},"live":{{json .NetworkSettings.Ports}},
    "mode":{{json .HostConfig.NetworkMode}},"nets":{{json .NetworkSettings.Networks}},
    "mounts":{{json .Mounts}},"drop":{{json .HostConfig.CapDrop}},
    "tmpfs":{{json (index .HostConfig "Tmpfs")}},
    "checks":{{if index .Config "Healthcheck"}}true{{else}}false{{end}},
    "pg_extra":"{{range .Config.Env}}{{if and (ge (len .) 2) (eq (slice . 0 2) "PG") (ne . "PGPASSFILE=/run/worker.pgpass")}}x{{end}}{{end}}",
    "command_ok":{{if and (eq .Path PATH_VALUE) (eq (json .Args) ARGS_VALUE)}}true{{else}}false{{end}},
    "invalid":{{if or .HostConfig.Privileged .HostConfig.AutoRemove .HostConfig.Devices
         .HostConfig.DeviceRequests .HostConfig.DeviceCgroupRules .HostConfig.CapAdd .HostConfig.PidMode
         .HostConfig.ExtraHosts .HostConfig.Links .HostConfig.VolumesFrom .HostConfig.PublishAllPorts
         .State.OOMKilled (ne .HostConfig.Runtime "runc") (ne .HostConfig.IpcMode "private")
         (ne .HostConfig.RestartPolicy.Name "no") (not .HostConfig.ReadonlyRootfs)
         (ne .HostConfig.LogConfig.Type "none") (index .Config.Labels "com.docker.compose.project")
         }}true{{else}}false{{end}},
    "flags":[{{range .Config.Env}}{{if eq (index (split . "=") 0) KEYS}}
       {{if eq . VALUES}}{{json .}},{{else}}"invalid",{{end}}{{end}}{{end}}null]
    }""".replace("\n", "").replace("KEYS", keys).replace("VALUES", values)


def inspect_candidate(role, cid, expected):
    exe, *args = COMMAND[role]
    fmt = projection(expected).replace("PATH_VALUE", json.dumps(exe)).replace(
        "ARGS_VALUE", json.dumps(json.dumps(args, separators=(",", ":"))))
    return json.loads(docker("container", "inspect", "--format", fmt, r.digest(cid)))


def check_candidate(row, role, inventory, package, directory):
    edge = role in (CLOSED, BACK)
    image = package["release"]["images"][SERVICES[role]]
    expected = flags(role, package, inventory)
    ports = HTTPS if edge else {}
    name = "dev9001-" + inventory["package_sha256"][:12] + "-" + role
    require(row["id"] == inventory["candidates"][role] and row["image"] == image
            and row["role"] == role and row["pin"] == inventory["package_sha256"]
            and row["name"] == "/" + name and row["user"] == f"{os.getuid()}:{os.getgid()}"
            and row["invalid"] is False and row["command_ok"] is True and row["restarts"] == 0
            and row["drop"] in (["ALL"], ["all"]) and row["flags"][-1:] == [None]
            and sorted(row["flags"][:-1]) == sorted(f"{k}={v}" for k, v in expected.items()),
            "Unapproved container configuration")
    network = "bridge" if edge else scope.NETWORK
    require(row["tmpfs"] == {"/tmp": "rw,nosuid,nodev,size=256m,mode=1777"}
            and (edge or row["checks"] is True) and not row["pg_extra"], "Runtime prerequisites changed")
    require(row["mode"] == network and (row["ports"] or {}) == ports
            and set(row["nets"] or {}) <= {network}, "Unapproved network")
    if row["status"] == "running":
        live = {k: v for k, v in row["live"].items() if v}
        require(live == ports and set(row["nets"]) == {network}
                and (edge or row["nets"][network]["NetworkID"] == package["old"]["network_id"]),
                "Changed network or live exposure")
    mounts = {}
    if edge:
        mounts = {"/run/dev9001": (directory / role, False),
                  "/srv/dev9001/www": (directory / "web", False),
                  "/etc/nginx/nginx.conf": (directory / (role + ".conf"), False)}
        if not r.http_mode(package["release"]):
            mounts["/run/dev9001/tls"] = (directory / "tls", False)
    else:
        mounts[BATCH_DATA] = (Path(inventory["dev_root"]) / ".runtime/state/monomer-polymerization-batch", True)
        if role == NEW_WORKER:
            mounts["/run/worker.pgpass"] = (directory / "inputs/worker.pgpass", False)
            mounts["/run/policy.json"] = (directory / "inputs/policy.json", False)
        if role == NEW_API:
            mounts["/run/dev9001"] = (directory / CLOSED, True)
            mounts["/run/dev9001-control"] = (directory / "control", True)
            for name in API_INPUTS:
                mounts["/run/dev9001/" + name] = (directory / "inputs" / name, False)
            require("/app/model" in inventory["api_mounts"], "Missing model directory")
            for dest, item in inventory["api_mounts"].items():
                require(dest in scope.READ_ONLY[scope.API] - {"/app/.runtime/gpu-resource"}
                        or dest in scope.WRITABLE[scope.API], "Unknown application mount")
                mounts[dest] = (Path(item), dest in scope.WRITABLE[scope.API])
    binds = [m for m in row["mounts"] if not (m["Type"] == "tmpfs" and m["Destination"] == "/tmp")]
    require(len(binds) == len(mounts) and {m["Destination"] for m in binds} == set(mounts), "Mount set changed")
    for m in binds:
        path, rw = mounts[m["Destination"]]
        require(m["Type"] == "bind" and m["Source"] == str(path) and path.resolve(strict=True) == path
                and m["RW"] is rw and m["Propagation"] == "rprivate", "Unexpected bind")
    return row["status"]


def inspect_legacy(root, baseline):
    fmt = scope.INSPECT.replace("{{json .State.Health.Status}}",
                                '{{with index .State "Health"}}{{json .Status}}{{else}}null{{end}}')
    rows = [json.loads(line) for line in docker(
        "container", "inspect", "--format", fmt,
        *(f"{scope.PROJECT}-{name}-1" for name in scope.PORTS)).splitlines()]
    require([x["service"] for x in rows] == list(scope.PORTS), "Legacy service set changed")
    overlay = Path(rows[0]["directory"])
    require(scope.overlay_version(root, overlay) == baseline["workbench_revision"], "Legacy workbench changed")
    require(scope.cpu_runtime(root, overlay, rows) == baseline["runtime_sha256"], "Legacy runtime changed")
    for row in rows:
        role = row["service"]
        expected = (baseline["dependencies"] if role == scope.DB else baseline["targets"])[role]
        require(row["id"] == expected["id"] and row["image"] == expected["image"]
                and row["config"] == expected["config"] and row["project"] == scope.PROJECT
                and row["mode"] == scope.NETWORK and row["networks"] == 1 and row["privileged"] is False
                and row["restarts"] == expected["restarts"]
                and scope.check_mounts(role, row["mounts"], root, overlay) == expected["mounts_sha256"],
                "Legacy identity changed")
        if row["status"] == "running":
            require(row["ports"] == expected["ports"] and row["network"] == baseline["network_id"],
                    "Legacy network changed")
        if role == scope.DB:
            require(row["status"] == "running" and row["health"] == "healthy"
                    and row["started"] == expected["started"], "Database changed")
    return {row["service"]: row for row in rows}


def check_live_source(root, baseline):
    source = scope.live_source(root, baseline["mode"], baseline["workbench_revision"])
    expected = {key: baseline[key] for key in ("revision", "tree", "legacy_navigation_sha256")
                if key in baseline}
    require(source == expected, "Legacy source changed")


def request(path, host, *, uds, forward=True, peer_pid=None, http_dev=False):
    conn = http.client.HTTPConnection(host, timeout=5)
    try:
        conn.sock = socket.socket(socket.AF_UNIX)
        conn.sock.settimeout(5)
        conn.sock.connect(str(uds))
        if peer_pid is not None:
            credentials = conn.sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            pid, uid, _ = struct.unpack("3i", credentials)
            require(pid == peer_pid and uid == os.getuid(), "Wrong UDS process")
        headers = {"Host": host}
        if forward:
            headers.update({"X-Forwarded-Proto": "http" if http_dev else "https",
                            "X-Forwarded-Host": host, "X-Forwarded-Port": "9001"})
        conn.request("GET", path, headers=headers)
        response = conn.getresponse()
        require(response.status == 200, "Local probe failed")
        return json.loads(response.read(65537), object_pairs_hook=r.unique)
    finally:
        conn.close()


def http_probe(root, release, role):
    # Check only the closed / rollback edge through the loopback interface.
    r.origins(release["parent"], release["agent"], http_dev=True)
    for path, status in (("/index.html", 200), ("/health", 200), (r.edge.TICKET, 404),
                         ("/internal/deployment/status", 404), ("/assistant/", 404)):
        conn = http.client.HTTPConnection("127.0.0.1", 9001, timeout=8)
        try:
            conn.request("POST" if path == r.edge.TICKET else "GET", path,
                         headers={"Host": r.edge.LEGACY_HOST, "Connection": "close"})
            with conn.getresponse() as res:
                require(res.status == status and res.getheader("Location") is None
                        and res.getheader("Set-Cookie") is None, "Unexpected HTTP edge result")
                if path == "/index.html":
                    require(res.read(1048577) == (root / "web" / role / "index.html").read_bytes(),
                            "Unexpected HTTP portal")
                if path == "/health":
                    require(json.loads(res.read(65536)) == {"status": "ok"}, "Unexpected HTTP backend")
        finally:
            conn.close()


def tls_probe(root, release, role):
    def fetch(origin, path, status, method="GET"):
        hostname = urlsplit(origin).hostname
        result = command("/usr/bin/curl", "-q", "--silent", "--show-error", "--max-time", "8",
                         "--noproxy", "*", "--proto", "=https", "--cacert", str(root / "ca.pem"),
                         "--resolve", hostname + ":9001:127.0.0.1", "--max-filesize", "1048576",
                         "--request", method, "--write-out", "\n%{http_code}", origin + path)
        body, code = result.rsplit("\n", 1)
        require(code == str(status), "Unexpected TLS result")
        return body

    parent = release["parent"]
    # Never resolve the old public IP or follow a Location from this probe.
    legacy = http.client.HTTPConnection("127.0.0.1", 9001, timeout=8)
    try:
        legacy.request("GET", "/", headers={"Host": r.edge.LEGACY_HOST, "Connection": "close"})
        with legacy.getresponse() as response:
            require(response.status == 302 and response.getheader("Location") == parent + "/#"
                    and response.getheader("Cache-Control") == "no-store"
                    and response.getheader("Referrer-Policy") == "no-referrer"
                    and response.getheader("Set-Cookie") is None, "Unsafe legacy bookmark redirect")
    finally:
        legacy.close()
    require(fetch(parent, "/index.html", 200) == (root / "web" / role / "index.html").read_text()
            and json.loads(fetch(parent, "/health", 200)) == {"status": "ok"}, "Wrong portal or backend")
    fetch(parent, r.edge.TICKET, 404, "POST")
    fetch(parent, "/internal/deployment/status", 404)
    fetch(release["agent"], "/", 404)


class Host:
    def __init__(self, directory, inventory, package):
        import rollback_bridge
        self.root, self.inventory, self.package = directory, inventory, package
        self.release = package["release"]
        self.base = inventory["scope"]
        self.dev = Path(inventory["dev_root"])
        self.ids = {**inventory["candidates"], **package["old"]["targets"]}
        self.http_dev = r.http_mode(self.release)
        self.host = urlsplit(self.release["parent"]).netloc
        self.backend = self.base["targets"][scope.API]
        self.bridge = rollback_bridge.contract(
            self.release["parent"], self.release["agent"], self.backend["id"], self.backend["image"],
            self.base["revision"], directory / BACK / "platform.sock", http_dev=self.http_dev)
        self.unit = "nexpoly-dev9001-rollback-" + scope.digest(self.bridge)[:20] + ".service"

    def preflight(self, first):
        r.disk._require_operator()
        check_live_source(self.dev, self.base)
        for name in ("", BACK, CLOSED, "control", "inputs") + (() if self.http_dev else ("tls",)):
            private_dir(self.root / name)
        release = self.release
        require(r.web.source_revision() == release["revision"]
                and r.web.git("rev-parse", "HEAD^{tree}").decode().strip() == release["tree"]
                and not r.web.git("status", "--porcelain", "--untracked-files=normal"), "Changed release")
        plan, policy = (self.root / "inputs" / name for name in ("plan.json", "policy.json"))
        keys = [r.runtime._private(self.root / "inputs" / name, 257).removesuffix(b"\n") for name in API_INPUTS[2:]]
        require(len(set(keys)) == 3 and all(re.fullmatch(rb"[a-zA-Z0-9_-]{32,256}", k) for k in keys),
                "Invalid API keys")
        for name in ("inputs/worker.pgpass",) + (() if self.http_dev else ("tls/fullchain.pem", "tls/key.pem")):
            require(r.runtime._private(self.root / name, 65536), "Missing input")
        require(len(os.fsencode(self.root / "control/status.sock")) <= 107, "Control socket path too long")
        if first:
            import rollback_bridge
            require(rollback_bridge.generation(self.bridge)[0] == self.backend["started"],
                    "Rollback target not available")
            require(not os.path.lexists(self.bridge["socket"]), "Unclaimed bridge")
            require(self.package == r.assemble(release, self.dev, self.root / "web", plan, policy),
                    "Release does not match staged package")
        else:
            r.origins(release["parent"], release["agent"], http_dev=self.http_dev)
            r.read(plan, release["plan_sha256"])
            r.read(policy, release["policy_file_sha256"])
            r.image_ids(release["images"], release["revision"], release["tree"])
            r.web.verify(self.root / "web", release["parent"], release["agent"], release["web_sha256"],
                         http_dev=self.http_dev)
        if not self.http_dev:
            r.read(self.root / "ca.pem", self.inventory["ca_sha256"])
        for name in (CLOSED, BACK):
            conf = r.runtime._private(self.root / (name + ".conf"), 65536)
            require(conf.decode() == r.edge.render(release["parent"], release["agent"], name, http_dev=self.http_dev),
                    "Changed Nginx config")
        # The database login is deliberately separate from all application containers.
        with self.connection() as conn:
            control.get_drain_state(conn)
            self.worker_lease(conn)

    def containers(self):
        require(protected() == self.inventory["protected"], "Protected inventory changed")
        old = inspect_legacy(self.dev, self.base)
        sources = {m["Destination"]: m["Source"] for m in old[scope.API]["mounts"]}
        require(all(sources.get(k) == v for k, v in self.inventory["api_mounts"].items()),
                "API bind outside old site")
        result = {role: old[role] for role in scope.TARGETS}
        for role, cid in self.inventory["candidates"].items():
            row = inspect_candidate(role, cid, flags(role, self.package, self.inventory))
            check_candidate(row, role, self.inventory, self.package, self.root)
            result[role] = row
        return result

    def change(self, role, start):
        require(role in self.ids and role != scope.DB and (not start or role != scope.FRONTEND),
                "Out of scope")
        cid = r.digest(self.ids[role])
        args = ("start", cid) if start else ("stop", "--time", "-1", cid)
        require(docker(*args, timeout=180) == cid, "Unexpected Docker result")
        if start:
            for _ in range(60):
                ready = docker("container", "inspect", "--format",
                               '{{.State.Status}} {{with index .State "Health"}}{{.Status}}{{else}}none{{end}}', cid)
                if ready == "running healthy" or (role in (CLOSED, BACK) and ready == "running none"):
                    return
                require(ready == "running starting", "Failed health check")
                time.sleep(2)
            raise TimeoutError("Container not healthy")

    def database_address(self):
        return docker("container", "inspect", "--format",
                      '{{(index .NetworkSettings.Networks "nexpoly_dev_default").IPAddress}}',
                      r.digest(self.base["dependencies"][scope.DB]["id"]))

    def rollback_accounts(self):
        pin = self.release["plan_sha256"]
        owners, control_user = r.runtime.read_roster(r.read(self.root / "inputs/plan.json", pin), pin)
        data = json.dumps([self.database_address(), self.inventory["database_oid"], sorted(owners) + [control_user]])
        result = docker("exec", "-i", r.digest(self.ids[scope.API]), "python", "-IB", "-c", OLD_ACCOUNTS,
                        stdin=data)
        require(result == "frozen", "Rollback account closure unconfirmed")

    @contextmanager
    def connection(self):
        login = r.document(self.root / "control.json", self.inventory["control_sha256"])
        r.fields(login, {"user", "password"})
        require(all(isinstance(v, str) and v for v in login.values()) and
                not any(key.startswith("PG") for key in os.environ), "Unexpected PostgreSQL environment")
        ip = self.database_address()
        with psycopg.connect(host="127.0.0.1", hostaddr="127.0.0.1", port=15532, dbname="nexpoly_dev",
                             connect_timeout=4, row_factory=dict_row, **login) as conn:
            conn.execute("SET LOCAL search_path=pg_catalog,pg_temp")
            conn.execute("SET LOCAL lock_timeout='3s'")
            conn.execute("SET LOCAL statement_timeout='10s'")
            row = conn.execute("""SELECT d.oid AS db, host(inet_server_addr()) AS address
                FROM pg_database d,pg_roles u WHERE d.datname=current_database()
                AND d.datname='nexpoly_dev' AND inet_server_port()=5432
                AND u.rolname=current_user AND current_user=session_user
                AND NOT (u.rolsuper OR u.rolbypassrls OR u.rolcreatedb OR u.rolcreaterole)
                AND has_table_privilege('governance.deployment_control','SELECT')
                AND NOT EXISTS (SELECT FROM unnest(ARRAY['drain_enabled','activated_at','updated_at',
                    'activated_by','reason','release_sha']) AS fields(field) WHERE NOT
                    has_column_privilege('governance.deployment_control',field,'UPDATE'))
                """).fetchone()
            require(row == {"db": self.inventory["database_oid"], "address": ip} and ip,
                    "Unexpected development database")
            yield conn

    def fence(self, expected, *, action=None, actor=None, closed=False, checkpoint=None):
        with self.connection() as conn:
            now = control.get_drain_state(conn, lock=action is not None)
            if expected is None:
                require(not now.enabled, "An earlier drain exists")
            else:
                require(now.enabled and now.activated_by == expected["activated_by"]
                        and now.release_sha == expected["release_sha"]
                        and now.activated_at.isoformat() == expected["activated_at"]
                        and now.updated_at.isoformat() == expected["updated_at"], "Drain changed")
            if closed:
                row = conn.execute("""SELECT
                  (SELECT count(*)=1 AND bool_and(environment='dev-9001' AND enabled IS FALSE)
                   FROM ONLY openscience_m2.environments)
                  AND (SELECT count(*)=21 AND count(*) FILTER (WHERE is_control)=1
                       AND bool_and(environment='dev-9001' AND enabled IS FALSE)
                       FROM ONLY openscience_m2.workspace_bindings) AS ok""").fetchone()
                require(row["ok"] is True, "Isolation is not closed")
            if action == "drain":
                require(expected is None, "Already draining")
                target = control.enable_drain(conn, activated_by=actor, reason="dev-9001 maintenance",
                                              release_sha=self.release["revision"])
            elif action == "resume":
                target = control.disable_drain(conn, expected_activated_by=expected["activated_by"],
                                               expected_release_sha=expected["release_sha"])
            if action is not None:
                # If persistence fails the transaction rolls back. After a crash
                # only these exact before/after rows can be reconciled.
                checkpoint(_state_payload(now), _state_payload(target))

    def current_drain(self):
        with self.connection() as conn:
            return _state_payload(control.get_drain_state(conn))

    def status(self, role):
        require(role in (scope.API, NEW_API), "Unknown API")
        if role == scope.API:
            return json.loads(docker("exec", self.ids[role], "python", "-IB", "-c", OLD_STATUS),
                              object_pairs_hook=r.unique)
        return request("/internal/deployment/status", "maintenance", uds=self.root / "control/status.sock",
                       forward=False)

    @staticmethod
    def worker_lease(conn):
        return conn.execute("""SELECT count(*) AS held FROM pg_locks WHERE locktype='advisory'
            AND database=(SELECT oid FROM pg_database WHERE datname=current_database())
            AND granted AND mode='ExclusiveLock' AND objsubid=1 AND classid=%s AND objid=%s""",
            (WORKER_LOCK >> 32, WORKER_LOCK & 0xffffffff)).fetchone()["held"]

    def worker_stopped(self):
        with self.connection() as conn:
            require(self.worker_lease(conn) == 0, "Worker still owns the lease")
        require(not self.lock_holders(), "Worker or child still holds storage")

    def lock_holders(self):
        path = self.dev / ".runtime/state/monomer-polymerization-batch/.worker-execution.lock"
        info = path.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "Invalid worker lock")
        key = f"{os.major(info.st_dev):02x}:{os.minor(info.st_dev):02x}:{info.st_ino}"
        return {int(fields[4]) for line in Path("/proc/locks").read_text().splitlines()
                if len(fields := line.split()) >= 6 and fields[1:4] == ["FLOCK", "ADVISORY", "WRITE"]
                and fields[5] == key}

    def worker_ready(self, role, *, resumed=False):
        # Even disabled workers and workers without a lease can pass --healthcheck while drained.
        for _ in range(20):
            with self.connection() as conn:
                ready = self.worker_lease(conn) == 1
                if resumed:
                    heartbeat = conn.execute("""
                        SELECT available AND heartbeat_at > (SELECT updated_at FROM governance.deployment_control
                            WHERE control_key=%s) AND heartbeat_at > now()-interval '15s' AS fresh
                        FROM polymerization_batch.worker_status WHERE singleton""",
                        (control.CONTROL_KEY,)).fetchone()
                    ready = ready and heartbeat and heartbeat["fresh"]
            if ready:
                holders = self.lock_holders()
                processes = docker("top", self.ids[role], "-eo", "pid").splitlines()[1:]
                if len(holders) == 1 and holders <= {int(pid) for pid in processes}:
                    docker("exec", self.ids[role], "python", "-m", "app.monomer_polymerization_batch_worker",
                           "--healthcheck")
                    return
            time.sleep(1)
        raise TimeoutError("Worker not ready")

    def bridge_up(self, start=False):
        path = Path(self.bridge["socket"])
        argv = [sys.executable, "-IB", str(BRIDGE), "--parent", self.release["parent"],
                "--agent", self.release["agent"], "--api-id", self.backend["id"], "--image-id",
                self.backend["image"], "--revision", self.base["revision"], "--socket", str(path)]
        if self.http_dev:
            argv.append("--http-dev")
        if start and not os.path.lexists(path):
            command("/usr/bin/systemd-run", "--user", "--collect", "--quiet", "--unit=" + self.unit,
                    "--service-type=exec", "--property=UMask=0077", "--property=NoNewPrivileges=yes",
                    "--property=Restart=no", "--", *argv)
            for _ in range(100):
                if path.is_socket():
                    break
                time.sleep(.1)
        info = path.lstat()
        pid = int(command("/usr/bin/systemctl", "--user", "show", "-p", "MainPID", "--value", self.unit))
        require(pid > 1 and Path(f"/proc/{pid}/cmdline").read_bytes() == os.fsencode("\0".join(argv) + "\0")
                and command("/usr/bin/systemctl", "--user", "is-active", self.unit) == "active"
                and stat.S_ISSOCK(info.st_mode) and info.st_uid == os.geteuid()
                and stat.S_IMODE(info.st_mode) == 0o600
                and request("/health", self.host, uds=path, peer_pid=pid, http_dev=self.http_dev) == {"status": "ok"}, "Unverified bridge")

    def smoke(self, role):
        if role == BACK:
            self.bridge_up()
        (http_probe if self.http_dev else tls_probe)(self.root, self.release, role)
        worker = scope.BATCH if role == BACK else NEW_WORKER
        self.worker_ready(worker)
