"""Two-owner recovery or twenty-owner concurrency rehearsal. Local test artifacts and a disposable PG16 only."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
import copy
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import time
from uuid import uuid4

from station import (HERE, PY, ROOT, Station, dev, manager, run, sandbox,
                     stop_process, transfer, wait_until)
from openscience_m2_dev import UI_IMAGE, install_login_preparation

PG_STEPS = ("revoke-a","enable-a","close-all","open-all")
DISPOSABLE_IMAGE = "sha256:eb4759788a2182f08257135e61a34f2cfc3c2914079f3465d64ee62350f4d081"
PORTAL_REV = "7dc6b4077b9a1e2d1d15d36866abde863f9ba79d"
PORTAL_SHA = "0ac8afd4e997723b4b827355adc9a296928afdfca22548222c1f6f061c87fd5e"


def digest(text):
    return sha256(text.encode()).hexdigest()


def signal_file(path):
    with path.open("xb") as out:
        out.write(b"1")


def ui_assets(base):
    dest = base/"ui"
    dest.mkdir()
    ident = run("docker", "create", "--pull=never", "--network", "none",
                "--entrypoint", "/bin/true", UI_IMAGE)
    try:
        run("docker","cp",ident+":/usr/share/nginx/html/.",dest)
    finally:
        run("docker","rm",ident)
    install_login_preparation(dest)


def verify_portal(web, expected=None, http_dev=False):
    if expected is not None:
        import build_dev9001_web as release
        from app.auth.dev9001_origins import HTTP_ORIGIN
        parent, agent = ((HTTP_ORIGIN, HTTP_ORIGIN) if http_dev else
                         ("https://app.dev.test:9001", "https://agent.dev.test:9001"))
        if not re.fullmatch("[a-f0-9]{64}", expected):
            raise ValueError("Expected reviewed web manifest hash")
        release.verify(web, parent, agent, expected, http_dev=http_dev)
        print("PASS verified current portal files", expected)
        return
    if http_dev:
        raise ValueError("Pass --web-sha256 for the reviewed HTTP bundle")
    info = web / "manifest.json"
    if sha256(info.read_bytes()).hexdigest() != PORTAL_SHA:
        raise ValueError("Expected the frozen closed/isolated/rollback portal release")
    manifest = json.loads(info.read_bytes())
    assert manifest["candidate"] == PORTAL_REV
    # Test-only changes do not require repacking identical frontend sources.
    run("git","diff","--exit-code",PORTAL_REV,"--","frontend","scripts/build_dev9001_web.py")
    for variant in ("closed","isolated","rollback"):
        assets = manifest["bundles"][variant]["files"]
        path = web / variant
        assert {str(p.relative_to(path)) for p in path.rglob("*") if p.is_file()} == set(assets)
        for name, expected in assets.items():
            file = path / name
            assert file.resolve() == file and sha256(file.read_bytes()).hexdigest()==expected
    print("PASS pinned portal files", PORTAL_SHA)


def _summary_line(line):
    # Nine can include timings for as many as nine waves of 20 owners.
    # Keep a hard cap and parse the complete JSON before exporting it.
    if line.startswith(("PASS Nine {", "PASS RF phases {", "PASS Assistant {")):
        limit = 192 * 1024 if line.startswith("PASS Nine {") else 32 * 1024
        if len(line) > limit:
            raise ValueError("Oversized rehearsal summary")
        json.loads(line[line.index("{"):])
        return line
    return line[:480]


def receipt_files(profile):
    if profile in ("business", "business-nine"):
        yield "business-receipts.json", 8192
    if profile in ("nine", "business-nine"):
        yield "nine-receipts.json", 262144


@contextmanager
def platform(base, backing, tg, twenty, pooled, stack_cpus, assistant=False, mode=None, *,
             catalog=False, parallel_metering=False, profile=None, smoke=False, joint=0, extra=False, continuous=False, auth_pool=8, stack_cores=""):
    pg = base/"pg"
    env = dict(os.environ, share=str(pg), DEV9001_BACKING_UUID=backing, DEV9001_CHAIN_TG=str(int(tg)),
               DEV9001_CHAIN_TWENTY=str(int(twenty)), DEV9001_CHAIN_POOLED=str(int(pooled)),
               DEV9001_CHAIN_MIXED=str(int(bool(mode))), DEV9001_CHAIN_SOAK=str(int(mode=="soak")),
               DEV9001_CHAIN_BUSINESS=str(int(profile in ("business", "business-nine"))),
               DEV9001_CHAIN_NINE=str(int(profile in ("nine", "business-nine"))),
               DEV9001_CHAIN_BUSINESS_NINE=str(int(profile=="business-nine")),
               DEV9001_CHAIN_AUTH_POOL=str(auth_pool), DEV9001_CHAIN_JOINT=str(joint), DEV9001_CHAIN_EXTRA=str(int(extra)),
               DEV9001_CHAIN_CONTINUOUS=str(int(continuous)), DEV9001_CHAIN_SMOKE=str(int(smoke)), DEV9001_CHAIN_CATALOG=str(int(catalog)),
               DEV9001_CHAIN_PARALLEL_METERING=str(int(parallel_metering)),
               DEV9001_CHAIN_STACK_CORES=stack_cores, DEV9001_CHAIN_CPUS=str(stack_cpus),
               DEV9001_CHAIN_ASSISTANT=str(int(assistant)))
    log = base / "log/pg.log"
    with log.open("wb") as out:
        proc = subprocess.Popen(["bash", HERE/"chain-pg.sh"], env=env, stdout=out, stderr=out)
        try:
            wait_until((pg/"ready").exists,seconds=180,process=proc)
            for name in ("key","fixture"):
                manager.write_atomic(base/"edge"/name, (pg/name).read_bytes(), 0o600)
            yield proc
        finally:
            signal_file(pg/"done")
            try:
                proc.wait(timeout=45)
            finally:
                stop_process(proc)
                cleanup_container(base, "pg")
                for line in log.read_text(errors="replace").splitlines():
                    if line.startswith(("CI authority failure", "signed, consumed:", "Tg ", "PASS ", "PG shutdown ", "M3 ", "M4 ", "Assistant ", "RF ")):
                        print(_summary_line(line))
    n = 20 * (3 + int(extra)) if joint else 20
    counts = (n,n) if twenty else ((2,2) if assistant else (6,5))
    lines = log.read_text(errors="replace").splitlines()
    if proc.returncode:
        raise RuntimeError(f"PG container exited with code {proc.returncode}")
    if (lines.count("PG shutdown runner=0 database=0 files=0") != 1 or
            (assistant and sum(line.startswith("PASS Assistant ") for line in lines)!=1) or
            lines.count(f"signed, consumed: {counts}") != 1):
        raise RuntimeError("Missing PG shutdown or signed and consumed ticket audit")
    print("PASS PG container exited cleanly with reconciled ticket counts")


def resource_snapshot(base):
    """Read only the cgroup of this run's PG/API/RF container on cgroup v2."""
    ident = (base/"pg.cid").read_text().strip()
    assert re.fullmatch("[0-9a-f]{64}", ident)
    pid = int(run("docker","inspect","--format","{{.State.Pid}}",ident))
    owner = Path("/proc",str(pid),"cgroup").read_text().strip()
    if not owner.startswith("0::/") or ident not in owner:
        print("PG/API cgroup sample unavailable")
        return
    root = Path("/sys/fs/cgroup") / owner[4:]
    metrics = {}
    for name in ("cpu.stat","memory.events"):
        for line in (root/name).read_text().splitlines():
            key, value = line.split()
            if key in ("usage_usec","nr_periods","nr_throttled","throttled_usec","oom_kill"):
                metrics[key] = int(value)
    if (root/"memory.peak").is_file():
        metrics["memory_peak_bytes"] = int((root/"memory.peak").read_text())
    print("PG/API/RF cgroup",json.dumps(metrics,sort_keys=True))
    assert metrics["oom_kill"] == 0


