// Measure two real UI actions separately from the ordinary assistant-click workload.
import assert from "node:assert/strict";
import { createHash, randomUUID } from "node:crypto";
import { open, readFile, writeFile } from "node:fs/promises";
import { resolve } from "node:path";
import { parseArgs } from "node:util";
import { developmentBrowser, enrolledMembers } from "./openscience_dev_browser.mjs";
import { firstVisibleFullReply, isSingleTestPrompt } from "./openscience_chat_diagnostics.mjs";
import { safeErrorKind } from "./openscience_platform_result.mjs";
import { observeActionNetwork } from "./openscience_chat_action_network.mjs";
import { waitForWave } from "./openscience_wave_gate.mjs";

const { values } = parseArgs({ options: {
  state: {type:"string"}, output: {type:"string"}, "history-run": {type:"string"},
  "history-only": {type:"boolean",default:false},
  "gate-prefix": {type:"string"}, segments:{type:"boolean",default:false}, users: {type:"string",default:"20"},
} });
const site = resolve(values.state);
const stack = JSON.parse(await readFile(resolve(site,"running.json")));
const count = Number(values.users), prior = values["history-run"];
const historyOnly = values["history-only"];
assert.ok(stack.environment === "deploy-m6" && stack.capacity_twenty && stack.platform_server_tls);
assert.ok([1,20].includes(count) && /^[a-f0-9-]{36}$/.test(prior));
const members = enrolledMembers(stack).slice(0,count);
const suffix = "?directory=" + encodeURIComponent("/openscience/files/general");
const question = "What colour is snow? Give a short answer.";
const report = {run:randomUUID(),history_run:prior,history_only:historyOnly,planned:count,accounts:{},stages:{},started:new Date().toISOString(),
  measures:{send:"Trusted send click to the native user message.updated event on a dedicated authenticated SSE stream; verified by persisted message ID and text.",
    old:"Trusted sidebar history click to the first sampled visible matching assistant text in that conversation; verified against native turn ID and text."}};
await (await open(values.output,"wx",0o600)).close();
const save = () => writeFile(values.output,JSON.stringify(report,null,2)+"\n",{mode:0o600});
const suite = await developmentBrowser(site,stack,[],{nativeCache:true});
const actors = members.map((member,i) => {
  const tag = "abcdefghijklmnopqrst"[i];
  const row = report.accounts[tag] = {};
  return {tag,member,row};
});
function recordFailure(row,stage,error) {
  (row.errors ??= {})[stage] = safeErrorKind(error);
}
async function stage(name,items,operation) {
  await Promise.all(items.map(async a => {
    try { await operation(a); }
    catch (error) { recordFailure(a.row,name,error); }
  }));
  await save();
}
function gate(name,prepared) {
  return waitForWave(values["gate-prefix"],name,count,prepared,name === "first" ? 1200000 : 300000);
}
function submitButton(actor) {
  return actor.editor.locator("xpath=ancestor::form").locator('button[type="submit"]');
}
async function stampTrustedClick(locator,key) {
  await locator.evaluate((node,key) => node.addEventListener("click",event => {
    if (event.isTrusted) window[key] = performance.timeOrigin + event.timeStamp;
  }, {once:true,capture:true}),key);
}

