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

export function modelWaveAcceptance(planned, deliveryVerified, streaming) {
  return {passed: deliveryVerified && (!streaming || streaming.all_observed),
    required_owners: planned, delivery_verified: deliveryVerified, streaming_verified: streaming?.all_observed ?? null};
}

// This capacity fixture asks a public, plain-language colour question. Preserve
// its factual check separately from evidence that a native stop ended a clean reply.
export function plainAnswerFormat(text) {
  if (!text.trim()) return false;
  const protocol = /<\||\|>|<\/?\s*[A-Za-z][\w:-]*\b|<<\/?SYS>>|\[\/?(?:INST|assistant|user|system|tool)\]|capability_gateway_/i;
  const roleLine = /^\s*(?:#{1,6}\s*)?(?:assistant|user|human|system|developer|tool|function|instruction)[^\S\n]*(?:[:：]|$)/im;
  const code = /[`{}]|~~~|=>|#!\/|\b(?:console\.log|print)\s*\(|(?:^|\n)\s*(?:import\s+\w|(?:const|let|var|def|function|class)\s+[\w$]+\s*[(=:]|SELECT\s+.+?\s+FROM\b)/i;
  return !protocol.test(text) && !roleLine.test(text) && !code.test(text);
}

// Serialized by Playwright into the user's selected, newly created conversation.
export function observeModelAnswer(session) {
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
    if (!seen.armed || document.visibilityState !== "visible" || location.pathname !== "/chat/" + session) return;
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
      if (/\bwhite\b/i.test(text)) {
        seen.readable ??= time;
        turn.readable ??= time;
      }
      if (element.matches(final)) {
        presentation.visible_final_text = true;
        turn.summaryFirst ??= time;
        if (turn.text !== text) {
          turn.text = text;
          turn.last_text_epoch_ms = time;
        }
      } else if (element.matches(live)) {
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

export function modelDeliveryMetrics(tags, accounts, ledger) {
  const byTag = new Map(accounts.map(r => [r.tag, r]));
  if (new Set(tags).size !== tags.length || byTag.size !== accounts.length ||
      accounts.some(r => !tags.includes(r.tag))) throw Error("Unexpected or duplicate measured owner");
  const rows = tags.map(tag => {
    const r = byTag.get(tag) ?? {};
    const owner = ledger.per_owner[tag];
    const foreground = owner?.rows.filter(row => row.background === false) ?? [];
    const physical = foreground.length === 1 ? foreground[0] : null;
    const actual = Boolean(physical?.state === "actual" && physical.input_tokens === physical.reserved_input &&
      physical.output_tokens > 0 && owner.actual_local_receipts === owner.rows.filter(row => row.state === "actual").length);
    const timed = Number.isFinite(physical?.physical_prefill_epoch_ms) &&
      Number.isFinite(physical?.physical_finish_epoch_ms) && physical.physical_finish_epoch_ms >= physical.physical_prefill_epoch_ms;
    const visible = r.rendered_matches && r.completed && Number.isFinite(r.final_visible_epoch_ms) &&
      Number.isFinite(r.start_ms) ? r.final_visible_epoch_ms - r.start_ms : null;
    const correct = r.http === 200 && r.history_http === 200 && r.user_messages === 1 &&
      r.assistant_messages === 1 && r.finish === "stop" && r.valid_answer === true && r.plain_answer_format === true;
    const verified = correct && actual && physical.worker_eos === true && physical.worker_cancelled === false;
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
      foreground_worker_ms: timed ? physical.worker_elapsed_ms ?? null : null};
  });
  return {accounts: rows, actual_foreground_receipts: rows.filter(r => r.actual_foreground_receipt).length,
    valid_persisted_stops: rows.filter(r => r.valid_persisted_stop).length,
    ...Object.fromEntries(["first_visible_ms","terminal_text_visible_ms","correct_stop_visible_ms",
      "verified_stop_visible_ms","verified_stop_confirmed_ms","foreground_queue_wait_ms","foreground_worker_first_text_ms",
      "foreground_worker_ms"].map(key => [key,timings(rows.map(r => r[key]))]))};
}