def cleanup_container(base, role):
    # A disconnected Docker client may exit before its --rm container.
    # Verify the full ID and this run's private bind before stopping it.
    source, target = {"pg": ("pg", "/exchange"), "browser": ("edge", "/run/dev9001")}[role]
    cid = base / (role + ".cid")
    if not cid.is_file():
        return
    ident = cid.read_text().strip()
    assert re.fullmatch("[0-9a-f]{64}", ident)
    if run("docker","ps","-aq","--no-trunc","--filter","id="+ident) != ident:
        return
    meta = json.loads(run("docker","inspect","--format","[{{json .Image}},{{json .Mounts}}]",ident))
    assert meta[0] == DISPOSABLE_IMAGE
    assert any(m["Destination"] == target and m["Source"] == str(base / source) for m in meta[1])
    run("docker","stop",ident)
    wait_until(lambda: not run("docker","ps","-aq","--filter","id="+ident))


def browser(base,web,cpus,tg,twenty,assistant=False,mode=None,*,profile=None,smoke=False,joint=0,extra=False,continuous=False,overload=False):
    http_dev = os.environ.get("DEV9001_CHAIN_HTTP") == "1"
    env = dict(PATH="/opt/node/bin:/usr/sbin:/usr/bin:/bin", HOME="/tmp", LANG="C.UTF-8",
               PLAYWRIGHT_BROWSERS_PATH="/opt/pw")
    if http_dev:
        env["DEV9001_CHAIN_HTTP"] = "1"
    if profile:
        env["DEV9001_CHAIN_PROFILE"] = "business" if profile == "business-nine" else profile
        env["DEV9001_CHAIN_BUSINESS_NINE"] = str(int(profile == "business-nine"))
        env["DEV9001_CHAIN_SMOKE"] = str(int(smoke))
        env["DEV9001_CHAIN_JOINT"] = str(joint)
        env["DEV9001_CHAIN_EXTRA"] = str(int(extra))
        env["DEV9001_CHAIN_CONTINUOUS"] = str(int(continuous))
        env["DEV9001_CHAIN_OVERLOAD"] = str(int(overload))
    args = ["nice","-n","12","taskset","-c",cpus,"bwrap","--die-with-parent","--unshare-net","--unshare-pid",
            "--unshare-ipc","--tmpfs","/tmp","--tmpfs","/run","--dev","/dev","--proc","/proc",
            "--dir","/var/log/nginx","--dir","/var/lib/nginx","--dir","/var/cache/fontconfig",
            "--bind",base/"edge","/run/dev9001","--ro-bind",base/"ui","/run/ui",
            "--ro-bind",web,"/tmp/bundles","--ro-bind",Path(shutil.which("node")).resolve().parents[1],"/opt/node",
            "--ro-bind",Path.home()/".cache/ms-playwright","/opt/pw"]
    if profile in ("nine", "business-nine"):
        args.extend(["--ro-bind", ROOT/"scripts/tests/fixtures/station-rf-reference.json",
                     "/run/dev9001/station-rf-reference.json"])
    for folder in ("bin","sbin","lib","lib64"):
        args.extend(["--symlink","usr/"+folder,"/"+folder])
    for path in ("/usr","/etc/ld.so.cache","/etc/fonts","/etc/alternatives","/etc/ssl/openssl.cnf",
                 "/etc/ssl/certs","/etc/nginx/mime.types","/etc/passwd","/etc/group","/etc/nsswitch.conf"):
        args.extend(["--ro-bind",path,path])
    for part in ("frontend/package.json","frontend/node_modules/playwright","frontend/node_modules/playwright-core",
                 "backend/app/auth/dev9001_origins.py","ops/openscience-per-user-dev","scripts/ci/dev9001_chain"):
        args.extend(["--ro-bind",ROOT/part,"/repo/"+part])
    if assistant:
        for module in ("openscience_chat_diagnostics","openscience_model_queue_status",
                       "openscience_model_workload","openscience_prediction_answer"):
            path = "scripts/ci/"+module+".mjs"
            args.extend(["--ro-bind", ROOT/path, "/repo/"+path])
        for part in ("openscience-m3-dev","openscience-m4-dev","openscience-mcp-dev"):
            args.extend(["--ro-bind", ROOT/"ops"/part, "/repo/ops/"+part])
    for name in ("authority.sock","platform.sock"):
        assert (base/"pg"/name).is_socket()
        (base/"edge"/name).touch(mode=0o600)
        args.extend(["--bind",base/"pg"/name,"/run/dev9001/"+name])
    args.extend(["--chdir","/repo","--","node","scripts/ci/dev9001_chain/browser.mjs"])
    if tg:
        args.append("--tg")
    if twenty:
        args.append("--twenty")
    if assistant:
        args.append("--assistant")
    if mode:
        args.append("--"+mode)
    if http_dev:
        return http_browser(base, args, env, cpus)
    return subprocess.Popen(args,env=env)


