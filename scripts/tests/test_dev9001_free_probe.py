"""Fake local engine, no Docker sockets, services, mounts or credentials."""
from concurrent.futures import Future, ThreadPoolExecutor
from copy import deepcopy
import json
from pathlib import Path
import sys
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import openscience_per_user_dev as manager

probe = manager.pilot_module("dev9001_free_probe")
DEPLOYMENT, IDENTIFIER, VOLUME = "a" * 32, "b" * 64, "c" * 64


@pytest.fixture
def engine(monkeypatch):
    state = SimpleNamespace(log=[], change=None, left=None, fail=None, readings=iter(["93452", "3400"]))
    def call(*args, missing=False, timeout=None):
        state.log.append(args)
        if args[0] == "ps":
            assert args[1:] == ("-aq", "--filter", "label="+manager.PREFIX+"free-probe",
                                "--filter", "label="+manager.PREFIX+"deployment="+DEPLOYMENT)
            return "previous" if state.fail == "orphan" else ""
        if args[0] == "create":
            assert args[args.index("--mount")+1] == "type=volume,dst=/data,volume-nocopy,readonly"
            for key, value in {"--cpus": "0.5", "--memory": "96m", "--network": "none",
                               "--user": "65534:65534", "--memory-swap": "96m"}.items():
                assert args[args.index(key)+1] == value
            labels = dict(args[i+1].split("=") for i, arg in enumerate(args) if arg == "--label")
            assert labels[manager.PREFIX+"deployment"] == DEPLOYMENT
            assert labels[manager.PREFIX+"role"] == "volume-check"
            mount = dict(Type="volume", Target="/data", ReadOnly=True, VolumeOptions={"NoCopy": True})
            host = dict(CapDrop=["ALL"], CapAdd=None, SecurityOpt=["no-new-privileges"], NetworkMode="none",
                        ReadonlyRootfs=True, Privileged=False, Binds=None, VolumesFrom=None, PidsLimit=32,
                        Mounts=[mount], Memory=96*1024**2, MemorySwap=96*1024**2, NanoCpus=500000000)
            state.info = {"Id": IDENTIFIER, "Image": manager.PYTHON, "Name": "/"+args[args.index("--name")+1],
                          "State.Status": "created", "Config.Cmd": list(args[args.index(manager.PYTHON)+1:]),
                          "Config.Entrypoint": None, "Config.User": "65534:65534", "Config.Labels": labels,
                          "HostConfig": host, "Mounts": [dict(Name=VOLUME, Type="volume", Destination="/data",
                                                             RW=False, Driver="local")]}
            if state.fail == "ack":
                raise ValueError("lost acknowledgement")
            return IDENTIFIER
        if args[0] == "start":
            assert args[1] == IDENTIFIER
            if state.fail == "start":
                raise ValueError("start failed")
            state.info["State.Status"] = "running"
        elif args[0] == "exec":
            assert args[1:] == ("--user", "210123:210123", IDENTIFIER, "python", "-ISB", "-c", manager.VOLUME_FREE_MIB)
            if state.fail == "exec":
                raise ValueError("exec failed")
            return next(state.readings)
        elif args[0] == "rm":
            assert args == ("rm", "--force", "--volumes", IDENTIFIER)
        elif missing:
            assert args[-1] == {"container": IDENTIFIER, "volume": VOLUME}[args[0]]
            return args[-1] if state.left == args[0] else None
        else:
            assert args[:2] == ("container", "inspect")
            assert args[-1] == (state.info["Name"][1:] if state.fail == "ack" else IDENTIFIER)
            info = deepcopy(state.info)
            if state.change:
                state.change(info)
            return json.dumps(info)
    monkeypatch.setattr(manager, "docker", call)
    return state


def workspace(monkeypatch, receipt):
    real = manager.pilot_module
    media = SimpleNamespace(host_free_mib=Mock(return_value=90000))
    monkeypatch.setattr(manager, "pilot_module", lambda key: media if key == "quota_nfs" else real(key))
    monkeypatch.setattr(manager, "assistant_root", lambda registry: True)
    monkeypatch.setenv(probe.ENV, receipt)
    registry = SimpleNamespace(capacity_station_slots=lambda: 20, locks=SimpleNamespace(lifecycle_held=True),
                               root=Path("/tmp/d9.abcdefgh/edge/workspaces"),
                               data={"candidate_owners": True, "host_media": {"dev-9001/a": "media"}})
    return SimpleNamespace(env=manager.DEV9001, direct=True, deployment=DEPLOYMENT, registry=registry,
                           identity="210123:210123", user="a", helper=Mock(return_value="555"))


