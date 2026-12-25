import { readPredictionAnswer } from "./openscience_prediction_answer.mjs";

// Same point prediction and per-owner input pattern as the five-active browser probe.
export function predictionWorkload(tag) {
  if (!/^[a-t]$/.test(tag)) throw Error("Unexpected prediction owner");
  const smiles = "*" + "C".repeat(tag.charCodeAt(0) - 97 + 2) + "*";
  const question = 'Use the polymer property prediction tool exactly once for polymer SMILES "' + smiles
    + '". Request only "Glass transition temperature". Report its value in degrees Celsius, exactly or rounded to two decimal places.';
  return {kind: "rf", smiles, question, readablePattern: /\d\s*°\s*C/i.source};
}

// Never persist the raw tool output, model text or provider IDs in the wave file.
export function predictionEvidence(smiles, tool, text, rendered, finish) {
  const property = "Glass transition temperature";
  const state = tool?.state;
  if (tool?.tool !== "capability_gateway_predict_polymer_properties" || !tool.callID ||
      state?.status !== "completed" || state.input?.smiles !== smiles ||
      !Array.isArray(state.input?.properties) || state.input.properties.length !== 1 ||
      state.input.properties[0] !== property) return null;
  let result;
  try { result = JSON.parse(state.output); } catch { return null; }
  const native = result?.predictions?.[property];
  if (!Number.isFinite(native) || result?.units?.[property] !== "°C") return null;
  let matched = false;
  try {
    const persisted = readPredictionAnswer(text, native, finish, smiles);
    matched = readPredictionAnswer(rendered, native, finish, smiles).value === persisted.value;
  } catch {
    // A completed, charged RF operation can still have an invalid or invisible answer.
  }
  return {call: tool.callID, tg_c: native, matched, start: state.time?.start, end: state.time?.end};
}

// A failed history read and a running generation are separate observations.
export function modelVerdict(history, post) {
  if (history.history_http !== 200) return "history_unverified";
  if (history.valid_answer) return "verified_answer";
  if (history.error_category) return history.error_category;
  if (post.http && post.http !== 200) return "http_" + post.http;
  if (history.completed) return history.finish === "length" ? "truncated_answer" : "unexpected_answer";
  return "no_terminal_reply_at_deadline";
}

export function mayAbortSyntheticTurn(verdict, post, workspace, now, deadline) {
  return (
    now >= deadline &&
    !post.http &&
    ["history_unverified", "no_terminal_reply_at_deadline"].includes(verdict) &&
    ["busy", "retry"].includes(workspace?.type)
  );
}

// A sibling on a multi-row device may already be decoding at cancellation.
export function cancellationTimingVerified(slots, releaseMs, nextStartMs) {
  return Number.isFinite(releaseMs) && releaseMs >= 0 && Number.isFinite(nextStartMs) &&
    (slots > 1 || nextStartMs >= 0);
}

export function modelWaveAcceptance(planned, deliveryVerified, streaming, rfPresentation) {
  const result = {passed: deliveryVerified && (!streaming || streaming.all_observed),
    required_owners: planned, delivery_verified: deliveryVerified, streaming_verified: streaming?.all_observed ?? null};
  if (rfPresentation !== undefined) {
    // A streaming temperature line alone does not show that the explanation streamed.
    result.rf_explanation_streaming_verified = rfPresentation.streamed_explanations === planned;
    // Preserve the original numeric answer check. Independently require evidence
    // that neither the saved nor the rendered explanation restated the reading.
    result.rf_explanation_numbers_verified = ["source","rendered"].every(side => {
      const counts = rfPresentation.explanation_counts?.[side];
      return counts?.observed === planned && counts.numbers === 0;
    });
    result.rf_presentation_verified = rfPresentation.verified_cards === planned &&
      rfPresentation.cards_before_explanation === planned && rfPresentation.verified_explained_answers === planned &&
      result.rf_explanation_streaming_verified;
    result.passed &&= result.rf_presentation_verified && result.rf_explanation_numbers_verified;
  }
  return result;
}