async function prepare(a) {
  a.row.setup_step = "login";
  a.context = await suite.device();
  if (values.segments) a.readNetwork = observeActionNetwork(a.context, stack.agent);
  a.bodyReads = new Map();
  a.loadedHistories = new Map();
  a.pendingHistories = new Map();
  a.oldResponses = new Map();
  a.context.on("request",r => {
    const url = new URL(r.url());
    if (url.origin !== stack.agent || r.method() !== "GET") return;
    const match = /^\/openscience-api\/session\/(ses_[\w-]+)\/message$/.exec(url.pathname);
    if (!match) return;
    const reads = a.bodyReads.get(match[1]) ?? [];
    reads.push({request:r, observed:performance.timeOrigin+performance.now()});
    a.bodyReads.set(match[1],reads);
  });
  a.context.on("response",r => {
    const url = new URL(r.url());
    if (url.origin !== stack.agent || r.request().method() !== "GET" || r.status() !== 200) return;
    const match = /^\/openscience-api\/session\/(ses_[\w-]+)\/message$/.exec(url.pathname);
    if (!match || (match[1] !== a.old && match[1] !== a.fresh)) return;
    const loaded = r.json().then(messages=>{
      if (!Array.isArray(messages)) return null;
      a.loadedHistories.set(match[1],messages);
      if (values.segments && match[1] === a.old) a.oldResponses.set(r.request(),messages);
      return messages;
    }).catch(()=>null);
    a.pendingHistories.set(match[1], loaded);
  });
  const page = a.page = await suite.app(a.context);
  page.setDefaultTimeout(120000);
  const who = await suite.login(page,a.member.username,a.tag);
  assert.equal(who.user_id,a.member.user_id);
  const sidebar = page.locator(".np-sidebar-desktop");
  a.row.setup_step = "enter_assistant";
  await sidebar.getByRole("button",{name:"智能助手",exact:true}).click();
  const frame = a.frame = await suite.workbench(page);
  const skip = page.frameLocator('iframe[title="智聚万物智能体工作台"]').getByRole("dialog")
    .getByRole("button",{name:/^Not now(?:\s|$)/i});
  await page.addLocatorHandler(skip,async () => { await skip.click(); a.row.setup_dismissed = true; },{times:1});
  const title = "Local model capacity " + prior + " " + a.tag;
  a.row.setup_step = "find_old_title";
  a.oldButton = sidebar.getByRole("button",{name:title,exact:true});
  await a.oldButton.waitFor();
  // Resolve only the title and ID. The browser must not read the old body in setup.
  const fixture = await frame.evaluate(async ({title,suffix}) => {
    const r = await fetch("/openscience-api/session" + suffix,{signal:AbortSignal.timeout(60000)});
    if (!r.ok) throw Error("History list unavailable");
    const list = await r.json(), matched = list.filter(s => s.title === title);
    if (matched.length !== 1) throw Error("Ambiguous conversation");
    return {old:matched[0].id, existing:list.map(s=>s.id)};
  },{title,suffix});
  a.old = fixture.old;
  assert.match(a.old,/^ses_[a-zA-Z0-9_-]+$/);
  a.row.old_session = a.old;
  a.row.setup_step = "find_home_editor";
  await frame.waitForFunction(() => location.pathname === "/",null,{timeout:20000});
  a.editor = frame.locator('[data-component="prompt-input"][role="textbox"][contenteditable="true"]');
  await a.editor.waitFor();
  a.row.send_entry = "assistant_home";
  const existing = new Set(fixture.existing);
  const promptRoute = url => url.origin === stack.agent && /^\/openscience-api\/session\/ses_[\w-]+\/(?:message|prompt_async)$/.test(url.pathname);
  a.row.session_creates_after_click = 0;
  page.on("response",r=>{
    const u = new URL(r.url());
    if (u.origin === stack.agent && u.pathname === "/openscience-api/session" && r.request().method() === "POST" && r.ok() && a.sendArmed) {
      a.row.session_creates_after_click++;
      a.created = r.json().then(data=>data.id).catch(()=>null);
    }
  });
  // Only this new home submission may reach the server. Remove the narrow guard before the old-chat measurement.
  a.guard = async route => {
    const r = route.request();
    if (r.method() !== "POST") return route.continue();
    const destination = new URL(r.url()).pathname.split("/").at(-2);
    if (!a.sendArmed || a.forwarded || existing.has(destination) || !a.created || await a.created !== destination ||
        !isSingleTestPrompt(r.postDataJSON(),question,stack.model_id)) {
      a.row.rejected_unexpected_post = true;
      return route.abort("blockedbyclient");
    }
    a.forwarded = true;
    return route.continue();
  };
  a.promptRoute = promptRoute;
  await a.context.route(promptRoute,a.guard);
  page.on("request",r => {
    const url = new URL(r.url());
    if (r.method() !== "POST" || !promptRoute(url)) return;
    a.fresh = url.pathname.split("/").at(-2);
    a.row.new_session = a.fresh;
    a.row.submissions = (a.row.submissions ?? 0) + 1;
    a.row.post_observed_epoch_ms ??= Date.now();
    const body = r.postDataJSON();
    a.row.correct_post = !existing.has(a.fresh) && isSingleTestPrompt(body,question,stack.model_id);
    a.row.route = url.pathname.split("/").at(-1);
    a.row.provider = body?.model?.providerID;
    a.post = r; a.requestId = body?.messageID;
    a.postFinished = r.response().then(async response => {
      if (!response || await response.finished()) return false;
      a.row.post_complete_epoch_ms = Date.now();
      return true;
    }).catch(()=>false);
  });
  page.on("response",r => {
    if (a.post && r.request() === a.post) {
      a.row.post_http = r.status();
      a.row.post_headers_epoch_ms = Date.now();
    }
  });
  // A server-originated message.updated is published after the native user-message write.
  // A separate authenticated SSE subscription does not rely on the composer's optimistic DOM.
  a.row.setup_step = "subscribe_native_events";
  await frame.evaluate(async suffix => {
    const seen = window.__npChatAction = {users:{},bodies:[],created:{},userInfo:{}};
    const source = seen.source = new EventSource("/openscience-api/event"+suffix);
    source.onmessage = event => {
      const item = JSON.parse(event.data), payload = item.payload ?? item;
      const info = payload.properties?.info;
      if (payload.type === "session.created" && info?.id && window.__npFirstSend)
        seen.created[info.id] ??= {received_epoch_ms:performance.timeOrigin+performance.now(), record_epoch_ms:info.time?.created};
      if (payload.type === "message.updated" && info?.role === "user" && window.__npFirstSend) {
        const turns = seen.users[info.sessionID] ??= {};
        turns[info.id] ??= performance.timeOrigin + performance.now();
        seen.userInfo[info.id] ??= info.time?.created;
      }
    };
    await new Promise((resolve,reject) => {
      const timeout = setTimeout(()=>reject(Error("SSE timeout")),15000);
      source.onopen = () => {clearTimeout(timeout); resolve();};
      source.onerror = () => {clearTimeout(timeout); reject(Error("SSE unavailable"));};
    });
  },suffix);
  if (values.segments) {
    await a.context.setExtraHTTPHeaders({"x-nexpoly-action-timing":"1"});
    a.row.clock_samples = [await sampleClock(frame)];
    if (a.tag === "a") {
      // Validate the complete diagnostic path on a different session before consuming the timed wave.
      const other = fixture.existing.find(id => id !== a.old && /^ses_[\w-]+$/.test(id));
      assert.ok(other);
      a.row.trace_probe = await frame.evaluate(async ({other,suffix}) => {
        const r = await fetch("/openscience-api/session/"+other+"/message"+suffix+"&limit=1");
        await r.arrayBuffer();
        return {http:r.status,id:r.headers.get("x-nexpoly-timing-id")};
      },{other,suffix});
      assert.equal(a.row.trace_probe.http,200);
      assert.match(a.row.trace_probe.id,/^[a-f0-9]{16}$/);
    }
  }
  if (!historyOnly) {
    a.row.setup_step = "fill_composer";
    await a.editor.fill(question);
    assert.equal((await a.editor.innerText()).trim(),question);
    await stampTrustedClick(submitButton(a),"__npFirstSend");
  }
  a.row.prepared = true;
  delete a.row.setup_step;
}

