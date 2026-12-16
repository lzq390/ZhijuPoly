"""Local twenty-owner station lifecycle. Never prepare disks or replace an NFS registry."""
import argparse
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import time

SCRIPT = Path(__file__).resolve()
HERE = SCRIPT.parent
ROOT = HERE.parent
DISK = ROOT / "disk"
MANIFEST = DISK / "manifest.json"
FORWARD = ROOT / "storage/direct-oncall-forward.json"
STATE = Path.home() / ".local/state/nexpoly-m6-twenty-local-20261209"
WS = STATE / "ws"
SITE = STATE / "site"
LIVE = SITE / "running.json"
REPO = (HERE / "repository").resolve()
UNITS = Path.home() / ".config/systemd/user"
APP = "nexpoly-capacity20-site-dec09.service"
STORE = "nexpoly-capacity20-storage-dec09.service"
ONCALL = "nexpoly-capacity20-oncall-dec09.service"
GUARD = "nexpoly-capacity20-direct-1215.service"
WARM = "nexpoly-capacity20-prewarm-dec09.service"
TIMER = WARM.removesuffix(".service") + ".timer"
DROP = "95-deepseek-direct-1215.conf"
LABEL = "# Managed by " + str(SCRIPT) + "\n"
RT = Path("/run/user") / str(os.getuid())
ALERT = RT / (STATE.name + "-oncall.sock")
PY = ["/usr/bin/python3", "-B"]
REG = [*PY, "scripts/openscience_per_user_dev.py", "--state-dir", WS]
VOLUMES = [*PY, "ops/openscience-per-user-dev/candidate_direct_volumes.py"]
PREPARE = [*PY, "scripts/openscience_prewarm_ten.py", "--state", SITE, "--active", "20", "--parallel", "2"]


