"""Exercise the disposable authority's decisions without PostgreSQL, HTTP or Docker."""
import builtins
from collections import namedtuple
from contextlib import contextmanager, nullcontext
import hashlib
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock
from uuid import UUID


SOURCE = Path(__file__).resolve().parents[1] / "ci/dev9001_chain/serve.py"
OWNERS = list("abcdefghijklmnopqrstu")


def authority(root, twenty=True, assistant=False, source=SOURCE):
    # Only this module sees the stand-ins. Do not change sys.path, sys.modules,
    # environment variables or the host's installed versions of optional packages.
    local_os = SimpleNamespace(**vars(os))
    local_os.environ = {"DEV9001_CHAIN_TWENTY": str(int(twenty)), "DEV9001_CHAIN_ASSISTANT": str(int(assistant))}
    local_os.getenv = local_os.environ.get
    deps = dict(os=local_os, sys=SimpleNamespace(path=[]), psycopg=SimpleNamespace(),
                uvicorn=SimpleNamespace(), authority_db=SimpleNamespace(export_members=None, install=None),
                dev9001_registry=SimpleNamespace(ROLES=OWNERS, enrollment=None, plan=None),
                verify_dev9001_authority=SimpleNamespace(AGENT="agent", PARENT="parent", DATABASE="test",
                                                        hash_password=None, portal_app=None, prepare=None))
    deps.update({"task_usage": SimpleNamespace(entitlements=None),
                 "task_usage.entitlement_config": SimpleNamespace(configured_policy=None),
                 "task_usage.entitlement_policy": SimpleNamespace(policy_sha256=None),
                 "task_usage.ledger": SimpleNamespace(metering_enabled=None)})

    def local_import(name, *args):
        return deps[name] if name in deps else builtins.__import__(name, *args)

    module = ModuleType("isolated_authority")
    module.__builtins__ = dict(vars(builtins), __import__=local_import)
    exec(compile(source.read_bytes(), str(source), "exec"), vars(module))
    module.ROOT = root
    return module


Grant = namedtuple("Grant", "owner login ticket live valid", defaults=(True, True))


class Ledger:
    """Represent the rows returned by the real queries, including the disabled control."""
    def __init__(self):
        self.enabled = True
        self.bindings = {u: (u, u != "u", "login-" + u) for u in OWNERS}
        self.grants = {u: Grant(u, "login-" + u, u) for u in OWNERS[:20]}
        self.commits = []
        self.after_update = lambda: None

    @contextmanager
    def transaction(self):
        yield
        self.commits.append({g.owner for g in self.grants.values() if g.live})

    def execute(self, query, params=()):
        if "max_connections" in query:
            return SimpleNamespace(fetchone=lambda: (160, 3))
        if "pg_stat_activity" in query:
            return SimpleNamespace(fetchone=lambda: (12,))
        if "count(redeemed_at)" in query:
            return SimpleNamespace(fetchone=lambda: (len(self.grants), sum(g.valid for g in self.grants.values())))
        if "SELECT environment,enabled" in query:
            return SimpleNamespace(fetchall=lambda: [("dev-9001", self.enabled)])
        if "SELECT b.user_id" in query:
            return SimpleNamespace(fetchall=lambda: list(self.bindings.values()))
        if "SELECT owner_id,login_id" in query and params == ("parent", "agent"):
            return SimpleNamespace(fetchall=lambda: list(self.grants.values()))
        if "SELECT handoff_id, owner_id" in query:
            return [(g.ticket, g.owner, g.login, g.valid, not g.live) for g in self.grants.values()]
        if "UPDATE openscience_m2.workspace_bindings" in query:
            enabled, user = (False, params[0]) if len(params) == 1 else params[:2]
            self.bindings[user] = (user, enabled, self.bindings[user][2])
            if not enabled:
                for key, grant in self.grants.items():
                    if grant.owner == user:
                        self.grants[key] = grant._replace(live=False)
        elif "UPDATE openscience_m2.environments" in query:
            self.enabled = params[0]
            if not self.enabled:
                self.grants = {k: g._replace(live=False) for k, g in self.grants.items()}
        else:
            raise ValueError("Unexpected query")
        self.after_update()
        return SimpleNamespace(rowcount=1)


class AuthorityTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.app = authority(self.root)
        self.db = Ledger()

    def test_assistant_pair_keeps_original_b_until_done(self):
        app = authority(self.root, twenty=False, assistant=True)
        self.db.bindings = {u: self.db.bindings[u] for u in "ab"}
        self.db.grants = {u: self.db.grants[u] for u in "ab"}
        app.wait_for = Mock()
        self.assertEqual(app.control(self.db, OWNERS[:2], None), (2, 2))
        self.assertEqual([call.args[1] for call in app.wait_for.call_args_list], ["revoke-a", "done"])
        self.assertEqual(self.db.commits, [{"b"}, set()])
        self.assertFalse(self.db.enabled)

    def test_twenty_keeps_original_nineteen_until_done(self):
        self.assertEqual((self.app.COUNT, self.app.ACTIVE), (21, 20))
        requests = []
        transfer = self.app.transfer

        def acknowledge(name, data):
            self.assertEqual(self.db.commits, [set(OWNERS[1:20])])
            transfer(name, data)

        def wait(child, step, deadline, sample):
            requests.append(step)
            sample()
            if step == "done":
                self.assertEqual(self.app.read_private(self.root / "revoke-a.ok"), b"1")

        self.app.transfer = acknowledge
        self.app.wait_for = wait
        self.assertEqual(self.app.control(self.db, OWNERS, None), (20, 20))
        self.assertEqual(requests, ["revoke-a", "done"])
        self.assertEqual(self.db.commits, [set(OWNERS[1:20]), set()])
        self.assertFalse(self.db.enabled)

    def test_control_login_required_and_never_enabled_or_issued_a_ticket(self):
        for name, row in (("missing", None), ("enabled", ("u", True, "login-u")),
                          ("duplicate", ("a", False, "login-u"))):
            db = Ledger()
            if row is None:
                del db.bindings["u"]
            else:
                db.bindings["u"] = row
            with self.subTest(name), self.assertRaises(AssertionError):
                self.app.verify_twenty(db, OWNERS, enabled=True, live=OWNERS[:20])
        for bad in (Grant("u", "login-u", "a"), Grant("u", "login-u", "a", False, False),
                    Grant("a", "login-b", "a"), Grant("a", "login-a", "a", True, False)):
            self.db.grants["a"] = bad
            with self.subTest(grant=bad), self.assertRaises(AssertionError):
                self.app.verify_twenty(self.db, OWNERS, enabled=True, live=OWNERS[:20])

    def test_invalid_revocation_or_replaced_ticket_never_acknowledged(self):
        self.app.wait_for = Mock()
        for key, change in (("a", {"live": True}), ("b", {"live": False}), ("b", {"ticket": "new"})):
            db = Ledger()

            def corrupt():
                db.grants[key] = db.grants[key]._replace(**change)

            db.after_update = corrupt
            with self.subTest(key=key, change=change), self.assertRaises(AssertionError):
                self.app.control(db, OWNERS, None)
            self.assertFalse((self.root / "revoke-a.ok").exists())
            self.assertEqual(db.commits, [])

    def test_closure_rejects_surviving_session(self):
        self.app.wait_for = Mock()

        def corrupt():
            if not self.db.enabled:
                self.db.grants["b"] = self.db.grants["b"]._replace(live=True)

        self.db.after_update = corrupt
        with self.assertRaises(AssertionError):
            self.app.control(self.db, OWNERS, None)
        self.assertEqual(self.db.commits, [set(OWNERS[1:20])])

    def test_pair_counts_expired_unspent_ticket_but_requires_fresh_logins(self):
        app = authority(self.root, twenty=False)
        self.assertEqual((app.COUNT, app.ACTIVE), (2, 2))
        for stale in (False, True):
            db = Ledger()
            db.grants = {u: db.grants[u] for u in "ab"}
            db.grants["extra"] = Grant("a", "login-a", "extra", True, False)

            def wait(child, step, deadline):
                if step == "close-all":
                    del db.grants["extra"]
                    db.grants["renewed"] = Grant("a", "renewed", "third")
                if step == "done":
                    db.grants["fresh-a"] = Grant("a", "renewed" if stale else "fresh-a", "fourth")
                    db.grants["fresh-b"] = Grant("b", "fresh-b", "fifth")

            app.wait_for = wait
            app.transfer = Mock()
            if stale:
                with self.assertRaises(AssertionError):
                    app.control(db, OWNERS[:2], None)
            else:
                self.assertEqual(app.control(db, OWNERS[:2], None), (6, 5))
                self.assertEqual(db.commits, [{"b"}, {"b"}, set(), set(), set()])

    def test_request_must_be_private_exact_and_in_order(self):
        child = SimpleNamespace(poll=lambda: None)
        deadline = time.monotonic() + 1
        later = self.root / "open-all.request"
        later.write_bytes(b"1")
        with self.assertRaisesRegex(RuntimeError, "Out-of-order"):
            self.app.wait_for(child, "revoke-a", deadline)
        later.unlink()
        path = self.root / "revoke-a.request"
        for body, mode in ((b"1", 0o644), (b"0", 0o600), (b"1\n", 0o600)):
            path.write_bytes(body)
            path.chmod(mode)
            with self.subTest(body=body, mode=mode), self.assertRaises(AssertionError):
                self.app.wait_for(child, "revoke-a", deadline)
        path.unlink()
        self.app.transfer(path.name, "1")
        self.app.wait_for(child, "revoke-a", deadline)
        os.link(path, later)
        with self.assertRaises(AssertionError):
            self.app.wait_for(child, "revoke-a", deadline)
        with self.assertRaises(FileExistsError):
            self.app.transfer(path.name, "1")

    def test_role_checks_reject_write_access_and_role_overlap(self):
        self.app.os.environ.update({env: role for role, env in self.app.ROLES.items()})

        def connect(role, *, connect_timeout):
            auth = role == "auth"
            login = "m2_" + role
            identity = ("test", login, login, None, False, auth or role == extra_auth, auth)
            grants = [(table, auth, role == writer) for table in ("environments", "workspace_bindings")]
            execute = Mock(side_effect=[SimpleNamespace(fetchone=lambda: identity),
                                        SimpleNamespace(fetchall=lambda: grants)])
            return nullcontext(SimpleNamespace(execute=execute))

        self.app.psycopg.connect = connect
        writer = extra_auth = None
        self.app.check_roles()
        for writer, extra_auth in [("auth", None), ("service", None), (None, "api")]:
            with self.subTest(writer=writer, extra=extra_auth), self.assertRaises(AssertionError):
                self.app.check_roles()

    def test_assistant_roles_reject_partial_access_and_column_drift(self):
        app = authority(self.root, assistant=True)
        app.os.environ.update({env: role for role, env in app.ROLES.items()})

        def connect(role, *, connect_timeout):
            auth = role == "auth"
            login = "m2_" + role
            identity = ("test", login, login, None, False, auth, auth)
            grants = [(table, auth, False) for table in ("environments", "workspace_bindings")]
            updates = [("delegations", ["response_status", "usage_operation_id", "usage_request_id", "used_at"]),
                       ("model_requests", ["budget_date", "created_at", "estimated_tokens", "input_tokens",
                                           "output_tokens", "reason", "settled_at", "state"]),
                       ("operations", [])]
            rows = [[table, True, auth, auth, auth, auth, False, columns if auth else []]
                    for table, columns in updates]
            if role == changed:
                rows[table_index][column] = value
            execute = Mock(side_effect=[SimpleNamespace(fetchone=lambda: identity),
                                        SimpleNamespace(fetchall=lambda: grants),
                                        SimpleNamespace(fetchall=lambda: list(map(tuple, rows)))])
            return nullcontext(SimpleNamespace(execute=execute))

        app.psycopg.connect = connect
        changed = None
        app.check_roles()
        for changed, table_index, column, value in [
            ("api", 0, 3, True), ("service", 0, 4, True), ("service", 1, 5, True),
            ("api", 2, 7, ["owner_id"]), ("auth", 0, 7, []), ("auth", 1, 6, True),
            ("auth", 1, 7, ["input_tokens"]), ("auth", 2, 7, ["owner_id"]),
            ("auth", 0, 1, False), ("auth", 2, 2, False),
        ]:
            with self.subTest(role=changed, table=table_index, column=column), self.assertRaises(AssertionError):
                app.check_roles()


