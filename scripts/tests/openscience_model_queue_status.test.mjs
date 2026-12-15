import { strict as assert } from "node:assert";
import { test } from "node:test";
import { mayAbortSyntheticTurn, modelDeliveryMetrics, modelVerdict, plainAnswerFormat, modelWaveAcceptance, cancellationTimingVerified,
  predictionWorkload, predictionEvidence, waveDrained, predictionPresentationSummary } from "../ci/openscience_model_queue_status.mjs";
import {predictionPresentation} from "../ci/openscience_prediction_visibility.mjs";
import { modelWorkload, expectedFact } from "../ci/openscience_model_workload.mjs";

test("mixed owners must answer their own question while the uniform control uses the original prompt", () => {
  const owners = [..."abcdefghijklmnopqrst"];
  const mixed = owners.map(tag => modelWorkload(tag, "mixed"));
  assert.equal(mixed.filter(row => row.kind === "ice").length, 10);
  assert.equal(new Set(owners.map(tag => modelWorkload(tag, "short").question)).size, 1);
  assert.equal(mixed[0].question, "What colour is snow? Give a short answer.");
  assert.ok(mixed[1].question.includes("Reading 16:"));
  assert.ok(expectedFact("snow", "Snow is white."));
  assert.equal(expectedFact("ice", "Snow is white."), false);
  const ice = "Ice has a lower density than the water around it. Its molecules form an open crystal structure when they freeze. Hydrogen bonds hold the molecules in this lattice, leaving more space between them.";
  assert.ok(expectedFact("ice", ice));
  assert.equal(expectedFact("ice", ice.replace("it. Its", "it and its")), false);
  assert.ok(new RegExp(mixed[1].readablePattern, "i").test("a lower density"));
  assert.equal(new RegExp(mixed[0].readablePattern, "i").test("a lower density"), false);
  assert.equal(expectedFact("snow", ice), false);
  assert.equal(expectedFact("ice", ice.replace("Hydrogen bonds", "Little rods")), false);
});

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

function remoteModelTurn(rf) {
  const requests = (rf ? ["tool_calls", "stop"] : ["stop"]).map((finish, i) => ({
    request_fingerprint: "req" + i, state: "actual", background: false, input_tokens: 111, reserved_input: 2300,
    output_tokens: 7, max_output: 1024, router_recheck_ms: 2, worker_elapsed_ms: 25, worker_first_text_ms: i + 3,
    provider_receipt: true, upstream_receipt: true, upstream_done: true, upstream_finish: finish, upstream_error: null,
    upstream_status: 200, turn_matched: true,
  }));
  const events = requests.flatMap(({request_fingerprint: request}) => [
    {event: "local_model_dispatch", request, background: false, wait_ms: 5, queue_only_ms: 3, recheck_ms: 2},
    {event: "local_model_response", request, status: 200},
  ]);
  const owner = {rows: requests, events, prediction_verified: rf};
  const ledger = {provider: "deepseek-api", per_owner: {a: owner}};
  const record = {tag: "a", workload_case: rf ? "rf" : "snow", http: 200, history_http: 200, user_messages: 1,
    assistant_messages: rf ? 2 : 1, start_ms: 100, first_visible_ms: 32, final_visible_epoch_ms: 166, terminal_epoch_ms: 165,
    finish: "stop", valid_answer: true, plain_answer_format: !rf, prediction_answer_verified: rf,
    completed: true, rendered_matches: true};
  return {requests, record, events, owner, read: () => modelDeliveryMetrics(["a"], [record], ledger)};
}

test("DeepSeek completion requires both final visible text and the native terminal event", () => {
  const {record, read} = remoteModelTurn(false);
  record.terminal_epoch_ms = 210;
  const lateStop = read();
  assert.equal(lateStop.verified_stop_visible_ms.p95_ms, 66);
  assert.equal(lateStop.verified_stop_confirmed_ms.p95_ms, 110);
  record.final_visible_epoch_ms = 230;
  assert.equal(read().verified_stop_confirmed_ms.p95_ms, 130);
  record.terminal_epoch_ms = null;
  assert.equal(read().verified_stop_confirmed_ms.p95_ms, null);
  record.terminal_epoch_ms = 210;
  record.rendered_matches = false;
  assert.equal(read().verified_stop_confirmed_ms.p95_ms, null);
});

