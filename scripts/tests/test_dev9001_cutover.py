"""Exercise the actual switch state machine with no engine, user service or database."""
from copy import deepcopy
import json
import os
from pathlib import Path
import time

import pytest

from scripts import dev9001_cutover as c
import dev9001_host as h
from scripts.tests import test_dev9001_release as fixtures

PIN = fixtures.PIN
S = c.scope
T = fixtures.REV


def test_resumed_preflight_rejects_clean_repaired_or_different_live_source_swaps(monkeypatch):
    root = Path("/old")
    clean = {"revision": S.nav.OLD_API, "tree": S.nav.OLD_TREE}
    repair = dict(clean, legacy_navigation_sha256="1" * 64)
    for frozen in (clean, repair):
        baseline = dict(frozen, mode="cpu", workbench_revision=S.nav.OLD_UI)
        for actual in (clean, repair, dict(repair, legacy_navigation_sha256="2" * 64),
                       dict(frozen, revision="e" * 40), dict(frozen, tree="f" * 40)):
            def source(directory, mode, overlay):
                assert (directory, mode, overlay) == (root, "cpu", S.nav.OLD_UI)
                return actual
            monkeypatch.setattr(h.scope, "live_source", source)
            if actual == frozen:
                h.check_live_source(root, baseline)
            else:
                with pytest.raises(ValueError, match="Legacy source changed"):
                    h.check_live_source(root, baseline)


class Site:
    def __init__(self):
        self.package = fixtures.package()
        self.package.update(activation_permitted=False, gpu_granted=False)
        self.package["old"]["network_id"] = PIN
        self.release = self.package["release"]
        self.base = dict(project=S.PROJECT, mode="cpu", network_id=PIN,
                         targets={k: {"started": "original", "id": v} for k, v in fixtures.OLD.items()},
                         dependencies={S.DB: {"id": fixtures.DB}})
        self.release["scope_sha256"] = S.digest(self.base)
        self.inventory = dict(scope=self.base, dev_root="/test", actor="release", package_sha256=PIN,
                              worker_login="unit_worker",
                              ca_sha256=PIN, control_sha256=PIN, database_oid=12, api_mounts={},
                              protected={"9000": PIN, "9011": PIN},
                              candidates={k: str(i)*64 for i, k in enumerate(h.SERVICES, 5)})
        c.validate(self.inventory, self.package)
        self.rows = {k: dict(status="running" if k in c.OLD else "created", health="healthy",
                             started="original" if k in c.OLD else "0001-01-01T00:00:00Z")
                     for k in c.OLD | c.NEW | {h.BACK}}
        self.events = []
        self.bridge = {"adapter": "unit"}
        self.current = None
        self.failure = None
        self.active = 0
        self.state = c.initial(self, PIN)

    def preflight(self, first):
        pass

    def containers(self):
        return self.rows

    def smoke(self, edge):
        assert self.rows[edge]["status"] == "running"
        self.events.append(("test", edge))
        if self.failure == "smoke":
            raise ValueError("smoke")

    def worker_stopped(self):
        assert not c.running(self.rows).keys() & {h.NEW_WORKER, S.BATCH}

    def worker_ready(self, worker, resumed=False):
        assert self.rows[worker]["status"] == "running"
        assert not resumed or self.current is None
        self.events.append(("heartbeat" if resumed else "lease", worker))
        if resumed and self.failure == "heartbeat":
            raise TimeoutError

    def bridge_up(self, start=False):
        assert self.rows[S.API]["status"] == "running"
        self.events.append(("bridge", start))

    def rollback_accounts(self):
        assert self.rows[S.API]["status"] == "running"
        if not self.current:
            assert self.state["pending"]["action"] == "resume-old"
            assert self.state["transaction"]["after"] == self.current_drain()
        self.events.append(("accounts", None))
        if self.failure == "accounts":
            raise ValueError("accounts")

    def change(self, role, start):
        assert self.current
        assert role != S.DB and not (start and role == S.FRONTEND)
        assert start != (role in c.running(self.rows, parking=not start))
        self.rows[role].update(status="running" if start else "exited", started="after")
        self.events.append(("start" if start else "stop", role))
        c.running(self.rows, parking=not start)
        if self.failure == role:
            raise TimeoutError

    def current_drain(self):
        return deepcopy(self.current) or {"enabled": False}

    def fence(self, expected, *, action=None, actor=None, closed=False, checkpoint=None):
        before = self.current_drain()
        if expected != self.current:
            raise ValueError("Lost drain")
        if action == "drain":
            self.current = dict(activated_at="time", updated_at="change", activated_by=actor, release_sha=T,
                                enabled=True)
        if action == "resume":
            assert closed and self.current
            self.current = None
        if action:
            checkpoint(before, self.current_drain())
            self.events.append((action, None))
            if self.failure == action:
                raise TimeoutError

    def status(self, role):
        assert self.rows[role]["status"] == "running"
        status = fixtures.receipt("deploy")["status"]
        status["drain"] = deepcopy(self.current) or {"enabled": False}
        status["active_total"] = self.active
        status["active_jobs"]["inflight_api_writes"] = self.active
        return status

    def receipt(self, action):
        evidence = fixtures.receipt(action)
        evidence.update(status=deepcopy(self.frozen), scope_sha256=self.release["scope_sha256"])
        if action == "deploy":
            self.b0 = fixtures.backup("B0", self.state["frozen_us"])
        else:
            evidence.update(B1=fixtures.backup("B1", self.state["frozen_us"]),
                            legacy_socket_check_sha256=S.digest(self.bridge), parent_b0_sha256=S.digest(self.b0))
        evidence["B0"] = deepcopy(self.b0)
        return evidence

    def do(self, action, evidence=None):
        if action.startswith("freeze"):
            self.frozen = self.status(S.API if action == "freeze-old" else h.NEW_API)
        if action in c.START and evidence is None:
            evidence = self.receipt(action)
        pin = S.digest(evidence) if evidence else None
        auth = dict(action=action, state_sha256=S.digest(self.state), inventory_sha256=PIN, receipt_sha256=pin,
                    expires=int(time.time())+300)
        if "update_mode" in self.release:
            auth["update_mode"] = self.release["update_mode"]
        c.authorize(auth, action, self.state, pin, PIN)
        c.execute(self, deepcopy(self.state), action, auth, evidence, pin, lambda s: setattr(self, "state", deepcopy(s)))

    def prepare(self):
        self.do("drain-old")
        self.do("freeze-old")
        return self.receipt("deploy")


