"""Pin the direct route to a closed CPU development site; no Docker, SQL or service writes."""

import json
import os
import time
from contextlib import nullcontext
from copy import deepcopy

import pytest

from scripts import dev9001_cutover as c
from scripts.tests import test_dev9001_cutover as switches
from scripts.tests import test_dev9001_release as fixtures

r = c.r
HTTP = "http://114.214.255.154:9001"


class DirectSite(switches.Site):
    def __init__(self):
        super().__init__()
        self.release.update(update_mode=r.DIRECT, parent=HTTP, agent=HTTP, http_dev=True)
        self.inventory["ca_sha256"] = None
        self.inventory["candidate_plan_sha256"] = fixtures.PIN
        c.validate(self.inventory, self.package)
        self.state = c.initial(self, fixtures.PIN)

    def receipt(self, action):
        volumes = {k: {"generation": 7, "filesystem_uuid": v} for k, v in fixtures.MEDIA.items()}
        row = {
            "environment": r.ENV,
            "operation": action,
            "update_mode": r.DIRECT,
            "actor": self.inventory["actor"],
            "status": deepcopy(self.frozen),
            "package_sha256": self.inventory["package_sha256"],
            "all_closed": True,
            "inflight": dict.fromkeys(r.INFLIGHT, 0),
            "scope_sha256": self.release["scope_sha256"],
            "database_id": fixtures.DB,
            "database_oid": self.inventory["database_oid"],
            "observed_us": self.state["frozen_us"],
            "volumes": volumes,
        }
        if action == "deploy":
            row["old_targets"] = fixtures.OLD.copy()
        else:
            row.update(
                compatible=True,
                new_writers_stopped=True,
                accept_cpu_degradation=True,
                deploy_receipt_sha256=self.state["direct_deploy"]["receipt_sha256"],
                legacy_api_id=fixtures.OLD[r.scope.API],
                rollback_web_sha256=fixtures.PIN,
                legacy_socket_check_sha256=r.scope.digest(self.bridge),
            )
        return row


@pytest.fixture
def direct(monkeypatch):
    monkeypatch.setattr(r.disk, "admit", lambda **kw: None)
    return DirectSite()


@pytest.mark.parametrize("role", c.SERVICES)
@pytest.mark.parametrize("status", ["created", "exited"])
def test_direct_candidate_must_never_have_started_before_drain(direct, role, status):
    direct.rows[role].update(status=status, started="earlier")
    with pytest.raises(ValueError, match="already started"):
        c.initial(direct, fixtures.PIN)
    with pytest.raises(ValueError, match="already started"):
        direct.do("drain-old")
    assert not direct.events and direct.current is None


@pytest.mark.parametrize("phase", ["old-draining", "old-off"])
def test_direct_rechecks_candidate_until_deploy(direct, phase):
    direct.do("drain-old")
    if phase == "old-off":
        direct.do("freeze-old")
    previous = direct.events.copy()
    direct.rows[c.BACK].update(status="exited", started="earlier")
    with pytest.raises(ValueError, match="already started"):
        direct.do("deploy" if phase == "old-off" else "freeze-old")
    assert direct.current and direct.events == previous and direct.state["phase"] == phase


def test_direct_rechecks_between_old_service_stops(direct, monkeypatch):
    direct.do("drain-old")
    change = direct.change

    def intervene(role, start):
        change(role, start)
        direct.rows[c.NEW_WORKER].update(status="exited", started="unexpected")

    monkeypatch.setattr(direct, "change", intervene)
    with pytest.raises(ValueError, match="already started"):
        direct.do("freeze-old")
    assert direct.current and direct.events == [("drain", None), ("stop", r.scope.FRONTEND)]
    assert direct.state["changing"] == {"role": r.scope.FRONTEND, "start": False}


