import {readPredictionReading} from "./openscience_prediction_answer.mjs";

// Serialized into the selected chat by Playwright. The card is never a model text sample.
export function observePredictionCard(session) {
  const seen = window.__npLocalModelObservation;
  const samples = new Map();
  const active = () => seen.armed && document.visibilityState === "visible" && location.pathname === "/chat/" + session;
  const fold = text => text.replace(/\*\*|__|\x60/g, "").trim().replace(/\s+/g, " ");
  let pending, confirmed;
  function visibleReading() {
    if (!active()) return;
    const cards = document.querySelectorAll('[data-slot="session-turn-prediction"]');
    if (cards.length !== 1) return;
    const card = cards[0];
    const {callId, turnId, toolMessageId} = card.dataset;
    if (!callId || !turnId || !toolMessageId ||
        card.closest('.sr-only,[hidden],[data-component="user-message"],[data-component="reasoning-part"]')) return;
    const group = card.closest("[data-message-id]")?.dataset.messageId;
    if (group !== turnId && group !== toolMessageId) return;
    const reading = {callId, turnId, toolMessageId};
    for (const field of ["property", "value", "unit", "smiles"]) {
      const elements = card.querySelectorAll('[data-slot="prediction-' + field + '"]');
      const el = elements[0];
      if (elements.length !== 1 || !el.innerText.trim() ||
          !el.checkVisibility({visibilityProperty: true, opacityProperty: true})) return;
      // Measure actual glyphs, not a container which can be half offscreen or obscured.
      const range = document.createRange();
      range.selectNodeContents(el);
      const boxes = Array.from(range.getClientRects());
      if (!boxes.length || !boxes.every(r => r.width > 0 && r.height > 0 && r.left >= 0 && r.top >= 0 &&
          r.right <= innerWidth && r.bottom <= innerHeight &&
          el.contains(document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2)))) return;
      reading[field] = el.innerText.trim();
    }
    return reading;
  }
  function inspect() {
    if (confirmed || pending) return;
    const reading = visibleReading();
    if (!reading) return;
    const first = Date.now();
    pending = true;
    requestAnimationFrame(() => {
      pending = false;
      const next = visibleReading();
      if (JSON.stringify(next) === JSON.stringify(reading)) confirmed = {...reading, first, confirmed: Date.now()};
      else if (next) inspect();
    });
  }
  new MutationObserver(inspect).observe(document, {subtree: true, childList: true, characterData: true, attributes: true});
  document.addEventListener("visibilitychange", inspect);
  document.addEventListener("scroll", inspect, {capture: true, passive: true});
  window.addEventListener("resize", inspect);
  seen.prediction = {
    // Only real streaming and final answer nodes enter this history. Keep transient
    // text in the page and match it to the persisted turn once the answer arrives.
    sample(id, text, at, live) {
      const rows = samples.get(id) ?? [];
      const value = fold(text);
      if (value && value !== rows.at(-1)?.value && rows.length < 512) rows.push({value, at, live});
      samples.set(id, rows);
    },
    snapshot(turn, last, tool, body, rendered) {
      const card = confirmed && confirmed.turnId === turn && confirmed.callId === tool?.callID &&
        confirmed.toolMessageId === tool.messageID && tool.sessionID === session ? confirmed : null;
      const line = fold(body.split(/\r?\n/, 1)[0]);
      const answer = fold(body);
      const rows = [turn, last].flatMap(id => samples.get(id) ?? []).sort((a,b) => a.at-b.at);
      const first = rows.find(r => line && (r.value === line || r.value.startsWith(line + " ")));
      const explanation = first && rows.find(r => r.value.startsWith(line + " ") &&
        /\p{L}/u.test(r.value.slice(line.length)) && answer.startsWith(r.value));
      return {card, line_at: first?.at, displayed_line: first?.value.slice(0,line.length),
        explanation_at: explanation?.at, explanation_matches: Boolean(explanation && fold(rendered) === answer),
        partial: Boolean(explanation?.live && explanation.value.length < answer.length)};
    },
  };
}

const fixed = new Intl.NumberFormat("en-US", {useGrouping: false, minimumFractionDigits: 2, maximumFractionDigits: 2});

// Do not persist native IDs, card content, tool output or raw model text.
export function predictionPresentation(observation, prediction, smiles, text, evidence) {
  if (!observation || !prediction) return {};
  const {card, line_at, displayed_line, explanation_at, explanation_matches, partial} = observation;
  const result = {};
  if (card?.property === "Glass transition temperature" && card.smiles === smiles &&
      card.unit === "°C" && card.value === fixed.format(prediction.tg_c) &&
      card.first >= prediction.end && card.confirmed >= card.first) {
    result.card_epoch_ms = card.first;
    result.card_confirmed_epoch_ms = card.confirmed;
  }
  if (evidence.prediction_recovery) return result;
  if (line_at >= prediction.end && displayed_line) {
    try {
      const nativeLine = readPredictionReading(text.split(/\r?\n/,1)[0], prediction.tg_c, smiles);
      const visibleLine = readPredictionReading(displayed_line, prediction.tg_c, smiles);
      if (nativeLine.value === visibleLine.value) result.first_line_epoch_ms = line_at;
    } catch { /* Preserve actual explanation timing even if the reading was wrong. */ }
  }
  if (explanation_at >= prediction.end) {
    result.explanation_epoch_ms = explanation_at;
    result.explanation_matches = explanation_matches;
    result.explanation_streamed = partial && explanation_at < evidence.final_visible_epoch_ms;
  }
  return result;
}