// A waiting title may not have a PG reservation yet. Require a quiet interval
// covering both sides of the queue, including work that started and ended
// between samples. Estimated charges fail acceptance separately.
export function waveDrained(previous, current) {
  const before = previous.queue_activity, after = current.queue_activity;
  return Boolean(before && after && !previous.states.reserved && !current.states.reserved &&
    before.router_active === 0 && after.router_active === 0 &&
    before.upstream_active === 0 && after.upstream_active === 0 &&
    before.attempts === after.attempts && before.upstream_attempts === after.upstream_attempts &&
    before.receipts_match && after.receipts_match && before.worker_receipts === after.worker_receipts);
}

// Both capacity questions require plain prose. Each question has its own factual check.
export function plainAnswerFormat(text) {
  if (!text.trim()) return false;
  const protocol = /<\||\|>|<\/?\s*[A-Za-z][\w:-]*\b|<<\/?SYS>>|\[\/?(?:INST|assistant|user|system|tool)\]|capability_gateway_/i;
  const roleLine = /^\s*(?:#{1,6}\s*)?(?:assistant|user|human|system|developer|tool|function|instruction)[^\S\n]*(?:[:：]|$)/im;
  const code = /[`{}]|~~~|=>|#!\/|\b(?:console\.log|print)\s*\(|(?:^|\n)\s*(?:import\s+\w|(?:const|let|var|def|function|class)\s+[\w$]+\s*[(=:]|SELECT\s+.+?\s+FROM\b)/i;
  return !protocol.test(text) && !roleLine.test(text) && !code.test(text);
}

// Serialized by Playwright into the user's selected, newly created conversation.
export function observeModelAnswer(target) {
  const {session, readablePattern, prefix = ""} = typeof target === "string" ? {session: target} : target;
  const readable = new RegExp(readablePattern ?? /\bwhite\b/.source, "i");
  const final = '[data-slot="session-turn-markdown"]';
  const live = '[data-slot="session-turn-streaming-answer"]';
  const panel = '[data-slot="session-turn-collapsible-content-inner"]';
  const toggle = '[data-slot="session-turn-collapsible-trigger-content"]';
  const stepText = panel + ' [data-component="text-part"] > [data-slot="text-part-body"] > [data-component="markdown"]';
  const exclude = '.sr-only,[hidden],[data-component="reasoning-part"],[data-component="user-message"],[data-component^="tool-"]';
  const presentation = {pre_final_toggle_collapsed: false, pre_final_toggle_expanded: false,
    pre_final_step_panel_mounted: false, visible_step_text: false, visible_final_text: false, visible_streaming_text: false};
  const seen = window.__npLocalModelObservation = {armed: false, first: null, readable: null, turns: new Map(), presentation};
  const inspect = () => {
    if (!seen.armed || document.visibilityState !== "visible" || location.pathname !== prefix + "/chat/" + session) return;
    for (const button of document.querySelectorAll(toggle)) {
      const group = button.closest("[data-message-id]");
      if (!group || group.querySelector(final)?.innerText.trim()) continue;
      if (button.getAttribute("aria-expanded") === "false") presentation.pre_final_toggle_collapsed = true;
      if (button.getAttribute("aria-expanded") === "true") presentation.pre_final_toggle_expanded = true;
      if (group.querySelector(panel)) presentation.pre_final_step_panel_mounted = true;
    }
    for (const element of document.querySelectorAll([final, live, stepText].join(","))) {
      const id = element.closest("[data-message-id]")?.getAttribute("data-message-id");
      if (!id || element.closest(exclude) || !element.checkVisibility({visibilityProperty: true, opacityProperty: true})) continue;
      const rect = element.getBoundingClientRect();
      if (!(rect.width && rect.height && rect.bottom > 0 && rect.right > 0 && rect.top < innerHeight && rect.left < innerWidth)) continue;
      const text = element.innerText.trim();
      if (!text) continue;
      const time = Date.now();
      const turn = seen.turns.get(id) ?? {text: "", first: time, readable: null};
      seen.first ??= time;
      if (readable.test(text)) {
        seen.readable ??= time;
        turn.readable ??= time;
      }
      if (element.matches(final)) {
        seen.prediction?.sample(id, text, time, false);
        presentation.visible_final_text = true;
        turn.summaryFirst ??= time;
        if (turn.text !== text) {
          turn.text = text;
          turn.last_text_epoch_ms = time;
        }
      } else if (element.matches(live)) {
        seen.prediction?.sample(id, text, time, true);
        presentation.visible_streaming_text = true;
        if (turn.liveFirst == null) {
          turn.liveFirst = time;
          turn.liveFirstText = text;
        }
      } else {
        presentation.visible_step_text = true;
        turn.stepFirst ??= time;
      }
      seen.turns.set(id, turn);
    }
  };
  new MutationObserver(inspect).observe(document, {subtree: true, childList: true, characterData: true, attributes: true,
    attributeFilter: ["class", "style", "hidden", "aria-hidden", "aria-expanded", "data-message-id"]});
  document.addEventListener("visibilitychange", inspect);
  document.addEventListener("scroll", inspect, {capture: true, passive: true});
}

// Each slot is a scheduled owner. Missing observations remain above every
// finite latency when calculating the nearest-rank percentiles.
function timings(values) {
  const observed = values.filter(v => Number.isFinite(v) && v >= 0).sort((a, b) => a - b);
  const rank = q => observed[Math.ceil(q * values.length) - 1] ?? null;
  return {planned: values.length, observed: observed.length, p50_ms: rank(.5), p95_ms: rank(.95),
    max_observed_ms: observed.at(-1) ?? null, within_5_min: observed.filter(v => v <= 300000).length};
}

function deepseekEvidence(owner, prediction) {
  const events = owner?.events ?? [];
  const foreground = owner?.rows.filter(row => row.background === false && row.state === "actual") ?? [];
  const dispatches = events.filter(e => e.event === "local_model_dispatch" && e.background === false);
  const count = (name, status) => events.filter(e => e.event === name && (!status || e.status === status)).length;
  const total = (rows, key) => rows.length && rows.every(row => Number.isFinite(row[key]) && row[key] >= 0)
    ? rows.reduce((sum, row) => sum + row[key], 0) : null;
  const actual = foreground.length === (prediction ? 2 : 1) &&
    foreground.every(row => row.provider_receipt && row.upstream_receipt && row.turn_matched &&
      row.input_tokens > 0 && row.input_tokens <= row.reserved_input &&
      row.output_tokens > 0 && row.output_tokens <= row.max_output);
  const verified = actual && foreground.every((row, index) =>
    row.upstream_status === 200 && row.upstream_done && row.upstream_error == null &&
    row.upstream_finish === (prediction && index === 0 ? "tool_calls" : "stop") &&
    Number.isFinite(row.router_recheck_ms) && row.router_recheck_ms >= 0 &&
    Number.isFinite(row.worker_elapsed_ms) && row.worker_elapsed_ms >= 0 &&
    (row.upstream_finish === "tool_calls" || (Number.isFinite(row.worker_first_text_ms) &&
      row.worker_first_text_ms >= 0 && row.worker_first_text_ms <= row.worker_elapsed_ms)) &&
    events.some(e => e.request === row.request_fingerprint && e.event === "local_model_response" && e.status === 200)) &&
    (!prediction || owner.prediction_verified === true);
  return {actual, verified, metrics: {
    foreground_queue_wait_ms: total(dispatches, "wait_ms"),
    foreground_queue_only_ms: total(dispatches, "queue_only_ms"),
    foreground_recheck_ms: total(dispatches, "recheck_ms"),
    foreground_worker_first_text_ms: foreground.at(-1)?.worker_first_text_ms ?? null,
    foreground_worker_ms: total(foreground, "worker_elapsed_ms"),
    foreground_dispatches: dispatches.length,
    router_rejected_429: count("local_model_rejected", 429),
    platform_response_429: count("local_model_response", 429),
    upstream_429: count("deepseek_upstream_end", 429),
  }};
}

function predictionTimings(owner, record, confirmed) {
  const elapsed = (end, start) => Number.isFinite(end) && Number.isFinite(start) && end >= start ? end - start : null;
  const presentation = owner?.prediction_verified ? record.rf_presentation : null;
  const card = presentation?.card_epoch_ms;
  const explanation = presentation?.explanation_epoch_ms;
  const verified = presentation?.explanation_matches && Number.isFinite(presentation.first_line_epoch_ms) &&
    explanation >= presentation.first_line_epoch_ms && record.final_visible_epoch_ms >= explanation;
  return {
    submit_to_tool_ms: elapsed(record.tool_start_epoch_ms, record.start_ms),
    tool_ms: elapsed(record.tool_end_epoch_ms, record.tool_start_epoch_ms),
    tool_to_answer_ms: elapsed(record.final_visible_epoch_ms, record.tool_end_epoch_ms),
    native_queue_ms: owner?.prediction_timings?.queue_wait_ms ?? null,
    native_execution_ms: owner?.prediction_timings?.execution_ms ?? null,
    ...(record.rf_presentation && {
      submit_to_card_ms: elapsed(card, record.start_ms),
      submit_to_card_confirmation_ms: elapsed(presentation?.card_confirmed_epoch_ms, record.start_ms),
      tool_to_card_ms: elapsed(card, record.tool_end_epoch_ms),
      submit_to_first_line_ms: elapsed(presentation?.first_line_epoch_ms, record.start_ms),
      submit_to_explanation_ms: elapsed(explanation, record.start_ms),
      card_to_explanation_ms: elapsed(explanation, card),
      submit_to_streamed_explanation_ms: presentation?.explanation_streamed && presentation.explanation_matches &&
        !record.prediction_recovery && explanation < record.final_visible_epoch_ms
        ? elapsed(explanation, record.start_ms) : null,
      submit_to_last_streamed_explanation_ms: elapsed(presentation?.last_streamed_explanation_epoch_ms, record.start_ms),
      max_explanation_gap_ms: presentation?.max_explanation_gap_ms ?? null,
      last_streamed_to_final_ms: elapsed(record.final_visible_epoch_ms, presentation?.last_streamed_explanation_epoch_ms),
      submit_to_explanation_final_visible_ms: presentation?.explanation_matches
        ? elapsed(record.final_visible_epoch_ms, record.start_ms) : null,
      submit_to_explanation_complete_ms: verified ? confirmed : null,
    }),
  };
}

export function predictionPresentationSummary(delivery) {
  const {prediction_timings: times, accounts} = delivery;
  const counts = side => {
    const rows = accounts.map(row => row.explanation_counts?.[side]).filter(Boolean);
    return {observed:rows.length, with_numbers:rows.filter(r => r.numbers > 0).length,
      with_repeated_temperatures:rows.filter(r => r.repeated_temperatures > 0).length,
      numbers:rows.reduce((sum,r) => sum + r.numbers,0),
      repeated_temperatures:rows.reduce((sum,r) => sum + r.repeated_temperatures,0)};
  };
  return {
    ...(accounts.some(row => row.explanation_counts) &&
      {explanation_counts:{source:counts("source"),rendered:counts("rendered")}}),
    verified_cards: times.submit_to_card_ms.observed,
    cards_before_model_text: accounts.filter(r => r.prediction_timings?.submit_to_card_ms != null &&
      r.prediction_timings.submit_to_card_ms < r.first_visible_ms).length,
    cards_before_explanation: accounts.filter(r => r.prediction_timings?.card_to_explanation_ms > 0).length,
    verified_first_lines: times.submit_to_first_line_ms.observed,
    visible_explanations: times.submit_to_explanation_ms.observed,
    streamed_explanations: times.submit_to_streamed_explanation_ms.observed,
    verified_explained_answers: times.submit_to_explanation_complete_ms.observed,
  };
}

export function modelDeliveryMetrics(tags, accounts, ledger) {
  const byTag = new Map(accounts.map(r => [r.tag, r]));
  if (new Set(tags).size !== tags.length || byTag.size !== accounts.length ||
      accounts.some(r => !tags.includes(r.tag))) throw Error("Unexpected or duplicate measured owner");
  const rows = tags.map(tag => {
    const r = byTag.get(tag) ?? {};
    const owner = ledger.per_owner[tag];
    const foreground = owner?.rows.filter(row => row.background === false) ?? [];
    const physical = foreground.length === 1 ? foreground[0] : null;
    const prediction = r.workload_case === "rf";
    const remote = ledger.provider === "deepseek-api" ? deepseekEvidence(owner, prediction) : null;
    const actual = remote?.actual ?? Boolean(physical?.state === "actual" && physical.input_tokens === physical.reserved_input &&
      physical.output_tokens > 0 && owner.actual_local_receipts === owner.rows.filter(row => row.state === "actual").length);
    const timed = Number.isFinite(physical?.physical_prefill_epoch_ms) &&
      Number.isFinite(physical?.physical_finish_epoch_ms) && physical.physical_finish_epoch_ms >= physical.physical_prefill_epoch_ms;
    const visible = r.rendered_matches && r.completed && Number.isFinite(r.final_visible_epoch_ms) &&
      Number.isFinite(r.start_ms) ? r.final_visible_epoch_ms - r.start_ms : null;
    const correct = r.http === 200 && r.history_http === 200 && r.user_messages === 1 &&
      r.assistant_messages === (prediction ? 2 : 1) && r.finish === "stop" && r.valid_answer === true &&
      (prediction ? Boolean(remote && r.prediction_answer_verified) : r.plain_answer_format === true);
    const verified = correct && !(r.rf_presentation && r.prediction_recovery) &&
      (remote?.verified ?? (actual && physical.worker_eos === true && physical.worker_cancelled === false));
    const confirmed = verified && visible !== null && visible >= 0 &&
      Number.isFinite(r.terminal_epoch_ms) && r.terminal_epoch_ms >= r.start_ms
      ? Math.max(visible, r.terminal_epoch_ms - r.start_ms) : null;
    return {tag, finish: r.finish ?? null, actual_foreground_receipt: actual, valid_persisted_stop: correct,
      first_visible_ms: r.first_visible_ms ?? null, terminal_text_visible_ms: visible,
      correct_stop_visible_ms: correct ? visible : null,
      verified_stop_visible_ms: verified ? visible : null,
      verified_stop_confirmed_ms: confirmed,
      foreground_queue_wait_ms: physical?.queue_wait_ms ?? null,
      foreground_worker_first_text_ms: physical?.worker_first_text_ms ?? null,
      foreground_worker_ms: timed ? physical.worker_elapsed_ms ?? null : null,
      ...remote?.metrics,
      ...(remote && prediction && owner?.prediction_verified && !r.prediction_recovery && r.rf_presentation?.explanation_counts &&
        {explanation_counts:r.rf_presentation.explanation_counts}),
      ...(remote && prediction && {prediction_timings: predictionTimings(owner, r, confirmed)})};
  });
  const remote = ledger.provider === "deepseek-api";
  const prediction = rows.find(row => row.prediction_timings)?.prediction_timings;
  return {accounts: rows, actual_foreground_receipts: rows.filter(r => r.actual_foreground_receipt).length,
    valid_persisted_stops: rows.filter(r => r.valid_persisted_stop).length,
    ...(remote && {rate_limits: Object.fromEntries(["router_rejected_429", "platform_response_429", "upstream_429"]
      .map(key => [key, rows.reduce((sum, row) => sum + row[key], 0)]))}),
    ...(prediction && {prediction_timings: Object.fromEntries(Object.keys(prediction)
      .map(key => [key, timings(rows.map(r => r.prediction_timings?.[key]))]))}),
    ...Object.fromEntries(["first_visible_ms","terminal_text_visible_ms","correct_stop_visible_ms",
      "verified_stop_visible_ms","verified_stop_confirmed_ms","foreground_queue_wait_ms","foreground_worker_first_text_ms",
      "foreground_worker_ms", ...(remote ? ["foreground_queue_only_ms", "foreground_recheck_ms"] : [])]
      .map(key => [key,timings(rows.map(r => r[key]))]))};
}
