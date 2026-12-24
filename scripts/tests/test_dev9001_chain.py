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
