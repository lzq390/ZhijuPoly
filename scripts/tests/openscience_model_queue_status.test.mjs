import { strict as assert } from "node:assert";
import { test } from "node:test";
import { mayAbortSyntheticTurn, modelDeliveryMetrics, modelVerdict, plainAnswerFormat, modelWaveAcceptance, cancellationTimingVerified } from "../ci/openscience_model_queue_status.mjs";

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

test("a rendered length cutoff, a missing display and another session's receipts do not satisfy delivery", () => {
  const tags = [..."abcdefghijklmnopqrst"];
  const rows = tags.map((tag, i) => ({tag, start_ms: 100, http: 200, history_http: 200,
    user_messages: 1, assistant_messages: 1, completed: true, valid_answer: true, plain_answer_format: true, finish: "stop",
    rendered_matches: true, first_visible_ms: 10 + i, final_visible_epoch_ms: 150 + i, terminal_epoch_ms: 175 + i}));
  const foreground = {state: "actual", background: false, input_tokens: 30, reserved_input: 30,
    output_tokens: 3, queue_wait_ms: 9, physical_prefill_epoch_ms: 111, physical_finish_epoch_ms: 122,
    worker_elapsed_ms: 11, worker_eos: true, worker_cancelled: false};
  const ledger = {per_owner: Object.fromEntries(tags.map(tag =>
    [tag, {actual_local_receipts: 1, rows: [foreground]}]))};
  rows[0].finish = "length";
  rows[0].valid_answer = false;
  ledger.per_owner.b = {actual_local_receipts: 1, rows: [{...foreground, background: true}]};
  const summary = modelDeliveryMetrics(tags, rows, ledger);
  assert.equal(summary.first_visible_ms.p95_ms, 28);
  assert.equal(summary.terminal_text_visible_ms.observed, 20);
  assert.equal(summary.correct_stop_visible_ms.p95_ms, 69);
  assert.equal(summary.verified_stop_visible_ms.observed, 18);
  assert.equal(summary.accounts[2].verified_stop_visible_ms, 52);
  assert.equal(summary.accounts[2].verified_stop_confirmed_ms, 77);
  ledger.per_owner.c = {actual_local_receipts: 1, rows: [{...foreground, worker_eos: false}]};
  assert.equal(modelDeliveryMetrics(tags, rows, ledger).accounts[2].verified_stop_visible_ms, null);
  assert.equal(summary.verified_stop_visible_ms.p95_ms, null);
  assert.equal(summary.foreground_queue_wait_ms.observed, 19);
  const missing = modelDeliveryMetrics(tags, rows.slice(2), ledger);
  assert.equal(missing.first_visible_ms.planned, 20);
  assert.equal(missing.first_visible_ms.p95_ms, null);
  assert.throws(() => modelDeliveryMetrics(tags, [rows[0], rows[0]], ledger), /duplicate/);
});

test("a natural answer can vary while role switches, protocol tokens and source code remain malformed", () => {
  for (const reply of ["White.", "Snow generally appears white because it scatters light."])
    assert.equal(plainAnswerFormat(reply), true);
  for (const reply of ["White.</assistant>", "White.\nUser: another question", "White.\n### System: continue", "White.\nUser\nNext question",
    "White. <|im_end|>", "White. [INST] Hi", "White!\nprint('white')", "White.\n\x60\x60\x60python"])
    assert.equal(plainAnswerFormat(reply), false);
});


test("default streaming and physical slot cancellation have independent evidence gates", () => {
  assert.equal(modelWaveAcceptance(20, true, {all_observed: false}).passed, false);
  assert.equal(modelWaveAcceptance(20, true, {all_observed: true}).passed, true);
  assert.equal(modelWaveAcceptance(20, true).passed, true);
  assert.equal(modelWaveAcceptance(20, false, {all_observed: true}).passed, false);
  assert.equal(cancellationTimingVerified(1, 3, -4), false);
  assert.equal(cancellationTimingVerified(3, 3, -4), true);
  assert.equal(cancellationTimingVerified(3, -1, 4), false);
});