test("a quiet PG snapshot cannot hide a waiting or just-completed DeepSeek title", () => {
  const snapshot = changes => ({states: {actual: 20}, queue_activity: {
    router_active: 0, upstream_active: 0, attempts: 20, upstream_attempts: 20,
    worker_receipts: 20, receipts_match: true, ...changes,
  }});
  const idle = snapshot();
  assert.equal(waveDrained(idle, idle), true);
  assert.equal(waveDrained(idle, {states: {}}), false);
  assert.equal(waveDrained(idle, {...idle, states: {reserved: 1}}), false);
  for (const difference of [{router_active: 1}, {upstream_active: 1}, {receipts_match: false},
    {worker_receipts: 19}, {attempts: 21}, {upstream_attempts: 21}]) {
    assert.equal(waveDrained(idle, snapshot(difference)), false);
    assert.equal(waveDrained(snapshot(difference), idle), false);
  }
});

test("DeepSeek accepts actual usage below reservation only with upstream completion and authorization evidence", () => {
  const {requests, events, read} = remoteModelTurn(false);
  events.push({event: "local_model_rejected", status: 429}, {event: "local_model_rejected", status: 401},
    {event: "local_model_response", status: 429}, {event: "deepseek_upstream_end", status: 429});
  const summary = read();
  assert.equal(summary.verified_stop_confirmed_ms.observed, 1);
  assert.equal(summary.foreground_queue_only_ms.p95_ms, 3);
  assert.equal(summary.foreground_recheck_ms.p95_ms, 2);
  assert.deepEqual(summary.rate_limits, {router_rejected_429: 1, platform_response_429: 1, upstream_429: 1});
  for (const [key, value] of Object.entries({provider_receipt: false, upstream_receipt: false, turn_matched: false,
    router_recheck_ms: null, upstream_done: false, upstream_finish: "length", input_tokens: 2301, state: "estimated"})) {
    const original = requests[0][key];
    requests[0][key] = value;
    assert.equal(read().verified_stop_confirmed_ms.observed, 0, key);
    requests[0][key] = original;
  }
});

test("assistant RF wave requires real tool selection, post-tool stop and the matching native settlement", () => {
  const {requests, owner, read} = remoteModelTurn(true);
  const summary = read();
  assert.equal(summary.foreground_queue_only_ms.p95_ms, 6);
  assert.equal(summary.foreground_worker_first_text_ms.p95_ms, 4);
  assert.equal(summary.verified_stop_confirmed_ms.p95_ms, 66);
  owner.prediction_verified = false;
  assert.equal(read().verified_stop_confirmed_ms.observed, 0);
  owner.prediction_verified = true;
  requests[0].upstream_finish = "stop";
  assert.equal(read().verified_stop_confirmed_ms.observed, 0);
});

test("RF predictions must match each actor's input and both answer representations", () => {
  const cases = [..."abcdefghijklmnopqrst"].map(predictionWorkload);
  assert.equal(new Set(cases.map(c => c.smiles)).size, 20);
  const property = "Glass transition temperature", {smiles} = cases[0];
  const tool = {tool: "capability_gateway_predict_polymer_properties", callID: "call", state: {
    status: "completed", input: {smiles, properties: [property]}, output: JSON.stringify({
      units: {[property]: "°C"}, predictions: {[property]: -22.698},
    }),
  }};
  const text = "Glass transition temperature is -22.70 °C.";
  assert.equal(predictionEvidence(smiles, tool, text, text, "stop").matched, true);
  assert.equal(predictionEvidence(cases[1].smiles, tool, text, text, "stop"), null);
  assert.equal(predictionEvidence(smiles, tool, text, text.replace("22", "32"), "stop").matched, false);
  assert.equal(predictionEvidence(smiles, tool, text, text, "length").matched, false);
});