def http_browser(base, args, env, cpus):
    # The original IP exists only on the loopback device of a disconnected
    # test container. No host route, published port, DNS or browser override.
    # Reuse precisely the browser mounts selected above.
    command = ["docker", "--host", "unix:///var/run/docker.sock", "run", "--rm", "--pull=never",
               "--network=none", "--runtime=runc", "--read-only", "--log-driver=none",
               "--security-opt=no-new-privileges", "--cap-drop=ALL", "--cap-add=NET_ADMIN",
               "--cap-add=SETPCAP", "--cap-add=SETUID", "--cap-add=SETGID", "--cpuset-cpus", cpus,
               "--shm-size=2g", "--memory=24g", "--memory-swap=24g", "--pids-limit=4096",
               "--cidfile", str(base / "browser.cid"), "--entrypoint=/bin/bash", "--workdir=/repo"]
    for path in ("/tmp","/run","/var/cache/fontconfig","/var/log/nginx","/var/lib/nginx","/var/lib/postgresql/data"):
        command.extend(["--tmpfs", path + ":rw,nosuid,nodev,mode=1777,size=" + ("3g" if path=="/tmp" else "8m")])
    for i, flag in enumerate(args):
        if flag in ("--bind","--ro-bind"):
            src, dst = map(str, args[i+1:i+3])
            if "," in src or "," in dst:
                raise ValueError("Unexpected bind path")
            command.extend(["--mount", f"type=bind,src={src},dst={dst}" + (",readonly" if flag=="--ro-bind" else "")])
    for key, value in env.items():
        command.extend(["--env", key + "=" + value])
    command.extend([DISPOSABLE_IMAGE,
        "-ec", 'test "$(ls /sys/class/net)" = lo && ip addr add 114.214.255.154/32 dev lo || exit 1; '
        'exec setpriv --reuid="$1" --regid="$2" --clear-groups --bounding-set=-all '
        '--inh-caps=-all --ambient-caps=-all --no-new-privs nice -n 12 node scripts/ci/dev9001_chain/browser.mjs "${@:3}"',
        "http-browser", str(os.getuid()), str(os.getgid()), *args[args.index("scripts/ci/dev9001_chain/browser.mjs")+1:]])
    return subprocess.Popen(command)