def test_direct_no_backup_same_database_switch_and_rollback(direct, monkeypatch):
    monkeypatch.setattr(r, "backup", lambda *a: pytest.fail("unexpected checkpoint"))
    for action in c.ACTIONS:
        direct.do(action)
        assert direct.state["phase"] == c.ACTIONS[action][1]
        assert direct.state["update_mode"] == r.DIRECT and "B0" not in direct.state
    assert direct.state["running"].keys() == c.ROLLBACK
    assert direct.events.count(("accounts", None)) == 2
    assert not any(role in {r.scope.DB, r.scope.FRONTEND} for event, role in direct.events if event == "start")
    assert r.handover("L1", direct.package, fixtures.PIN, None)["authorization"] == "revoke-and-verify"
    l3 = r.handover("L3", direct.package, fixtures.PIN, None)
    assert l3["maintenance"] and l3["restore"] == "unavailable" and not l3["backup_available"]
    assert not l3["restore_database"] and not l3["live_changes"]


@pytest.mark.parametrize(
    "bad",
    [
        {"update_mode": True},
        {"update_mode": "none"},
        {"update_mode": None},
        {"environment": "prod"},
        {"mode": "gpu"},
        {"existing_volumes": 0},
        {"existing_volumes": 21.0},
        {"http_dev": False},
        {"parent": HTTP[:-1] + "0"},
        {"agent": HTTP[:-2] + "11"},
    ],
)
def test_direct_mode_only_for_exact_cpu_site(direct, bad):
    direct.release.update(bad)
    with pytest.raises(ValueError):
        c.validate(direct.inventory, direct.package)


def test_direct_mode_cannot_be_inferred_from_missing_backup_or_changed_on_retry(direct):
    evidence = direct.prepare()
    standard = deepcopy(direct.package)
    del standard["release"]["update_mode"]
    with pytest.raises(ValueError):
        r.handover("deploy", standard, fixtures.PIN, evidence)
    del evidence["update_mode"]
    with pytest.raises((KeyError, ValueError)):
        r.handover("deploy", standard, fixtures.PIN, evidence)
    with pytest.raises(ValueError):
        c.check_mode(direct.state, standard["release"])
    with pytest.raises(ValueError):
        c.check_mode({"B0": fixtures.PIN}, direct.release)
    approval = {
        "action": "deploy",
        "state_sha256": r.scope.digest(direct.state),
        "inventory_sha256": fixtures.PIN,
        "receipt_sha256": fixtures.PIN,
        "expires": int(time.time()) + 60,
    }
    with pytest.raises(ValueError):
        c.authorize(approval, "deploy", direct.state, fixtures.PIN, fixtures.PIN)


@pytest.mark.parametrize(
    "path,value",
    [
        (("B0",), {}),
        (("B1",), None),
        (("update_mode",), "backup"),
        (("database_oid",), 13),
        (("database_oid",), True),
        (("database_id",), fixtures.PIN),
        (("observed_us",), 1),
        (("observed_us",), 2**62),
        (("volumes", "u", "generation"), -1),
        (("volumes", "u", "generation"), False),
        (("volumes", "a", "filesystem_uuid"), fixtures.MEDIA["u"]),
        (("all_closed",), False),
        (("inflight", "workers"), 0),
        (("inflight", "writers"), 1),
        (("inflight", "rf_running"), 1),
        (("status", "active_jobs", "monomer_md"), 1),
        (("old_targets", r.scope.API), fixtures.DB),
    ],
)
def test_direct_blocks_inconsistent_deploy_evidence(direct, path, value):
    row = direct.prepare()
    node = row
    for k in path[:-1]:
        node = node[k]
    node[path[-1]] = value
    with pytest.raises((ValueError, r.ReleaseError)):
        direct.do("deploy", row)
    assert direct.current and not direct.state["running"]


