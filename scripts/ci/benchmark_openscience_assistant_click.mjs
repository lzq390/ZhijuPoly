// Simultaneous real sidebar clicks on the independent capacity site. Run --seed once per
// site before measuring. It creates one named empty session per active owner without submitting a prompt.
// Run again with a new --output for each round; the process fails on any missing sample.
import assert from "node:assert/strict";
import { waitForWave } from "./openscience_wave_gate.mjs";
import { observeEntryTiming, readEntryTiming } from "./openscience_entry_timing.mjs";
import { safeErrorKind } from "./openscience_platform_result.mjs";
import { open, readFile } from "node:fs/promises";
import { resolve } from "node:path";
import { parseArgs } from "node:util";
import { readDurations } from "../../ops/openscience-per-user-dev/request-timing.mjs";
import { developmentBrowser, enrolledMembers } from "./openscience_dev_browser.mjs";
import { armNativeInput, observeLogin, synchronizeLogins, typeAsAnimationEnds, waitForLoginWorkspace } from "./openscience_login_preload_trial.mjs";

const { values } = parseArgs({ options: {
  state: { type: "string" }, mode: { type: "string" }, output: { type: "string" },
  "gate-prefix": {type:"string"}, users: {type:"string"}, "loopback-ip": { type: "string" }, seed: { type: "boolean" }, "login-preload": {type:"boolean"},
  "login-open-on-ready": {type:"boolean"}, "input-on-animation-end": {type:"boolean"}, "entry-timing": {type:"boolean"}, help: { type: "boolean" },
} });
if (values.help) {
  console.log("node scripts/ci/benchmark_openscience_assistant_click.mjs --state SITE --mode shared|isolated --output NEW.json [--seed | --login-preload [--entry-timing] [--login-open-on-ready | --input-on-animation-end]] [--users N] [--loopback-ip 127.0.0.1|127.0.0.2]");
  process.exit(0);
}
assert.ok(values.state && values.output && ["shared", "isolated"].includes(values.mode));
const state = resolve(values.state);
const stack = JSON.parse(await readFile(resolve(state, "running.json")));
assert.ok((stack.capacity_ten || stack.capacity_twenty) && stack.environment === "deploy-m6");
const { parent, agent } = stack;
const mode = values.mode, ip = values["loopback-ip"] ?? (mode === "shared" ? "127.0.0.2" : "127.0.0.1");
assert.equal(ip, mode === "shared" ? "127.0.0.2" : "127.0.0.1", "Shared and isolated trials use distinct loopback addresses");
const members = enrolledMembers(stack);
const tags = stack.capacity_twenty ? "abcdefghijklmnopqrst" : "abcdefghij";
const users = values.users === undefined ? tags.length : Number(values.users);
assert.ok(Number.isInteger(users) && users >= 1 && users <= tags.length && (!values.seed || users === tags.length));
if (values["gate-prefix"]) assert.ok(users===20 && mode==="isolated" && !values.seed && !values["login-open-on-ready"]);
const actors = [...tags.slice(0, users)].map((tag, index) => ({ tag, member: members[index] }));
assert.equal(new Set(actors.map(a => a.member.user_id)).size, users);
const titlePrefix = "NexPoly click benchmark " + stack.deployment + " ";
const testTitles = [...tags].map(tag => titlePrefix + tag);
const timeout = 90000, frameSelector = 'iframe[title="智聚万物智能体工作台"]';
const editorSelector = '[data-component="prompt-input"][role="textbox"][contenteditable="true"]';
const loginPreload = !!values["login-preload"];
const entryTiming = !!values["entry-timing"];
assert.ok(!entryTiming || loginPreload, "Entry timing requires the prepared private workspace");
assert.ok(!loginPreload || (mode === "isolated" && !values.seed));
const openOnReady = !!values["login-open-on-ready"];
assert.ok(!openOnReady || loginPreload);
const inputAtEnd = !!values["input-on-animation-end"];
assert.ok(!inputAtEnd || (loginPreload && !openOnReady));
const loginBarrier = loginPreload ? synchronizeLogins(actors.length, timeout) : undefined;
const report = { started: new Date().toISOString(), mode, loopback_ip: ip, seed: !!values.seed,
  login_preload:loginPreload, open_on_ready:openOnReady, input_on_animation_end:inputAtEnd, entry_timing:entryTiming,
  planned_users: actors.length, parent, agent, rounds: {}, setup: {} };
