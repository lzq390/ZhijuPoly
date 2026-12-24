"""Disposable 20-owner dev-9001 station. Share an empty volume, never its reading."""
from contextlib import contextmanager
import json
import re
from uuid import uuid4


ENV = "DEV9001_CHAIN_FREE_PROBE"
_COMMAND = ["python", "-ISB", "-c", "import signal; signal.pause()"]
_USER = "65534:65534"
_LIMIT = 96 * 1024**2
_FIELDS = ("Id", "Name", "Image", "State.Status", "Config.Labels", "Config.User", "Config.Cmd",
           "HostConfig", "Mounts")
_FORMAT = ('{"Config.Entrypoint":{{json (index .Config "Entrypoint")}},' +
           ",".join('"' + k + '":{{json .' + k + '}}' for k in _FIELDS) + "}")


def _labels(prefix, deployment, nonce):
    if not all(re.fullmatch("[a-f0-9]{32}", text) for text in (deployment, nonce)):
        raise ValueError("Invalid station identity")
    return {prefix+"role": "volume-check", prefix+"deployment": deployment,
            prefix+"environment": "dev-9001", prefix+"free-probe": nonce}


def _inspect(docker, target, image, labels, name):
    raw = docker("container", "inspect", "--format", _FORMAT, target, timeout=8)
    info = json.loads(raw)
    if (not re.fullmatch("[a-f0-9]{64}", info["Id"]) or info["Image"] != image or
            info["Name"] != "/" + name or target not in (name, info["Id"]) or
            any(info["Config.Labels"].get(k) != v for k, v in labels.items())):
        raise ValueError("Unexpected station disk probe identity")
    return info


def _volume(info):
    mount, = info["Mounts"]
    if (mount["Type"] != "volume" or mount["Destination"] != "/data" or mount["RW"] is not False or
            mount["Driver"] != "local" or not re.fullmatch("[a-f0-9]{64}", mount["Name"])):
        raise ValueError("Unexpected station disk probe mount")
    return mount["Name"]


def _verify(info):
    host = info["HostConfig"]
    mount, = host["Mounts"]
    if (info["State.Status"] != "running" or info["Config.User"] != _USER or
            info["Config.Cmd"] != _COMMAND or info["Config.Entrypoint"] or
            host["NetworkMode"] != "none" or host["Privileged"] is not False or
            host["ReadonlyRootfs"] is not True or host["CapDrop"] != ["ALL"] or host.get("CapAdd") or
            host["SecurityOpt"] not in (["no-new-privileges"], ["no-new-privileges:true"],
                                        ["no-new-privileges=true"]) or
            host["Memory"] != _LIMIT or host["MemorySwap"] != _LIMIT or
            host["NanoCpus"] != 500000000 or host["PidsLimit"] != 32 or
            host.get("Binds") or host.get("VolumesFrom") or host.get("Tmpfs") or
            host.get("Devices") or host.get("PortBindings") or
            (host.get("RestartPolicy") or {}).get("Name") not in (None, "", "no") or
            mount["Type"] != "volume" or mount["Target"] != "/data" or mount.get("Source") or
            mount["ReadOnly"] is not True or mount["VolumeOptions"]["NoCopy"] is not True):
        raise ValueError("Unexpected station disk probe configuration")
    return _volume(info)


@contextmanager
def running(manager, deployment):
    # The random label also identifies an interrupted create with no returned ID.
    nonce = uuid4().hex
    labels = _labels(manager.PREFIX, deployment, nonce)
    name = "d9-free-" + nonce
    identifier = volume = None
    docker = manager.docker
    try:
        candidate = docker("create", *manager.RUNTIME, "--name", name,
                           *(arg for k, v in labels.items() for arg in ("--label", k+"="+v)),
                           "--network", "none", "--user", _USER, "--memory", "96m", "--memory-swap", "96m",
                           "--cpus", "0.5", "--pids-limit", "32", "--mount",
                           "type=volume,dst=/data,volume-nocopy,readonly", manager.PYTHON, *_COMMAND)
        if not re.fullmatch("[a-f0-9]{64}", candidate):
            raise ValueError("No immutable station disk probe ID")
        identifier = candidate
        docker("start", identifier)
        volume = _verify(_inspect(docker, identifier, manager.PYTHON, labels, name))
        yield ":".join((nonce, identifier, volume))
    finally:
        # Never remove by name. Retain the pending station if ownership or
        # removal is uncertain, including disappearance outside this context.
        info = _inspect(docker, identifier or name, manager.PYTHON, labels, name)
        if volume is not None and _volume(info) != volume:
            raise ValueError("Station disk probe volume changed")
        volume = _volume(info)
        docker("rm", "--force", "--volumes", info["Id"])
        if (docker("container", "inspect", "--format", "{{.Id}}", info["Id"], missing=True) is not None or
                docker("volume", "inspect", "--format", "{{.Name}}", volume, missing=True) is not None):
            raise ValueError("Station disk probe removal not confirmed")


def sample(docker, image, prefix, deployment, receipt, identity, script):
    nonce, identifier, volume = receipt.split(":")
    if not re.fullmatch("[a-f0-9]{64}", identifier):
        raise ValueError("Invalid station disk probe ID")
    try:
        labels = _labels(prefix, deployment, nonce)
        info = _inspect(docker, identifier, image, labels, "d9-free-"+nonce)
        if _verify(info) != volume:
            raise ValueError("Wrong station disk probe volume")
    except (TypeError, KeyError, AttributeError) as exc:
        raise ValueError("Missing station disk probe evidence") from exc
    return docker("exec", "--user", identity, identifier, "python", "-ISB", "-c", script, timeout=8)