test("a card and independent Tg line cannot replace the verified post-tool model explanation", () => {
  const {record,owner,read} = remoteModelTurn(true);
  const card = {property:"Glass transition temperature", smiles:"*CC*", unit:"°C", value:"-22.70", first:120, confirmed:128};
  const observation = {card, line_at:138, displayed_line:"Tg: -22.70 °C", explanation_at:143,
    explanation_matches:true, partial:true};
  const text = "Tg: -22.70 °C\n\nThe polymer softens around this temperature.";
  const present = (sample = observation, source = text) =>
    predictionPresentation(sample, {tg_c:-22.698,end:110}, "*CC*", source, record);
  const summary = () => predictionPresentationSummary(read());
  record.tool_end_epoch_ms = 110;
  record.rf_presentation = present();
  record.terminal_epoch_ms = 172;
  const times = read().prediction_timings;
  assert.equal(times.submit_to_card_ms.p95_ms, 20);
  assert.equal(times.tool_to_card_ms.p95_ms, 10);
  assert.equal(times.submit_to_first_line_ms.p95_ms, 38);
  assert.equal(times.submit_to_explanation_ms.p95_ms, 43);
  assert.equal(times.card_to_explanation_ms.p95_ms, 23);
  assert.equal(times.submit_to_explanation_final_visible_ms.p95_ms, 66);
  assert.equal(times.submit_to_explanation_complete_ms.p95_ms, 72);
  assert.deepEqual(summary(), {verified_cards:1, cards_before_model_text:1, cards_before_explanation:1,
    verified_first_lines:1, visible_explanations:1, streamed_explanations:1, verified_explained_answers:1});
  for (const wrong of [{unit:"°F"}, {value:"-22.71"}, {value:"-22.7"}, {property:"Density"}, {smiles:"*CCC*"},
    {first:90}, {confirmed:119}]) {
    record.rf_presentation = present({...observation,card:{...card,...wrong}});
    assert.equal(summary().verified_cards,0);
    assert.equal(summary().verified_explained_answers,1);
  }
  record.rf_presentation = present({...observation,card:{...card,first:143,confirmed:147}});
  assert.equal(summary().verified_cards,1);
  assert.equal(summary().cards_before_explanation,0);
  record.rf_presentation = present({...observation,explanation_at:null});
  assert.equal(summary().verified_first_lines,1);
  assert.equal(summary().verified_explained_answers,0);
  assert.equal(read().verified_stop_confirmed_ms.observed,1);
  record.rf_presentation = present({...observation,displayed_line:"Tg: -22.71 °C"});
  assert.equal(summary().verified_first_lines,0);
  assert.equal(summary().verified_explained_answers,0);
  record.rf_presentation = present();
  record.prediction_answer_verified = false;
  assert.equal(summary().verified_first_lines,1);
  assert.equal(summary().verified_explained_answers,0);
  record.prediction_answer_verified = true;
  record.prediction_recovery = true;
  record.rf_presentation = present();
  assert.equal(summary().verified_cards,1);
  assert.equal(summary().verified_first_lines,0);
  assert.equal(summary().visible_explanations,0);
  assert.equal(read().verified_stop_confirmed_ms.observed,0);
  owner.prediction_verified = false;
  assert.equal(summary().verified_cards,0);
});

