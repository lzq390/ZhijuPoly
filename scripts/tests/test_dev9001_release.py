"""No Docker access, real login material, live databases or service changes."""
from copy import deepcopy
from hashlib import sha256
import json
from uuid import UUID

import pytest

from scripts import dev9001_release as r
from release_controller import ACTIVE_JOB_CATEGORIES_V5

REV = "a" * 40
TREE = "b" * 40
PIN = "c" * 64
OLD = {k: str(i) * 64 for i, k in enumerate(r.scope.TARGETS, 1)}
DB = "4" * 64
MEDIA = {k: str(UUID(int=i)) for i, k in enumerate(r.runtime.ROLES, 22)}


def ticket():
    return dict(environment=r.ENV, revision=REV, tree=TREE, parent="https://app.lab.example.org:9001",
                agent="https://agent.lab.example.org:9001", scope_sha256=PIN, mode="cpu", existing_volumes=21,
                policy_file_sha256=PIN, plan_sha256=PIN, web_sha256=PIN,
                images=dict.fromkeys(r.SERVICES, "sha256:" + PIN))


def package():
    return dict(environment=r.ENV, release=ticket(), default="closed", media_sha256=r.scope.digest(MEDIA),
                old=dict(targets=OLD.copy(), observe_only={r.scope.DB: DB}))


def backup(kind, cutoff):
    return dict(kind=kind, cutoff=cutoff, revision=REV,
                domains={k: dict(cutoff=cutoff, sha256=PIN) for k in r.DOMAINS},
                volumes={k: dict(cutoff=cutoff, sha256=PIN, filesystem_uuid=v, generation=2) for k,v in MEDIA.items()})


def receipt(operation):
    status = dict(active_jobs_schema_version=5, active_jobs=dict.fromkeys(ACTIVE_JOB_CATEGORIES_V5, 0),
                  active_total=0, drain=dict(enabled=True, release_sha=REV, activated_by="release"))
    row = dict(operation=operation, environment=r.ENV, scope_sha256=PIN, package_sha256=PIN,
               actor="release", status=status, inflight=dict.fromkeys(r.INFLIGHT, 0), all_closed=True,
               B0=backup("B0", 1000), old_targets=OLD.copy())
    if operation == "L2":
        row.update(B1=backup("B1", 2000), parent_b0_sha256=r.scope.digest(row["B0"]),
                   rollback_web_sha256=PIN, legacy_socket_check_sha256=PIN, legacy_api_id=OLD[r.scope.API],
                   compatible=True, new_writers_stopped=True, accept_cpu_degradation=True)
    return row


def private(path, data):
    raw = json.dumps(data).encode()
    path.write_bytes(raw)
    path.chmod(0o600)
    return sha256(raw).hexdigest()


def test_assemble_binds_real_validators_without_emitting_owner_rows(tmp_path, monkeypatch):
    plan = dict(environment=r.ENV, deployment="b" * 32, backing_uuid=str(UUID(int=800)),
                low_mib=32768, recover_mib=36864, max_active=20, owners={
                    k: dict(environment=r.ENV, user_id=str(UUID(int=100+i)), workspace=f"{i:032x}",
                            uid=210000+i, gid=210000+i, filesystem_uuid=uuid)
                    for i, (k, uuid) in enumerate(MEDIA.items())})
    policy = json.loads((r.ROOT / "config/examples/entitlements-example-v1.json").read_text())
    args = ticket()
    args["plan_sha256"] = private(tmp_path/"plan", plan)
    args["policy_file_sha256"] = private(tmp_path/"policy", policy)
    live = dict(revision="c"*40, workbench_revision=r.web.ROLLBACK, network_id=PIN,
                targets={k: {"id": v} for k,v in OLD.items()}, dependencies={r.scope.DB: {"id": DB}})
    monkeypatch.setattr(r.web, "source_revision", lambda: REV)
    monkeypatch.setattr(r.web, "git", lambda *cmd: TREE.encode() if cmd[0] == "rev-parse" else b"")
    seen = []
    monkeypatch.setattr(r.web, "verify", lambda *v, http_dev=False: seen.append((*v, http_dev)))
    monkeypatch.setattr(r.scope, "verify", lambda *a, **kw: live)
    monkeypatch.setattr(r.scope, "run", lambda *cmd: f"{cmd[-1]} {REV} {TREE}")

    def prepare():
        return r.assemble(args, tmp_path, tmp_path / "web", tmp_path/"plan", tmp_path/"policy")

    with pytest.raises(ValueError, match="Example policy"):
        prepare()
    policy.update(example=False, version="unit-test-v1")
    args["policy_file_sha256"] = private(tmp_path/"policy", policy)
    with pytest.raises(ValueError, match="roster or control"):
        prepare()
    owners = [row["user_id"] for row in plan["owners"].values()]
    policy["version"] = r.dev9001_policy_version(owners=owners[:-1], control=owners[-1])
    args["policy_file_sha256"] = private(tmp_path/"policy", policy)
    output = prepare()
    assert seen[-1] == (tmp_path / "web", args["parent"], args["agent"], PIN, False)
    assert output["default"] == "closed" and not output["gpu_granted"] and not output["activation_permitted"]
    assert output["media_sha256"] == r.scope.digest(MEDIA)
    assert set(output["edge"]) == {"closed", "rollback"}
    assert "9011" not in json.dumps(output["edge"]) and "router.sock" not in json.dumps(output["edge"])
    assert all("NVIDIA_VISIBLE_DEVICES" in env and env["NVIDIA_VISIBLE_DEVICES"] == "void"
               for env in output["environment_fragments"].values())
    assert not any(item["user_id"] in json.dumps(output) for item in plan["owners"].values())
    assert output["policy_sha256"] == r.policy_sha256(policy)
    https = dict(args)
    args.update(parent="http://114.214.255.154:9001", agent="http://114.214.255.154:9001")
    with pytest.raises(ValueError):
        prepare()
    args["http_dev"] = True
    http = prepare()
    assert seen[-1] == (tmp_path / "web", args["parent"], args["agent"], PIN, True)
    assert http["default"] == "closed" and not http["activation_permitted"]
    assert http["router"]["http_dev"] is True
    for key in ("backend", "gateway", "router"):
        assert http["environment_fragments"][key]["OPENSCIENCE_DEV9001_HTTP"] == "1"
    assert http["environment_fragments"]["backend"]["AUTH_COOKIE_SECURE"] == "false"
    assert http["environment_fragments"]["supervisor"]["NEXPOLY_DEV9001_ADMISSION_PROBE"] == "1"
    assert "NEXPOLY_DEV9001_ADMISSION_PROBE" not in output["environment_fragments"]["supervisor"]
    assert all("listen 9001 default_server" in value and "ssl" not in value and
               "router.sock" not in value for value in http["edge"].values())
    args["update_mode"] = r.DIRECT
    args["images"] = {key: args["images"][key] for key in r.DIRECT_SERVICES}
    direct = prepare()
    assert direct["release"]["update_mode"] == r.DIRECT
    assert direct["default"] == "closed" and not direct["activation_permitted"]
    args.clear()
    args.update(https)
    policy["version"] = r.dev9001_policy_version(owners=owners[1:], control=owners[0])
    args["policy_file_sha256"] = private(tmp_path/"policy", policy)
    with pytest.raises(ValueError, match="roster or control"):
        prepare()
    args["images"]["worker"] = "latest"
    with pytest.raises(ValueError, match="Mutable"):
        prepare()