def check(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def read(path):
    return json.loads(path.read_bytes())


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def run(*args, timeout=120):
    return subprocess.check_output(list(map(str, args)), cwd=REPO, text=True, timeout=timeout).strip()


def ctl(*args):
    return run("systemctl", "--user", *args, timeout=45)


def prop(unit, field):
    return ctl("show", "-p", field, "--value", unit)


def extra():
    path = ROOT / "extra-args.json"
    st = path.lstat()
    check(stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and st.st_mode & 0o077 == 0,
          "extra-args.json must be an owner-private regular file")
    args = read(path)
    check(isinstance(args, list) and len(args) % 2 == 0 and
          all(isinstance(x, str) and x and "\0" not in x for x in args), "Expected a string array of option/value pairs")
    if not args:
        return []
    pairs = dict(zip(args[::2], args[1::2]))
    check(len(pairs) * 2 == len(args) and "--m4-deepseek-config" in pairs and
          set(pairs) <= {"--m4-deepseek-config", "--m4-deepseek-capacity-dir", "--m4-deepseek-daily-budget"},
          "Unexpected DeepSeek options")
    config = Path(pairs["--m4-deepseek-config"])
    check(config.is_absolute() and config.is_file(), "Missing DeepSeek provider configuration")
    if "--m4-deepseek-capacity-dir" in pairs:
        check(Path(pairs["--m4-deepseek-capacity-dir"]) == ROOT / "capacity", "Unexpected capacity directory")
    if "--m4-deepseek-daily-budget" in pairs:
        check("--m4-deepseek-capacity-dir" in pairs and pairs["--m4-deepseek-daily-budget"] in
              {"131072", "262144", "524288"}, "Unexpected budget option")
    return args


def command():
    lines = [line[10:] for line in (UNITS / APP).read_text().splitlines() if line.startswith("ExecStart=")]
    check(len(lines) == 1, "Unexpected persistent site service")
    cmd = shlex.split(lines[0])
    check(cmd[:3] == [*PY, "scripts/openscience_m2_dev.py"] and
          all(key in cmd for key in ("--capacity-twenty", "--m3-adapters", "--m4")) and
          all(cmd[cmd.index(k) + 1] == str(v) for k, v in
              {"--environment": "deploy-m6", "--state-dir": SITE, "--registry": WS,
               "--candidate-members": STATE / "members.json", "--platform-dir": ROOT.parent / "platform"}.items()),
          "Unexpected station identity or launcher")
    return cmd + extra()


def disk_uuid():
    uuid, kind = run("findmnt", "-nr", "-o", "UUID,FSTYPE", "--target", DISK).split()
    check(kind == "ext4" and uuid == read(MANIFEST)["host_media"]["filesystem_uuid"] and
          uuid == run("findmnt", "-nro", "UUID", "--mountpoint", "/data"), "Wrong data disk")
    return uuid


def pins(*, cold=False):
    reg = read(WS / "registry.json")
    m = read(MANIFEST)
    expected = {m["holder_id"], m["watchdog_id"]}
    check(len(expected) == 2 and all(re.fullmatch("[0-9a-f]{64}", ident) for ident in expected),
          "Invalid guard identifiers")
    direct = reg.get("direct_storage", {})
    check(reg["format"] == 7 and reg["max_active"] == 20 and "nfs_endpoints" not in reg and
          len(direct) == 21 and set(direct) == set(reg["host_media"]) == set(reg["quota_storage"]) and
          set(reg["candidate_owners"]) == set(m["workspaces"]) == {v["role"] for v in direct.values()},
          "An already registered twenty-owner direct deployment is required")
    if cold:
        check(not LIVE.exists() and not any(row["leases"] for row in reg["workspaces"].values()),
              "Drain the site and all leases before changing guard ownership")
    for ep in direct.values():
        row = m["workspaces"][ep["role"]]
        file = DISK / "images" / (ep["role"] + ".ext4")
        check(not file.is_symlink() and file.is_file() and file.stat().st_ino == ep["inode"] and
              ep["file"] == str(file) and ep["source"] == str(DISK / "published" / ("vol-" + ep["role"]) / "workspace")
              and all(ep[k] == m[k] for k in ("deployment", "registry_sha256", "socket", "claim"))
              and all(ep[k] == row[k] for k in ("file", "inode", "source", "device", "workspace_inode",
                                                   "filesystem_uuid", "workspace", "uid", "user_id", "volume_label")),
              "A persistent volume or guard identity changed")
    return expected


def guard_start():
    disk_uuid()
    ids = pins(cold=True)
    # Wait for Docker on a normal machine boot. Never force-remove an orphan or a partial pair.
    for attempt in range(30):
        try:
            existing = set(run("docker", "ps", "-aq", "--no-trunc", timeout=5).split())
            break
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            if attempt == 29:
                raise
            time.sleep(2)
    if not ids & existing:
        print("Reattaching existing ext4 volumes", flush=True)
        run(*VOLUMES, "start", "--root", DISK)
    else:
        check(ids <= set(run("docker", "ps", "-q", "--no-trunc").split()), "Partial or inactive guard pair")
        print("Adopting existing direct guards", flush=True)
    result = json.loads(run(*REG, "register-quota-direct", "--manifest", MANIFEST, "--reattach"))
    check(result["registered"] == 21, "Incomplete reattachment")
    confirm()
    print("21 direct workspaces registered")


def confirm():
    ids = pins()
    check(all(set(ep["guard_containers"]) == ids for ep in read(WS / "registry.json")["direct_storage"].values()),
          "Guard IDs do not match the live registry")


def guard_stop():
    pins(cold=True)
    confirm()
    run(*VOLUMES, "stop", "--root", DISK)
    print("Direct guards released, all ext4 images retained")


def launch():
    confirm()
    cmd = command()
    if "--m4-deepseek-config" in cmd:
        for name in ("OPENSCIENCE_M4_LOCAL_CPUS", "OPENSCIENCE_M4_LOCAL_INSTRUCT_GPU", "OPENSCIENCE_M4_PUBLIC_PREFIX"):
            os.environ.pop(name, None)
    os.chdir(REPO)
    os.execv(cmd[0], cmd)


def await_portal():
    args = extra()
    if args:
        sys.path.insert(0, str(REPO / "scripts"))
        from openscience_m4_deepseek_egress import MODEL_ID
    else:
        MODEL_ID = "qwen2.5-7b"
    deadline = time.monotonic() + 400
    while time.monotonic() < deadline:
        if LIVE.is_file():
            row = read(LIVE)
            check(row.get("capacity_twenty") and row["m4"] and row["model_id"] == MODEL_ID
                  and row["registry"] == str(WS) and row["state_dir"] == str(SITE)
                  and (not args or ("local_model_queue" not in row and bool(row.get("model_route_sha256"))))
                  and ("--m4-deepseek-capacity-dir" not in args or row["deepseek_model_queue"]["owners"] == 20),
                  "Unexpected live site or model")
            try:
                run("curl", "--noproxy", "*", "--silent", "--fail", "--cacert", SITE / "tls.crt",
                    "--resolve", "app.capacity20-m6.test:19260:127.0.0.1", "--connect-timeout", "1", "--max-time", "3",
                    "-o", "/dev/null", "https://app.capacity20-m6.test:19260/api/v1/auth/session", timeout=5)
                return
            except (subprocess.TimeoutExpired, subprocess.CalledProcessError):
                pass
        time.sleep(2)
    raise TimeoutError("Portal readiness timeout")


def water():
    await_portal()
    confirm()
    uuid = disk_uuid()
    check(ALERT.is_socket(), "Oncall socket unavailable")
    for attempt in range(8):
        try:
            result = run(*REG, "set-disk-watermark", "--filesystem-uuid", uuid, "--low-mib", "32768",
                         "--recover-mib", "36864", "--alert-socket", ALERT, timeout=45)
            state = json.loads(result)
            check(state["filesystem_uuid"] == uuid and state["low_bytes"] == 32768 * 1024**2 and
                  state["recover_bytes"] == 36864 * 1024**2, "Watermark policy mismatch")
            if state["state"] == "normal" and state["write_allowed"] and len(state["workspaces"]) == 21 and all(
                    w["group_gate"] == "open" for w in state["workspaces"].values()):
                write(HERE / "direct-water.json", result + "\n")
                print(f"Normal watermark, 21 open gates, attempt {attempt + 1}", flush=True)
                return
            check(state["state"] != "low", "Data disk headroom is low")
        except (subprocess.TimeoutExpired, subprocess.CalledProcessError):
            if attempt == 7:
                raise
        time.sleep(2)
    raise RuntimeError("Could not confirm normal watermarks")


def ready():
    water()
    if not FORWARD.is_file() or FORWARD.stat().st_size == 0:
        print("Initial handoff pending. Run alert continuity and resample before manually starting prewarm.")
        return
    receipt = read(FORWARD)
    check(receipt["target_workspace_count"] == 21 and receipt["target_group_open_count"] == 21,
          "Unexpected alert handoff")
    warmed = run(*PREPARE, "--hold-seconds", "900", timeout=850)
    check(len(json.loads(warmed)["prepared"]) == 20, "Incomplete prewarm")
    write(HERE / "prepared.json", warmed + "\n")
    ctl("start", "--no-block", TIMER)
    print("20 active residents prepared, refresh timer queued")


def release():
    if LIVE.is_file() and FORWARD.is_file():
        result = run(*PREPARE, "--release", timeout=180)
        check(len(json.loads(result)["released"]) == 20, "Incomplete release")
        print("Resident prewarm holds released")


def units():
    check(all(re.fullmatch(r"/[A-Za-z0-9_./-]+", str(p)) for p in (SCRIPT, REPO, STATE)),
          "Unexpected path in systemd unit")
    runner = f"/usr/bin/python3 -B {SCRIPT}"
    base = f"""[Unit]
Description=Reattach 21 persistent ext4 workspaces for the 20 active NexPoly owners
Requires={STORE}
After={STORE}
Before={APP}
StartLimitIntervalSec=0

[Service]
Type=oneshot
RemainAfterExit=yes
WorkingDirectory={REPO}
UMask=0077
TimeoutStartSec=8min
TimeoutStopSec=5min
ExecStart={runner} guard-start
ExecStop={runner} guard-stop
"""
    site = f"""[Unit]
Requires={STORE} {ONCALL} {GUARD}
After={STORE} {ONCALL} {GUARD}
StartLimitIntervalSec=0

[Service]
WorkingDirectory={REPO}
UMask=0077
KillMode=mixed
TimeoutStartSec=30min
TimeoutStopSec=15min
Restart=on-failure
RestartSec=10s
Environment=OPENSCIENCE_M6_TEN_AUTH_MODE=batch-reuse OPENSCIENCE_M6_TEN_PROBE_CHANNEL=1
EnvironmentFile=-{HERE}/egress.env
Environment=OPENSCIENCE_M6_FRESH_SESSION_LIST=1 OPENSCIENCE_M6_EARLY_ENTRY_CHECK=1 OPENSCIENCE_M6_PG_CAPACITY_TRIAL=1
ExecStart=
ExecStart={runner} launch
ExecStartPost=
ExecStartPost={runner} ready
ExecStop=
ExecStop=-{runner} release
"""
    timer = f"""[Unit]
PartOf={APP}
ConditionFileNotEmpty={FORWARD}
"""
    warm = f"""[Unit]
PartOf={APP}
After={APP}
ConditionFileNotEmpty={FORWARD}
"""
    return {GUARD: LABEL + base, APP + ".d/" + DROP: LABEL + site,
            TIMER + ".d/" + DROP: LABEL + timer, WARM + ".d/" + DROP: LABEL + warm}


def idle():
    for unit in (APP, TIMER, WARM, GUARD):
        check(prop(unit, "ActiveState") in ("inactive", "failed"), "Stop " + unit + " before install/remove")
    check(not LIVE.exists(), "A live site must not be reconfigured")


def install(remove=False):
    idle()
    if not remove:
        command()
        disk_uuid()
        pins(cold=True)
        check((UNITS / "default.target.wants" / APP).resolve() == UNITS / APP, "Site autostart is missing")
    files = units()
    for name in files:
        path = UNITS / name
        check(not path.is_symlink() and (not path.exists() or path.read_text().startswith(LABEL)),
              "Refusing to replace an unmanaged unit " + name)
    for name, content in files.items():
        path = UNITS / name
        if remove:
            path.unlink(missing_ok=True)
        else:
            write(path, content)
    ctl("daemon-reload")
    if remove:
        print("Managed units removed. Restore the cold registry, storage and archive before starting the original site.")
        return
    for unit in (APP, WARM, TIMER):
        check(str(UNITS / (unit + ".d") / DROP) in prop(unit, "DropInPaths").split(), "Inactive override " + unit)
    for field, action in (("ExecStart", "launch"), ("ExecStartPost", "ready"), ("ExecStop", "release")):
        active = prop(APP, field)
        check(active.count("argv[]=") == 1 and f"{SCRIPT} {action}" in active, "Unexpected combined " + field)
    check(set((GUARD, STORE, ONCALL)) <= set(prop(APP, "Requires").split()) and
          prop(GUARD, "FragmentPath") == str(UNITS / GUARD), "Unexpected startup dependencies")
    print("Installed and checked active systemd overrides. Services remain stopped.")


def preview():
    command()
    disk_uuid()
    for name, content in units().items():
        write(HERE / "preview" / name, content)
    print("Rendered private preview. No systemd changes.")


if __name__ == "__main__":
    os.umask(0o077)
    os.environ.update(XDG_RUNTIME_DIR=str(RT), DBUS_SESSION_BUS_ADDRESS="unix:path=" + str(RT / "bus"))
    check((REPO / "scripts/openscience_m2_dev.py").is_file(), "Set service/repository to the deployment checkout")
    check(ROOT.stat().st_uid == os.getuid() and ROOT.stat().st_mode & 0o077 == 0,
          "Use an owner-private deployment directory")
    actions = {"preview": preview, "install": install, "remove": lambda: install(remove=True),
               "guard-start": guard_start, "guard-stop": guard_stop, "launch": launch, "water": water,
               "ready": ready, "release": release}
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=actions)
    actions[parser.parse_args().action]()
