"""A fixed verifier inside a prepared backend, authenticated by Docker and SO_PEERCRED."""
import http.client
import json
import os
import re
import secrets
import socket
import stat
import struct
import threading
import time

from openscience_per_user_dev import CONTROL, local_engine


# The socket is created only after same-UID sibling introspection is disabled.
# Docker's detached command has no input or output involved in the proof.
HELPER_START = """
import ctypes
if ctypes.CDLL(None).prctl(4, 0, 0, 0, 0) != 0:  # PR_SET_DUMPABLE
    raise SystemExit(1)
import json, os, re, select, socket, stat, sys, time, urllib.error, urllib.request
from pathlib import Path
if int(Path('/proc/sys/kernel/yama/ptrace_scope').read_text()) < 1:
    raise SystemExit(1)
def in_backend():
    return all(os.path.samefile('/proc/self/ns/' + kind, '/proc/1/ns/' + kind) for kind in ('mnt', 'net'))
if not in_backend():
    raise SystemExit(1)
"""
HELPER_LOOP = """
args = tuple(sys.argv)
deadline = time.clock_gettime(time.CLOCK_BOOTTIME) + hold_seconds
with socket.socket(socket.AF_UNIX) as connection:
    connection.settimeout(5)
    connection.connect(rendezvous)
    connection.sendall(b'ready\\n')
    with connection.makefile('rb') as stream:
        while (remaining := deadline - time.clock_gettime(time.CLOCK_BOOTTIME)) > 0:
            if not select.select([connection], [], [], remaining)[0]:
                break
            challenge = stream.readline(34)
            if not re.fullmatch(b'[0-9a-f]{32}\\n', challenge) or not in_backend():
                break
            sys.argv = list(args)
            def send_metrics(metrics):
                connection.sendall(challenge[:-1] + b':' + metrics.encode('ascii') + b'\\n')
            exec(probe, {'_emit_metrics': send_metrics})
"""


class ProbeUnavailable(RuntimeError):
    """The current verifier did not provide a complete, matched reply."""


def engine_request(endpoint, method, path, body=None):
    with socket.socket(socket.AF_UNIX) as stream:
        stream.settimeout(5)
        stream.connect(endpoint)
        client = http.client.HTTPConnection("localhost", timeout=5)
        client.sock = stream
        try:
            client.request(method, path, None if body is None else json.dumps(body), {"Content-Type": "application/json"})
            response = client.getresponse()
            raw = response.read(65537)
            if not 200 <= response.status < 300 or len(raw) > 65536:
                raise ProbeUnavailable("Docker exec operation failed")
            return json.loads(raw) if raw else {}
        except http.client.HTTPException as error:
            raise ProbeUnavailable("Docker exec transport failed") from error
        finally:
            client.close()


class ResidentProbeChannel:
    def __init__(self, connection):
        self.connection = connection
        self.lock = threading.Lock()

    @classmethod
    def open(cls, container_id, args, check, seconds, control, uid):
        endpoint = local_engine()
        if not re.fullmatch(r"[0-9a-f]{64}", container_id):
            raise ProbeUnavailable("Expected an immutable backend ID")
        # The directory is owned by the supervisor and read-only inside the
        # backend. Its parent is private. A worker may connect, never replace it.
        directory = os.open(control, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(directory)
            if info.st_uid != os.getuid() or info.st_mode & 0o022:
                raise ProbeUnavailable("Unsafe verifier control directory")
            name = ".resident-check.sock"
            try:
                prior = os.stat(name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                if not stat.S_ISSOCK(prior.st_mode) or prior.st_uid != os.getuid():
                    raise ProbeUnavailable("Unexpected control directory entry")
                # Registration holds this owner's lifecycle/probe locks.
                os.unlink(name, dir_fd=directory)
            with socket.socket(socket.AF_UNIX) as listener:
                listener.bind(f"/proc/self/fd/{directory}/{name}")
                try:
                    os.chmod(name, 0o622, dir_fd=directory)
                    listener.listen(4)
                    source = HELPER_START + "\nprobe = compile(" + repr(check) + ", '<fixed-probe>', 'exec')\n"
                    source += f"hold_seconds = {seconds}\nrendezvous = {CONTROL + '/' + name!r}\n" + HELPER_LOOP
                    created = engine_request(endpoint, "POST", "/containers/" + container_id + "/exec", {
                        "Cmd": ["python3", "-ISBu", "-c", source, *args], "User": f"{uid}:{uid}",
                        "AttachStdin": False, "AttachStdout": False, "AttachStderr": False, "Tty": False,
                    })
                    exec_id = created.get("Id", "")
                    if not re.fullmatch(r"[0-9a-f]{64}", exec_id):
                        raise ProbeUnavailable("Missing Docker exec identity")
                    path = "/exec/" + exec_id
                    engine_request(endpoint, "POST", path + "/start", {"Detach": True, "Tty": False})
                    # Bind the *kernel* identity of the accepted connection to
                    # this exact supervisor-created Docker exec and container.
                    def verified_pid(pid):
                        status = engine_request(endpoint, "GET", path + "/json")
                        return (status.get("ID") == exec_id and status.get("ContainerID") == container_id
                                and status.get("Running") is True and type(status.get("Pid")) is int
                                and pid > 0 and status["Pid"] == pid)
                    return cls.accept(listener, uid, verified_pid)
                finally:
                    os.unlink(name, dir_fd=directory)
        finally:
            os.close(directory)

    @classmethod
    def accept(cls, listener, uid, verified_pid):
        deadline = time.monotonic() + 6
        while (remaining := deadline - time.monotonic()) > 0:
            listener.settimeout(remaining)
            peer, _ = listener.accept()
            try:
                credentials = peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
                pid, peer_uid, peer_gid = struct.unpack("3i", credentials)
                if (peer_uid, peer_gid) == (uid, uid) and verified_pid(pid):
                    channel = cls(peer)
                    if channel.line(remaining) != b"ready":
                        raise ProbeUnavailable("Verifier initialization failed")
                    return channel
            except BaseException:
                peer.close()
                raise
            peer.close()
        raise ProbeUnavailable("No verified backend connected")

    def line(self, timeout):
        deadline = time.monotonic() + timeout
        data = bytearray()
        while len(data) < 2048:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ProbeUnavailable("Verifier timed out")
            self.connection.settimeout(remaining)
            chunk = self.connection.recv(2048 - len(data))
            if not chunk:
                break
            data.extend(chunk)
            if b"\n" in chunk:
                if data.count(b"\n") == 1 and data.endswith(b"\n"):
                    return bytes(data[:-1])
                break
        raise ProbeUnavailable("Incomplete verifier reply")

    def check(self):
        with self.lock:
            challenge = secrets.token_hex(16).encode("ascii")
            self.connection.settimeout(1)
            self.connection.sendall(challenge + b"\n")
            echo, sep, metrics = self.line(5).partition(b":")
            if not sep or echo != challenge:
                raise ProbeUnavailable("Verifier reply does not match this request")
            return metrics

    def close(self):
        with self.lock:
            self.connection.close()  # EOF also retires the detached helper.