def test_emergency_closure_needs_no_gpu_or_backup():
    result = r.handover("L1", package(), PIN, None)
    assert "router.sock" not in result["edge"] and "authority.sock" not in result["edge"]
    assert not result["resume"] and not result["live_changes"]
    l3 = r.handover("L3", package(), PIN, None)
    assert l3["maintenance"] and l3["restore"] == "independent-target-only" and "edge" not in l3


def test_closed_handover_never_restarts_the_database():
    result = r.handover("deploy", package(), PIN, receipt("deploy"))
    assert result["variant"] == "closed" and result["maintenance"] and not result["resume"]
    assert DB not in result["old_targets"].values()
    row = receipt("L2")
    rollback = r.handover("L2", package(), PIN, row)
    assert rollback["legacy_start_order"] == [OLD[k] for k in (r.scope.API, r.scope.BATCH)]
    assert rollback["keep_stopped"] == OLD[r.scope.FRONTEND]
    assert "/www/rollback" in rollback["edge"] and "9011" not in rollback["edge"]
    assert rollback["cpu_degraded"] and not rollback["restore_database"] and not rollback["resume"]


def test_first_install_must_explicitly_pin_an_empty_baseline():
    pkt, row = package(), receipt("deploy")
    row["B0"]["volumes"] = {}
    with pytest.raises(ValueError):
        r.handover("deploy", pkt, PIN, row)
    pkt["release"]["existing_volumes"] = 0
    assert r.handover("deploy", pkt, PIN, row)["maintenance"]


@pytest.mark.parametrize("path,bad", [
    (("environment",), "prod"), (("package_sha256",), "a"*64), (("actor",), "other"),
    (("all_closed",), 1), (("inflight","rf_queued"), True), (("inflight","worker_locks"), 1),
    (("status","active_jobs_schema_version"), 4), (("status","active_jobs","monomer_md"), 1),
    (("B0","domains","roles","cutoff"), 1001), (("B0","domains","objects","sha256"), "short"),
    (("B1","volumes","u","generation"), 1), (("B1","volumes","a","filesystem_uuid"), MEDIA["u"]),
    (("B1","volumes","b","filesystem_uuid"), str(UUID(int=9))),
    (("B1","volumes"), {}), (("B1","kind"), "B0"), (("B1","cutoff"), 999),
    (("compatible",), False), (("new_writers_stopped",), False),
    (("parent_b0_sha256",), "5"*64), (("accept_cpu_degradation",), False),
    (("legacy_socket_check_sha256",), ""), (("legacy_api_id",), DB),
    (("rollback_web_sha256",), "0"*64),
])
def test_l2_blocks_inconsistent_recovery_inputs(path, bad):
    row = receipt("L2")
    current = row
    for k in path[:-1]:
        current = current[k]
    current[path[-1]] = bad
    with pytest.raises((ValueError, r.ReleaseError)):
        r.handover("L2", package(), PIN, row)


def test_wrong_target_rejected_even_with_matching_receipt():
    pkt, row = package(), receipt("deploy")
    pkt["old"]["targets"][r.scope.BATCH] = DB
    row["old_targets"] = deepcopy(pkt["old"]["targets"])
    with pytest.raises(ValueError):
        r.handover("deploy", pkt, PIN, row)


def test_cli_uses_frozen_private_input_and_hides_rejected_bytes(tmp_path, capsys):
    package_file = tmp_path / "bundle"
    pin = private(package_file, package())
    args = ["L1", "--package", str(package_file), "--package-sha256", pin]
    assert r.main(args) == 0
    assert json.loads(capsys.readouterr().out)["resume"] is False
    package_file.write_text("private-corrupt-data")
    assert r.main(args) == 1
    output = capsys.readouterr()
    assert not output.out and "private-corrupt-data" not in output.err
