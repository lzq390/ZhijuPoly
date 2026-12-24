"""Offline installer checks. The disposable PG16 integration exercises the SQL itself."""
from hashlib import sha256
import unittest
from unittest.mock import MagicMock, Mock, patch
from uuid import uuid4

import authority_db as db


TARGET = ("nexpoly_dev9001_test", None, "m2_admin", "m2_admin", "on", 16)
LEDGER = [(r["version"], r["checksum"]) for r in db.registered_retrosynthesis_ledger()]


def result(value):
    cursor = Mock()
    cursor.fetchone.return_value = cursor.fetchall.return_value = value
    return cursor


class Installer(unittest.TestCase):
    def test_pinned_scripts_share_one_outer_transaction(self):
        self.assertEqual([v for v, _ in db.EXTENSIONS], ["0001_workspace_access", "0002_membership_revocation"])
        for entry in db.EXTENSIONS:
            body = db._script(*entry)
            self.assertNotIn("BEGIN;", body)
            self.assertNotIn("COMMIT;", body)
            self.assertIn("SECURITY DEFINER SET search_path = pg_catalog", body)
        with self.assertRaisesRegex(ValueError, "checksum"):
            db._script(db.EXTENSIONS[0][0], "0" * 64)
        bad = b"BEGIN;\nCOMMIT;\nSELECT 1;\n"
        with patch.object(db.Path, "read_bytes", return_value=bad), self.assertRaisesRegex(ValueError, "wrapper"):
            db._script("bad", sha256(bad).hexdigest())

    def test_bad_rosters_never_open_a_transaction(self):
        conn, uid = Mock(), uuid4()
        for owners in (None, [], [uid, uid], [str(uid)], [uuid4() for _ in range(22)]):
            with self.assertRaisesRegex(ValueError, "distinct UUID"):
                db.install(conn, owners)
        conn.transaction.assert_not_called()
        conn.execute.assert_not_called()

    def test_assistant_extensions_need_disposable_mode_and_matching_roster(self):
        self.assertEqual([v[:4] for v, _ in db.ASSISTANT_EXTENSIONS],
                         ["0003", "0004", "0005", "0006", "0008", "0009", "0013"])
        for item in db.ASSISTANT_EXTENSIONS:
            self.assertTrue(db._script(*item))
        conn = Mock()
        for disposable, assistant, size in (("0", "1", 2), ("1", "0", 21), ("1", "1", 20)):
            with patch.dict(db.os.environ, DEV9001_DISPOSABLE_CI=disposable, DEV9001_CHAIN_ASSISTANT=assistant):
                with self.assertRaisesRegex(ValueError, "disposable assistant"):
                    db.install(conn, [uuid4() for _ in range(size)], assistant=True)
        conn.transaction.assert_not_called()
        conn.execute.assert_not_called()

    @patch.dict(db.os.environ, DEV9001_DISPOSABLE_CI="1", DEV9001_CHAIN_ASSISTANT="1")
    def test_assistant_schema_cannot_upgrade_existing_authority_or_include_knowledge(self):
        required = [("openscience_m2",), ("openscience_m3",), ("openscience_m4",)]
        for assistant, schemas in ((False, required), (True, required[:1]),
                                   (True, required + [("openscience_m4_knowledge",)])):
            conn = MagicMock()
            conn.execute.side_effect = [result(("public",)), None, result(schemas)]
            with patch.object(db, "_preflight"), self.assertRaisesRegex(ValueError, "namespaces"):
                db.install(conn, [uuid4(), uuid4()], assistant=assistant)

    def test_non_disposable_databases_or_connections_stop_before_locks(self):
        for index, value in ((0, "nexpoly_dev"), (0, "nexpoly_m2_dev"), (1, "127.0.0.1"),
                             (2, "another_admin"), (3, "other_role"), (4, "off"), (5, 15)):
            conn, target = Mock(), list(TARGET)
            target[index] = value
            conn.execute.return_value = result(tuple(target))
            with self.assertRaisesRegex(ValueError, "disposable"):
                db._preflight(conn, [uuid4()])
            conn.execute.assert_called_once()

    def test_ledger_must_be_exact_and_all_owners_active(self):
        self.assertEqual(len(LEDGER), 26)
        for ledger in (LEDGER[:-1], LEDGER[1:], LEDGER + [("0027", "unknown")],
                       [("bad", "checksum"), *LEDGER[1:]]):
            conn = Mock()
            conn.execute.side_effect = [result(TARGET), None, None, result(ledger)]
            with self.assertRaisesRegex(ValueError, "0026"):
                db._preflight(conn, [uuid4()])
        for unsafe_roles, reason in ((True, "privileges"), (False, "non-system")):
            conn = Mock()
            conn.execute.side_effect = [result(TARGET), None, None, result(LEDGER), result((unsafe_roles,)), result([])]
            with self.assertRaisesRegex(ValueError, reason):
                db._preflight(conn, [uuid4()])

    def test_repeat_is_read_only_and_refuses_drift(self):
        owners = sorted(uuid4() for _ in range(21))
        extensions = [(*entry, "digest") for entry in db.EXTENSIONS]
        bindings = [("dev-9001", uid, str(uid)) for uid in owners]
        for ledger, rows, mismatch in ((extensions, bindings, None), (extensions[:-1], bindings, "ledger"),
                                       (extensions, bindings[:-1], "bindings"),
                                       (extensions, [*bindings[:-1], ("dev-9001", owners[-1], "wrong")], "bindings")):
            conn = MagicMock()
            conn.execute.side_effect = [result(("public",)), None, result([("openscience_m2",)]),
                                        result(("present",)), None, result(ledger),
                                        result([("dev-9001",)]), result(rows), None]
            with patch.object(db, "_preflight"), patch.object(db, "_catalog_digest", return_value="digest"):
                if mismatch:
                    with self.assertRaisesRegex(ValueError, mismatch):
                        db.install(conn, owners)
                else:
                    db.install(conn, owners[::-1])
            for call in conn.execute.call_args_list:
                self.assertIn(call.args[0].split()[0], ("SHOW", "SET", "SELECT", "LOCK"))


if __name__ == "__main__":
    unittest.main()
