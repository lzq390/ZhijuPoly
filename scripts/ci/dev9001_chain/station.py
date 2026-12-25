"""Disposable integration station. Never adopt an existing deployment."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
OPS = ROOT / "ops/openscience-per-user-dev"
sys.path[:0] = [str(ROOT / "scripts"), str(OPS)]
import dev9001_registry as dev
import dev9001_assistant
import openscience_per_user_dev as manager

IMAGE = dev9001_assistant.IMAGE
ROLES = "abcdefghijklmnopqrstu"
PY = sys.executable
MANAGER = ROOT / "scripts/openscience_per_user_dev.py"
SERVICE = ROOT / "scripts/openscience_per_user_service.py"
MEDIA = OPS / "candidate_direct_volumes.py"
RECEIVER = OPS / "oncall_receiver.py"


def run(*args, timeout=120, env=None):
    result = subprocess.run([str(x) for x in args], capture_output=True, text=True, timeout=timeout, env=env)
    if result.returncode:
        message = re.sub(r"[a-fA-F0-9-]{20,}", "[id]", result.stderr[-600:])
        raise RuntimeError(f"{Path(args[0]).name} exited {result.returncode}: {message}")
    return result.stdout.strip()


def wait_until(check, seconds=45, process=None):
    deadline = time.monotonic() + seconds
    while not check():
        if process and process.poll() is not None:
            raise RuntimeError(f"Helper exited with status {process.returncode}")
        if time.monotonic() > deadline:
            raise TimeoutError("Timed out waiting for a private test service")
        time.sleep(.1)


def stop_process(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            raise


def safe_remove(directory):
    # Never recurse into any mount, even if a failed run left a published volume.
    if any(line.split()[4].startswith(str(directory) + "/") or line.split()[4] == str(directory)
           for line in Path("/proc/self/mountinfo").read_text().splitlines()):
        raise RuntimeError(f"Mount still present. Retained test directory {directory}")
    for label in ("initial", "restored"):
        for role in ROLES:
            mountpoint = directory / label / "published" / ("vol-" + role)
            if mountpoint.exists():
                # The now empty underlying root-owned 0700 directory cannot be listed.
                mountpoint.rmdir()
    shutil.rmtree(directory)


@contextmanager
def sandbox(parent):
    if not __debug__ or os.getuid() == 0 or Path.cwd().resolve() != ROOT:
        raise ValueError("Run as a non-root test operator at the repository root")
    os.umask(0o077)
    os.environ.pop("DOCKER_CONTEXT", None)
    os.environ.pop("OPENSCIENCE_M3_OVERLAY", None)
    os.environ.pop("DEV9001_CHAIN_ASSISTANT", None)
    os.environ.pop("DEV9001_CHAIN_FREE_PROBE", None)
    os.environ.pop("NEXPOLY_DEV9001_ADMISSION_PROBE", None)
    os.environ.pop("NEXPOLY_DEV9001_ADMISSION_RECEIPT", None)
    os.environ.update(DOCKER_HOST="unix:///var/run/docker.sock", PYTHONDONTWRITEBYTECODE="1")
    manager.software_image(IMAGE)
    parent = Path(parent)
    if parent.resolve(strict=True) != parent or not parent.is_dir() or parent.stat().st_uid != os.getuid():
        raise ValueError("Expected a canonical operator-owned ext4 parent")
    if run("findmnt", "-T", parent, "-n", "-o", "FSTYPE,PROPAGATION").split() != ["ext4", "shared"]:
        raise ValueError("Require existing shared ext4 backing mount")
    uuid = run("findmnt", "-T", parent, "-n", "-o", "UUID")
    if Path("/tmp").stat().st_dev == parent.stat().st_dev:
        raise ValueError("Data and test registry must use different filesystems")
    base = Path(tempfile.mkdtemp(prefix="d9.", dir="/tmp"))
    data = Path(tempfile.mkdtemp(prefix=".d9.", dir=parent))
    try:
        for part in ("pg", "edge", "log", "snapshots"):
            (base/part).mkdir(mode=0o700)
        yield base, data, uuid
    finally:
        try:
            if (base / "shutdown-pending").exists():
                raise RuntimeError("Unconfirmed supervisor or station shutdown")
            for plan in (base/"edge/registry.json", base/"prior-plan"):
                if plan.is_file():
                    deployment = dev.read(plan)["deployment"]
                    selector = "label=" + manager.PREFIX + "deployment=" + deployment
                    if run("docker","ps","-aq","--filter",selector):
                        raise RuntimeError("Residual test residents")
            for cfg in data.glob("*/admin/config.json"):
                name = dev.read(cfg)["name"]
                for suffix in ("","-watch"):
                    if run("docker","ps","-aq","--filter",f"name=^/{name}{suffix}$"):
                        raise RuntimeError("Residual volume holder")
            for relative in ("pg","provider","edge","edge/assistant/gateway"):
                if run("docker","ps","-aq","--filter","volume="+str(base/relative)):
                    raise RuntimeError("A temporary service still has a bind mount")
            safe_remove(data)
            safe_remove(base)
        except Exception:
            print(f"Retaining pending cleanup at {base} and {data}", file=sys.stderr)
            raise


class Station:
    def __init__(self, base, data, profile, name, *, twenty=False, assistant=False):
        self.base, self.profile = base, profile
        self.path = base / "edge/workspaces"
        self.storage = data / name
        self.manifest = self.storage / "manifest.json"
        self.log = base / "log" / (name + ".log")
        self.name = name
        self.services = ExitStack()
        self.probes = ExitStack()
        self.supervisor = None
        self.guards = False
        self.bound = False
        self.assistant = assistant
        self.manager_env = dict(os.environ)
        self.manager_env.pop("DEV9001_CHAIN_ASSISTANT", None)
        if assistant:
            self.manager_env["DEV9001_CHAIN_ASSISTANT"] = "1"
            if twenty:
                # The isolated supervisor does not inherit the PG container's
                # environment. Enable its anonymous ensure timings explicitly.
                self.manager_env["DEV9001_DISPOSABLE_CI"] = "1"
        self.owners = dev.enrollment(profile, dev.read(base/"pg/members"))
        self.active = ROLES[:20] if twenty else "ab"
        if (set(self.owners) != set(ROLES if twenty else "ab") or
                profile["max_active"] != len(self.active) or
                name not in (("initial",) if twenty else ("initial", "restored"))):
            raise ValueError("Unexpected test enrollment or phase")
        for owner in self.owners.values():
            try:
                pwd.getpwuid(owner["uid"])
            except KeyError:
                continue
            raise ValueError("UID already present on this host")

    def command(self, verb, *args):
        return json.loads(run(PY, MANAGER, "--state-dir", self.path, verb, *args, env=self.manager_env))

    def owner_command(self, role, verb):
        return self.command(verb, "--environment", dev.ENV, "--user-id", self.owners[role]["user_id"])

    def volume(self, action):
        args = ["--registry", self.path] if action == "prepare" else []
        run(PY, MEDIA, action, "--root", self.storage, *args, timeout=420)

    def process(self, *args, env=None, supervisor=False):
        stream = self.services.enter_context(self.log.open("ab"))
        proc = subprocess.Popen(list(map(str,args)), stdout=stream, stderr=stream, env=env)
        if supervisor:
            self.supervisor = proc
        else:
            self.services.callback(stop_process, proc)
        return proc

    def start(self):
        if self.path.exists() or self.storage.exists():
            raise ValueError("Refusing to take over existing data")
        plan = self.base / "edge/registry.json"
        dev.create_exclusive(plan, self.profile)
        extra = ("--memory-profile","interactive") if len(self.active)==20 else ()
        state = self.command("init","--image",IMAGE,"--dev9001-plan",plan,
                             "--candidate-members",self.base/"pg/members","--max-active",str(len(self.active)), *extra)
        assert state["registered"] == len(self.owners) and state["format"] == 6
        self.volume("prepare")
        try:
            self.volume("start")
        except BaseException:
            # The holder can have committed its private manifest immediately
            # before its launcher was interrupted. Only that claim permits stop.
            if self.manifest.is_file() and not self.manifest.is_symlink():
                self.guards = dev.read(self.manifest)["deployment"] == self.profile["deployment"]
            raise
        self.guards = True
        info = self.command("register-quota-direct","--manifest",self.manifest)
        self.bound = True
        assert info["registered"] == len(self.owners) and info["storage_backend"] == manager.DIRECT_BACKEND
        checked = manager.Registry(self.path)
        checked.check_format()
        assert checked.data["dev9001"] == self.profile
        for role in self.owners:
            assert self.endpoint(role)["filesystem_uuid"] == self.profile["owners"][role]["filesystem_uuid"]
        if self.assistant:
            with manager.locked_registry(self.path, False) as registry:
                registry.check_format()
                dev9001_assistant.prepare(registry)
            print("PASS fixed assistant image, private workspace peers and local model overlay")
        control = self.path / "host-watermark/oncall.sock"
        run(PY, RECEIVER, "--dev9001-registry", self.path, "init")
        inbox = self.process(PY, HERE/"station.py", "inbox", self.path)
        wait_until(control.is_socket, process=inbox)
        supervisor_env = self.manager_env.copy()
        if len(self.active) == 20 and supervisor_env.get("DEV9001_CHAIN_HTTP") == "1":
            supervisor_env.update(DEV9001_DISPOSABLE_CI="1", NEXPOLY_DEV9001_ADMISSION_PROBE="1")
            print("PASS selected supervisor-managed HTTP admission probe")
        elif self.assistant and len(self.active) == 20:
            probe = manager.pilot_module("dev9001_free_probe")
            supervisor_env[probe.ENV] = self.probes.enter_context(probe.running(manager, self.profile["deployment"]))
        supervisor = self.process(PY, SERVICE, "--state-dir", self.path, "--sweep-seconds","60",
                                  env=supervisor_env, supervisor=True)
        wait_until((self.path/"supervisor.sock").is_socket, process=supervisor)
        result = self.command("set-disk-watermark","--filesystem-uuid",self.profile["backing_uuid"],
                              "--low-mib",self.profile["low_mib"],"--recover-mib",self.profile["recover_mib"],
                              "--alert-socket",control)
        if result["state"] != "normal" or result["write_allowed"] is not True:
            raise RuntimeError("Disk monitor failed to confirm initial normal write admission")
        print(f"PASS {self.name} {len(self.owners)} direct ext4 mounts, real guard, watchdog, inbox, supervisor and water monitor")

    def endpoint(self, role):
        row = manager.Registry(self.path).data["direct_storage"][dev.ENV+"/"+self.owners[role]["user_id"]]
        assert Path(row["source"]) == self.storage / "published" / ("vol-"+role) / "workspace"
        return row

    def verify(self):
        if len(self.active) == 20 and self.manager_env.get("DEV9001_CHAIN_HTTP") == "1":
            assert not run("docker", "ps", "-aq", "--filter", "label="+manager.PREFIX+"free-probe",
                           "--filter", "label="+manager.PREFIX+"deployment="+self.profile["deployment"])
            print("PASS no admission probe left after the login wave")
        rows = self.command("list")["workspaces"]
        assert len(rows) == len(self.owners)
        assert {r["user_id"] for r in rows} == {o["user_id"] for o in self.owners.values()}
        live = []
        for v in rows:
            role = next(k for k,owner in self.owners.items() if owner["user_id"] == v["user_id"])
            owner = self.profile["owners"][role]
            assert v["environment"]==dev.ENV and v["deployment"]==self.profile["deployment"]
            assert v["workspace"]==owner["workspace"] and v["uid"]==v["gid"]==owner["uid"]
            assert v["storage_backend"]==manager.DIRECT_BACKEND
            assert v["quota"]["filesystem_uuid"]==owner["filesystem_uuid"]
            if role in self.active:
                assert v["state"]=="running" and v["generation"]>0 and v["container_id"]
                live.append(v)
            else:
                assert v["state"]=="recycled" and v["generation"]==0
                assert not v["container_id"] and "token_sha256" not in v
        for key in ("uid", "container_id", "token_sha256", "workspace"):
            assert len({v[key] for v in live}) == len(self.active)
        if self.assistant:
            generations = self.base / "edge/assistant/generations"
            assert {p.name for p in generations.iterdir()} == {v["user_id"] for v in live}
        print("PASS supervisor verified", len(live), "distinct live owners, idle", len(rows)-len(live))
        return live

    def drain(self):
        if not self.bound:
            return
        def recycle(role):
            pending = "unknown"
            def gone():
                nonlocal pending
                result = self.owner_command(role, "recycle")
                reason = result.get("reason")
                if reason in ("busy", "active_session", "active_request", "pending_input", "activity_unknown"):
                    pending = reason
                return result["state"] == "recycled"
            try:
                wait_until(gone, seconds=120)
            except TimeoutError as error:
                raise TimeoutError(f"Workspace {role} did not drain ({pending})") from error
        with ThreadPoolExecutor(max_workers=4) as pool:
            for count, _ in enumerate(pool.map(recycle,self.owners),1):
                if count % 5 == 0:
                    print("Drain verified",count,"of",len(self.owners))
        registry = manager.Registry(self.path)
        assert not registry.resident_ids() and not any(r["leases"] for r in registry.data["workspaces"].values())
        if self.assistant:
            assert not any((self.base / "edge/assistant/generations").iterdir())

    def quiesce(self):
        # A router timeout does not cancel an accepted ensure. The supervisor
        # closes admission on TERM, then joins its handler and reaper threads.
        # Killing it could orphan a manager still creating a resident.
        if self.supervisor is None:
            return
        if self.supervisor.poll() is None:
            self.supervisor.terminate()
        if self.supervisor.wait(timeout=210) != 0:
            raise RuntimeError("Supervisor shutdown could not be confirmed")
        self.supervisor = None

    def close(self):
        if not self.bound and not self.guards:
            self.services.close()
            return
        pending = self.base / "shutdown-pending"
        pending.touch(mode=0o600, exist_ok=False)
        try:
            self.quiesce()
            # An accepted ensure can still be sampling disk space until all
            # supervisor handlers have joined. Never retire the probe earlier.
            try:
                self.probes.close()
            finally:
                self.drain()
        finally:
            try:
                self.services.close()
            finally:
                # The volume command itself checks the pinned guards, claim and
                # consumer census. Never detach underneath a possible late start.
                if self.supervisor is None and self.guards:
                    self.volume("stop")
                    self.guards = False
                    self.bound = False
        assert not any(p.is_mount() for p in (self.storage/"published").glob("vol-*"))
        pending.unlink()
        print(f"PASS {self.name} residents released, guards stopped, mounts detached")


def inbox(root):
    """Deliver one private Unix listener using the service's socket activation contract."""
    import socket
    path = root / "host-watermark/oncall.sock"
    sock = socket.socket(socket.AF_UNIX)
    sock.bind(str(path))
    os.chmod(path,0o600)
    sock.listen(32)
    if sock.fileno() != 3:
        os.dup2(sock.fileno(),3)
    os.set_inheritable(3,True)
    os.environ.update(LISTEN_PID=str(os.getpid()), LISTEN_FDS="1")
    os.execv(PY,[PY,str(RECEIVER),"--dev9001-registry",str(root),"serve"])