@pytest.fixture
def site(monkeypatch):
    monkeypatch.setattr(c.r.disk, "admit", lambda **kw: None)
    return Site()


def test_closed_cutover_and_rollback_never_overlap_writers(site):
    for action in c.ACTIONS:
        site.do(action)
        assert site.state["phase"] == c.ACTIONS[action][1]
        assert site.state["pending"] is None
        assert bool(site.current) == (not action.startswith("resume-"))
    assert site.state["running"].keys() == c.ROLLBACK
    assert [entry for entry in site.events if entry[0] in ("stop", "start", "bridge")] == [
        ("stop", S.FRONTEND), ("stop", S.BATCH), ("stop", S.API),
        ("start", h.NEW_API), ("start", h.NEW_WORKER), ("start", h.CLOSED),
        ("stop", h.CLOSED), ("stop", h.NEW_WORKER), ("stop", h.NEW_API),
        ("start", S.API), ("start", S.BATCH), ("bridge", True), ("start", h.BACK)]
    assert site.events[-2:] == [("heartbeat", S.BATCH), ("drain", None)]
    assert site.events.count(("accounts", None)) == 2


def test_rollback_rechecks_disabled_accounts_before_bridge_and_resumption(site):
    site.prepare()
    site.do("deploy")
    site.do("freeze-new")
    evidence = site.receipt("L2")
    site.failure = "accounts"
    with pytest.raises(ValueError, match="accounts"):
        site.do("L2", evidence)
    assert site.current and ("bridge", True) not in site.events and h.BACK not in site.state["running"]
    site.failure = h.BACK
    with pytest.raises(TimeoutError):
        site.do("L2", evidence)
    # Reconciling a timed-out edge start must not reuse a previous read.
    site.failure = "accounts"
    with pytest.raises(ValueError, match="accounts"):
        site.do("L2", evidence)
    site.failure = None
    site.do("L2", evidence)
    assert site.events.count(("bridge", True)) == 1
    site.failure = "accounts"
    with pytest.raises(ValueError, match="accounts"):
        site.do("resume-old")
    assert site.current and ("resume", None) not in site.events
    site.failure = None
    site.do("resume-old")
    assert site.current is None and site.events.count(("resume", None)) == 1


