"""Expose only the four pinned M5 guest filesystems to the native development Docker engine."""

import argparse
import asyncio
from contextlib import contextmanager
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import runpy
import secrets
import shlex
import signal
import socket
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
import time
import urllib.request

import openscience_per_user_dev as manager

OPS = Path(__file__).resolve().parents[1] / "ops/openscience-per-user-dev"
ALIAS = "m5-quota-guest"
FMT = "nexpoly-m5-nfs-v1"
GUEST = "/opt/nexpoly-m5-nfs"


@contextmanager
def storage_lock(vm):
    with (vm / "storage.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def mounted_paths():
    # mountinfo is local to this namespace. stat() of a disconnected hard mount can hang.
    def unescape(value):
        return value.replace(r"\040", " ").replace(r"\011", "\t").replace(r"\012", "\n").replace(r"\134", "\\")
    return {Path(unescape(line.split()[4])) for line in Path("/proc/self/mountinfo").read_text().splitlines()}


def private_dir(path):
    path.mkdir(mode=0o700, exist_ok=True)
    if (
        path.is_symlink()
        or path.stat().st_uid != os.getuid()
        or path.stat().st_mode & 0o077
    ):
        raise ValueError(f"Private operator directory required: {path}")
    return path


def ssh_config_text(work, port):
    return (
        f"Host m5-quota-guest\n  HostName 127.0.0.1\n  Port {port}\n  User root\n"
        f'  IdentityFile "{work}/key"\n  UserKnownHostsFile "{work}/known_hosts"\n'
        "  StrictHostKeyChecking yes\n  GlobalKnownHostsFile /dev/null\n  IdentitiesOnly yes\n"
        "  HostKeyAlgorithms ssh-ed25519\n  BatchMode yes\n  ConnectTimeout 15\n"
    )


def ssh(vm):
    config = vm / "ssh.conf"
    if (
        config.is_symlink()
        or config.stat().st_uid != os.getuid()
        or config.stat().st_mode & 0o077
    ):
        raise ValueError("Expected private SSH configuration from the M5 VM launcher")
    machine = json.loads((vm / "vm.json").read_bytes())
    port = machine["ssh_port"]
    if (
        machine["format"] != "nexpoly-m5-isolated-browser-v1"
        or type(port) is not int
        or not 1024 <= port <= 65535
        or port == 9011
        or config.read_text() != ssh_config_text(vm, port)
    ):
        raise ValueError("Expected the pinned M5 VM's loopback SSH endpoint")
    return [
        "ssh",
        "-F",
        str(config),
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=yes",
    ]


def guest(vm, command, data=None):
    return subprocess.check_output([*ssh(vm), ALIAS, command], input=data, timeout=180)


def install(vm, package_dir):
    pins = OPS / "nfs-ubuntu-packages.json"
    data = io.BytesIO()
    with TemporaryDirectory() as tmp, tarfile.open(fileobj=data, mode="w:gz") as tar:
        tar.add(OPS / "guest-nfs-exports.py", "guest.py")
        tar.add(pins, "packages.json")
        for source, expected in json.loads(pins.read_bytes()).items():
            name = Path(source).name
            path = package_dir / name if package_dir else Path(tmp) / name
            if not package_dir:
                with urllib.request.urlopen(
                    "https://archive.ubuntu.com/ubuntu/" + source, timeout=30
                ) as response:
                    path.write_bytes(response.read(4 * 1024 * 1024))
            if (
                path.is_symlink()
                or hashlib.sha256(path.read_bytes()).hexdigest() != expected
            ):
                raise ValueError(f"Unexpected Ubuntu package: {name}")
            tar.add(path, "debs/" + name, recursive=False)
    return json.loads(
        guest(
            vm,
            f"umask 077 && install -d -m0700 {GUEST} && tar --no-same-owner -C {GUEST} -xzf - && python3 -IB {GUEST}/guest.py install",
            data.getvalue(),
        )
    )


def mount_options(manifest, row):
    return {
        "type": "nfs",
        "device": ":" + row["pseudo"] + "/workspace",
        "o": f"addr=127.0.0.1,port={manifest['port']},nfsvers=4.1,proto=tcp,resvport,hard,timeo=30,retrans=2",
    }


def volume_labels(manifest, slot, row):
    return {
        "org.nexpoly.m5.native": manifest["run_id"],
        "org.nexpoly.m5.slot": slot,
        "org.nexpoly.m5.filesystem-uuid": row["filesystem_uuid"],
    }


def prepare(vm, package_dir):
    path = vm / "native/manifest.json"
    if path.exists():
        current = read(vm)
        rows = json.loads(
            guest(
                vm,
                f"python3 -IB {GUEST}/guest.py status",
            )
        )
    else:
        rows = install(vm, package_dir)
    if set(rows) != set(expected_slots(vm)):
        raise ValueError("Unexpected guest quota exports")
    if path.exists():
        run_id = current["run_id"]
        port = current["port"]
    else:
        run_id = secrets.token_hex(6)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
    for slot, row in rows.items():
        row["volume"] = f"nexpoly-m5-{run_id}-{slot}"
    result = {
        "format": FMT,
        "run_id": run_id,
        "ssh_config": str(vm / "ssh.conf"),
        "ssh_alias": ALIAS,
        "port": port,
        "workspaces": rows,
    }
    if path.exists() and result != current:
        raise ValueError("Retained manifest differs from actual guest bindings")
    manager.write_atomic(
        path, json.dumps(result, sort_keys=True, indent=2).encode() + b"\n", 0o600
    )
    return result


def read(vm):
    path = vm / "native/manifest.json"
    if (
        path.is_symlink()
        or path.stat().st_mode & 0o077
        or path.stat().st_uid != os.getuid()
    ):
        raise ValueError("Unexpected native storage manifest permissions")
    data = json.loads(path.read_bytes())
    if (
        data["format"] != FMT
        or data["ssh_config"] != str(vm / "ssh.conf")
        or data["ssh_alias"] != ALIAS
    ):
        raise ValueError("Unexpected M5 native storage manifest")
    if len(data["run_id"]) != 12 or any(
        c not in "0123456789abcdef" for c in data["run_id"]
    ):
        raise ValueError("Invalid native storage run identifier")
    if not 1024 <= data["port"] <= 65535 or data["port"] == 9011:
        raise ValueError("Invalid native NFS port")
    return data


def expected_slots(vm):
    roles = json.loads((vm / "vm.json").read_bytes()).get("roles", ["a", "b"])
    return runpy.run_path(str(OPS / "guest-nfs-exports.py"))["export_slots"](roles)


def volumes(config):
    manager.local_engine()
    for slot, row in config["workspaces"].items():
        opts = mount_options(config, row)
        labels = volume_labels(config, slot, row)
        name = row["volume"]
        existing = manager.docker("volume", "inspect", name, missing=True)
        if existing is None:
            args = ["volume", "create", "--driver", "local"]
            for key, val in opts.items():
                args.extend(("--opt", key + "=" + val))
            for key, val in labels.items():
                args.extend(("--label", key + "=" + val))
            manager.docker(*args, name)
        data = json.loads(manager.docker("volume", "inspect", name))[0]
        if (
            data["Driver"] != "local"
            or data["Options"] != opts
            or data["Labels"] != labels
        ):
            raise ValueError("Volume identity differs: " + name)


def require_detached_clients(vm, config):
    root = vm / "native" / "client-mounts"
    if root.is_dir() and (
        manager.docker("ps", "-aq", "--filter", "label=org.nexpoly.m6.nfs-client=" + config["run_id"])
        or mounted_paths().intersection(root / slot / "workspace" for slot in config["workspaces"])
    ):
        raise ValueError("Stop the candidate's per-account NFS clients before storage maintenance")


def refresh_exports(vm, config):
    expected = config["workspaces"]
    if set(expected) != set(expected_slots(vm)):
        raise ValueError("Expected the four retained workspace exports")
    manager.local_engine()
    require_detached_clients(vm, config)
    rows = {}
    # Reserve the loopback port through the service restart so a concurrent
    # relay cannot admit a mount after the holder check.
    with socket.socket() as reservation:
        reservation.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            reservation.bind(("127.0.0.1", config["port"]))
        except OSError as error:
            raise ValueError("Stop the retained native storage relay before refreshing exports") from error
        reservation.listen(1)
        for slot, row in expected.items():
            name = "nexpoly-m5-" + config["run_id"] + "-" + slot
            if row["volume"] != name:
                raise ValueError("Unexpected registered test volume name")
            marker = "label=org.nexpoly.m5.filesystem-uuid=" + row["filesystem_uuid"]
            aliases = manager.docker("volume", "ls", "-q", "--filter", marker).splitlines()
            if any(manager.docker("ps", "-aq", "--filter", "volume=" + volume) for volume in {name, *aliases}):
                raise ValueError("Stop all consumers of the registered test volumes first")
            rows[slot] = {k: v for k, v in row.items() if k != "volume"}
        digest = hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()
        runner = """import json, runpy, sys, tempfile
from pathlib import Path
with tempfile.TemporaryDirectory(dir="/opt/nexpoly-m5-nfs") as stage:
    driver = Path(stage) / "guest.py"
    driver.write_bytes(sys.stdin.buffer.read())
    refresh = runpy.run_path(str(driver))["refresh"]
    print(json.dumps(refresh(sys.argv[1])))
"""
        result = guest(vm, "python3 -IB -c " + shlex.quote(runner) + " " + digest,
                       (OPS / "guest-nfs-exports.py").read_bytes())
        if json.loads(result) != rows:
            raise ValueError("Export refresh returned different workspace bindings")


def socket_dir(config):
    return private_dir(
        Path("/tmp") / f"nexpoly-m5-native-{os.getuid()}-{config['run_id']}"
    )


def control(config, verb):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(2)
        s.connect(str(socket_dir(config) / "control"))
        s.sendall(verb.encode() + b"\n")
        if s.recv(80) != b"ok\n":
            raise ValueError("Unexpected storage relay response")


async def copy(source, target):
    try:
        while block := await source.read(256 * 1024):
            target.write(block)
            await target.drain()
    finally:
        target.close()


async def relay(vm, config):
    # NFS AUTH_SYS is available only to the host kernel or trusted CAP_NET_BIND_SERVICE holders.
    setting = Path("/proc/sys/net/ipv4/ip_unprivileged_port_start")
    if int(setting.read_text()) < 1024:
        raise ValueError("Privileged source ports required")
    directory = socket_dir(config)
    stopped = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(sig, stopped.set)

    async def client(reader, writer):
        host, port = writer.get_extra_info("peername")[:2]
        if host != "127.0.0.1" or port >= 1024 or int(setting.read_text()) < 1024:
            writer.close()
            return
        try:
            remote, sink = await asyncio.open_unix_connection(directory / "nfs")
        except OSError:
            writer.close()
            return
        await asyncio.gather(
            copy(reader, sink), copy(remote, writer), return_exceptions=True
        )

    async def command(reader, writer):
        line = await reader.readline()
        if line in (b"ping\n", b"stop\n"):
            writer.write(b"ok\n")
            await writer.drain()
            if line == b"stop\n":
                stopped.set()
        writer.close()

    server = await asyncio.start_server(client, "127.0.0.1", config["port"])
    control_path = directory / "control"
    control_path.unlink(missing_ok=True)
    (directory / "nfs").unlink(missing_ok=True)
    child = await asyncio.create_subprocess_exec(
        *ssh(vm),
        "-o",
        "ExitOnForwardFailure=yes",
        "-o",
        "StreamLocalBindUnlink=yes",
        "-o",
        "ServerAliveInterval=10",
        "-o",
        "ServerAliveCountMax=3",
        "-N",
        "-L",
        f"{directory}/nfs:127.0.0.1:2049",
        ALIAS,
    )
    try:
        for _ in range(200):
            if child.returncode is not None:
                raise RuntimeError("SSH storage forwarding exited")
            if (directory / "nfs").is_socket():
                break
            await asyncio.sleep(0.1)
        else:
            raise TimeoutError("SSH storage forward did not become available")
        channel = await asyncio.start_unix_server(command, path=str(control_path))
        async with server, channel:
            tasks = [
                asyncio.create_task(child.wait()),
                asyncio.create_task(stopped.wait()),
            ]
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in tasks:
                task.cancel()
    finally:
        server.close()
        if child.returncode is None:
            child.terminate()
        await child.wait()
        control_path.unlink(missing_ok=True)
        (directory / "nfs").unlink(missing_ok=True)


def start(vm, data):
    # A retained VM can outlive this checkout. Check both files so a restart
    # after an interrupted upgrade also gets the reviewed server configuration.
    driver = OPS / "guest-nfs-exports.py"
    config = runpy.run_path(str(driver))["export_config"](data["workspaces"])
    expected = [hashlib.sha256(driver.read_bytes()).hexdigest(), hashlib.sha256(config.encode()).hexdigest()]
    measured = guest(vm, f"sha256sum {GUEST}/guest.py {GUEST}/ganesha.conf").decode().splitlines()
    if [line.split()[0] for line in measured] != expected:
        refresh_exports(vm, data)
    else:
        guest(vm, f"python3 -IB {GUEST}/guest.py start")
    try:
        control(data, "ping")
        return
    except (FileNotFoundError, ConnectionRefusedError):
        pass
    # Existing per-account mounts bind the original Unix socket inode.
    # Start a new relay only after these clients have been detached.
    require_detached_clients(vm, data)
    with (vm / "native/relay.log").open("ab") as log:
        process = subprocess.Popen(
            [sys.executable, __file__, "--vm", str(vm), "relay"],
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
        )
    for _ in range(200):
        if process.poll() is not None:
            raise RuntimeError("Storage relay exited; see its private log")
        try:
            control(data, "ping")
            return
        except (FileNotFoundError, ConnectionRefusedError):
            time.sleep(0.15)
    raise TimeoutError("Native storage relay unavailable")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vm", type=Path, required=True)
    parser.add_argument(
        "--packages-dir",
        type=Path,
        help="Previously downloaded pinned Ubuntu .deb files",
    )
    parser.add_argument(
        "action", choices=("prepare", "volumes", "start", "stop", "relay", "refresh-exports")
    )
    args = parser.parse_args()
    os.umask(0o077)
    vm = private_dir(args.vm.resolve(strict=True))
    private_dir(vm / "native")
    if args.action == "relay":
        # The parent start holds the VM lock until this child acknowledges its control socket.
        asyncio.run(relay(vm, read(vm)))
        return
    with storage_lock(vm):
        if args.action == "prepare":
            prepare(vm, args.packages_dir)
        config = read(vm)
        if args.action in ("prepare", "start"):
            start(vm, config)
        elif args.action == "refresh-exports":
            refresh_exports(vm, config)
        elif args.action == "volumes":
            volumes(config)
        elif args.action == "stop":
            manager.local_engine()
            require_detached_clients(vm, config)
            for row in config["workspaces"].values():
                if manager.docker("ps", "-aq", "--filter", "volume=" + row["volume"]):
                    raise ValueError("Recycle native workspace containers before stopping the relay")
            control(config, "stop")
            deadline = time.monotonic() + 10
            while (socket_dir(config) / "control").exists():
                if time.monotonic() >= deadline:
                    raise TimeoutError("Native storage relay did not finish shutting down")
                time.sleep(0.1)
    print(
        json.dumps(
            {
                "action": args.action,
                "manifest": str(vm / "native/manifest.json"),
                "port": config["port"],
            }
        )
    )


if __name__ == "__main__":
    main()