if __name__ == "__main__" and sys.argv[1:2] == ["inbox"]:
    inbox(Path(sys.argv[2]))


def transfer(station, role, operation, *, archive=None):
    import quota_direct

    entry = station.endpoint(role)
    binding = manager.Registry(station.path).data["quota_storage"][dev.ENV+"/"+station.owners[role]["user_id"]]
    quota_direct.inspect_volume(entry, binding, manager.docker)
    checker = station.base/"client.py"
    if not checker.exists():
        manager.write_atomic(checker,quota_direct.CLIENT_CHECK.encode(),0o444)
    if checker.read_text()!=quota_direct.CLIENT_CHECK:
        raise ValueError("Private mount verifier changed")
    restore = operation == "restore"
    if restore:
        station.owner_command(role, "check-write")
        assert archive and archive.is_file() and archive.stat().st_size < 128*1024**2
    uid = str(binding["uid"])
    # The helper has no engine, control, authentication, network or second owner's bind.
    command = [
        "docker","run","--rm","-i","--pull=never","--network","none","--read-only","--log-driver=none",
        "--cap-drop=ALL","--security-opt=no-new-privileges","--pids-limit","12","--memory","256m","--cpus","1",
        "--user",uid+":"+uid,"--mount","type=bind,src="+entry["source"]+",dst=/data"+("" if restore else ",readonly"),
        "--mount",manager.Workspace.bind(checker,"/client.py"),
        manager.PYTHON,"python","-IBc",(HERE/"transfer.py").read_text(),operation,
        *quota_direct.client_args(entry,binding,"/data")]
    with ExitStack() as stack:
        source = stack.enter_context(archive.open("rb")) if restore else subprocess.DEVNULL
        output = stack.enter_context(archive.open("xb")) if operation=="backup" else subprocess.PIPE
        result = subprocess.run(command,stdin=source,stdout=output,stderr=subprocess.PIPE,timeout=100)
        if result.returncode:
            raise RuntimeError(f"Volume {operation} failed: " + result.stderr.decode(errors="replace")[-350:])
        if operation=="backup":
            output.flush()
            os.fsync(output.fileno())
            return None
        if operation=="checkpoint":
            return result.stdout.decode().strip()
        return json.loads(result.stdout)