def test_rollback_uses_only_pinned_api_database_and_stdin_roster(site, tmp_path, monkeypatch):
    from unittest.mock import Mock

    driver = object.__new__(h.Host)
    driver.root, driver.base, driver.inventory = tmp_path, site.base, site.inventory
    driver.ids, driver.release = fixtures.OLD, site.release
    owners, control = list(fixtures.MEDIA.values())[:-1], fixtures.MEDIA["u"]
    monkeypatch.setattr(h.r, "read", lambda path, pin: (path, pin))

    def read_roster(raw, pin):
        assert raw == (tmp_path / "inputs/plan.json", PIN) and pin == PIN
        return frozenset(owners), control

    monkeypatch.setattr(h.r.runtime, "read_roster", read_roster)
    docker = Mock(side_effect=["172.22.0.12", "frozen", "172.22.0.12", ""])
    monkeypatch.setattr(h, "docker", docker)
    driver.rollback_accounts()
    lookup, probe = docker.call_args_list
    assert lookup.args[-1] == fixtures.DB
    assert probe.args == ("exec", "-i", fixtures.OLD[S.API], "python", "-IB", "-c", h.OLD_ACCOUNTS)
    assert json.loads(probe.kwargs["stdin"]) == ["172.22.0.12", 12, sorted(owners) + [control]]
    with pytest.raises(ValueError, match="closure"):
        driver.rollback_accounts()


@pytest.mark.parametrize("target,closed", [(False, True), (True, False), (True, True)])
def test_rollback_auth_probe_is_read_only_and_fails_closed(monkeypatch, capsys, target, closed):
    import io
    import sys
    from unittest.mock import MagicMock, Mock
    from app.auth import schema

    owners = list(fixtures.MEDIA.values())
    ip = "172.22.0.12"
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps([ip, 12, owners])))
    monkeypatch.setenv("AUTH_POSTGRES_DSN", "host=lab-postgres dbname=nexpoly_dev user=auth_login")
    monkeypatch.setattr(h.socket, "gethostbyname", lambda _: ip)
    connect, validate = MagicMock(), Mock()
    monkeypatch.setattr(h.psycopg, "connect", connect)
    monkeypatch.setattr(schema, "validate_runtime_role", validate)
    db = connect.return_value.__enter__.return_value
    db.execute.return_value.fetchone.side_effect = [{"ok": target}, {"ok": closed}]
    if target and closed:
        exec(h.OLD_ACCOUNTS, {})
    else:
        with pytest.raises(SystemExit, match="1"):
            exec(h.OLD_ACCOUNTS, {})
    assert capsys.readouterr().out == ("frozen\n" if target and closed else "")
    assert connect.call_args.kwargs["hostaddr"] == ip
    assert "default_transaction_read_only=on" in connect.call_args.kwargs["options"]
    assert db.execute.call_args_list[0].args[1] == (12, ip, "auth_login")
    if target:
        validate.assert_called_once_with(db, "nexpoly_auth")
        sql, params = db.execute.call_args.args
        assert params == (owners, owners)
        assert "count(*)=21" in sql and "status='disabled'" in sql and "NOT is_system" in sql
        assert "NOT EXISTS" in sql and "revoked_at IS NULL" in sql and "expires_at>statement_timestamp()" in sql
    else:
        validate.assert_not_called()
        assert db.execute.call_count == 1


@pytest.mark.parametrize("rollback", [False, True])
@pytest.mark.parametrize("failure", ["resume", "heartbeat", "smoke", None])
def test_reclose_after_failed_or_unconfirmed_resume(site, rollback, failure):
    site.prepare()
    site.do("deploy")
    if rollback:
        site.do("freeze-new")
        site.do("L2")
    action = "resume-old" if rollback else "resume-new"
    site.failure = failure
    if failure:
        with pytest.raises((TimeoutError, ValueError)):
            site.do(action)
    else:
        site.do(action)
    assert bool(site.current) == (failure == "smoke")
    writes = site.events.count(("drain", None))
    for role in ((S.BATCH, h.BACK) if rollback else (h.NEW_WORKER, h.CLOSED)):
        site.rows[role]["health"] = "unhealthy"
    site.active = 1
    site.do("drain-rollback" if rollback else "drain-new")
    assert site.current and site.events.count(("drain", None)) == writes + (failure != "smoke")
    assert site.state["phase"] == ("rollback-draining" if rollback else "new-draining")
    if not rollback:
        with pytest.raises(ValueError):
            site.do("freeze-new")
        site.active = 0
        site.do("freeze-new")
        assert site.state["phase"] == "new-off"


