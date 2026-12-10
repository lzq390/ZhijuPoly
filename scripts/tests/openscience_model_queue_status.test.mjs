import { strict as assert } from "node:assert";
import { test } from "node:test";
import { mayAbortSyntheticTurn, modelVerdict } from "../ci/openscience_model_queue_status.mjs";

test("a returned native POST and an unavailable timeline do not imply an active reply", () => {
  const post = { http: 200 },
    verdict = modelVerdict({ history_http: null }, post);
  assert.equal(verdict, "history_unverified");
  for (const type of ["busy", "idle", "retry"])
    assert.equal(mayAbortSyntheticTurn(verdict, post, { type }, 3, 2), false);
});

test("cancel only an outstanding private request still busy at its deadline", () => {
  const post = { http: null },
    verdict = modelVerdict({ history_http: 200, completed: false }, post);
  assert.equal(verdict, "no_terminal_reply_at_deadline");
  assert.equal(mayAbortSyntheticTurn(verdict, post, { type: "idle" }, 3, 2), false);
  assert.equal(mayAbortSyntheticTurn(verdict, post, { unavailable: true }, 3, 2), false);
  assert.equal(mayAbortSyntheticTurn(verdict, post, { type: "busy" }, 1, 2), false);
  assert.equal(mayAbortSyntheticTurn(verdict, post, { type: "busy" }, 2, 2), true);
});

test("truncation stays distinct from a completed, validated answer", () => {
  assert.equal(
    modelVerdict(
      { history_http: 200, completed: true, finish: "length", valid_answer: false },
      { http: 200 },
    ),
    "truncated_answer",
  );
  assert.equal(
    modelVerdict({ history_http: 200, completed: true, finish: "stop", valid_answer: true }, { http: 200 }),
    "verified_answer",
  );
});