def checkpoint(station):
    previous = {}
    for role in station.owners:
        baseline = transfer(station,role,"checkpoint")
        assert baseline == digest(role.upper()+"-v1")
        previous[role] = baseline
    print("PASS both first revisions independently read on registered mounted volumes")
    return previous


def save_latest(station, previous):
    # All web grants have been revoked and the router stopped. Reap processes
    # before the final archive so a successful later write cannot be missed.
    live = station.verify()
    station.drain()
    receipts = {}
    for role,row in station.owners.items():
        before = transfer(station,role,"inspect")
        assert before["visible"]["same.txt"] != previous[role]
        assert before["visible"] == {"same.txt":digest({"a":"A-enabled","b":"B-live"}[role]),
                                     "extra.txt":digest(role.upper()+"-extra")}
        archive = station.base/"snapshots"/(role+".tar")
        transfer(station,role,"backup",archive=archive)
        assert transfer(station,role,"inspect") == before
        file_hash = sha256(archive.read_bytes()).hexdigest()
        actual = next(v for v in live if v["user_id"]==row["user_id"])
        receipts[role] = dict(owner=row, archive=archive, checksum=file_hash, contents=before,
                              credential=actual["token_sha256"], deployment=actual["deployment"])
        print("PASS drained final archive",role,"files",before["files"],"latest two files included")
    return receipts


def restore(station, receipts):
    assert receipts["a"]["owner"] != receipts["b"]["owner"]
    for role, receipt in receipts.items():
        archive = receipt["archive"]
        assert receipt["owner"] == station.owners[role] and receipt["deployment"] != station.profile["deployment"]
        assert sha256(archive.read_bytes()).hexdigest()==receipt["checksum"]
        result = transfer(station,role,"restore",archive=archive)
        assert result == receipt["contents"] == transfer(station,role,"inspect")
        print("PASS fresh destination",role,"all file bytes, paths, modes, UID/GID verified before service access")