@pytest.mark.parametrize(
    "bad",
    [
        {"compatible": False},
        {"new_writers_stopped": False},
        {"accept_cpu_degradation": False},
        {"legacy_api_id": fixtures.DB},
        {"legacy_socket_check_sha256": fixtures.PIN},
        {"deploy_receipt_sha256": fixtures.PIN},
        {"database_oid": 13},
        {"rollback_web_sha256": "d" * 64},
        {"B1": {}},
        {"parent_b0_sha256": fixtures.PIN},
        {"observed_us": 1},
        {"volumes": {}},
    ],
)
def test_direct_rejects_unrelated_or_incompatible_rollback(direct, bad):
    direct.do("deploy", direct.prepare())
    direct.do("freeze-new")
    row = direct.receipt("L2")
    row.update(bad)
    with pytest.raises(ValueError):
        direct.do("L2", row)
    assert direct.current and not direct.state["running"]


def test_direct_failed_edge_can_park_but_cannot_regress_generation(direct):
    evidence = direct.prepare()
    direct.failure = switches.h.CLOSED
    with pytest.raises(TimeoutError):
        direct.do("deploy", evidence)
    assert direct.state["direct_deploy"]["receipt_sha256"] == r.scope.digest(evidence)
    direct.failure = None
    direct.do("freeze-new")
    row = direct.receipt("L2")
    row["volumes"]["u"]["generation"] -= 1
    with pytest.raises(ValueError):
        direct.do("L2", row)
    row["volumes"]["u"]["generation"] += 2
    direct.do("L2", row)
    assert direct.state["phase"] == "rollback-held" and direct.current


def test_direct_reconciles_park_timeout_with_a_simultaneous_worker_exit(direct):
    direct.do("deploy", direct.prepare())
    direct.failure = c.CLOSED
    with pytest.raises(TimeoutError):
        direct.do("freeze-new")
    direct.rows[c.NEW_WORKER]["status"] = "exited"
    direct.failure = None
    direct.do("freeze-new")
    assert direct.events.count(("stop", c.CLOSED)) == 1
    assert ("stop", c.NEW_WORKER) not in direct.events
    direct.do("L2")
    assert direct.current and direct.state["phase"] == "rollback-held"


def test_park_timeout_keeps_the_interrupted_deploy_pin_inspectable(direct):
    evidence = direct.prepare()
    direct.failure = switches.h.CLOSED
    with pytest.raises(TimeoutError):
        direct.do("deploy", evidence)
    with pytest.raises(TimeoutError):
        direct.do("freeze-new")
    assert direct.state["phase"] == "old-off"
    assert direct.state["pending"]["action"] == "freeze-new"
    c.check_mode(direct.state, direct.release)
    changed = deepcopy(direct.state)
    changed["history"][-1]["receipt_sha256"] = "b" * 64
    with pytest.raises(ValueError, match="receipt changed"):
        c.check_mode(changed, direct.release)
    direct.failure = None
    direct.do("freeze-new")
    c.check_mode(direct.state, direct.release)
    assert direct.current and not direct.state["running"]


@pytest.mark.parametrize("field", ["missing", "pin", "generation", "mode"])
def test_direct_refuses_reopen_on_incomplete_journal(direct, field):
    direct.do("deploy", direct.prepare())
    if field == "missing":
        del direct.state["direct_deploy"]
    elif field == "pin":
        direct.state["direct_deploy"]["receipt_sha256"] = "b" * 64
    elif field == "generation":
        direct.state["direct_deploy"]["generations"]["u"] = False
    else:
        direct.state["B1"] = {}
    with pytest.raises(ValueError):
        direct.do("resume-new")
    assert direct.current and direct.state["phase"] == "new-held"


def test_recheck_frozen_accounts_after_commit_before_accepting_rollback(direct):
    direct.do("deploy", direct.prepare())
    direct.do("freeze-new")
    direct.do("L2")
    direct.failure = "resume"
    with pytest.raises(TimeoutError):
        direct.do("resume-old")
    assert direct.current is None
    direct.failure = "accounts"
    with pytest.raises(ValueError, match="accounts"):
        direct.do("resume-old")
    direct.failure = None
    direct.do("drain-rollback")
    assert direct.current and direct.state["phase"] == "rollback-draining"