test("RF card acceptance requires a real partial explanation from every owner, independent of first text and stop", () => {
  const {record,owner} = remoteModelTurn(true);
  const tags = [..."abcdefghijklmnopqrst"];
  const ledger = {provider:"deepseek-api", per_owner:Object.fromEntries(tags.map(tag => [tag,owner]))};
  const accounts = tags.map(tag => ({...record,tag,rf_presentation:{
    card_epoch_ms:110, card_confirmed_epoch_ms:111, first_line_epoch_ms:134,
    explanation_epoch_ms:144, explanation_matches:true, explanation_streamed:true,
    explanation_counts:{source:{numbers:0,repeated_temperatures:0},rendered:{numbers:0,repeated_temperatures:0}},
  }}));
  const read = () => modelDeliveryMetrics(tags,accounts,ledger);
  const acceptance = delivery => modelWaveAcceptance(tags.length,true,{all_observed:true},predictionPresentationSummary(delivery));
  const baseline = read();
  assert.equal(acceptance(baseline).passed,true);
  const last = accounts.at(-1).rf_presentation;
  for (const side of ["source","rendered"]) {
    const counts = last.explanation_counts[side];
    last.explanation_counts[side] = {...counts,numbers:1};
    assert.equal(acceptance(read()).rf_explanation_numbers_verified,false);
    assert.equal(acceptance(read()).passed,false);
    delete last.explanation_counts[side];
    assert.equal(acceptance(read()).passed,false);
    last.explanation_counts[side] = counts;
  }
  last.explanation_streamed = false; // This owner's live text ended after the temperature line.
  last.explanation_epoch_ms = record.final_visible_epoch_ms;
  const finalOnly = read();
  assert.equal(predictionPresentationSummary(finalOnly).verified_explained_answers,20);
  assert.equal(predictionPresentationSummary(finalOnly).streamed_explanations,19);
  assert.equal(acceptance(finalOnly).rf_explanation_streaming_verified,false);
  assert.equal(acceptance(finalOnly).rf_presentation_verified,false);
  assert.equal(acceptance(finalOnly).passed,false);
  assert.equal(acceptance(finalOnly).streaming_verified,true);
  assert.deepEqual(finalOnly.first_visible_ms,baseline.first_visible_ms);
  assert.deepEqual(finalOnly.verified_stop_confirmed_ms,baseline.verified_stop_confirmed_ms);
  last.explanation_streamed = true;
  assert.equal(acceptance(read()).passed,false); // A final-only timestamp cannot support a partial.
  last.explanation_epoch_ms = 144;
  last.explanation_matches = false;
  assert.equal(acceptance(read()).rf_explanation_streaming_verified,false);
});

test("RF repeat counts retain distinct source and screen samples without changing answer acceptance", () => {
  const {record,owner} = remoteModelTurn(true);
  const ledger = {provider:"deepseek-api",per_owner:{a:owner,b:owner,c:owner}};
  const first = {source:{numbers:2,repeated_temperatures:1},rendered:{numbers:1,repeated_temperatures:0}};
  const second = {source:{numbers:0,repeated_temperatures:0}};
  const accounts = [first,second,first].map((counts,i) => ({...record,tag:"abc"[i],prediction_recovery:i===2,
    rf_presentation:predictionPresentation({explanation_counts:counts,explanation_at:130,last_streamed_at:160,
      max_gap_ms:i===0 ? 25 : undefined,explanation_matches:true,partial:true}, {end:120},"*CC*","",{
        final_visible_epoch_ms:166,prediction_recovery:i===2})}));
  const delivery = modelDeliveryMetrics(["a","b","c"],accounts,ledger);
  assert.deepEqual(predictionPresentationSummary(delivery).explanation_counts,{
    source:{observed:2,with_numbers:1,with_repeated_temperatures:1,numbers:2,repeated_temperatures:1},
    rendered:{observed:1,with_numbers:1,with_repeated_temperatures:0,numbers:1,repeated_temperatures:0},
  });
  const timing = delivery.accounts[0].prediction_timings;
  assert.equal(timing.submit_to_last_streamed_explanation_ms,60);
  assert.equal(timing.max_explanation_gap_ms,25);
  assert.equal(timing.last_streamed_to_final_ms,6);
  assert.equal(delivery.prediction_timings.max_explanation_gap_ms.observed,1);
  assert.equal(delivery.prediction_timings.max_explanation_gap_ms.p95_ms,null);
  assert.equal(delivery.verified_stop_confirmed_ms.observed,2);
});

test("missing RF evidence stays in each 20-account denominator", () => {
  const {record,owner} = remoteModelTurn(true);
  const tags = [..."abcdefghijklmnopqrst"];
  const ledger = {provider:"deepseek-api", per_owner:Object.fromEntries(tags.map(tag => [tag,owner]))};
  const accounts = tags.map((tag,i) => ({...record,tag,rf_presentation:i<19 ? {
    card_epoch_ms:110+i, card_confirmed_epoch_ms:111+i, first_line_epoch_ms:134,
    explanation_epoch_ms:144, explanation_matches:true,
  } : {}}));
  const read = () => modelDeliveryMetrics(tags,accounts,ledger).prediction_timings;
  assert.equal(read().submit_to_card_ms.p95_ms,28);
  accounts[18].rf_presentation = {};
  assert.equal(read().submit_to_card_ms.p95_ms,null);
  assert.equal(read().submit_to_explanation_complete_ms.p95_ms,null);
});