def test_interrupted_resume_cannot_adopt_intervening_write_epoch(site, monkeypatch):
    site.prepare()
    site.do("deploy")
    site.failure = "heartbeat"
    with pytest.raises(TimeoutError):
        site.do("resume-new")
    before = deepcopy(site.state)
    monkeypatch.setattr(site, "current_drain", lambda: {"enabled": False, "updated_at": "other"})
    with pytest.raises(ValueError):
        site.do("drain-new")
    assert site.state == before and site.current is None


def test_reclose_allows_only_a_known_worker_exit(site):
    site.prepare()
    site.do("deploy")
    site.do("resume-new")
    worker = site.rows[h.NEW_WORKER]
    previous = worker["started"]
    worker.update(status="exited", started="other")
    with pytest.raises(ValueError, match="Unrelated exit"):
        site.do("drain-new")
    worker["started"] = previous
    site.do("drain-new")
    site.do("freeze-new")
    assert site.current and not site.state["running"]
    assert ("stop", h.NEW_WORKER) not in site.events


@pytest.mark.parametrize("role", [h.NEW_WORKER, h.CLOSED])
def test_park_requires_same_generation_for_prior_exit(site, role):
    site.do("deploy", site.prepare())
    site.rows[role].update(status="exited", started="other")
    with pytest.raises(ValueError, match="Unrelated exit"):
        site.do("freeze-new")
    site.rows[role]["started"] = site.state["running"][role]
    site.do("freeze-new")
    assert ("stop", role) not in site.events
    assert site.current and not site.state["running"]
    site.do("L2")
    assert site.state["phase"] == "rollback-held"


def test_worker_exit_between_status_and_stop_during_park(site, monkeypatch):
    site.do("deploy", site.prepare())
    status = site.status

    def read_status(api):
        if site.rows[h.CLOSED]["status"] == "exited":
            site.rows[h.NEW_WORKER]["status"] = "exited"
        return status(api)

    monkeypatch.setattr(site, "status", read_status)
    site.do("freeze-new")
    assert ("stop", h.NEW_WORKER) not in site.events
    assert site.current and not site.state["running"]


def test_drain_waits_for_zero_and_rechecks_owner(site):
    site.active = 1
    site.do("drain-old")
    with pytest.raises(ValueError):
        site.do("freeze-old")
    site.active = 0
    site.current["activated_at"] = "another"
    with pytest.raises(ValueError):
        site.do("freeze-old")
    assert site.events == [("drain", None)]


@pytest.mark.parametrize("bad", ["epoch", "owner", "work", "drain", "activation"])
def test_rejects_unrelated_evidence(site, bad):
    row = site.prepare()
    if bad == "epoch":
        row["B0"] = fixtures.backup("B0", 1)
    if bad == "owner":
        row["actor"] = row["status"]["drain"]["activated_by"] = "unknown"
    if bad == "work":
        row["inflight"]["batch_unsettled"] = 1
    if bad == "drain":
        row["status"]["drain"]["activated_at"] = "other"
    if bad == "activation":
        row["all_closed"] = False
    with pytest.raises(ValueError):
        site.do("deploy", row)
    assert not site.state["running"] and site.current


def test_interrupted_start_only_adopts_intended_step(site):
    row = site.prepare()
    site.failure = h.NEW_API
    with pytest.raises(TimeoutError):
        site.do("deploy", row)
    site.failure = None
    site.rows[S.BATCH].update(status="running")
    with pytest.raises(ValueError):
        site.do("deploy", row)
    site.rows[S.BATCH].update(status="exited")
    site.do("deploy", row)
    assert site.events.count(("start", h.NEW_API)) == 1
    assert site.current


