import contextlib
import hashlib
import io
import json
import sqlite3
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ci"))
import openscience_model_queue_ledger as ledger


class ModelWaveLedgerTest(unittest.TestCase):
    def test_only_measured_request_supplies_queue_and_first_decoded_text(self):
        with TemporaryDirectory() as temp:
            state = Path(temp)
            model = "qwen2.5-7b-instruct"
            (state / "running.json").write_text(json.dumps({
                "pg": "db", "deployment": "station", "model_id": model, "capacity_twenty": True,
            }))
            member = {"tag": "a", "owner": "owner", "login": "login", "generation": "generation"}
            start = "2026-12-10T00:00:00+00:00"
            spec = {"state": temp, "pg": "db", "deployment": "station", "sessions": {"session": member},
                    "start": start, "final": True, "worker": "1" * 12}
            row = {"request_id": "scheduled", "workspace_session": "session", "model": model,
                   "owner_id": "owner", "workspace_user_id": "owner", "login_id": "login",
                   "workspace_generation_fingerprint": "generation", "state": "actual", "protocol": "messages",
                   "reserved_input": 10, "input_tokens": 10, "output_tokens": 3, "estimated_tokens": None,
                   "max_output": 48, "reason": None, "created_at": start, "settled_at": start}
            key = hashlib.sha256(b"scheduled").hexdigest()[:16]
            other = "2" * 16
            (state / "logs").mkdir()
            with (state / "logs/router.log").open("w") as file:
                for request, wait in [(other, 900), (key, 17)]:
                    file.write(json.dumps({"event": "local_model_dispatch", "request": request,
                                           "wait_ms": wait, "background": False}, separators=(",", ":")) + "\n")
                file.write('{"event":"local_model_dispatch","request":"unfinished')
            lines = "\n".join([
                f"{start} local_model_prefill request={key} input=10 public_prefix=5",
                f"{start} local_model_finished request={other} cancelled=False elapsed_ms=420 first_text_ms=400 eos=False",
                f"{start} local_model_finished request={key} cancelled=False elapsed_ms=21 first_text_ms=0 eos=True",
            ])
            with (
                patch.object(sys, "stdin", io.StringIO(json.dumps(spec))),
                patch.object(ledger, "pg_target", return_value="db"),
                patch.object(ledger, "query", return_value=([row], 0)),
                patch.object(ledger.subprocess, "run") as worker,
                patch.object(ledger, "match_provider_receipts", return_value=1) as receipts,
                contextlib.redirect_stdout(io.StringIO()) as result,
            ):
                worker.return_value.stdout = lines
                ledger.main()
            receipts.assert_called_once_with(state, [row])
            output = json.loads(result.getvalue())["per_owner"]["a"]["rows"][0]
            self.assertEqual((output["queue_wait_ms"], output["worker_first_text_ms"], output["worker_elapsed_ms"]),
                             (17, 0, 21))
            self.assertTrue(output["worker_eos"])

    def test_deepseek_receipt_matches_worker_trace_and_actual_usage_without_leaking_identifiers(self):
        with TemporaryDirectory() as temp:
            state = Path(temp)
            start = "2026-12-12T00:00:00+00:00"
            member = {"tag": "a", "owner": "owner", "login": "login", "generation": "generation", "turn": "turn"}
            (state / "running.json").write_text(json.dumps({
                "pg": "db", "deployment": "station", "model_id": ledger.DEEPSEEK, "capacity_twenty": True,
                "model_route_sha256": ledger.route_digest(),
            }))
            spec = {"state": temp, "pg": "db", "deployment": "station", "sessions": {"session": member},
                    "start": start, "final": True, "worker": "1" * 12, "deepseek": True, "streams": 10}
            row = {"request_id": "private-request", "workspace_session": "session", "model": ledger.DEEPSEEK,
                   "owner_id": "owner", "workspace_user_id": "owner", "login_id": "login", "turn_id": "turn",
                   "workspace_generation_fingerprint": "generation", "state": "actual", "protocol": "chat.completions",
                   "reserved_input": 4000, "input_tokens": 301, "output_tokens": 3, "estimated_tokens": None,
                   "max_output": 300, "reason": None, "created_at": start, "settled_at": start}
            db = state / "m4-model-receipts" / "receipts.sqlite"
            db.parent.mkdir()
            with contextlib.closing(sqlite3.connect(db)) as conn, conn:
                conn.executescript("""
                    CREATE TABLE receipts(request_id, input_tokens, output_tokens);
                    CREATE TABLE deepseek_provider_receipts(request_id, upstream_request_id, model);
                    INSERT INTO receipts VALUES ('private-request',301,3);
                """)
                conn.execute("INSERT INTO deepseek_provider_receipts VALUES (?,?,?)",
                             ("private-request", "private-deepseek-id", ledger.DEEPSEEK))
            key = ledger.fingerprint("private-request")
            (state / "logs").mkdir()
            trace = dict(request=key, session=ledger.fingerprint("session"), owner=ledger.fingerprint("owner"),
                         at_ms=123, streams=10, background=False)
            (state / "logs/router.log").write_text("".join(json.dumps(e, separators=(",", ":")) + "\n" for e in [
                {"event": "local_model_rejected", **trace, "session": "other", "status": 429},
                {"event": "local_model_rejected", **trace, "status": 429},
                {"event": "local_model_dispatch", **trace, "wait_ms": 31, "queue_only_ms": 30, "recheck_ms": 1},
                {"event": "local_model_response", **trace, "status": 200},
            ]))
            end = {"event": "deepseek_upstream_end", "request": key, "receipt": True, "status": 200,
                   "elapsed_ms": 25, "first_text_ms": 15, "error": None, "done": True, "finish": "stop",
                   "upstream_fingerprint": ledger.fingerprint("private-deepseek-id")}

            def read_report():
                with (
                    patch.object(sys, "stdin", io.StringIO(json.dumps(spec))),
                    patch.object(ledger, "pg_target", return_value="db"),
                    patch.object(ledger, "query", return_value=([row], 0)),
                    patch.object(ledger.subprocess, "run") as worker,
                    contextlib.redirect_stdout(io.StringIO()) as result,
                ):
                    worker.return_value.stdout = start + " INFO: " + json.dumps(end)
                    ledger.main()
                self.assertNotIn("private-", result.getvalue())
                return json.loads(result.getvalue())

            report = read_report()
            self.assertEqual(report["token_usage"], {"input_tokens": 301, "output_tokens": 3})
            self.assertEqual(report["actual_provider_receipts"], 1)
            actor = report["per_owner"]["a"]
            self.assertEqual(len(actor["events"]), 4)
            self.assertEqual(actor["rows"][0]["worker_first_text_ms"], 15)
            self.assertTrue(actor["rows"][0]["turn_matched"])
            spec["streams"] = 5
            with self.assertRaisesRegex(ValueError, "stream limit"):
                read_report()
            spec["streams"] = 10
            end["upstream_fingerprint"] = ledger.fingerprint("another")
            with self.assertRaisesRegex(ValueError, "worker receipt"):
                read_report()

    def test_priority_wave_tracks_waiting_titles_retries_and_physical_peaks_by_session(self):
        members = {"session": {"owner": "owner", "tag": "a"}}

        def route(action, key, **extra):
            record = dict(event="local_model_" + action, session=ledger.fingerprint("session"),
                          owner=ledger.fingerprint("owner"), request=key, background=key != "answer")
            if action != "queue_enter":
                record["streams"] = 3
            return json.dumps({**record, **extra}, separators=(",", ":")) + "\n"

        def worker(action, key, **extra):
            return json.dumps(dict(event="deepseek_upstream_" + action, request=key, **extra))

        router = [
            route("queue_enter", "ignored", session="other"),
            route("queue_enter", "title"), route("queue_enter", "answer"), route("dispatch", "answer"),
        ]
        upstream = [worker("start", "ignored"), worker("start", "answer")]

        def activity(*receipts):
            return ledger.deepseek_trace(members, 3, router, upstream, actual_ids=set(receipts))[-1]

        self.assertEqual(activity()["router_active"], 2)
        self.assertEqual(activity()["upstream_active"], 1)
        self.assertEqual(activity()["upstream_peak"], 1)
        router.extend([route("dispatch", "title"), route("queue_leave", "answer"), route("queue_leave", "title"),
                       route("queue_enter", "title"), route("response", "title", status=422),
                       route("queue_leave", "title")])
        upstream.extend([worker("start", "title"), worker("end", "answer", receipt=True),
                         worker("end", "title", receipt=True)])
        self.assertFalse(activity("answer")["receipts_match"])
        self.assertFalse(activity("answer", "wrong")["receipts_match"])
        self.assertEqual(activity("answer", "title"), {
            "attempts": 3, "foreground_attempts": 1, "background_attempts": 2, "extra_background_attempts": 1,
            "background_http_422": 1, "router_active": 0, "upstream_attempts": 2, "upstream_active": 0,
            "upstream_peak": 2, "foreground_upstream_peak": 1, "background_upstream_peak": 1,
            "worker_receipts": 2, "receipts_match": True,
        })
        router.append(route("queue_leave", "title"))
        with self.assertRaisesRegex(ValueError, "matching entry"):
            activity()
        router.pop()
        router.append(route("queue_enter", "new", owner="other"))
        with self.assertRaisesRegex(ValueError, "another owner"):
            activity()

    def test_prediction_requires_the_original_turn_and_exactly_one_entitlement_settlement(self):
        member = {"owner": "owner", "login": "login", "turn": "turn", "prediction": {"call": "call"}}
        receipt = dict(status=200, native_status=200, native_received=True, qualified=True, has_result=True,
                       browser_result_matches=True, module="predict", native_operation="operation",
                       usage_operation_id="operation", native_outcome="response_finished", completed_sync_spans=1,
                       settlements=1, state="succeeded", key_hash=hashlib.sha256(b"openscience-op").hexdigest())
        op = dict(operation_id="op", tool="predict_polymer_properties", call_id="call", owner_id="owner",
                  workspace_user_id="owner", login_id="login", login_owned=True, workspace_bound=True,
                  turn_id="turn", linked_quota_rows=1, receipts=[receipt])
        self.assertTrue(ledger.prediction_verified(member, [op]))
        self.assertFalse(ledger.prediction_verified(member, [op, op]))
        self.assertFalse(ledger.prediction_verified(member, [dict(op, turn_id="other")]))
        self.assertFalse(ledger.prediction_verified(member, [dict(op, workspace_bound=False)]))
        receipt["settlements"] = 2
        self.assertFalse(ledger.prediction_verified(member, [op]))