const output = await open(resolve(values.output), "wx", 0o600);
let suite;
const now = () => performance.timeOrigin + performance.now();
const ms = v => Number(v.toFixed(2));
const assistant = a => a.page.locator(".np-sidebar-desktop").getByRole("button", {name: "智能助手", exact: true});
const toolsButton = a => a.page.locator(".np-sidebar-desktop").getByRole("button", {name: "实验工具", exact: true});
function category(request) {
  const url = new URL(request.url());
  if (url.origin === parent && url.pathname === "/api/v1/openscience/workspace-ticket") return "ticket";
  if (url.origin !== agent) return;
  if (url.pathname.startsWith("/_nexpoly/")) return url.pathname.split("/")[2];
  if (request.resourceType() === "document") return "workspace_document";
  if (url.pathname === "/openscience-api/session" && request.method() === "GET") return "session_list";
  if (/\/session\/[^/]+\/(prompt_async|message)$/.test(url.pathname) && request.method() === "POST") return "prompt_submit";
}
async function setup(a, beforeSubmit) {
  const ctx = await suite.device();
  a.page = await ctx.newPage();
  a.page.setDefaultTimeout(timeout);
  a.events = [];
  const pending = new WeakMap();
  a.page.on("request", req => {
    const type = category(req);
    if (!type) return;
    const entry = { type, start: now(), ...(type === "status" && req.headers()["x-nexpoly-entry-check"] === "1" && {entry_check:true}) };
    pending.set(req, entry); a.events.push(entry);
  });
  a.page.on("response", resp => {
    const e = pending.get(resp.request());
    if (!e) return;
    const headers = resp.headers();
    Object.assign(e, {status: resp.status(), response: now()});
    const stages = readDurations(headers["server-timing"]);
    if (Object.keys(stages).length) e.server_timing_ms = stages;
    const timingID = headers["x-nexpoly-timing-id"];
    if (/^[0-9a-f]{16}$/.test(timingID || "")) e.timing_id = timingID;
  });
  a.page.on("requestfailed", req => {
    const e = pending.get(req);
    if (e) e.failed = true;
  });
  if (loginPreload) {
    const origins = {parentOrigin:parent,agentOrigin:agent,frameSelector,editorSelector};
    await observeLogin(a.page, {...origins,title:titlePrefix+a.tag});
    if (entryTiming) await observeEntryTiming(a.page, {...origins,marker:"timing-"+a.tag});
  }
  await a.page.goto(parent + "/research-tools", { waitUntil: "domcontentloaded" });
  const identity = await suite.login(a.page, a.member.username, a.tag, beforeSubmit);
  assert.equal(identity.user_id, a.member.user_id);
  assert.equal(new URL(a.page.url()).pathname, "/research-tools");
  await toolsButton(a).waitFor();
  if (loginPreload) a.warm = await waitForLoginWorkspace(a.page, frameSelector, timeout, titlePrefix+a.tag);
}
async function sessionProbe(a, seed) {
  // The server-provided production script is also present on the shared release.
  // Ignore the about:blank and ticket-exchange documents during handoff.
  const doc = a.page.frameLocator(frameSelector).locator('html:has(script[src*="index-production"])');
  return doc.evaluate(async (_, { titles, tagIndex, seed, mode, origin }) => {
    if (location.origin !== origin) throw Error("Wrong OpenScience origin");
    const url = new URL("/openscience-api/session", location.origin);
    url.searchParams.set("directory", "/openscience/files/general");
    const options = { credentials: "same-origin", redirect: "error", cache: "no-store", signal: AbortSignal.timeout(seed ? 90000 : 30000) };
    const requested = performance.timeOrigin + performance.now();
    const resp = await fetch(url, options);
    if (!resp.ok) throw Error("Session list HTTP " + resp.status);
    const list = await resp.json();
    if (!Array.isArray(list)) throw Error("Invalid session list");
    const own = titles[tagIndex];
    const matches = list.filter(s => s.title === own);
    if (matches.length > 1) throw Error("Duplicate benchmark session");
    if (seed && !matches.length) {
      const created = await fetch(url, {...options, method:"POST", headers:{"Content-Type":"application/json"},
        body:JSON.stringify({title:own})});
      if (!created.ok) throw Error("Seed session HTTP " + created.status);
      const row = await created.json();
      if (row.title !== own || !row.id) throw Error("Seed session did not persist");
    } else if (!matches.length) throw Error("Run --seed before measuring this site");
    if (mode === "isolated" && list.some(s => s.title !== own && titles.includes(s.title))) throw Error("Foreign marker in private workspace");
    return { at: performance.timeOrigin + performance.now(), requested, doc: performance.timeOrigin };
  }, { titles: testTitles, tagIndex: actors.indexOf(a), seed, mode, origin: agent }, { timeout });
}
async function arm(a) {
  await assistant(a).evaluate((button, {origin, title, selector, privateWorkspace, loginPreload}) => {
    window.__npClickTrial = {};
    const oldFrame = document.querySelector(selector);
    button.addEventListener("click", e => {
      if (!e.isTrusted) return;
      const t = window.__npClickTrial;
      t.click = performance.timeOrigin + e.timeStamp;
      t.previousFrame = oldFrame;
      const ticketUrl = location.origin + "/api/v1/openscience/workspace-ticket";
      const ticketStart = new PerformanceObserver(list => {
        for (const entry of list.getEntries()) {
          if (entry.name === ticketUrl) t.ticketStart ??= performance.timeOrigin + entry.startTime;
        }
      });
      ticketStart.observe({type:"resource"});
      const motion = new MutationObserver(() => {
        const home = document.querySelector('main[aria-busy="false"] [data-module-content="home"][data-module-phase="idle"]');
        if (!home || home.hasAttribute("inert") || location.pathname !== "/") return;
        t.animationEnd = performance.timeOrigin + performance.now();
        const frame = home.querySelector(selector);
        t.frameVisibleAtEnd = !!frame?.getClientRects().length;
        if (loginPreload) frame?.contentWindow?.postMessage({type:"np-trial:animation-finished",click:t.click},origin);
        motion.disconnect();
      });
      motion.observe(document.querySelector("main"), {attributes:true,subtree:true,attributeFilter:["data-module-phase","data-module-content","inert","aria-busy"]});
      const stampHistory = () => {
        if (!t.snapshot || document.querySelector(selector) !== t.snapshotFrame) return;
        const labels = document.querySelectorAll(".np-sidebar-desktop .np-sidebar-session__main .np-sidebar-list-item__title");
        if (Array.from(labels).some(el => el.textContent === title && el.getClientRects().length)) {
          t.history ??= performance.timeOrigin + performance.now();
          historyObserver.disconnect();
        }
      };
      const historyObserver = new MutationObserver(stampHistory);
      historyObserver.observe(document.body, {childList:true,attributes:true,subtree:true});
      function snapshot(event) {
        const frame = document.querySelector(selector);
        if (event.origin !== origin || !frame || event.source !== frame.contentWindow || (!privateWorkspace && frame === oldFrame)) return;
        if (privateWorkspace && event.data?.type === "nexpoly:openscience:verified") t.verified = true;
        if ((privateWorkspace && !t.verified) || event.data?.namespace !== "openscience.zhijupoly" || event.data?.version !== 1 ||
          event.data?.type !== "general.sessions.snapshot" || !event.data?.sessions?.some(s => s.title === title)) return;
        t.snapshotFrame = frame;
        t.snapshot = performance.timeOrigin + performance.now();
        stampHistory();
      }
      window.addEventListener("message", snapshot);
      t.stop = () => {window.removeEventListener("message", snapshot); historyObserver.disconnect(); ticketStart.disconnect(); motion.disconnect();};
      const note = () => {
        if (button.getAttribute("aria-current") !== "page") return;
        observer.disconnect();
        requestAnimationFrame(() => { t.navigation_feedback = performance.timeOrigin + performance.now(); });
      };
      const observer = new MutationObserver(note);
      observer.observe(button, { attributes: true, attributeFilter:["aria-current"] });
      note();
    }, {capture:true, once:true});
  }, {origin:agent, title:titlePrefix+a.tag, selector:frameSelector, privateWorkspace:mode === "isolated", loginPreload});
}
async function failureState(a) {
  return a.page.evaluate(({selector, title}) => {
    const f = document.querySelector(selector);
    const trial = window.__npClickTrial;
    return { foreground: !document.hidden, assistant_path: location.pathname === "/",
      has_frame: !!f, frame_hidden: !f || !f.getClientRects().length,
      original_frame_replaced: !!f && !!trial?.previousFrame && f !== trial.previousFrame,
      marker_snapshot_received: !!trial?.snapshot, marker_rendered: !!trial?.history,
      marker_in_sidebar: [...document.querySelectorAll(".np-sidebar-desktop .np-sidebar-list-item__title")].some(el => el.textContent === title),
      retry_offered: [...document.querySelectorAll('[role="alert"] button')].some(el => el.textContent === "重试") };
  }, {selector:frameSelector,title:titlePrefix+a.tag}).catch(() => null);
}
async function inputProbe(a) {
  const pane = a.page.frameLocator(frameSelector), editor = pane.locator(editorSelector);
  // On a fresh browser the real release can open its model setup dialog in
  // front of the editor. Follow the same on-screen opt-out in either trial arm.
  const skip = pane.getByRole("dialog").getByRole("button", {name: /^Not now(?:\s|$)/i});
  let dismissed = null;
  await a.page.addLocatorHandler(skip, async () => {
    await skip.click();
    dismissed = await a.page.evaluate(() => performance.timeOrigin + performance.now());
  }, {times:1});
  try { await editor.click(); }
  finally { await a.page.removeLocatorHandler(skip); }
  // Capture the actual native input event timestamp inside the workspace renderer.
  const marker = "timing-" + a.tag;
  await editor.evaluate((el, marker) => {
    delete el.dataset.benchmarkInputAt;
    const onInput = () => {
      if (el.innerText.trim() === marker) {
        el.dataset.benchmarkInputAt = String(performance.timeOrigin + performance.now());
        el.removeEventListener("input", onInput);
      }
    };
    el.addEventListener("input", onInput);
  }, marker);
  await editor.fill(marker);
  const typed = await editor.evaluate(el => ({ text: el.innerText.trim(), at: Number(el.dataset.benchmarkInputAt) }));
  assert.equal(typed.text, marker);
  assert.ok(Number.isFinite(typed.at));
  await editor.fill("");
  return {at:typed.at, dismissed};
}
async function prepareBeforeClick(a, phase) {
  assert.ok(a.prepared, "Login/setup failed");
  if (phase === "return") {
    assert.ok(a.firstOk, "First click failed");
    await toolsButton(a).click();
  }
  // The route commits before the module gap and entry animation have finished.
  // Both clicks must begin on the fully displayed research tools page.
  await a.page.waitForFunction(() => location.pathname === "/research-tools" &&
    !!document.querySelector('main[aria-busy="false"] [data-module-content="researchTools"][data-module-phase="idle"]')?.getClientRects().length,
  null, {timeout, polling:"raf"});
  assert.notEqual(await assistant(a).getAttribute("aria-current"), "page");
  a.eventIndex = a.events.length;
  if (phase === "first" && loginPreload) {
    assert.ok(a.warm && a.events.filter(e=>e.type==="ticket").length===1 && a.events.some(e=>e.type==="ticket" && e.status===200),
      "Expected exactly one real ticket during login preparation");
    if (inputAtEnd) await armNativeInput(a.page.frameLocator(frameSelector).locator(editorSelector), "timing-" + a.tag);
  } else if (phase === "first" && mode === "isolated" && !values.seed) {
    assert.ok(!a.events.some(e => e.type === "ticket"), "Private ticket was issued before first click");
    assert.equal(await a.page.locator(frameSelector).count(), 0, "Private frame mounted before first click");
  }
  await arm(a);
}
async function waitForActiveDocument(a) {
  // The shared UI remounts its document on navigation. A hidden preloaded
  // frame may still exist immediately after click and must never satisfy this trial.
  await a.page.waitForFunction(({selector, remount}) => {
    const el = document.querySelector(selector), trial = window.__npClickTrial;
    return el && trial?.click && (!remount || el !== trial.previousFrame) && el.getClientRects().length;
  }, {selector: frameSelector, remount: mode === "shared"}, {timeout, polling:"raf"});
}
function net(a, from, click) {
  return (a.events ?? []).slice(from).map(e => ({ type:e.type, start_ms: ms(e.start-click),
    ...(e.entry_check && {entry_check:true}),
    ...(e.server_timing_ms ? {server_timing_ms:e.server_timing_ms} : {}), ...(e.timing_id ? {timing_id:e.timing_id} : {}),
    ...(e.response ? {headers_ms:ms(e.response-click),status:e.status} : {}), ...(e.failed ? {failed:true} : {}) }));
}
async function measure(a, phase, result) {
  const started = now();
  try {
    await assistant(a).click();
    await waitForActiveDocument(a);
    const [session, input, history] = await Promise.all([
      sessionProbe(a, false), inputAtEnd && phase === "first"
        ? typeAsAnimationEnds(a.page,a.page.frameLocator(frameSelector).locator(editorSelector),"timing-" + a.tag)
        : inputProbe(a), a.page.waitForFunction(selector => {
        const t = window.__npClickTrial;
        return t.snapshotFrame === document.querySelector(selector) && t.history;
      }, frameSelector, {timeout, polling:"raf"}),
    ]);
    const rendered = await history.jsonValue();
    await a.page.waitForFunction(() => !!window.__npClickTrial?.animationEnd, null, {timeout});
    if (loginPreload) {
      // A missing animation-end sample counts against the readiness diagnostic.
      // Preserve the independently observed interaction even when the frame was
      // unavailable for the hit test at that earlier instant.
      await a.page.waitForFunction(() => Number.isFinite(window.__npClickTrial?.parentHitAt), null, {timeout:2000})
        .catch(err => { if (err.name !== "TimeoutError") throw err; });
    }
    const t = await a.page.evaluate(() => {
      const {click, navigation_feedback, ticketStart, animationEnd, frameVisibleAtEnd, editorHit, editorHitAt, parentHitAt} = window.__npClickTrial;
      window.__npClickTrial.stop();
      return {click, navigation_feedback, ticketStart, animationEnd, frameVisibleAtEnd, editorHit, editorHitAt, parentHitAt};
    });
    assert.ok(t.click, "No trusted sidebar click");
    const elapsed = Math.max(session.at, input.at, rendered) - t.click;
    assert.ok(elapsed >= 0 && elapsed <= timeout, "Interactive deadline exceeded");
    Object.assign(result, { click_epoch_ms:ms(t.click), navigation_feedback_ms:t.navigation_feedback ? ms(t.navigation_feedback-t.click) : null,
      ticket_request_start_ms:t.ticketStart === undefined ? null : ms(t.ticketStart-t.click),
      verification_request_start_ms:ms(session.requested-t.click),
      verified_session_list_ms:ms(session.at-t.click), visible_history_ms:ms(rendered-t.click), workspace_ready_ms:ms(Math.max(rendered,session.at)-t.click), typed_ms:ms(input.at-t.click),
      setup_dismissed_ms: input.dismissed === null ? null : ms(input.dismissed-t.click), interactive_ms:ms(elapsed),
      animation_end_ms:ms(t.animationEnd-t.click), interactive_minus_animation_end_ms:ms(t.click+elapsed-t.animationEnd),
      frame_visible_at_animation_end:t.frameVisibleAtEnd,
      ...(loginPreload && {editor_hit_at_animation_end:t.editorHit === true,
        editor_hit_sample_delay_ms:t.editorHitAt === undefined ? null : ms(t.editorHitAt-t.animationEnd),
        parent_hit_sample_delay_ms:t.parentHitAt === undefined ? null : ms(t.parentHitAt-t.animationEnd)}),
      same_document:phase === "return" ? session.doc === a.firstDoc : null });
    result.network = net(a, a.eventIndex, t.click);
    assert.ok(!result.network.some(e => e.type === "prompt_submit"), "Benchmark submitted a model prompt");
    if (mode === "isolated") {
      if (phase === "first" && !loginPreload) {
        const tickets = result.network.filter(e => e.type === "ticket");
        assert.ok(tickets.length === 1 && tickets[0].status === 200, "Expected a single successful fresh ticket");
      }
      else {
        const sameDocument = phase === "first" ? session.doc === a.warm.doc : result.same_document;
        assert.ok(sameDocument && !result.network.some(e => e.type === "ticket"), "Warm entry remounted the private workspace");
        assert.ok(result.network.some(e => e.type === "status" && e.status === 200), "Warm return did not revalidate");
        if (loginPreload) {
          assert.ok(result.network.some(e => e.entry_check && e.start_ms >= 0 && e.status === 200 && e.server_timing_ms?.validate_call !== undefined),
            "Login-prepared entry did not perform live authorization");
          if (entryTiming) result.entry_timing = await readEntryTiming(a.page, a.page.frameLocator(frameSelector).locator(editorSelector), t.click, t.animationEnd);
          if (phase === "first") Object.assign(result,{same_document:sameDocument, prepared_to_click_ms:ms(t.click-a.warm.ready)});
        }
      }
    } else assert.ok(!result.network.some(e => e.type === "ticket"), "Shared baseline entered private handoff");
    if (phase === "first") { a.firstDoc = session.doc; a.firstOk = true; }
    result.ok = true;
  } catch (err) {
    result.error = safeErrorKind(err);
    result.ui = await failureState(a);
    const t = await a.page.evaluate(() => window.__npClickTrial?.click).catch(() => null);
    if (t) result.click_epoch_ms = ms(t);
    result.network = net(a, a.eventIndex, t || started);
  } finally { result.observed_wall_ms = ms(now() - started); }
}
function summary(all) {
  const rows = Object.values(all), good = rows.filter(r=>r.ok).map(r=>r.interactive_ms).sort((a,b)=>a-b);
  const rank = Math.ceil(.95 * rows.length), clicks = rows.map(r=>r.click_epoch_ms).filter(Number.isFinite);
  return { successes:good.length, attempted:rows.length, success_fraction:good.length/rows.length,
    p95_all_ms:good.length >= rank ? good[rank-1] : null, p95_explanation:"nearest rank; failed attempts exceed any successful latency",
    p50_success_ms:good.length ? good[Math.ceil(.5 * good.length)-1] : null,
    p95_success_ms:good.length ? good[Math.ceil(.95 * good.length)-1] : null,
    click_spread_ms:clicks.length > 1 ? ms(Math.max(...clicks)-Math.min(...clicks)) : null,
    first_click_to_all_interactive_ms:good.length === rows.length ? ms(Math.max(...rows.map(r=>r.click_epoch_ms+r.interactive_ms))-Math.min(...clicks)) : null };
}
async function collect(phase) {
  const accounts = Object.fromEntries(actors.map(a=>[a.tag, {ok:false}]));
  const preparation = await Promise.allSettled(actors.map(a=>prepareBeforeClick(a,phase)));
  const gate = await waitForWave(values["gate-prefix"], phase, actors.length, preparation.filter(r => r.status === "fulfilled").length);
  await Promise.all(actors.map(async (a,i) => {
    const r = preparation[i];
    if (r.status === "rejected") accounts[a.tag].error = safeErrorKind(r.reason);
    else await measure(a,phase,accounts[a.tag]);
  }));
  report.rounds[phase] = { accounts, summary:summary(accounts), ...(gate && {gate}) };
}
try {
  suite = await developmentBrowser(state, stack, [], {loopbackIp:ip,nativeCache:true});
  report.browser = suite.browser.version();
  const immediateAccounts = openOnReady && Object.fromEntries(actors.map(a=>[a.tag, {ok:false}]));
  // Stage only the synthetic browser setup before the shared login barrier.
  // All users still submit together and click the already loaded portal together.
  const stageForms = loginPreload && stack.capacity_twenty;
  const formReady = stageForms ? actors.map(() => Promise.withResolvers()) : [];
  await Promise.all(actors.map(async (a, index) => {
    if (stageForms && index >= 4) await formReady[index - 4].promise;
    try {
      await setup(a, stageForms ? () => { formReady[index].resolve(); return loginBarrier(); } : loginBarrier);
      a.prepared = true;
      report.setup[a.tag] = {ok:true, ...a.warm?.fields, ...(loginPreload && {login_network:net(a,0,a.warm.fields.login_submit_epoch_ms)})};
    }
    catch (err) { report.setup[a.tag] = {ok:false,error:safeErrorKind(err)}; }
    finally { if (stageForms) formReady[index].resolve(); }
    if (immediateAccounts) {
      try {
        await prepareBeforeClick(a,"first");
        await measure(a,"first",immediateAccounts[a.tag]);
      } catch (err) { immediateAccounts[a.tag].error = safeErrorKind(err); }
    }
  }));
  if (values.seed) {
    await Promise.all(actors.filter(a=>a.prepared).map(async a => {
      try {
        await prepareBeforeClick(a, "first");
        await assistant(a).click();
        await waitForActiveDocument(a);
        await sessionProbe(a, true);
      }
      catch (err) { report.setup[a.tag] = {ok:false,error:safeErrorKind(err)}; }
    }));
    report.ok = Object.values(report.setup).every(r=>r.ok);
  } else {
    if (immediateAccounts) report.rounds.first = {accounts:immediateAccounts,summary:summary(immediateAccounts)};
    else await collect("first");
    await collect("return");
    report.ok = Object.values(report.rounds).every(r=>r.summary.successes === actors.length);
  }
} catch (err) { report.ok = false; report.error = safeErrorKind(err); }
finally {
  await suite?.browser.close();
  report.ended = new Date().toISOString();
  await output.writeFile(JSON.stringify(report,null,2)+"\n");
  await output.close();
}
console.log(JSON.stringify({ok:report.ok,output:values.output,summary:Object.fromEntries(Object.entries(report.rounds).map(([k,v])=>[k,v.summary]))}));
if (!report.ok) process.exitCode = 1;
