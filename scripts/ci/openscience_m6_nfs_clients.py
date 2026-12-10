"""Mount each registered source export through its own isolated Linux NFSv4.1 client."""
import argparse
import asyncio
import ctypes
import json
import os
from pathlib import Path
import re
import signal
import struct
import subprocess
import sys
import time

MOUNT = Path("/stage/workspace")
SCRIPT = Path(__file__).resolve()


def session_in_call(data):
    # Decode only the RPC and COMPOUND header, never persist any request payload.
    if data[4:24] != struct.pack(">IIIII", 0, 2, 100003, 4, 1):
        return None
    pos = 24
    try:
        for _ in range(2):
            length = struct.unpack_from(">I", data, pos + 4)[0]
            pos += 8 + ((length + 3) & ~3)
        length = struct.unpack_from(">I", data, pos)[0]
        pos += 4 + ((length + 3) & ~3)
        minor, count, op = struct.unpack_from(">III", data, pos)
        if minor == 1 and count and op == 53 and len(data) >= pos + 28:
            return data[pos + 12:pos + 28].hex()
    except struct.error:
        pass
    return None


async def copy(source, dest, first_session=None):
    try:
        while first_session is not None and not first_session.done():
            header = await source.readexactly(4)
            size = struct.unpack(">I", header)[0] & 0x7fffffff
            if size > 2 * 1024 * 1024:
                raise ValueError("Unexpected NFS request size")
            record = await source.readexactly(size)
            session = session_in_call(record)
            if session and not first_session.done():
                first_session.set_result(session)
            dest.write(header + record)
            await dest.drain()
        while block := await source.read(256 * 1024):
            dest.write(block)
            await dest.drain()
    except (asyncio.IncompleteReadError, ConnectionError):
        pass
    finally:
        dest.close()


def syscall(name, *args):
    # ctypes stores errno per calling thread.
    if getattr(ctypes.CDLL(None, use_errno=True), name)(*args):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def detach(slot, port):
    rows = [line.split() for line in Path("/proc/self/mountinfo").read_text().splitlines()]
    if any(r[4].startswith(str(MOUNT) + "/") for r in rows):
        raise ValueError("Refusing to detach a workspace with unexpected nested mounts")
    mounted = [r for r in rows if r[4] == str(MOUNT)]
    if not mounted:
        return
    row = mounted[0]
    fs, source, options = row[row.index("-") + 1:]
    if (len(mounted) != 1 or row[3] != "/" or fs != "nfs4" or source != f":/m5-{slot}/workspace"
            or not {"addr=127.0.0.1", "vers=4.1", f"port={port}"} <= set(options.split(","))):
        raise ValueError("Refusing to detach a foreign mount")
    # Caller excluded all tenant consumers. Detach the mount without waiting for a failed server.
    syscall("umount2", os.fsencode(MOUNT), 2)  # MNT_DETACH


async def serve(slot, port):
    if not re.fullmatch("src-[a-u]", slot) or not 1024 <= port <= 65535:
        raise ValueError("Invalid source slot or relay port")
    if Path("/proc/sys/net/ipv4/ip_unprivileged_port_start").read_text().strip() != "1024":
        raise ValueError("NFS forwarding requires privileged source ports")
    loop = asyncio.get_running_loop()
    first_session = loop.create_future()
    stopped = asyncio.Event()
    loop.add_signal_handler(signal.SIGTERM, stopped.set)

    async def connection(source, writer):
        ip, source_port = writer.get_extra_info("peername")
        if ip != "127.0.0.1" or source_port >= 1024:
            writer.close()
            return
        try:
            remote, dest = await asyncio.open_unix_connection("/nfs-forward")
        except OSError:
            writer.close()
            return
        await asyncio.gather(copy(source, dest, first_session), copy(remote, writer))

    options = f"vers=4.1,addr=127.0.0.1,port={port},proto=tcp,sec=sys,hard,timeo=30,retrans=2".encode()
    async with await asyncio.start_server(connection, "127.0.0.1", port):
        await asyncio.to_thread(syscall, "mount", f":/m5-{slot}/workspace".encode(), os.fsencode(MOUNT), b"nfs", 0, options)
        try:
            device = MOUNT.stat().st_dev
            servers = Path("/proc/fs/nfsfs/servers").read_text().splitlines()[1:]
            if len(servers) != 1 or servers[0].split()[:4] != ["v4", "7f000001", format(port, "04x"), "1"]:
                raise ValueError("Expected an independent single-volume NFSv4 client")
            print(json.dumps({"slot": slot, "superblock": f"{os.major(device)}:{os.minor(device)}",
                              "network_namespace": os.readlink("/proc/self/ns/net"),
                              "nfs_session_id": await asyncio.wait_for(first_session, 10)}), flush=True)
            await stopped.wait()
        finally:
            await asyncio.to_thread(detach, slot, port)


