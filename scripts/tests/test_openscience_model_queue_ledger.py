import contextlib
import hashlib
import io
import json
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