def test_direct_closing_is_possible_even_if_deploy_checkpoint_is_lost(direct):
    direct.do("deploy", direct.prepare())
    direct.do("resume-new")
    del direct.state["direct_deploy"]
    direct.do("drain-new")
    direct.do("freeze-new")
    assert direct.current and not direct.state["running"]
    with pytest.raises(ValueError):
        c.check_mode(direct.state, direct.release)


def test_cli_verifies_deploy_receipt_before_reopening_but_never_blocks_parking(direct, tmp_path, monkeypatch):
    import dev9001_candidates

    tmp_path.chmod(0o700)
    direct.inventory["package_sha256"] = fixtures.private(tmp_path / "package.json", direct.package)
    pin = fixtures.private(tmp_path / "inventory.json", direct.inventory)
    args = ["--directory", str(tmp_path), "--inventory-sha256", pin]
    monkeypatch.setattr(c, "lock_path", lambda: tmp_path / "lock")
    monkeypatch.setattr(c, "Host", lambda *_: direct)
    monkeypatch.setattr(dev9001_candidates, "verify_handoff", lambda *args, **kwargs: None)
    monkeypatch.setattr(r.disk, "monitor_direct", lambda *args, **kwargs: nullcontext())
    evidence = direct.prepare()
    direct.do("deploy", evidence)
    direct.state["inventory_sha256"] = pin
    receipt = tmp_path / "deploy.json"
    receipt.write_bytes(json.dumps(evidence, sort_keys=True, separators=(",", ":")).encode())
    receipt.chmod(0o600)

    def apply(action, state):
        c.save(tmp_path / "state.json", state)
        approval = {
            "action": action,
            "update_mode": r.DIRECT,
            "state_sha256": r.scope.digest(state),
            "inventory_sha256": pin,
            "receipt_sha256": None,
            "expires": int(time.time()) + 300,
        }
        auth = fixtures.private(tmp_path / "approval.json", approval)
        return c.main(args + ["--apply", action, "--approval-sha256", auth])

    mask = os.umask(0o077)
    try:
        c.save(tmp_path / "state.json", direct.state)
        assert c.main(args) == 0
        earlier = deepcopy(direct.state)
        earlier["direct_deploy"]["observed_us"] = 1
        assert apply("resume-new", earlier) == 1
        older = deepcopy(direct.state)
        older["direct_deploy"]["generations"]["u"] = 0
        assert apply("resume-new", older) == 1
        receipt.write_bytes(receipt.read_bytes() + b"\n")
        assert apply("resume-new", direct.state) == 1
        receipt.unlink()
        assert apply("resume-new", direct.state) == 1
        assert direct.current and ("resume", None) not in direct.events
        assert apply("freeze-new", direct.state) == 0
        assert direct.current and not c.running(direct.rows)
    finally:
        os.umask(mask)


def test_direct_capacity_failure_at_first_start_keeps_writers_off(direct):
    evidence = direct.prepare()
    pin = r.scope.digest(evidence)

    class FailingCapacity:
        count = 0

        def check(self, *, remaining_docker_bytes=0):
            self.count += 1
            if self.count == 3:
                assert remaining_docker_bytes == 1024**3
                raise r.disk.DiskError("capacity changed before start")

    with pytest.raises(r.disk.DiskError, match="before start"):
        c.execute(
            direct,
            deepcopy(direct.state),
            "deploy",
            {"expires": int(time.time()) + 60},
            evidence,
            pin,
            lambda state: setattr(direct, "state", deepcopy(state)),
            capacity=FailingCapacity(),
        )
    assert direct.current and direct.state["phase"] == "old-off"
    assert not direct.state["running"] and not any(action == "start" for action, _ in direct.events)
    assert direct.state["changing"]["role"] == switches.h.NEW_API
    direct.do("deploy", evidence)
    assert direct.state["phase"] == "new-held" and direct.current