def test_fresh_and_locked(engine, monkeypatch):
    with probe.running(manager, DEPLOYMENT) as receipt:
        ws = workspace(monkeypatch, receipt)
        assert manager.Workspace.driver_free_mib(ws) == 90000
        assert manager.Workspace.driver_free_mib(ws) == 3400
        ws.registry.locks.lifecycle_held = False
        with pytest.raises(ValueError):
            manager.Workspace.driver_free_mib(ws)
        assert not ws.helper.called
    steps = [a[0] for a in engine.log]
    assert steps == ["create","start","container","container","exec","container","exec","container","rm","container","volume"]


@pytest.mark.parametrize("change", [
    lambda info: info.update(Id="d"*64), lambda info: info.update(Image="wrong"),
    lambda info: info["Config.Labels"].update({manager.PREFIX+"deployment": "d"*32}),
    lambda info: info["HostConfig"].update(NanoCpus=1000000000),
    lambda info: info["HostConfig"].update(Memory=0), lambda info: info["HostConfig"].update(ReadonlyRootfs=False),
    lambda info: info["HostConfig"].update(NetworkMode="bridge"), lambda info: info["HostConfig"].update(Privileged=True),
    lambda info: info["HostConfig"]["Mounts"][0].update(Source="existing"),
    lambda info: info["Mounts"][0].update(RW=True), lambda info: info["Mounts"][0].update(Name="e"*64),
    lambda info: info.update({"State.Status":"exited"}), lambda info: info.update({"Config.Cmd":["sh"]}),
])
def test_never_exec_unverified_probe(engine, monkeypatch, change):
    with probe.running(manager, DEPLOYMENT) as receipt:
        ws = workspace(monkeypatch, receipt)
        engine.change = change
        try:
            with pytest.raises(ValueError):
                manager.Workspace.driver_free_mib(ws)
        finally:
            engine.change = None
        assert not ws.helper.called and all(a[0] != "exec" for a in engine.log)


@pytest.mark.parametrize("failure", ["start", "ack", "exec", "invalid"])
def test_failure_cleans_by_id(engine, monkeypatch, failure):
    engine.fail = failure
    engine.readings = iter(["-1"])
    with pytest.raises(ValueError), probe.running(manager, DEPLOYMENT) as receipt:
        manager.Workspace.driver_free_mib(workspace(monkeypatch, receipt))
    assert [a[0] for a in engine.log][-3:] == ["rm", "container", "volume"]


@pytest.mark.parametrize("left", ["container","volume"])
def test_unconfirmed_cleanup_fails(engine, left):
    engine.left = left
    with pytest.raises(ValueError, match="removal not confirmed"), probe.running(manager, DEPLOYMENT):
        pass


def test_admission_probe_shared_until_last_borrower_exits(engine):
    leases = probe.AdmissionProbe(manager, DEPLOYMENT)
    entered, release = Future(), Event()

    def second_owner():
        with leases.borrow() as receipt:
            entered.set_result(receipt)
            assert release.wait(5)

    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            with leases.borrow() as first:
                assert first.split(":")[1:] == [IDENTIFIER, VOLUME]
                other = pool.submit(second_owner)
                assert entered.result(timeout=5) == first
            # The creator finished while another owner still needs the probe.
            assert [a[0] for a in engine.log] == ["ps", "create", "start", "container"]
        finally:
            release.set()
        other.result(timeout=5)
    cycle = ["ps", "create", "start", "container", "container", "rm", "container", "volume"]
    assert [a[0] for a in engine.log] == cycle
    with leases.borrow() as fresh:
        assert fresh != first
    assert [a[0] for a in engine.log] == cycle * 2


def test_admission_probe_borrower_failure_cleans_and_allows_new_probe(engine):
    leases = probe.AdmissionProbe(manager, DEPLOYMENT)
    with pytest.raises(RuntimeError, match="owner cancelled"), leases.borrow() as first:
        raise RuntimeError("owner cancelled")
    assert [a[0] for a in engine.log][-3:] == ["rm", "container", "volume"]
    with leases.borrow() as fresh:
        assert fresh != first
    assert [a[0] for a in engine.log if a[0] in ("create", "rm")] == ["create", "rm"] * 2


@pytest.mark.parametrize("left", ["container", "volume"])
def test_admission_probe_unconfirmed_cleanup_blocks_further_borrows(engine, left):
    leases = probe.AdmissionProbe(manager, DEPLOYMENT)
    engine.left = left
    with pytest.raises(ValueError, match="removal not confirmed"), leases.borrow():
        pass
    before = len(engine.log)
    engine.left = None
    with pytest.raises(RuntimeError, match="Unconfirmed admission probe cleanup"), leases.borrow():
        pytest.fail("Unconfirmed cleanup must prevent reuse")
    assert len(engine.log) == before


def test_no_cross_environment_switch(engine, monkeypatch):
    ws = workspace(monkeypatch, "invalid")
    ws.registry.data["candidate_owners"] = {}
    ws.registry.capacity_station_slots = lambda: 2
    assert manager.Workspace.driver_free_mib(ws) == 555
    ws.registry.capacity_station_slots = lambda: 20
    ws.env = manager.DEPLOY_ENV
    assert manager.Workspace.driver_free_mib(ws) == 555
    ws.env = manager.DEV9001
    monkeypatch.delenv(probe.ENV)
    assert manager.Workspace.driver_free_mib(ws) == 555 and not engine.log