def test_failed_smoke_stays_drained_and_b1_binds_original_backup_and_bridge(site):
    row = site.prepare()
    site.failure = "smoke"
    with pytest.raises(ValueError, match="smoke"):
        site.do("deploy", row)
    with pytest.raises(ValueError):
        site.do("resume-new")
    site.do("freeze-new")
    site.failure = None
    evidence = site.receipt("L2")
    for key in ("B0", "adapter", "cpu"):
        invalid = deepcopy(evidence)
        if key == "adapter":
            invalid["legacy_socket_check_sha256"] = PIN
        if key == "B0":
            invalid["B0"]["domains"]["files"]["sha256"] = "a"*64
            invalid["parent_b0_sha256"] = S.digest(invalid["B0"])
        if key == "cpu":
            invalid["accept_cpu_degradation"] = False
        with pytest.raises(ValueError):
            site.do("L2", invalid)
    assert not c.running(site.rows)
    site.do("L2", evidence)
    assert site.current and site.state["running"].keys() == c.ROLLBACK


def test_resume_cannot_ignore_generation_change(site):
    site.prepare()
    site.do("deploy")
    site.rows[h.NEW_API]["started"] = "other"
    with pytest.raises(ValueError):
        site.do("resume-new")
    assert site.current


def test_control_commit_retries_without_repeating_write(site):
    for action in ("drain-old", "freeze-old", "deploy", "resume-new"):
        sql = action.split("-")[0]
        if sql in ("drain", "resume"):
            site.failure = sql
            with pytest.raises(TimeoutError):
                site.do(action)
            assert site.current_drain() == site.state["transaction"]["after"]
            site.failure = None
        site.do(action)
        if sql in ("drain", "resume"):
            assert site.events.count((sql, None)) == 1
    assert site.state["phase"] == "new-live" and not site.current


def test_intervening_drain_never_adopted(site):
    site.failure = "drain"
    with pytest.raises(TimeoutError):
        site.do("drain-old")
    site.current["activated_at"] = "unrelated"
    with pytest.raises(ValueError):
        site.do("drain-old")
    assert len(site.events) == 1


@pytest.mark.parametrize("failed", [h.NEW_WORKER, h.CLOSED])
def test_failed_candidate_can_be_parked_with_healthy_api(site, failed):
    row = site.prepare()
    site.failure = failed
    with pytest.raises(TimeoutError):
        site.do("deploy", row)
    site.failure = None
    site.rows[failed]["health"] = "unhealthy"
    site.do("freeze-new")
    assert site.current and not c.running(site.rows)
    site.do("L2")
    assert site.state["phase"] == "rollback-held"


@pytest.mark.parametrize("key,value", [("action", "resume-new"), ("state_sha256", "b"*64),
                                       ("inventory_sha256", "b"*64), ("expires", 1), ("expires", 10**12),
                                       ("receipt_sha256", PIN)])
def test_approvals_are_narrow_and_expire(site, key, value):
    approval = dict(action="drain-old", state_sha256=S.digest(site.state), inventory_sha256=PIN,
                    receipt_sha256=None, expires=int(time.time())+300)
    approval[key] = value
    with pytest.raises(ValueError):
        c.authorize(approval, "drain-old", site.state, None, PIN)


def test_checkpoint_is_private_and_cli_never_applies_implicitly(tmp_path, monkeypatch):
    path = tmp_path / "state.json"
    c.save(path, {"phase": "start"})
    c.save(path, {"phase": "last"})
    assert json.loads(c.r.runtime._private(path, 65536)) == {"phase": "last"}
    assert list(tmp_path.iterdir()) == [path]
    argv = ["--directory", str(tmp_path), "--inventory-sha256", PIN]
    monkeypatch.setattr(c, "execute", lambda *args: pytest.fail("unauthorized execution"))
    mask = os.umask(0o077)
    try:
        assert c.main(argv + ["--apply", "deploy"]) == 1
        assert c.main(argv + ["--approval-sha256", PIN]) == 1
    finally:
        os.umask(mask)


