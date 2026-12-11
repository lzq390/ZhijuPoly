import assert from "node:assert/strict";

// The renderer clock of every document is converted to the same epoch. Install
// before login and read only after the existing interaction endpoint completes.
export function observeEntryTiming(page, {parentOrigin, agentOrigin, frameSelector, editorSelector, marker}) {
  return page.addInitScript(({parentOrigin, agentOrigin, frameSelector, editorSelector, marker}) => {
    if (self === top && location.origin === parentOrigin) {
      const receipts = window.__npEntryReceipts = [];
      document.addEventListener("nexpoly:workspace-entry-authorized", event => {
        if (event.target === document.querySelector(frameSelector)) {
          receipts.push(performance.timeOrigin + event.timeStamp);
        }
      });
    } else if (self !== top && location.origin === agentOrigin) {
      const events = window.__npEntryEditor = {focus: [], input: []};
      document.addEventListener("focusin", event => {
        if (event.isTrusted && event.target.matches(editorSelector)) events.focus.push(performance.timeOrigin + event.timeStamp);
      }, true);
      document.addEventListener("input", event => {
        if (event.isTrusted && event.target.matches(editorSelector) && event.target.innerText.trim() === marker) {
          events.input.push(performance.timeOrigin + event.timeStamp);
        }
      }, true);
    }
  }, {parentOrigin, agentOrigin, frameSelector, editorSelector, marker});
}

export async function readEntryTiming(page, editor, click, animationEnd) {
  const [receipt, events] = await Promise.all([
    page.evaluate(click => window.__npEntryReceipts.find(at => at >= click), click),
    editor.evaluate((_, click) => ({
      focus: window.__npEntryEditor.focus.find(at => at >= click),
      input: window.__npEntryEditor.input.find(at => at >= click),
    }), click),
  ]);
  assert.ok([click, receipt, animationEnd, events.focus, events.input].every(Number.isFinite),
    "Missing click, accepted entry authorization, animation finish, editor focus or trusted input");
  // Cross-origin performance timers can independently round a timestamp to 1ms.
  assert.ok(animationEnd >= click, "Animation finish preceded the measured click");
  assert.ok(Math.max(receipt, animationEnd, events.focus) <= events.input + 1,
    "Trusted input preceded authorization, animation finish or focus");
  const elapsed = at => Number((at - click).toFixed(2));
  return {authorization_receipt_ms: elapsed(receipt), animation_end_ms: elapsed(animationEnd),
    editor_focus_ms: elapsed(events.focus), first_trusted_input_ms: elapsed(events.input)};
}