async function sampleClock(frame) {
  const before = Date.now();
  const frameEpoch = await frame.evaluate(() => performance.timeOrigin+performance.now());
  return {host_before_ms:before, browser_epoch_ms:frameEpoch, host_after_ms:Date.now()};
}

async function send(a) {
  a.sendArmed = true;
  await submitButton(a).click();
  a.row.send_click_epoch_ms = await a.frame.evaluate(() => window.__npFirstSend);
  assert.ok(a.row.send_click_epoch_ms);
  await a.frame.waitForFunction(() => Object.keys(window.__npChatAction.users).length > 0,null,{timeout:150000});
  assert.ok(a.forwarded && a.fresh && !a.row.rejected_unexpected_post);
  const events = await a.frame.evaluate(id=>window.__npChatAction.users[id] ?? {},a.fresh);
  assert.equal(Object.keys(events).length,1);
  const [msg,at] = Object.entries(events)[0];
  assert.ok(a.row.correct_post && a.row.submissions === 1 && (!a.requestId || a.requestId === msg));
  assert.ok(at >= a.row.send_click_epoch_ms);
  a.row.message_id = msg;
  if (values.segments) a.row.native_event_times = await a.frame.evaluate(({session,msg}) => ({
    created:window.__npChatAction.created[session] ?? null, user_created_epoch_ms:window.__npChatAction.userInfo[msg] ?? null,
  }),{session:a.fresh,msg});
  a.row.server_event_epoch_ms = at;
  a.row.send_to_server_event_ms = Math.round(at-a.row.send_click_epoch_ms);
}

