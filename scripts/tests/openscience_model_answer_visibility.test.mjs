import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { test } from "node:test";
import { observeModelAnswer } from "../ci/openscience_model_queue_status.mjs";

const { chromium } = createRequire(new URL("../../frontend/package.json", import.meta.url))("playwright");

test("only visible answer text in the selected native conversation starts the clock", async () => {
  const browser = await chromium.launch({ headless: true });
  try {
    const page = await browser.newPage();
    await page.route("http://fixture.test/chat/measured", route => route.fulfill({
      contentType: "text/html",
      body: `<main data-message-id="turn">
        <button data-slot="session-turn-collapsible-trigger-content" aria-expanded="false">Steps</button>
        <div data-component="reasoning-part"><div data-slot="session-turn-markdown">Reasoning</div></div>
        <div class="sr-only"><div data-slot="session-turn-markdown">Announcement</div></div>
        <div style="opacity:0"><div data-slot="session-turn-markdown">Transparent</div></div>
        <div data-slot="session-turn-collapsible-content-inner" hidden>
          <div data-component="text-part"><div data-slot="text-part-body"><div data-component="markdown">White</div></div></div>
        </div>
      </main>`,
    }));
    await page.goto("http://fixture.test/chat/measured");
    await page.evaluate(observeModelAnswer, "measured");
    await page.evaluate(() => {
      window.__npLocalModelObservation.armed = true;
      document.body.classList.add("working");
    });
    assert.equal(await page.evaluate(() => window.__npLocalModelObservation.first), null);
    await page.evaluate(() => {
      const panel = document.querySelector('[data-slot="session-turn-collapsible-content-inner"]');
      // The native release suppresses screen-reader narration on this visible panel.
      panel.setAttribute("aria-hidden", "true");
      panel.hidden = false;
    });
    const first = await page.evaluate(() => {
      const turn = window.__npLocalModelObservation.turns.get("turn");
      return { first: turn.first, stepFirst: turn.stepFirst, final: turn.summaryFirst };
    });
    assert.ok(Number.isFinite(first.first));
    assert.equal(first.stepFirst, first.first);
    assert.equal(first.final, undefined);
    await page.evaluate(() => {
      const answer = document.createElement("div");
      answer.dataset.slot = "session-turn-markdown";
      answer.textContent = "White snow.";
      document.querySelector("main").append(answer);
    });
    const final = await page.evaluate(() => window.__npLocalModelObservation.turns.get("turn"));
    assert.equal(final.first, first.first);
    assert.ok(final.last_text_epoch_ms >= first.first);
    assert.equal(final.last_text_epoch_ms, final.summaryFirst);
    assert.equal(final.text, "White snow.");
  } finally {
    await browser.close();
  }
});

test("a collapsed turn records its first visible partial separately from the final Markdown", async () => {
  const browser = await chromium.launch({ headless: true });
  try {
    const page = await browser.newPage();
    await page.route("http://fixture.test/chat/live", route => route.fulfill({
      contentType: "text/html", body: '<main data-message-id="u"></main>',
    }));
    await page.goto("http://fixture.test/chat/live");
    await page.evaluate(observeModelAnswer, {session: "live", readablePattern: "\\bdensity\\b"});
    await page.evaluate(() => {
      window.__npLocalModelObservation.armed = true;
      const node = document.createElement("div");
      node.dataset.slot = "session-turn-streaming-answer";
      node.textContent = "Ice";
      document.querySelector("main").append(node);
    });
    const partial = await page.evaluate(() => window.__npLocalModelObservation.turns.get("u"));
    assert.equal(partial.liveFirst, partial.first);
    assert.equal(partial.liveFirstText, "Ice");
    assert.equal(partial.readable, null);
    assert.equal(partial.text, "");
    await page.evaluate(() => {
      const node = document.querySelector("main > div");
      node.dataset.slot = "session-turn-markdown";
      node.textContent = "Ice has a lower density.";
    });
    const final = await page.evaluate(() => window.__npLocalModelObservation.turns.get("u"));
    assert.equal(final.text, "Ice has a lower density.");
    assert.ok(final.readable >= partial.first);
    assert.equal(final.liveFirst, partial.liveFirst);
    assert.ok(final.last_text_epoch_ms >= partial.liveFirst);
  } finally {
    await browser.close();
  }
});

