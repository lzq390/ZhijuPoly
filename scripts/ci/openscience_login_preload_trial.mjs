// Browser-side evidence for the separate login-preparation experiment.
// Readiness is observed while the original workspace is still hidden.
import assert from "node:assert/strict";

export function synchronizeLogins(count, timeoutMs) {
  const arrived = Promise.withResolvers();
  let remaining = count, timer;
  return () => {
    if (!timer) timer = setTimeout(() => arrived.reject(Error("Login submission barrier timed out")), timeoutMs).unref();
    if (--remaining === 0) { clearTimeout(timer); arrived.resolve(); }
    return arrived.promise;
  };
}

export async function observeLogin(page, options) {
  await page.addInitScript(({parentOrigin, agentOrigin, frameSelector, editorSelector, title}) => {
    const now = () => performance.timeOrigin + performance.now();
    if (location.origin === agentOrigin) {
      const editorReady = () => {
        const el = document.querySelector(editorSelector);
        if (!el?.isContentEditable || el.getAttribute("aria-disabled") === "true") return;
        window.__npEditorAttached ??= now();
        editor.disconnect();
      };
      const editor = new MutationObserver(editorReady);
      editor.observe(document, {subtree:true, childList:true, attributes:true, attributeFilter:["contenteditable","aria-disabled"]});
      editorReady();
      window.addEventListener("message", e => {
        if (e.source !== parent || e.origin !== parentOrigin || e.data?.type !== "np-trial:animation-finished") return;
        const el = document.querySelector(editorSelector), rect = el?.getBoundingClientRect();
        const x = rect ? rect.left + rect.width / 2 : 0, y = rect ? rect.top + rect.height / 2 : 0;
        const canType = !!(el?.isContentEditable && rect.width && rect.height && !el.closest("[inert]") &&
          el.getAttribute("aria-disabled") !== "true" && el.contains(document.elementFromPoint(x,y)));
        parent.postMessage({type:"np-trial:editor-hit", click:e.data.click, at:now(), canType, x, y}, parentOrigin);
      });
      return;
    }
    if (location.origin !== parentOrigin || window !== top) return;
    const t = window.__npLoginStage = {};
    document.addEventListener("submit", e => { if (e.isTrusted && e.target.querySelector('input[type="password"]')) t.submit = now(); }, true);
    window.addEventListener("message", e => {
      const frame = document.querySelector(frameSelector);
      if (!frame || e.origin !== agentOrigin || e.source !== frame.contentWindow) return;
      if (e.data?.type === "np-trial:editor-hit") {
        const trial = window.__npClickTrial;
        if (!trial?.animationEnd || trial.click !== e.data.click) return;
        const rect = frame.getBoundingClientRect();
        const x = rect.left + frame.clientLeft + e.data.x, y = rect.top + frame.clientTop + e.data.y;
        trial.editorHit = e.data.canType && document.elementFromPoint(x,y) === frame;
        if (trial.editorHit) trial.editorPoint = {x,y};
        trial.editorHitAt = e.data.at;
        trial.parentHitAt = now();
        return;
      }
      if (location.pathname !== "/research-tools") return;
      if (e.data?.type === "nexpoly:openscience:verified") t.verified = now();
      if (t.verified && e.data?.namespace === "openscience.zhijupoly" && e.data?.type === "general.sessions.snapshot" &&
          e.data?.version === 1 && e.data.sessions?.some(s => s.title === title)) t.history ??= now();
    });
  }, options);
}

export async function armNativeInput(editor, marker) {
  await editor.evaluate((el, marker) => {
    const accept = event => {
      if (!event.isTrusted || el.innerText.trim() !== marker) return;
      el.dataset.trialTrustedInput = String(performance.timeOrigin + performance.now());
      el.removeEventListener("input", accept);
    };
    el.addEventListener("input", accept);
  }, marker);
}

export async function typeAsAnimationEnds(page, editor, marker) {
  const ready = await page.waitForFunction(() => {
    const t = window.__npClickTrial;
    return t?.parentHitAt && {point:t.editorPoint, visible:t.frameVisibleAtEnd};
  }, null, {polling:"raf",timeout:10000});
  const {point,visible} = await ready.jsonValue();
  assert.ok(visible && point, "Editor was not the visible hit target at the end of the transition");
  await page.mouse.click(point.x, point.y);
  await page.keyboard.insertText(marker);
  const {at,text} = await editor.evaluate(el => ({at:Number(el.dataset.trialTrustedInput),text:el.innerText.trim()}));
  assert.ok(Number.isFinite(at) && text===marker, "Actual mouse and keyboard input was not accepted");
  await editor.fill("");
  return {at,dismissed:null};
}

export async function waitForLoginWorkspace(page, frameSelector, timeout, title) {
  // In this experiment the browser harness waits at the login boundary. The
  // portal's ordinary login and guest flows keep their production behavior.
  await page.waitForFunction(() => !!window.__npLoginStage?.history, null, {timeout});
  const frame = page.frameLocator(frameSelector).locator('html:has(script[src*="index-production"])');
  const {attached, doc} = await frame.evaluate(async (_, timeout) => {
    if (!window.__npEditorAttached) await new Promise((resolve,reject) => {
      const watch = setInterval(() => { if (window.__npEditorAttached) { clearTimeout(timer); clearInterval(watch); resolve(); } }, 20);
      const timer = setTimeout(() => { clearInterval(watch); reject(Error("Editor bootstrap timed out")); }, timeout);
    });
    return {attached:window.__npEditorAttached, doc:performance.timeOrigin};
  }, timeout);
  const info = await page.evaluate(({selector,title}) => {
    const {submit,history,verified} = window.__npLoginStage;
    const response = performance.getEntriesByName(location.origin + "/api/v1/auth/login").at(-1);
    if (!response || !submit) throw Error("Missing login submission or response timing");
    const frame = document.querySelector(selector);
    if (!frame || frame.getClientRects().length || location.pathname !== "/research-tools") throw Error("Workspace became visible during login preparation");
    const labels = document.querySelectorAll(".np-sidebar-desktop .np-sidebar-list-item__title");
    if ([...labels].some(el=>el.textContent === title && el.getClientRects().length)) throw Error("Hidden workspace history displayed on tools page");
    return {submit, response:performance.timeOrigin+response.responseEnd, history, verified};
  }, {selector:frameSelector,title});
  const ready = Math.max(info.history, info.verified, attached, info.response);
  assert.ok(ready >= info.submit && ready >= doc);
  return {doc, ready, fields:{login_submit_epoch_ms:info.submit, login_http_ms:info.response-info.submit,
    login_through_warm_ms:ready-info.submit, auth_response_to_warm_ms:ready-info.response}};
}