async function armOld(a) {
  if (!historyOnly) await a.context.unroute(a.promptRoute,a.guard);
  await a.frame.evaluate(() => window.__npChatAction.source.close());
  await a.oldButton.scrollIntoViewIfNeeded();
  await stampTrustedClick(a.oldButton,"__npOldOpen");
  await a.page.evaluate(agent => {
    const frame = document.querySelector('iframe[title="智聚万物智能体工作台"]');
    window.addEventListener("message", event => {
      const data = event.data;
      if (event.origin !== agent || event.source !== frame?.contentWindow ||
          data?.type !== "np-trial:old-body-point" || document.hidden || !window.__npOldOpen) return;
      const rect = frame.getBoundingClientRect();
      const x = rect.left + frame.clientLeft + data.x, y = rect.top + frame.clientTop + data.y;
      if (document.elementFromPoint(x,y) === frame) event.source.postMessage({
        type:"np-trial:old-body-visible",id:data.id,revision:data.revision,at:performance.timeOrigin+performance.now(),
      },agent);
    });
  },stack.agent);
  await a.frame.evaluate(({old,portal}) => {
    const seen = window.__npChatAction;
    if (location.pathname === "/chat/"+old) throw Error("Already in old conversation");
    const candidates = new Map();
    const latest = new Map();
    let revision = 0;
    window.addEventListener("message", event => {
      const data = event.data, c = candidates.get(data?.revision);
      if (event.origin === portal && event.source === parent && data?.type === "np-trial:old-body-visible" && c && c.id === data.id && !c.visible) {
        c.visible = true;
        seen.bodies.push({id:c.id, at:data.at, normalized:c.normalized});
      }
    });
    const sample = () => {
      if (seen.stop) return;
      if (location.pathname === "/chat/"+old) {
        seen.old_route_epoch_ms ??= performance.timeOrigin+performance.now();
        for (const node of document.querySelectorAll('[data-message-id] [data-slot="session-turn-markdown"]')) {
          const id = node.closest("[data-message-id]").dataset.messageId;
          const rect = node.getBoundingClientRect();
          const left = Math.max(0,rect.left), right = Math.min(innerWidth,rect.right);
          const top = Math.max(0,rect.top), bottom = Math.min(innerHeight,rect.bottom);
          if (right <= left || bottom <= top || !node.contains(document.elementFromPoint((right+left)/2,(bottom+top)/2))) continue;
          const text = node.innerText.trim();
          if (/\bwhite\b/i.test(text)) {
            let candidate = latest.get(id);
            if (candidate?.text !== text) {
              candidate = {id, text, normalized:text.toLowerCase().match(/[a-z0-9]+/g)?.join(" ") ?? "", revision:++revision};
              latest.set(id,candidate);
              candidates.set(revision,candidate);
            }
            if (!candidate.visible) parent.postMessage({type:"np-trial:old-body-point",id,revision:candidate.revision,
              x:(right+left)/2,y:(bottom+top)/2},portal);
          }
        }
      }
      requestAnimationFrame(sample);
    };
    requestAnimationFrame(sample);
  },{old:a.old,portal:stack.parent});
  a.armedOld = true;
}