def docker(*args, program=None):
    return subprocess.check_output(["docker", *args], text=True, input=program, timeout=60).strip()


def stop_carrier(cid, mount, receipt_path, endpoint, storage):
    if mount in storage.mounted_paths():
        if not cid:
            raise ValueError("Candidate mount remains without its registered carrier")
        call = ["python", "-IB", "-", "detach", endpoint["slot"], str(endpoint["port"])]
        if docker("inspect", "--format", "{{.State.Running}}", cid) == "true":
            docker("exec", "-i", cid, *call, program=SCRIPT.read_text())
        else:
            # The stopped container still pins the exact image even if its tag has been removed.
            image = docker("inspect", "--format", "{{.Image}}", cid)
            docker("run", "--rm", "-i", "--pull=never", "--network", "none", "--read-only", "--cap-drop", "ALL",
                   "--cap-add", "SYS_ADMIN", "--cap-add", "DAC_OVERRIDE", "--security-opt", "apparmor=unconfined",
                   "--security-opt", "no-new-privileges", "--mount", f"type=bind,src={mount.parent},dst=/stage,bind-propagation=rshared",
                   image, *call, program=SCRIPT.read_text())
    if mount in storage.mounted_paths():
        raise ValueError("Candidate workspace is still mounted")
    if cid:
        docker("stop", "-t", "15", cid)
        docker("rm", cid)
    receipt_path.unlink(missing_ok=True)


def configure(args):
    sys.path.insert(0, str(SCRIPT.parents[1]))
    import openscience_m5_native_storage as storage
    vm = args.vm.resolve(strict=True)
    with storage.storage_lock(vm):
        configure_locked(args, vm, storage)