Inference = namedtuple("Inference", "request owner login generation session turn state inputs outputs maximum")


class AssistantReceiptTests(unittest.TestCase):
    def setUp(self):
        self.tg = authority(None, twenty=False, assistant=True, source=SOURCE.with_name("tg.py"))
        self.actors = {u: ("login-" + u, "generation-" + u) for u in "ab"}
        self.proof = dict(members=[
            dict(session="ses_" + u, turn="msg_" + u, chat_session="ses_chat" + u,
                 chat_turn="msg_chat" + u, call="call_" + u, tg_sha256="a"*64) for u in "ab"],
            retained=[dict(session="ses_held", turn="msg_held")],
            running_cancelled=dict(session="ses_running", turn="msg_running"),
            cancelled=dict(session="ses_cancel", turn="msg_cancel"),
            revoked=dict(session="ses_revoke", turn="msg_revoke"))
        self.sessions = self.tg.assistant_turns(self.proof, OWNERS[:2])
        self.rows = [
            Inference(UUID(int=index), owner, *self.actors[owner], session, turn, "actual", 75, 8, 80)
            for index, (session, (owner, turn, kind)) in enumerate(self.sessions.items())
            if kind not in ("cancelled", "revoked")]
        self.assertEqual(self.rows[-1].session, "ses_running")

    def verify(self, rows, receipts=None):
        if receipts is None:
            receipts = {r.request: (r.inputs, r.outputs) for r in rows}
        return self.tg.verify_model_rows(rows, receipts, self.sessions, self.actors)

    def test_all_inference_counted_only_matching_short_request_is_candidate(self):
        running = self.rows[-1]
        rows = self.rows + [running._replace(request=UUID(int=21), outputs=80),
                            self.rows[0]._replace(request=UUID(int=22))]
        report, candidates = self.verify(rows)
        self.assertEqual(candidates, [hashlib.sha256(str(running.request).encode()).hexdigest()[:16]])
        self.assertEqual(report["model_requests"], report["provider_matched"])
        self.assertEqual(report["model_requests"], len(rows))
        self.assertEqual(report["input_tokens"], sum(r.inputs for r in rows))
        self.assertEqual(report["output_tokens"], sum(r.outputs for r in rows))

    def test_missing_or_inconsistent_provider_receipts_rejected(self):
        original = {r.request: (r.inputs, r.outputs) for r in self.rows}
        for changes in [{UUID(int=99): (75, 8)}, {self.rows[0].request: (75, 7)}, {self.rows[0].request: None}]:
            receipts = {k: v for k, v in {**original, **changes}.items() if v is not None}
            with self.subTest(changes=changes), self.assertRaises(RuntimeError):
                self.verify(self.rows, receipts)
        with self.assertRaises(RuntimeError):
            self.verify(self.rows + [self.rows[-1]])

    def test_invalid_actors_missing_turn_or_unsettled_usage_rejected(self):
        for changes in [dict(login="login-a"), dict(generation="old"), dict(session="ses_new"),
                        dict(owner="a", login="login-a", generation="generation-a"), dict(turn="msg_wrong"),
                        dict(state="estimated"), dict(state="released"), dict(outputs=80), dict(outputs=81)]:
            with self.subTest(changes=changes), self.assertRaises(RuntimeError):
                self.verify([*self.rows[:-1], self.rows[-1]._replace(**changes)])
        with self.assertRaises(RuntimeError):
            self.verify(self.rows[:-1])

    def test_cancelled_and_revoked_queue_entries_must_have_no_model_work(self):
        for entry in ("cancelled", "revoked"):
            extra = Inference(UUID(int=20), "a", *self.actors["a"], **self.proof[entry],
                              state="actual", inputs=40, outputs=5, maximum=40)
            with self.subTest(entry=entry), self.assertRaises(RuntimeError):
                self.verify(self.rows + [extra])

    def test_other_turn_in_same_session_rejected_even_with_original_present(self):
        extra = self.rows[0]._replace(request=UUID(int=40), turn="msg_foreign")
        with self.assertRaises(RuntimeError):
            self.verify(self.rows + [extra])

    def test_browser_proof_must_identify_distinct_sessions(self):
        self.proof["running_cancelled"] = self.proof["cancelled"]
        with self.assertRaises(RuntimeError):
            self.tg.assistant_turns(self.proof, OWNERS[:2])


