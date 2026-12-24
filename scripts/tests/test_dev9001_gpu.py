"""9001 M4 is an inventory entry only. Never contact Docker, NVML, systemd or MPS."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from ops.gpu_broker import server
from scripts import dev_gpu_session as session


GPU0 = "GPU-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
GPU1 = server.EXPECTED_GPU_UUIDS[1]
CID = "a" * 64
PIN = CID + "@" + GPU0
ENV = server.DEV9001_M4_CLAIM_ENV


def m4():
    return {
        "Id": CID, "RestartCount": 0,
        "State": {"Running": True, "Pid": 708, "StartedAt": "2026-11-01T22:10:00.000Z"},
        "Config": {"Labels": {}, "Env": [
            "NEXPOLY_DEV9001_RUNTIME=1", "M4_LOCAL_MODEL=qwen2.5-7b-instruct",
            "M4_LOCAL_MODEL_QUEUE=1", "NVIDIA_VISIBLE_DEVICES=" + GPU0,
            "CUDA_VISIBLE_DEVICES=0", "NVIDIA_DRIVER_CAPABILITIES=compute,utility",
        ]},
        "Mounts": [{"Type": "bind", "Source": "/data/weights", "Destination": "/model"}],
        "HostConfig": {
            "Privileged": False, "ReadonlyRootfs": True, "NetworkMode": "none",
            "Runtime": "runc", "CapDrop": ["ALL"], "CapAdd": None,
            "DeviceRequests": [{
                "Driver": "", "Count": 0, "DeviceIDs": [GPU0], "Capabilities": [["gpu"]],
                "Options": {},
            }],
        },
    }


def docker(*containers, identity="0, " + GPU0, second=None, calls=None):
    inspected = 0

    def run(command, **kwargs):
        nonlocal inspected
        if calls is not None:
            calls.append((command[0], kwargs["timeout"]))
        if command[0] == "nvidia-smi":
            assert command[1:] == ["-i", "0", "--query-gpu=index,uuid", "--format=csv,noheader,nounits"]
            return SimpleNamespace(stdout=identity)
        if command == ["docker", "container", "ls", "--quiet", "--no-trunc"]:
            return SimpleNamespace(stdout="\n".join(raw["Id"] for raw in containers))
        assert command == ["docker", "container", "inspect", *sorted(raw["Id"] for raw in containers)]
        inspected += 1
        payload = second if inspected == 2 and second is not None else containers
        return SimpleNamespace(stdout=json.dumps(payload))

    return run


def test_only_explicit_development_call_accepts_pinned_gpu0(monkeypatch):
    monkeypatch.setenv(ENV, PIN)
    with pytest.raises(server.BrokerError, match="Docker GPU claim is invalid"):
        server.query_docker_gpu_claims(run=docker(m4()))
    calls = []
    (claim,) = server.query_docker_gpu_claims(
        run=docker(m4(), calls=calls), dev9001_m4_claim=PIN, deadline=10.5, monotonic=lambda: 10,
    )
    assert (claim.container_id, claim.init_pid, claim.registration_id) == (CID, 708, None)
    assert claim.gpu_uuids == {GPU0}
    assert calls == [("nvidia-smi", .5)] + [("docker", .5)] * 5
    assert 0 not in server.EXPECTED_GPU_UUIDS and GPU0 not in server.EXPECTED_GPU_UUIDS.values()
    assert all(0 not in indexes for indexes in server.DEVICE_POLICY.values())
    with pytest.raises(ValueError):
        server._resolve_gpu_claim_tokens([GPU0])


@pytest.mark.parametrize("pin", [
    "", CID[:12] + "@" + GPU0, CID + "@0", CID + "@all", CID + "@" + GPU1, PIN + ",1",
    PIN + "\n", PIN.upper(), "b" * 64 + "@" + GPU0,
])
def test_invalid_or_unmatched_pin_is_a_hard_failure(pin):
    with pytest.raises(server.BrokerError):
        server.query_docker_gpu_claims(run=docker(m4()), dev9001_m4_claim=pin)


@pytest.mark.parametrize("identity", ["", "1, " + GPU0, "0, " + GPU1, ("0, " + GPU0 + "\n") * 2])
def test_wrong_or_ambiguous_physical_identity_is_a_hard_failure(identity):
    with pytest.raises(server.BrokerError):
        server.query_docker_gpu_claims(run=docker(m4(), identity=identity), dev9001_m4_claim=PIN)


@pytest.mark.parametrize("mutation", [
    lambda item: item.update(RestartCount=1),
    lambda item: item["State"].update(Paused=True),
    lambda item: item["Config"]["Labels"].update({"com.nexpoly.gpu.registration": "backend-dev"}),
    lambda item: item["Config"]["Env"].append("CUDA_MPS_PIPE_DIRECTORY=/tmp/x"),
    lambda item: item["Config"]["Env"].append("NVIDIA_VISIBLE_DEVICES=" + GPU0),
    lambda item: item["Config"]["Env"].__setitem__(3, "NVIDIA_VISIBLE_DEVICES=all"),
    lambda item: item["Config"]["Env"].__setitem__(3, "NVIDIA_VISIBLE_DEVICES=" + GPU1),
    lambda item: item["Config"]["Env"].__setitem__(4, "CUDA_VISIBLE_DEVICES=1"),
    lambda item: item["Config"]["Env"].pop(0),
    lambda item: item["Config"]["Env"].pop(1),
    lambda item: item["HostConfig"].update(Privileged=True),
    lambda item: item["HostConfig"].update(Devices=["/dev/nvidia1"]),
    lambda item: item["Mounts"][0].update(Source="/dev/nvidia1"),
    lambda item: item["HostConfig"].update(DeviceRequests=[]),
    lambda item: item["HostConfig"]["DeviceRequests"].append({}),
    lambda item: item["HostConfig"]["DeviceRequests"][0].update(DeviceIDs=["0"]),
    lambda item: item["HostConfig"]["DeviceRequests"][0].update(DeviceIDs=[GPU0, GPU1]),
    lambda item: item["HostConfig"]["DeviceRequests"][0].update(DeviceIDs=[GPU1]),
    lambda item: item["HostConfig"]["DeviceRequests"][0].update(Count=-1),
    lambda item: item["HostConfig"]["DeviceRequests"][0].update(Count=False),
    lambda item: item["HostConfig"]["DeviceRequests"][0].update(Options={"extra": "1"}),
])
def test_foreign_mixed_all_or_contradictory_declaration_never_becomes_free(mutation):
    item = m4()
    mutation(item)
    with pytest.raises(server.BrokerError):
        server.query_docker_gpu_claims(run=docker(item), dev9001_m4_claim=PIN)


def test_pinned_container_must_be_present_and_stable_and_cannot_cover_a_second_gpu0():
    second = m4()
    second["State"]["Pid"] += 1
    foreign = m4()
    foreign["Id"] = "b" * 64
    foreign["Config"]["Env"] = []
    for run in (docker(), docker(m4(), second=[second]), docker(m4(), foreign)):
        with pytest.raises(server.BrokerError):
            server.query_docker_gpu_claims(run=run, dev9001_m4_claim=PIN)


def test_cpu_portal_can_name_its_socket_model_without_claiming_a_gpu():
    portal = m4()
    portal["Id"] = "b" * 64
    portal["HostConfig"]["DeviceRequests"] = []
    portal["Config"]["Env"] = [
        "NEXPOLY_DEV9001_RUNTIME=1", "M4_LOCAL_MODEL=qwen2.5-7b-instruct",
        "M4_MODEL_SOCKET=/m4provider/model.sock", "NVIDIA_VISIBLE_DEVICES=void",
        "CUDA_VISIBLE_DEVICES=",
    ]
    (claim,) = server.query_docker_gpu_claims(run=docker(m4(), portal), dev9001_m4_claim=PIN)
    assert claim.container_id == CID
    portal["Config"]["Env"].append("M4_LOCAL_MODEL_QUEUE=1")
    with pytest.raises(server.BrokerError):
        server.query_docker_gpu_claims(run=docker(m4(), portal), dev9001_m4_claim=PIN)


def test_native_gpu1_admissions_cannot_schedule_gpu0_or_mask_other_claims(monkeypatch):
    monkeypatch.setenv("NEXPOLY_GPU1_ONLY_SESSION", "1")
    processes = {GPU0: frozenset({708})}
    policy = server.ExternalReservationPolicy(frozenset(), {}, {})
    mps = server.MpsAuthoritySnapshot(
        frozenset(), frozenset({server.SystemdGpuDeclarer(701, 20, "/mps", frozenset({GPU1}))}),
        frozenset(), True,
    )

    def empty_systemd(command, **kwargs):
        assert command[0] == "systemctl" and "list-units" in command
        return SimpleNamespace(returncode=0, stdout="")

    def inventory(*items):
        monkeypatch.setitem(server.query_docker_gpu_claims.__kwdefaults__, "run", docker(*items))

    monkeypatch.setitem(server.query_systemd_gpu_claims.__kwdefaults__, "run", empty_systemd)
    inventory(m4())
    with pytest.raises(ValueError):
        server.ExternalGpuGuard(policy, dev9001_m4_claim=PIN)
    guard = server.ExternalGpuGuard(
        policy, dev9001_m4_claim=PIN, process_query=lambda: processes,
        mps_authority_query=lambda index, uuid: mps, allow_descriptor_mps_authority=True,
    )

    def busy(index=1, uuid=GPU1, env="dev"):
        return guard(index, uuid, (), server.OwnerIdentity(103, 40, "host"), "backend", env)

    assert busy(0, GPU0) and busy(3, server.EXPECTED_GPU_UUIDS[3]) and busy(env="prod")
    assert not busy()
    processes[GPU1] = frozenset({708})
    assert busy()
    del processes[GPU1]
    foreign = m4()
    foreign["Id"] = "c" * 64
    foreign["Config"]["Env"] = ["NVIDIA_VISIBLE_DEVICES=all"]
    foreign["HostConfig"]["DeviceRequests"] = []
    inventory(m4(), foreign)
    assert busy()
    foreign["Config"]["Env"] = ["NVIDIA_VISIBLE_DEVICES=" + GPU1]
    assert busy()


def test_controller_and_mps_forward_same_pin_only_on_audited_start(monkeypatch, tmp_path):
    monkeypatch.setattr(session, "DEV9001_M4_CLAIM", None)
    monkeypatch.setenv(ENV, PIN)
    monkeypatch.setattr(session, "up_execute", lambda **kwargs: {})
    assert session.main(["up", "--execute", "--direct-start"]) == 2
    assert session.main(["up", "--execute"]) == 0
    controller = session.SessionController(tmp_path / ("run-" + "c" * 32), "a" * 40, "b" * 40)
    controller.root_fd, controller.reservations_fd = 7, 8
    controller.pipe_fd, controller.log_fd, controller.slot_fd = 9, 10, 11
    assert controller._safe_env(NEXPOLY_GPU1_ONLY_SESSION="1")[ENV] == PIN
    assert controller._mps_env("start")[ENV] == PIN
    monkeypatch.setitem(server.query_docker_gpu_claims.__kwdefaults__, "run", docker(m4()))
    assert session._gpu1_docker_claims() == ()
    # Execute the actual inline MPS audit against fake inventory providers.
    source = session.MPS_CONTROL.read_text()
    script = source.split('"$external_reservations" "$expected_uuid" <<\'PY\'\n')[1].split("\nPY\n")[0]
    monkeypatch.setattr(server, "load_external_reservations",
                        lambda path: server.ExternalReservationPolicy(frozenset(), {}, {}))
    monkeypatch.setattr(server, "query_systemd_gpu_claims", lambda: ())
    monkeypatch.setattr("sys.argv", ["-", str(Path("/unused")), GPU1])
    exec(script, {})
    monkeypatch.delenv(ENV)
    with pytest.raises(server.BrokerError):
        exec(script, {})