async function readHistory(a,id) {
  return a.frame.evaluate(async ({id,suffix}) => {
    const r = await fetch("/openscience-api/session/"+id+"/message"+suffix,{signal:AbortSignal.timeout(120000)});
    if (!r.ok) throw Error("Native messages unavailable");
    return r.json();
  },{id,suffix});
}
async function openOld(a) {
  await a.oldButton.click();
  a.row.old_click_epoch_ms = await a.page.evaluate(() => window.__npOldOpen);
  assert.ok(a.row.old_click_epoch_ms);
  await a.frame.waitForFunction(() => window.__npChatAction.bodies.length > 0,null,{timeout:150000});
  // The native UI's history response supplies the reference after the click. A cached UI with no
  // observed history response uses a separate readback; the visibility timestamp remains the original.
  const data = a.loadedHistories.get(a.old) ?? await a.pendingHistories.get(a.old) ?? await readHistory(a,a.old);
  const users = userTurns(data);
  assert.equal(users.length,1);
  const replies = data.filter(m => m.info.role === "assistant" && m.info.parentID === users[0].info.id && m.info.time?.completed);
  assert.equal(replies.length,1);
  const ids = [users[0].info.id,replies[0].info.id];
  const text = replies[0].parts.filter(p=>p.type==="text"&&!p.synthetic).map(p=>p.text).join(" ");
  const normalized = text.toLowerCase().match(/[a-z0-9]+/g)?.join(" ") ?? "";
  assert.ok(normalized.length >= 12);
  const handle = await a.frame.waitForFunction(firstVisibleFullReply,{ids,normalized},{timeout:150000});
  const visible = await handle.jsonValue();
  assert.ok(visible.at >= a.row.old_click_epoch_ms);
  a.row.visible_turns = [{id:visible.id,at:visible.at,normalized_length:normalized.length,
    normalized_sha256:createHash("sha256").update(visible.normalized).digest("hex")}];
  a.row.old_message_id = users[0].info.id;
  a.row.old_body_epoch_ms = visible.at;
  a.row.old_to_body_ms = Math.round(visible.at-a.row.old_click_epoch_ms);
  a.row.old_body_matched = true;
  if (values.segments) {
    a.row.old_route_epoch_ms = await a.frame.evaluate(() => window.__npChatAction.old_route_epoch_ms);
    a.row.clock_samples.push(await sampleClock(a.frame));
    a.matchesOld = data => data?.some(m => m.info?.id === replies[0].info.id &&
      m.info?.parentID === users[0].info.id && normalized === (m.parts.filter(p=>p.type==="text" && !p.synthetic)
        .map(p=>p.text).join(" ").toLowerCase().match(/[a-z0-9]+/g)?.join(" ") ?? ""));
  }
  await a.frame.evaluate(() => { window.__npChatAction.stop = true; });
}
const userTurns = messages => messages.filter(m => m.info?.role === "user" && m.parts?.some(p => p.type === "text" && p.text === question));
function saveNetwork(a) {
  if (a.readNetwork && Number.isFinite(a.row.send_click_epoch_ms))
    a.row.action_requests = a.readNetwork(a.old,a.fresh,a.row.send_click_epoch_ms,
      request => !!a.matchesOld?.(a.oldResponses.get(request)));
}
function countOldReads(a) {
  const starts = (a.bodyReads.get(a.old) ?? []).map(({request,observed}) => {
    const start = request.timing().startTime;
    return start > 0 ? start : observed;
  });
  a.row.pre_open_body_reads = starts.filter(t=>t < a.row.old_click_epoch_ms).length;
  a.row.observed_old_body_gets = starts.length;
}
async function verifySend(a) {
  let users = userTurns(a.loadedHistories.get(a.fresh) ?? []);
  if (!users.some(m=>m.info.id === a.row.message_id)) users = userTurns(await readHistory(a,a.fresh));
  assert.equal(users.length,1);
  assert.equal(users[0].info.id,a.row.message_id);
  assert.equal(users[0].info.sessionID,a.fresh);
  assert.ok(a.row.correct_post && a.row.submissions === 1);
  a.row.confirmed_own_send = true;
  if (a.row.route === "prompt_async" && a.row.post_http === 204)
    a.row.send_to_http_accepted_ms = Math.round(a.row.post_headers_epoch_ms-a.row.send_click_epoch_ms);
}
function summarize(metric,verified) {
  const rows = actors.map(a=>a.row);
  const vals = rows.filter(r => r[verified] && Number.isFinite(r[metric])).map(r=>r[metric]).sort((a,b)=>a-b);
  return {planned:count,verified:vals.length,p50_ms:vals[Math.ceil(.5*count)-1]??null,
    p95_ms:vals[Math.ceil(.95*count)-1]??null,max_verified_ms:vals.at(-1)??null,within_2s:vals.filter(x=>x<=2000).length};
}
try {
  for(let i=0;i<count;i+=4) await stage("prepare",actors.slice(i,i+4),prepare);
  const ready = actors.filter(a=>a.row.prepared);
  report.prepared_epoch_ms = Date.now();
  assert.equal(new Set(ready.map(a=>a.old)).size,ready.length);
  await save();
  if (!historyOnly) {
    report.stages.send = await gate("first",ready.length);
    await stage("send",ready,send);
    const submitted = ready.filter(a=>a.forwarded);
    assert.equal(new Set(submitted.map(a=>a.fresh)).size,submitted.length);
  }
  await stage("arm_old",ready,armOld);
  const readers = ready.filter(a=>a.armedOld);
  report.stages.old = await gate("return",readers.length);
  await stage("open_old",readers,openOld);
  for (const a of ready) saveNetwork(a);
  report.timed_windows_ended = new Date().toISOString();
  await save();
  // Readback begins after all timed open attempts, so validation does not add load to their window.
  for (let i=0;i<ready.length;i+=4) {
    const batch=ready.slice(i,i+4);
    for (const a of batch.filter(a=>a.row.old_click_epoch_ms)) countOldReads(a);
    await stage("verify_send",batch.filter(a=>a.row.message_id),verifySend);
  }
  report.summary = {send:summarize("send_to_server_event_ms","confirmed_own_send"),
    http_accepted:summarize("send_to_http_accepted_ms","confirmed_own_send"),
    old_conversation:summarize("old_to_body_ms","old_body_matched")};
  await save();
  // The UI can use a streaming synchronous POST. Closing its context at the acknowledgement
  // would terminate that transport while the model is still processing the accepted question.
  await Promise.all(ready.filter(a=>a.postFinished).map(async a => {
    let timer;
    try {
      const remaining = Math.max(1,a.row.post_observed_epoch_ms+930000-Date.now());
      a.row.post_completed = await Promise.race([a.postFinished,
        new Promise(resolve=>{timer=setTimeout(()=>resolve(false),remaining);})]);
    } finally { clearTimeout(timer); }
  }));
  if (historyOnly) {
    delete report.summary.send;
    delete report.summary.http_accepted;
    assert.ok(actors.every(a => !a.forwarded && !a.row.submissions && !a.row.rejected_unexpected_post));
  }
  if ((!historyOnly && report.summary.send.verified !== count) || report.summary.old_conversation.verified !== count) process.exitCode=2;
} finally {
  for (const a of actors) saveNetwork(a);
  report.ended = new Date().toISOString();
  await save();
  await suite.browser.close();
}