def configure_locked(args, vm, storage):
    from openscience_per_user_dev import locked_registry, pilot_module, write_atomic

    manifest = storage.read(vm)
    nfs = pilot_module("quota_nfs")
    slots = [f"src-{role}" for role in "abcdefghijklmnopqrstu"]
    if set(manifest["workspaces"]) != {prefix + s[3:] for prefix in ("src", "dst") for s in slots}:
        raise ValueError("Expected the twenty-user test site's twenty-one registered owners")
    base = vm / "native/client-mounts"
    base.mkdir(mode=0o700, exist_ok=True)
    sessions = {}
    launch = None
    with locked_registry(args.state_dir, False, operation="nfs-client-carriers" if args.action == "stop" else "check-write") as registry:
        registry.check_format()
        if len(registry.quota_keys()) != 21 or registry.data["format"] != 5:
            raise ValueError("Expected the twenty-user registered isolation test station")
        endpoints = {v["slot"]: (v, registry.data["quota_storage"][k]) for k, v in registry.data["nfs_endpoints"].items()}
        if any(ep["ssh_config"] != str(vm / "ssh.conf") or ep["run_id"] != manifest["run_id"] for ep, _ in endpoints.values()):
            raise ValueError("NFS manifest differs from registered source volumes")
        if args.action == "stop" and registry.data.get("nfs_client_mode"):
            raise ValueError("Return the quiescent registry to shared mode before removing the candidate clients")
        if args.action == "stop":
            # A stopped application container can still own the bind until it is removed.
            if nfs.namespace_consumers((ep for ep, _ in endpoints.values()), docker):
                raise ValueError("A workspace still holds a candidate mount")
        for slot in ([args.slot] if args.slot else slots):
            endpoint, binding = endpoints[slot]
            mount = nfs.namespace_path(endpoint)
            work = mount.parent
            work.mkdir(mode=0o700, exist_ok=True)
            if not work.samefile(base / slot) or work.resolve() != work or work.stat().st_uid != os.getuid():
                raise ValueError("Unexpected namespace mount root")
            name = f"nexpoly-nfs-{manifest['run_id']}-{slot}"
            label = "org.nexpoly.m6.nfs-client"
            cid = docker("ps", "-aq", "--no-trunc", "--filter", f"name=^/{name}$", "--filter", f"label={label}={manifest['run_id']}")
            receipt_path = work / "client.json"
            if args.action == "stop":
                stop_carrier(cid, mount, receipt_path, endpoint, storage)
                continue
            if args.action == "start" and not cid:
                if mount in storage.mounted_paths():
                    raise ValueError("Unexpected existing candidate mount")
                if launch is None:
                    forward = storage.socket_dir(manifest) / "nfs"
                    if not forward.is_socket():
                        raise ValueError("Native SSH relay socket does not exist")
                    storage.control(manifest, "ping")
                    image = docker("image", "inspect", "--format", "{{.Id}}", "python:3.12-slim-bookworm")
                    launch = forward, image
                forward, image = launch
                mount.mkdir(mode=0, exist_ok=True)
                if mount.is_symlink() or mount.stat().st_mode & 0o777:
                    raise ValueError("Expected an inaccessible underlying mountpoint")
                cid = docker("run", "-d", "--name", name, "--label", f"{label}={manifest['run_id']}",
                             "--hostname", name, "--network", "none", "--cap-drop", "ALL", "--cap-add", "SYS_ADMIN",
                             "--cap-add", "NET_BIND_SERVICE", "--cap-add", "DAC_OVERRIDE",
                             "--security-opt", "apparmor=unconfined", "--security-opt", "no-new-privileges",
                             "--sysctl", "net.ipv4.ip_unprivileged_port_start=1024", "--memory", "80m", "--pids-limit", "24", "--read-only",
                             "--mount", f"type=bind,src={SCRIPT},dst=/client.py,readonly",
                             "--mount", f"type=bind,src={forward},dst=/nfs-forward,readonly",
                             "--mount", f"type=bind,src={work},dst=/stage,bind-propagation=rshared",
                             image, "python", "-IBu", "/client.py", "serve", slot, str(manifest["port"]))
            if not cid or docker("inspect", "--format", "{{.State.Running}}", cid) != "true":
                raise ValueError("Missing running candidate NFS client for " + slot)
            deadline = time.monotonic() + 30
            while True:
                logs = docker("logs", cid).splitlines()
                if logs:
                    break
                if time.monotonic() > deadline or docker("inspect", "--format", "{{.State.Running}}", cid) != "true":
                    raise RuntimeError("Candidate mount failed for " + slot)
                time.sleep(0.25)
            receipt = json.loads(logs[0])
            receipt.update(filesystem_uuid=binding["filesystem_uuid"], container_id=cid)
            if args.action == "start":
                write_atomic(receipt_path, json.dumps(receipt).encode() + b"\n", 0o600)
            elif json.loads(nfs.private_content(receipt_path)) != receipt:
                raise ValueError("Candidate carrier identity changed")
            nfs.namespace_mount(endpoint, binding)
            if receipt["slot"] != slot or receipt["nfs_session_id"] in sessions.values():
                raise ValueError("Candidate exports still share an NFS session")
            sessions[slot] = receipt["nfs_session_id"]
    print(json.dumps({"action": args.action, "nfs_sessions": sessions}, indent=2))


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "serve":
        asyncio.run(serve(sys.argv[2], int(sys.argv[3])))
    elif len(sys.argv) == 4 and sys.argv[1] == "detach":
        detach(sys.argv[2], int(sys.argv[3]))
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--vm", required=True, type=Path)
        parser.add_argument("--state-dir", required=True, type=Path)
        parser.add_argument("--slot", choices=["src-" + role for role in "abcdefghijklmnopqrstu"])
        parser.add_argument("action", choices=("start", "status", "stop"))
        configure(parser.parse_args())