class HttpAssistantGateTests(unittest.TestCase):
    @staticmethod
    def evidence(n):
        import json

        batch, total, label = (1, 2, "AB") if n == 2 else (2, 21, "20")
        verified = f"PASS supervisor verified {n} distinct live owners, idle {total-n}"
        lines = [
            "PASS HTTP dev 9001 original IP, private network",
            f"PASS local offline Qwen2.5-7B-Instruct BF16 verified on one GPU, batch {batch}",
            "PASS pinned M3 gateway, private MCP socket, distinct service identities",
            "PASS fixed assistant image, private workspace peers and local model overlay",
            f"PASS initial {total} direct ext4 mounts, real guard, watchdog, inbox, supervisor and water monitor",
        ]

        def put(name, **data):
            lines.append(name + " " + json.dumps(data))

        if n == 2:
            lines.append("AB portal + assistant UI ready ms [15000,30000]")
            put("AB assistant entry ms", entry=[1500, 1900], editor=[1800, 2000])
        else:
            def dist(ms):
                return dict(n=n, p50=100, p95=ms, max=ms+10)
            put("20 login ms", logins=dist(500), tickets=dist(400), exchanges=dist(3000),
                loginCommonOverlap=40, prepared=dist(30000), entry=dist(1800), editor=dist(2000))
            lines[-1] += " failures []"
            put("Tg RF", workers=8, waiting_capacity="router")
            for role, size in (("app", 24), ("auth", 8), ("service", 8)):
                put("PASS PG pool " + role, pool_max=size, requests_waiting=0, requests_errors=0)
        lines.append(verified)
        for i in range(n):
            put("Assistant Tg", index=i, tool="predict_polymer_properties", calls=1, properties=1,
                args=2, finish="stop", status="completed", smiles=True, tg=True, celsius=True,
                native_c=70.4328, rendered={"location": "ok"}, saved={"location": "ok"})
            lines.append(json.dumps(dict(event="rf_prediction", status=200, slots=min(n, 8))))

        def metric(ms, peak=None):
            return dict(observed=n, p50=ms, p95=ms, max=peak or ms)

        for kind in ("snow", "rf"):
            first = 30000 if kind == "snow" else 45000
            peak = 60000 if n == 2 else 120000
            put("Assistant UI", kind=kind, verified=n, foreign404=n, model_headers_ms=metric(100),
                first_visible_ms=metric(first), visible_answer_ms=metric(60000, peak),
                samples=[dict(index=i, model_headers_ms=100, first_visible_ms=first,
                              visible_answer_ms=peak if i == 0 else 60000) for i in range(n)])
        for i in range(1, 4):
            put("Soak conversation", round=i, verified=n, foreign404=n, model_headers_ms=metric(100),
                first_visible_ms=metric(30000), visible_answer_ms=metric(60000))
        for drain in (90, 40):
            put("Assistant stop", abort_http=200, drain_ms=drain, aborted=True, stopped=False,
                answers=1, errors=["MessageAbortedError"], finish=["missing"])
        put("Assistant revoke", verified=n, revoke_to_verified_ms=30000)
        put("Assistant held-stream checks", held=batch, held_completed=batch, measured_latency=False,
            queued_cancelled=1, queued_revoked=1, cancelled_after_dispatch=1)
        put(label+" PASS assistant signed in and isolated", logins=total, tickets=n, exchanges=n, shared=0)
        put("PG/API/RF cgroup", oom_kill=0)
        for i in range(10*n):
            lines.append(json.dumps(dict(event="local_model_dispatch", request=f"{i:016x}", background=i >= 6*n+1+batch)))
        put("PASS Assistant", owners=n, predictions=n, recall_turns=3*n, queued_cancelled=1, queued_revoked=1,
            input_tokens=6000, output_tokens=1200, model_requests=10*n, provider_matched=10*n)
        return lines + [
            verified, "PASS same workspace generations and credentials through all live assistant turns",
            f"M3 verified {n} owner-bound delegated predictions and settlements",
            f"PASS PG {total} member logins, {n} distinct exchanges, {n-1} live after revoking A",
            f"PASS PG connections sampled_peak 15 max_connections {100 if n == 2 else 160} reserved 3",
            "PG shutdown runner=0 database=0 files=0",
            "PASS PG container exited cleanly with reconciled ticket counts",
            "PASS non-EOS cancellation of running turn matched in PG and provider, elapsed ms 200",
            "M4 provider interrupted before EOS 1", f"M4 provider prefill {10*n} public prefix hits 6 max batch {batch}",
            "PASS initial residents released, guards stopped, mounts detached",
            "PASS removed the test mounts, containers, private files and temporary databases",
        ]

    def test_pair_twenty_and_supplement_at_thresholds(self):
        from scripts.ci.dev9001_chain.assistant_gate import evaluate

        for mode, n in (("pair", 2), ("twenty", 20), ("entry", 20)):
            result = evaluate(self.evidence(n), mode)
            self.assertEqual(result["errors"], [])
            self.assertEqual(result["editor_p95_ms"], 2000)
            if mode != "entry":
                self.assertEqual(result["stop_drain_ms"], [90, 40])
                self.assertEqual(len(result["waves"]), 5)

    def test_incomplete_duplicate_or_mixed_station(self):
        from scripts.ci.dev9001_chain.assistant_gate import evaluate

        lines = self.evidence(2)
        self.assertTrue(evaluate(lines, "twenty")["errors"])
        self.assertIn("fixture evidence", evaluate(["FIXTURE no model", *lines], "pair")["errors"])
        for prefix in ("PASS HTTP", "PASS local offline", "AB assistant entry", "Assistant stop",
                       "Assistant revoke", "Soak conversation", "M3 verified", "PASS non-EOS", "PASS removed"):
            with self.subTest(prefix=prefix):
                i = next(i for i, line in enumerate(lines) if line.startswith(prefix))
                self.assertTrue(evaluate(lines[:i]+lines[i+1:], "pair")["errors"])
                self.assertTrue(evaluate(lines[:i+1]+lines[i:], "pair")["errors"])

    def test_gate_rejects_bad_timings_queue_outcomes_and_accounting(self):
        from scripts.ci.dev9001_chain.assistant_gate import evaluate

        text = "\n".join(self.evidence(20))
        for old, new in (
            ('"first_visible_ms": 30000', '"first_visible_ms": null'),
            ('"visible_answer_ms": 120000', '"visible_answer_ms": 120001'),
            ('"index": 0', '"index": 1'), ('"foreign404": 20', '"foreign404": 19'),
            ('"round": 3', '"round": 2'), ('"aborted": true', '"aborted": false'),
            ('"request": "0000000000000001"', '"request": "0000000000000000"'),
            ('"background": false', '"background": true'),
            ('"revoke_to_verified_ms": 30000', '"revoke_to_verified_ms": 30001'),
            ('"queued_revoked": 1', '"queued_revoked": 0'), ('"recall_turns": 60', '"recall_turns": 59'),
            ('"provider_matched": 200', '"provider_matched": 199'), ('"status": 200', '"status": 409'),
            ("M4 provider prefill 200", "M4 provider prefill 199"), ("before EOS 1", "before EOS 0"),
        ):
            with self.subTest(old=old):
                self.assertIn(old, text)
                self.assertTrue(evaluate(text.replace(old, new, 1).splitlines(), "twenty")["errors"])

    def test_consistently_reported_slow_waves_and_queue_refusals_still_fail(self):
        from scripts.ci.dev9001_chain.assistant_gate import evaluate

        lines = self.evidence(20)
        for limit in (30000, 45000, 60000, 120000):
            with self.subTest(limit=limit):
                slow = [s.replace(str(limit), str(limit+1)) if s.startswith("Assistant UI ") else s
                        for s in lines]
                self.assertTrue(evaluate(slow, "twenty")["errors"])
        refused = ['{"event":"local_model_rejected","background":true}', *lines]
        self.assertIn("model queue rejection", evaluate(refused, "twenty")["errors"])

    def test_entry_supplement_checks_cold_and_joint_resident_waves(self):
        from scripts.ci.dev9001_chain.assistant_gate import evaluate

        lines = self.evidence(20)
        cold = next(s for s in lines if s.startswith("20 login ms "))
        warm = cold.replace("30000", "10000")
        counts = '20 PASS joint logins and independent handoffs {"logins":61,"tickets":60,"exchanges":60,"shared":0}'
        joint = lines[:2] + [cold, warm, warm, counts] + lines[-7:]
        self.assertEqual(evaluate(joint, "entry")["errors"], [])
        for prior, changed in (("10000", "10001"), ("30000", "30001"), ("2000", "2001"),
                               ("failures []", "failures [1]"), ('"n": 20', '"n": 19')):
            with self.subTest(prior=prior):
                altered = "\n".join(joint).replace(prior, changed, 1)
                self.assertTrue(evaluate(altered.splitlines(), "entry")["errors"])