def test_switch_limits_legacy_actions_and_old_status_to_loopback(site, monkeypatch):
    driver = object.__new__(h.Host)
    driver.ids = {**fixtures.OLD, **site.inventory["candidates"]}
    commands = []

    def docker(*args, **kwargs):
        commands.append(args)
        if args[0] == "exec":
            return '{"fixture":true}'
        if args[0] == "container":
            return "running healthy"
        return args[-1]

    monkeypatch.setattr(h, "docker", docker)
    for role in (S.FRONTEND, S.DB, "backend-prefix"):
        with pytest.raises(ValueError):
            driver.change(role, True)
    assert commands == []
    driver.change(S.API, False)
    driver.change(S.API, True)
    assert commands[:2] == [("stop", "--time", "-1", fixtures.OLD[S.API]), ("start", fixtures.OLD[S.API])]
    assert driver.status(S.API) == {"fixture": True}
    assert commands[-1][0:2] == ("exec", fixtures.OLD[S.API]) and '"127.0.0.1", 8000' in commands[-1][-1]
    assert "9011" not in repr(commands) and fixtures.DB not in repr(commands)
    driver.root = Path("/private")
    monkeypatch.setattr(h, "request", lambda path, host, **kw: (path, host, kw))
    assert driver.status(h.NEW_API) == ("/internal/deployment/status", "maintenance",
                                       {"uds": Path("/private/control/status.sock"), "forward": False})


def test_identity_does_not_allow_shared_database_or_gpu(site):
    candidate = site.inventory["candidates"]
    candidate[h.CLOSED] = fixtures.DB
    with pytest.raises(ValueError):
        c.validate(site.inventory, site.package)
    candidate[h.CLOSED] = "f"*64
    site.package["gpu_granted"] = True
    with pytest.raises(ValueError):
        c.validate(site.inventory, site.package)


@pytest.mark.parametrize("role", [h.NEW_API, h.NEW_WORKER])
def test_cpu_candidates_pin_disabled_features_and_keep_new_policy(site, role):
    fragments = {"backend": c.r.runtime.required_settings(http_dev=True), "worker": {}, "edge": {}}
    site.package["environment_fragments"] = fragments
    original = deepcopy(fragments)
    flags = h.flags(role, site.package, site.inventory)
    expected = dict(
        GPU_BROKER_ENABLED="false", GPU_BROKER_ENVIRONMENT="dev", GPU_PRELOAD_MODE="lazy",
        NVIDIA_VISIBLE_DEVICES="void", CUDA_VISIBLE_DEVICES="", WEB_CONCURRENCY="1",
        MONOMER_MD_SUBMIT_ENABLED="false", MONOMER_DFT_SUBMIT_ENABLED="false",
        GEN_DEVICE="cpu", GEN_MODEL_ENABLED="false", OCSR_DEVICE="cpu", OCSR_ENABLED="false",
        POLYTAO_DEVICE="cpu", POLYTAO_ENABLED="false", RETRO_DEVICE="cpu", RETRO_MODEL_ENABLED="false",
        MONOMER_POLYMERIZATION_BATCH_ENABLED="true", DEPLOYMENT_DRAIN_ENABLED="true",
        USAGE_METERING_ENABLED="true", USAGE_ENTITLEMENTS_ENABLED="true", USAGE_ENTITLEMENTS_ALLOW_EXAMPLE="false",
    )
    assert expected.items() <= flags.items()
    projected = h.projection(flags)
    for key, value in expected.items():
        assert json.dumps(key) in projected and json.dumps(f"{key}={value}") in projected
    if role == h.NEW_API:
        assert flags["OPENSCIENCE_DEV9001_HTTP"] == "1"
        assert flags["RF_PREDICTION_NUMERIC_PROCESSES"] == "8"
        assert flags["USAGE_ENTITLEMENTS_POLICY_FILE"] == "/run/dev9001/policy.json"
    else:
        assert flags["USAGE_ENTITLEMENTS_POLICY_FILE"] == "/run/policy.json"
    for edge in (h.CLOSED, h.BACK):
        assert h.flags(edge, site.package, site.inventory) == {"NVIDIA_VISIBLE_DEVICES": "void", "CUDA_VISIBLE_DEVICES": ""}
    assert fragments == original