@pytest.mark.parametrize("native", [False, True])
def test_supervisor_probe_rechecks_every_owner_under_lock(monkeypatch, engine, native):
    with probe.running(manager, DEPLOYMENT) as receipt:
        ws = workspace(monkeypatch, receipt)
        monkeypatch.delenv(probe.ENV)
        monkeypatch.setenv(probe.ENABLED, "1")
        monkeypatch.setenv(probe.RECEIPT, receipt)
        ws.registry.data.update(format=7, dev9001={"deployment": DEPLOYMENT})
        if native:
            ws.registry.data["dev9001_runtime_sha256"] = "f"*64
            monkeypatch.setenv("NEXPOLY_DEV9001_RUNTIME", "1")
        else:
            monkeypatch.setenv("DEV9001_DISPOSABLE_CI", "1")
            monkeypatch.setenv("DEV9001_CHAIN_HTTP", "1")
            monkeypatch.setattr(manager, "assistant_root", lambda registry: None)
        assert manager.Workspace.driver_free_mib(ws) == 90000
        assert manager.Workspace.driver_free_mib(ws) == 3400
        monkeypatch.setenv(probe.RECEIPT, "unavailable")
        with pytest.raises(manager.CapacityRefusal, match="admission probe unavailable"):
            manager.Workspace.driver_free_mib(ws)
        monkeypatch.setenv(probe.RECEIPT, receipt)
        ws.registry.locks.lifecycle_held = False
        with pytest.raises(ValueError):
            manager.Workspace.driver_free_mib(ws)
        ws.registry.locks.lifecycle_held = True
        monkeypatch.setenv(probe.ENV, receipt)
        with pytest.raises(ValueError):
            manager.Workspace.driver_free_mib(ws)
        monkeypatch.delenv(probe.ENV)
        if native:
            monkeypatch.setattr(manager, "assistant_root", lambda registry: None)
        else:
            ws.registry.root = Path("/run/dev9001/workspaces")
        with pytest.raises(ValueError):
            manager.Workspace.driver_free_mib(ws)
        assert not ws.helper.called
        assert sum(a[0] == "exec" for a in engine.log) == 2


def test_probe_receipt_is_private_to_the_ensure_child(monkeypatch, engine):
    import openscience_per_user_service as service

    request = dict(operation="ensure", environment=manager.DEV9001, user_id="test")
    child = Mock(return_value=SimpleNamespace(returncode=0, stdout='{"ok":true}'))
    monkeypatch.setattr(service.subprocess, "run", child)
    monkeypatch.setattr(service, "ensure_timeout_seconds", lambda root: 150)
    registry = SimpleNamespace(data={"workspaces":{"dev-9001/test":{"generation":0}}})
    monkeypatch.setattr(service, "Registry", lambda root: registry)
    pool = probe.AdmissionProbe(manager, DEPLOYMENT)
    assert service.dispatch(Path("/tmp"), request, probe=pool) == {"ok":True}
    assert child.call_args.kwargs["env"][probe.RECEIPT].endswith(":"+IDENTIFIER+":"+VOLUME)
    for op in ("status", "check-write", "touch"):
        service.dispatch(Path("/tmp"), dict(request, operation=op), probe=pool)
        assert child.call_args.kwargs["env"] is None
    with pytest.raises(ValueError):
        service.dispatch(Path("/tmp"), dict(request, receipt="client"), probe=pool)
    assert sum(a[0] == "create" for a in engine.log) == 1


def test_resident_skips_probe_and_unavailable_probe_only_blocks_cold_start(engine):
    pool = probe.AdmissionProbe(manager, DEPLOYMENT)
    row = {"id":"resident", "generation":1}
    registry = SimpleNamespace(data={"workspaces":{"dev-9001/test":row}}, resident_ids=lambda: {"resident"})
    with pool.admission(registry, "test") as receipt:
        assert receipt is None
    assert not engine.log
    registry.resident_ids = lambda: set()
    engine.fail = "orphan"
    with pool.admission(registry, "test") as receipt:
        assert receipt == "unavailable"
    assert [args[0] for args in engine.log] == ["ps"]
    engine.fail = "start"
    with pool.admission(registry, "test") as receipt:
        assert receipt == "unavailable"
    engine.fail = None
    # Failure after cleanup confirmation can be retried on a new request.
    with pytest.raises(RuntimeError, match="manager failure"), pool.admission(registry, "test") as receipt:
        assert receipt.endswith(":"+IDENTIFIER+":"+VOLUME)
        raise RuntimeError("manager failure")
    assert sum(a[0] == "rm" for a in engine.log) == 2