test("an RF card must expose its own turn's value and unit before explanation streaming", async () => {
  const {observePredictionCard, predictionPresentation} = await import("../ci/openscience_prediction_visibility.mjs");
  const {predictionCard} = await import("../../ops/openscience-m4-dev/workspace-ui.mjs");
  const browser = await chromium.launch({headless:true});
  try {
    const page = await browser.newPage();
    await page.route("**/*", route => route.fulfill({contentType:"text/html",body:'<main data-message-id="turn"></main>'}));
    await page.goto("http://fixture.test/chat/measured");
    await page.addScriptTag({content: "window.makeCard = " + predictionCard.toString()});
    await page.evaluate(observeModelAnswer, "measured");
    await page.evaluate(observePredictionCard, "measured");
    const text = "Tg: -22.70 °C\n\nThe polymer softens around this temperature.";
    await page.evaluate(text => {
      const seen = window.__npLocalModelObservation;
      seen.armed = true;
      const tool = {callID:"call",messageID:"tool",sessionID:"measured"};
      window.read = (overrides = {}) => seen.prediction.snapshot("turn", "last", {...tool,...overrides},
        text, document.querySelector('[data-slot="session-turn-markdown"]')?.innerText ?? "");
      const card = window.makeCard({turn:"turn", message:"tool", call:"call", smiles:"*CC*",
        property:"Glass transition temperature", value:"-22.70", unit:"°C"}, "en");
      window.unit = card.querySelector('[data-slot="prediction-unit"]');
      window.unit.style.opacity = "0";
      document.querySelector("main").append(card);
    }, text);
    const settled = () => page.evaluate(() => new Promise(done =>
      requestAnimationFrame(() => requestAnimationFrame(() => done(window.read().card)))));
    assert.equal(await settled(), null);
    await page.evaluate(() => {window.unit.style.opacity = "1"; window.unit.style.position = "fixed"; window.unit.style.left = "-300px";});
    assert.equal(await settled(), null);
    await page.evaluate(() => {window.unit.style.position = ""; window.unit.style.left = "";});
    const reading = await settled();
    assert.ok(reading.confirmed >= reading.first);
    assert.equal(await page.evaluate(() => window.__npLocalModelObservation.first), null);
    for (const other of [{callID:"other"}, {messageID:"other"}, {sessionID:"other"}])
      assert.equal(await page.evaluate(other => window.read(other).card, other), null);
    await page.evaluate(() => {
      const node = document.createElement("div");
      node.dataset.slot = "session-turn-streaming-answer";
      node.textContent = "Tg: -22.70 °C";
      document.querySelector("main").append(node);
    });
    const line = await page.evaluate(() => window.read());
    assert.ok(line.line_at >= reading.confirmed);
    assert.equal(line.explanation_at, undefined);
    await page.evaluate(() => {document.querySelector("main > div").textContent += "\n\nThe polymer";});
    const partial = await page.evaluate(() => window.read());
    assert.ok(partial.partial && partial.explanation_at >= line.line_at);
    await page.waitForFunction(time => Date.now() > time, partial.explanation_at);
    await page.evaluate(text => {
      const node = document.querySelector("main > div");
      node.dataset.slot = "session-turn-markdown";
      node.textContent = text.replace("\n\n"," ");
    }, text);
    const {observation,final} = await page.evaluate(() => ({observation:window.read(),
      final:window.__npLocalModelObservation.turns.get("turn").last_text_epoch_ms}));
    const proof = predictionPresentation(observation, {tg_c:-22.698,end:reading.first-1},
      "*CC*", text, {final_visible_epoch_ms:final});
    assert.deepEqual(proof, {card_epoch_ms:reading.first, card_confirmed_epoch_ms:reading.confirmed,
      first_line_epoch_ms:line.line_at, explanation_epoch_ms:partial.explanation_at,
      explanation_matches:true, explanation_streamed:true});
  } finally {
    await browser.close();
  }
});