def exercise(base, data, backing, args):
    ui_assets(base)
    # Close the browser first, then revoke the cohort and reconcile PG while
    # original disks still exist. Finally recycle the remaining residents.
    with ExitStack() as stack, ExitStack() as workers, ExitStack() as clients:
        if args.assistant:
            from assistant import gateway, provider, private_bytes
            workers.enter_context(provider(base,args.gpu,args.weights,args.twenty, mixed=bool(args.mode),
                                           model_cores=args.model_cores))
        pg = workers.enter_context(platform(base,backing,args.tg,args.twenty,args.pooled,
                                            args.stack_cpus,args.assistant,args.mode,catalog=args.catalog,
                                            parallel_metering=args.parallel_metering, profile=args.profile, smoke=args.smoke,
                                            joint=args.joint_round, extra=args.joint_extra, auth_pool=args.auth_pool,
                                            continuous=args.joint_continuous,
                                            stack_cores=args.stack_cores))
        if args.assistant:
            workers.enter_context(gateway(base))
        profile = dev.read(base/"pg/registry.json")
        assert profile["backing_uuid"]==backing
        first = stack.enter_context(closing(Station(base,data,profile,"initial",twenty=args.twenty,assistant=args.assistant)))
        first.start()
        if args.http_dev:
            clients.callback(cleanup_container, base, "browser")
        node = browser(base,args.web,args.cpus,args.tg,args.twenty,args.assistant,args.mode,
                       profile=args.profile,smoke=args.smoke,joint=args.joint_round,
                       extra=args.joint_extra,continuous=args.joint_continuous,overload=args.overload)
        clients.callback(stop_process,node)
        edge = base/"edge"
        complete = set()
        steps = (("cohort-ready","revoke-a") if args.twenty or args.assistant else
                 ("checkpoint","revoke-a","enable-a","close-all","restore","open-all"))
        if args.mode == "mixed":
            steps = ("cohort-ready","controlled","four","eight","full","revoke-a","partial")
        elif args.mode == "soak":
            steps = ("cohort-ready","multi-ok","revoke-a")
        deadline = time.monotonic() + (3300 if args.assistant else 750)
        while node.poll() is None:
            if pg.poll() is not None:
                raise RuntimeError("Test authority stopped during browser exercise")
            if time.monotonic()>deadline:
                raise TimeoutError("Browser deadline")
            if args.mode and (base/"pg/rf-error").exists():
                raise RuntimeError("Shared RF gate failed its checks")
            for name in steps:
                request = edge/(name+".request")
                if name in complete or not request.exists() or not request.stat().st_size:
                    continue
                assert request.read_bytes()==b"1" and name == steps[len(complete)]
                if name in ("controlled","four","eight","full","partial"):
                    if name == "controlled":
                        signal_file(base/"pg/controlled")
                    else:
                        reply = base/"pg"/(name+".ok")
                        wait_until(reply.exists,seconds=24,process=pg)
                        assert reply.read_bytes()==b"1"
                elif name=="multi-ok":
                    assert args.mode=="soak"
                    resource_snapshot(base)
                elif name in PG_STEPS:
                    if name=="open-all":
                        assert "restore" in complete
                    signal_file(base/"pg"/request.name)
                    reply = base/"pg"/(name+".ok")
                    wait_until(reply.exists,seconds=25,process=pg)
                    assert reply.read_bytes()==b"1"
                elif name=="cohort-ready":
                    initial = first.verify()
                elif name=="checkpoint":
                    first.verify()
                    previous = checkpoint(first)
                else:
                    assert complete == {"checkpoint","revoke-a","enable-a","close-all"}
                    receipts = save_latest(first,previous)
                    first.close()
                    first.path.rename(base/"prior-registry")
                    (edge/"registry.json").rename(base/"prior-plan")
                    target = copy.deepcopy(profile)
                    target["deployment"] = uuid4().hex
                    for owner in target["owners"].values():
                        owner["filesystem_uuid"] = str(uuid4())
                    assert len({v["filesystem_uuid"] for plan in (profile,target)
                                for v in plan["owners"].values()})==4
                    second = stack.enter_context(closing(Station(base,data,target,"restored")))
                    second.start()
                    restore(second,receipts)
                complete.add(name)
                signal_file(edge/(name+".ok"))
            time.sleep(.05)
        if node.returncode or complete != set(steps):
            raise RuntimeError("Browser assertions incomplete")
        if args.assistant or args.twenty:
            def identity(rows):
                return {row["user_id"]:(row["token_sha256"],row["container_id"],row["generation"]) for row in rows}
            assert identity(first.verify())==identity(initial)
            resource_snapshot(base)
        if args.assistant:
            proof = edge/"assistant-receipts.json"
            data_bytes = private_bytes(proof, 65536 if args.mode else 16384)
            people = {None:"members", "mixed":"normal", "soak":"chats"}[args.mode]
            assert len(json.loads(data_bytes)[people])==len(first.active)
            files = {proof.name:data_bytes}
            for name, limit in receipt_files(args.profile):
                files[name] = private_bytes(edge/name, limit)
            for name,contents in files.items():
                with (base/"pg"/name).open("xb") as dst:
                    dst.write(contents)
                    dst.flush()
                    os.fsync(dst.fileno())
            print("PASS same workspace generations and credentials through all live assistant turns")
            return
        if args.tg:
            receipts_file = dev.read(edge/"tg-receipts.json")
            assert set(receipts_file) == {"receipts_sha256"}
            hashes = receipts_file["receipts_sha256"]
            assert len(hashes)==len(set(hashes))==len(first.active)
            assert all(re.fullmatch("[a-f0-9]{64}", h) for h in hashes)
            dev.create_exclusive(base/"pg/tg-receipts.json",receipts_file)
        if args.twenty:
            def latest(role):
                value = "A-v1" if role=="a" else role.upper()+"-live"
                assert transfer(first,role,"checkpoint")==digest(value)
            latest("a")
            with ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(latest,first.active[1:]))
            print("PASS direct readback of 20 independent same.txt revisions after revocation")
            return
        fresh = second.verify()
        assert {row["token_sha256"] for row in fresh}.isdisjoint(
            {item["credential"] for item in receipts.values()})
        for role, value in {"a":"A-recovered","b":"B-live"}.items():
            assert transfer(second,role,"checkpoint")==digest(value)
        print("PASS new deployments and credentials; direct final volume readback matches browser")


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--media-parent", type=Path, required=True)
    parser.add_argument("--http-dev", action="store_true")
    parser.add_argument("--web-sha256")
    parser.add_argument("--web", type=Path, required=True)
    parser.add_argument("--cpus", required=True)
    parser.add_argument("--tg",action="store_true")
    parser.add_argument("--twenty", action="store_true")
    parser.add_argument("--pooled", action="store_true", help="Use the platform runtime PG pools in a 20-owner run")
    parser.add_argument("--stack-cpus", type=int, choices=(6,8), default=6,
                        help="CPU quota for the disposable twenty-owner API, PG and RF combined")
    parser.add_argument("--worker-cores", help="One NUMA node. Eight distinct cores for the HTTP portal run, "
                        "plus four more for the local model in mixed mode")
    parser.add_argument("--assistant",action="store_true",help="Real offline assistant conversation and delegated Tg")
    parser.add_argument("--catalog",action="store_true",help="Compare batched schema checks during the mixed rehearsal")
    parser.add_argument("--parallel-metering",action="store_true",help="Add independent RF execution ledger writes")
    parser.add_argument("--gpu",help="One idle development GPU UUID, never a device index")
    parser.add_argument("--weights",type=Path,help="Canonical path to the pinned Qwen2.5-7B-Instruct directory")
    modes = parser.add_mutually_exclusive_group()
    for name in ("mixed", "soak"):
        modes.add_argument("--"+name, action="store_const", const=name, dest="mode")
    profiles = parser.add_mutually_exclusive_group()
    for name in ("business","nine"):
        profiles.add_argument("--"+name,action="store_const",const=name,dest="profile")
    profiles.add_argument("--business-nine", action="store_const", const="business-nine", dest="profile",
                          help="30-minute business schedule with dual Tg, in-session chat and nine-property waves")
    parser.add_argument("--smoke",action="store_true",help="One minute of business traffic and one RF burst")
    parser.add_argument("--joint-round", type=int, choices=(1,2,3), default=0,
                        help="Combine three portal waves with prewarm, real assistant entry and M4 traffic")
    parser.add_argument("--joint-continuous", action="store_true",
                        help="Diagnostic only: replace the supplemental wave with four serial requests per owner")
    parser.add_argument("--joint-extra", action="store_true", help="Also test an offset RF release at login")
    parser.add_argument("--overload", action="store_true", help="Measure 40/80 outstanding portal reads and recovery")
    parser.add_argument("--auth-pool", type=int, choices=(8,16), default=8,
                        help="Compare disposable database authorization pool sizes on the mixed stack")
    args = parser.parse_args()
    if args.http_dev and args.assistant:
        parser.error("--http-dev does not run model inference. Omit --assistant and GPU options.")
    args.stack_cores, args.model_cores = "", None
    if args.worker_cores is not None:
        portal_only = args.http_dev and args.twenty and args.pooled and args.stack_cpus == 8 and not args.assistant
        if not (args.mode or portal_only):
            parser.error("--worker-cores requires a mixed run or a pooled HTTP 20-owner portal run with 8 CPUs")
        from openscience_m2_dev import local_model_placement
        try:
            cores = local_model_placement(args.worker_cores)["cpus"].split(",")
        except ValueError as exc:
            parser.error(str(exc))
        if len(cores) != (8 if portal_only else 12):
            parser.error("Expected 8 stack cores and, for mixed runs, 4 additional model cores")
        args.stack_cores = ",".join(cores[:8])
        if args.mode:
            args.model_cores = ",".join(cores[8:])
        print("PASS selected CPU placement PG/API/RF", args.stack_cores, "model", args.model_cores)
    if args.auth_pool != 8 and not args.mode:
        parser.error("--auth-pool 16 requires --mixed or --soak")
    if args.joint_round and args.profile != "nine":
        parser.error("--joint-round requires --nine")
    if args.joint_extra and not args.joint_round:
        parser.error("--joint-extra requires --joint-round")
    if args.joint_continuous and not (args.joint_extra and args.joint_round in (2, 3)):
        parser.error("--joint-continuous needs --joint-extra and a nine-property joint round (2 or 3)")
    if args.overload and not args.smoke:
        parser.error("--overload requires --smoke --business")
    if args.profile and (args.mode != "soak" or not args.parallel_metering):
        parser.error("--business, --business-nine and --nine require --soak --catalog --parallel-metering")
    if args.smoke and args.profile != "business":
        parser.error("--smoke requires --business")
    if args.catalog and not args.mode:
        parser.error("--catalog requires --mixed or --soak")
    if args.parallel_metering and not args.catalog:
        parser.error("--parallel-metering requires --catalog")
    if args.mode and not (args.twenty and args.assistant and args.pooled and args.stack_cpus==8):
        parser.error("Shared RF requires --twenty --assistant --pooled --stack-cpus 8")
    if args.assistant:
        if not args.tg or not args.gpu or not args.weights or (args.twenty and not args.pooled):
            parser.error("--assistant needs --tg, --gpu UUID, --weights PATH and --pooled for twenty owners")
    elif args.gpu or args.weights:
        parser.error("--weights and --gpu require --assistant")
    if args.stack_cpus!=6 and not args.twenty:
        parser.error("CPU comparison requires --twenty")
    if args.pooled and not args.twenty:
        parser.error("--pooled requires --twenty")
    if args.twenty and not args.tg:
        parser.error("--twenty requires --tg")
    if not __debug__ or not os.environ.get("CI_VENV"):
        raise ValueError("Requires assertions and a disposable authority test venv")
    os.environ["DEV9001_CHAIN_HTTP"] = str(int(args.http_dev))
    verify_portal(args.web, args.web_sha256, args.http_dev)
    if args.http_dev:
        print("PASS HTTP dev 9001 original IP, private network")
    with sandbox(args.media_parent) as (base,data,uuid):
        if args.twenty:
            free = shutil.disk_usage(data).free // 1024**2
            manager.check_twenty_host_headroom(free)
            # 21 fresh 3 GiB images plus both physical space and quota reserves.
            required = 21*3072 + 20*manager.VOLUME_RESERVE_MIB + 36864
            if free < required:
                raise ValueError("Insufficient temporary media space for direct mounts")
            print("PASS preflight media MiB",free,"memory MiB",manager.host_available_mib(),
                  "PG/API/RF CPU quota",args.stack_cpus,"pooled",args.pooled)
        exercise(base,data,uuid,args)
    print("PASS removed the test mounts, containers, private files and temporary databases")


if __name__ == "__main__":
    def stop(*_):
        raise SystemExit(130)
    signal.signal(signal.SIGTERM,stop)
    main()