def test_edge_protocol_and_minimal_mounts(site, tmp_path):
    role = h.BACK
    site.package["environment_fragments"] = {"edge": {}}
    flags = h.flags(role, site.package, site.inventory)
    paths = {"/run/dev9001": "rollback", "/run/dev9001/tls": "tls", "/srv/dev9001/www": "web",
             "/etc/nginx/nginx.conf": "rollback.conf"}
    for item in paths.values():
        (tmp_path/item).mkdir()
    binds = [dict(Destination=dest, Type="bind", Source=str(tmp_path/name), RW=False, Propagation="rprivate")
             for dest, name in paths.items()]
    row = dict(id=site.inventory["candidates"][role], image=site.release["images"]["edge"],
               user=f"{os.getuid()}:{os.getgid()}", role=role, pin=PIN, restarts=0, drop=["ALL"],
               name="/dev9001-" + PIN[:12] + "-rollback", command_ok=True, invalid=False,
               flags=[*(f'{k}={v}' for k,v in flags.items()), None], mode="bridge", ports=h.HTTPS,
               nets={"bridge": {}}, status="running", live=h.HTTPS, mounts=binds,
               tmpfs={"/tmp": "rw,nosuid,nodev,size=256m,mode=1777"}, pg_extra="")
    def check(**change):
        return h.check_candidate({**row, **change}, role, site.inventory, site.package, tmp_path)

    assert check() == "running"
    for bad in (dict(mode="host"), dict(live=S.PORTS[S.FRONTEND]), dict(ports={"9000/tcp": []}),
                dict(mounts=binds + [binds[0]]), dict(mounts=[{**m, "RW": True} for m in binds]),
                dict(mounts=[{**m, "Source": "/var/run/docker.sock"} for m in binds]),
                dict(invalid=True), dict(command_ok=False), dict(role=h.CLOSED), dict(tmpfs=None),
                dict(pg_extra="x"), dict(flags=["NVIDIA_VISIBLE_DEVICES=all", None])):
        with pytest.raises(ValueError):
            check(**bad)


    site.release.update(http_dev=True, parent="http://114.214.255.154:9001", agent="http://114.214.255.154:9001")
    with pytest.raises(ValueError):
        c.validate(site.inventory, site.package)
    site.inventory["ca_sha256"] = None
    c.validate(site.inventory, site.package)
    with pytest.raises(ValueError):
        check()
    assert check(mounts=[m for m in binds if m["Destination"] != "/run/dev9001/tls"]) == "running"


def test_http_smoke_is_loopback_only_and_does_not_follow_redirects(site, monkeypatch, tmp_path):
    from unittest.mock import MagicMock
    page = tmp_path / "web/rollback/index.html"
    page.parent.mkdir(parents=True)
    page.write_text("closed")
    calls = []
    redirect = False
    def client(host, port, timeout):
        assert (host, port) == ("127.0.0.1", 9001)
        conn = MagicMock()
        def request(method, path, headers):
            assert headers["Host"] == h.r.edge.LEGACY_HOST
            calls.append(path)
            res = conn.getresponse.return_value.__enter__.return_value
            res.status = 200 if path in ("/index.html", "/health") else 404
            res.getheader.return_value = "/" if redirect else None
            res.read.return_value = b'{"status":"ok"}' if path == "/health" else b"closed"
        conn.request.side_effect = request
        return conn
    monkeypatch.setattr(h.http.client,"HTTPConnection",client)
    site.release.update(http_dev=True, parent="http://114.214.255.154:9001", agent="http://114.214.255.154:9001")
    h.http_probe(tmp_path, site.release, h.BACK)
    assert calls == ["/index.html", "/health", h.r.edge.TICKET, "/internal/deployment/status", "/assistant/"]
    redirect = True
    with pytest.raises(ValueError):
        h.http_probe(tmp_path, site.release, h.BACK)


def test_smoke_pins_local_tls_and_forbids_assistant_and_internal_routes(site, monkeypatch, tmp_path):
    from unittest.mock import MagicMock

    page = tmp_path / "web/rollback/index.html"
    page.parent.mkdir(parents=True)
    page.write_text("fixture\n")
    visits = []

    def fetch(*args):
        assert args[:2] == ("/usr/bin/curl", "-q")
        assert "--insecure" not in args and "-k" not in args
        assert args[args.index("--resolve")+1].endswith(":9001:127.0.0.1")
        visits.append(args[-1])
        if args[-1].endswith("/index.html"):
            return "fixture\n\n200"
        if args[-1].endswith("/health"):
            return '{"status":"ok"}\n200'
        return "\n404"

    monkeypatch.setattr(h, "command", fetch)
    http = MagicMock()
    response = http.return_value.getresponse.return_value.__enter__.return_value
    response.status = 302
    headers = {"Location": site.release["parent"] + "/#", "Cache-Control": "no-store",
               "Referrer-Policy": "no-referrer"}
    response.getheader.side_effect = headers.get
    monkeypatch.setattr(h.http.client, "HTTPConnection", http)
    h.tls_probe(tmp_path, site.release, h.BACK)
    http.assert_called_once_with("127.0.0.1", 9001, timeout=8)
    http.return_value.request.assert_called_once_with(
        "GET", "/", headers={"Host": "114.214.255.154:9001", "Connection": "close"})
    assert len(visits) == 5 and visits[-1] == site.release["agent"] + "/"
    with monkeypatch.context() as patch:
        patch.setitem(headers, "Location", site.release["agent"] + "/#")
        with pytest.raises(ValueError, match="bookmark"):
            h.tls_probe(tmp_path, site.release, h.BACK)
    page.write_text("different")
    with pytest.raises(ValueError):
        h.tls_probe(tmp_path, site.release, h.BACK)


def test_worker_cannot_borrow_another_process_lock(site, monkeypatch):
    from contextlib import nullcontext
    driver = object.__new__(h.Host)
    driver.ids = site.inventory["candidates"]
    driver.connection = lambda: nullcontext(None)
    driver.worker_lease = lambda _: 1
    driver.lock_holders = lambda: {100}
    monkeypatch.setattr(h.time, "sleep", lambda _: None)
    calls = []

    def docker(*args):
        calls.append(args)
        return "PID\n200\n"

    monkeypatch.setattr(h, "docker", docker)
    with pytest.raises(TimeoutError):
        driver.worker_ready(h.NEW_WORKER)
    assert not any(call[0]=="exec" for call in calls)
    driver.lock_holders = lambda: {200}
    driver.worker_ready(h.NEW_WORKER)
    assert calls[-1][:2] == ("exec", driver.ids[h.NEW_WORKER])


def test_cli_read_only_then_one_authorized_transition(site, tmp_path, monkeypatch, capsys):
    tmp_path.chmod(0o700)
    site.inventory["package_sha256"] = fixtures.private(tmp_path/"package.json", site.package)
    pin = fixtures.private(tmp_path/"inventory.json", site.inventory)
    args = ["--directory", str(tmp_path), "--inventory-sha256", pin]
    monkeypatch.setattr(c, "lock_path", lambda: tmp_path/"lock")
    monkeypatch.setattr(c, "Host", lambda *_: site)
    mask = os.umask(0o077)
    try:
        assert c.main(args) == 0
        data = json.loads(capsys.readouterr().out)
        assert data["applied"] is None and not site.events and not (tmp_path/"state.json").exists()
        approval = {"action": "drain-old", "state_sha256": data["state_sha256"], "inventory_sha256": pin,
                    "receipt_sha256": None, "expires": int(time.time())+300}
        args += ["--apply", "drain-old", "--approval-sha256", fixtures.private(tmp_path/"approval.json", approval)]
        assert c.main(args) == 0
        assert json.loads(capsys.readouterr().out)["phase"] == "old-draining"
        assert c.main(args) == 1
        assert site.events == [("drain", None)]
    finally:
        os.umask(mask)


def test_bridge_socket_checks_peer_before_sending_http():
    import socket
    import tempfile
    from threading import Thread
    with tempfile.TemporaryDirectory(dir="/tmp") as root, socket.socket(socket.AF_UNIX) as sock:
        path = Path(root)/"platform.sock"
        sock.bind(str(path))
        sock.settimeout(5)
        sock.listen(2)
        received = []

        def reply():
            for _ in range(2):
                conn, _ = sock.accept()
                with conn:
                    body = conn.recv(4096)
                    received.append(body)
                    if body:
                        conn.sendall(b'HTTP/1.1 200 OK\r\nContent-Length: 15\r\n\r\n{"status":"ok"}')

        thread = Thread(target=reply)
        thread.start()
        with pytest.raises(ValueError):
            h.request("/health", "portal.lab:9001", uds=path, peer_pid=os.getpid()+1)
        assert h.request("/health", "portal.lab:9001", uds=path, peer_pid=os.getpid()) == {"status":"ok"}
        thread.join(5)
        assert received[0] == b"" and b"X-Forwarded-Proto: https" in received[1]
