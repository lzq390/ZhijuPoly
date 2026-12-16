// Click as soon as the ordinary login releases the portal. Never await hidden iframe readiness before clicking.
import assert from "node:assert/strict";
import {waitForWave} from "./openscience_wave_gate.mjs";
import {safeErrorKind} from "./openscience_platform_result.mjs";
import {open, readFile} from "node:fs/promises";
import {resolve} from "node:path";
import {parseArgs} from "node:util";
import {developmentBrowser, enrolledMembers} from "./openscience_dev_browser.mjs";
import {synchronizeLogins} from "./openscience_login_preload_trial.mjs";
import {observeEntryTiming, readEntryTiming} from "./openscience_entry_timing.mjs";
import {readDurations} from "../../ops/openscience-per-user-dev/request-timing.mjs";

const {values} = parseArgs({options:{"gate-prefix":{type:"string"},"entry-timing":{type:"boolean"},state:{type:"string"}, users:{type:"string"}, output:{type:"string"}, role:{type:"string"}}});
const entryTiming=!!values["entry-timing"];
const state = resolve(values.state), count = Number(values.users);
const stack = JSON.parse(await readFile(resolve(state,"running.json")));
assert.ok(stack.capacity_twenty && [1,20].includes(count));
const roles="abcdefghijklmnopqrst";
const first = values.role ? roles.indexOf(values.role) : 0;
assert.ok(first >= 0 && (!values.role || (count === 1 && values.role.length === 1)));
const members = enrolledMembers(stack).slice(first,first+count);
const suite = await developmentBrowser(state,stack,[],{nativeCache:true});
const output = await open(resolve(values.output),"wx",0o600);
const report = {start:new Date().toISOString(), planned:count, entry_timing:entryTiming, accounts:[]};
if (values["gate-prefix"]) assert.equal(count,20);
const barrier = synchronizeLogins(count,120000);
let wave;
const editor = '[data-component="prompt-input"][role="textbox"][contenteditable="true"]';
const frame = 'iframe[title="智聚万物智能体工作台"]';

async function visit(member,index) {
  const tag=roles[first+index], result={tag,ok:false};
  const context=await suite.device();
  const p=await context.newPage();
  const responses={};
  const liveChecks=[];
  p.on("response", res => {
    const url = new URL(res.url());
    const req=res.request();
    if (entryTiming && url.origin===stack.agent && url.pathname==="/_nexpoly/status" && req.headers()["x-nexpoly-entry-check"]==="1") {
      const validate=readDurations(res.headers()["server-timing"]).validate_call;
      liveChecks.push({req,status:res.status(),validate});
    }
    if (url.origin===stack.parent && ["/api/v1/auth/login","/api/v1/openscience/workspace-ticket"].includes(url.pathname) ||
        url.origin===stack.agent && ["/_nexpoly/auth/exchange","/_nexpoly/status","/openscience-api/session"].includes(url.pathname)) {
      const key=url.pathname+" "+res.status();
      responses[key]=(responses[key]??0)+1;
    }
  });
  try {
    p.setDefaultTimeout(90000);
    if (entryTiming) await observeEntryTiming(p,{parentOrigin:stack.parent,agentOrigin:stack.agent,frameSelector:frame,
      editorSelector:editor,marker:"login-probe-"+tag});
    await p.addInitScript(({app,agent,frame,marker})=>{
      if (location.origin === agent && self !== top) {
        document.addEventListener("input", e => {
          if (e.isTrusted && e.target.isContentEditable && e.target.innerText.trim() === marker)
            window.loginProbeInputTime = performance.timeOrigin + e.timeStamp;
        },true);
        return;
      }
      if (location.origin!==app || self!==top) return;
      const t=window.loginCompletionProbe={};
      const now=()=>performance.timeOrigin+performance.now();
      document.addEventListener("visibilitychange",()=>{t.visibilityChanges=(t.visibilityChanges??0)+1;});
      document.addEventListener("submit",e=>{if(e.isTrusted&&e.target.querySelector('input[type=password]'))t.submit=now();},true);
      window.addEventListener("message",e=>{
        if (e.origin!==agent || e.source!==document.querySelector(frame)?.contentWindow) return;
        if(e.data?.type==="nexpoly:openscience:ready") t.exchanged??=now();
        if(e.data?.type==="nexpoly:openscience:login-prepared") t.prepared??=now();
        if(e.data?.type==="nexpoly:openscience:login-unavailable" || e.data?.type==="nexpoly:openscience:error" ||
            e.data?.type==="nexpoly:openscience:expired") {
          t.workspaceFailure = e.data.type;
          t.workspaceFailureAt = now();
          const reasons = ["workspace_unavailable","workspace_timeout","workspace_disk_low_watermark",
            "workspace_disk_monitor_unavailable","workspace_restarting","workspace_transport_unavailable",
            "workspace_capacity","session_expired","authority_unavailable","stale_handoff","invalid_handoff"];
          t.workspaceFailureReason = reasons.includes(e.data.reason) ? e.data.reason : null;
        }
        if(e.data?.type==="nexpoly:openscience:verified") {
          t.verified??=now();
          if (t.click) t.verifiedAfterClick??=now();
        }
        if(e.data?.type==="general.sessions.snapshot") t.history??=now();
      });
      new MutationObserver(()=>{
        const account=document.querySelector('.np-sidebar-desktop [aria-label^="账号菜单："]');
        if (account?.getClientRects().length && !account.closest('[hidden],[inert],[aria-hidden=true]')) t.released??=now();
        if(document.querySelector('[role=dialog] [data-workspace-login-status]')) t.preparing??=now();
        if (t.click && !t.animationEnd && location.pathname === "/") {
          const home=document.querySelector('main[aria-busy="false"] [data-module-content="home"][data-module-phase="idle"]');
          if (home && !home.closest('[hidden],[inert],[aria-hidden="true"]')) t.animationEnd=now();
        }
      }).observe(document,{subtree:true,childList:true,attributes:true});
      document.addEventListener("click",e=>{
        if(e.isTrusted && location.pathname==="/research-tools" && e.target.closest('.np-sidebar-desktop button')?.textContent.trim()==="智能助手")
          t.click??=performance.timeOrigin+e.timeStamp;
      },true);
    },{app:stack.parent,agent:stack.agent,frame,marker:"login-probe-"+tag});
    await p.goto(stack.parent+"/research-tools",{waitUntil:"domcontentloaded"});
    const sidebar=p.locator(".np-sidebar-desktop");
    await sidebar.getByRole("button",{name:"游客账号菜单",exact:true}).click();
    await p.getByRole("menuitem",{name:"登录",exact:true}).click();
    const form=p.getByRole("dialog",{name:"登录工作空间"});
    await form.getByLabel("用户名",{exact:true}).fill(member.username);
    await form.getByLabel("密码",{exact:true}).fill((await readFile(resolve(state,"credentials",tag),"utf8")).trim());
    await barrier();
    if (values["gate-prefix"]) {
      wave ??= waitForWave(values["gate-prefix"], "strict", count, count);
      report.gate = await wave;
    }
    await form.getByRole("button",{name:"登录",exact:true}).click();
    await sidebar.getByRole("button",{name:"账号菜单："+member.username,exact:true}).waitFor();
    const assistant = sidebar.getByRole("button",{name:"智能助手",exact:true});
    const clicks = [assistant.click()];
    if (entryTiming) {
      // Starting a locator click on the hidden frame invokes Playwright's
      // escalating actionability retries. Arm the real reveal while clicking
      // the sidebar, then issue the same trusted editor click on the shown UI.
      clicks.push(p.waitForFunction(() => {
        const t = window.loginCompletionProbe;
        return t?.click && t.animationEnd && window.__npEntryReceipts?.some(at => at >= t.click);
      }).then(handle => handle.dispose()));
    }
    await Promise.all(clicks);
    const f=p.frameLocator(frame);
    const marker="login-probe-"+tag;
    const box=f.locator(editor);
    const commands = {};
    if (entryTiming) commands.editor_click_started = Date.now();
    await box.click();
    if (entryTiming) commands.input_sent = Date.now();
    await p.keyboard.insertText(marker);
    if (entryTiming) commands.input_acknowledged = Date.now();
    assert.equal(await box.innerText(),marker);
    await box.fill("");
    if (entryTiming) commands.followup_requested = Date.now();
    const timing=await box.evaluate(async(el,entryTiming)=>{
      const listStarted=performance.timeOrigin+performance.now();
      const response=await fetch("/openscience-api/session?directory="+encodeURIComponent("/openscience/files/general"),{cache:"no-store"});
      const headersAt=entryTiming ? performance.timeOrigin+performance.now() : null;
      if(!response.ok)throw Error("Current workspace is not interactive");
      const list=await response.json();
      const jsonAt=entryTiming ? performance.timeOrigin+performance.now() : null;
      if(!Array.isArray(list) || !el.isContentEditable)throw Error("Current workspace is not interactive");
      const complete=performance.timeOrigin+performance.now();
      return {input:window.loginProbeInputTime,listStarted,complete,...(entryTiming && {headersAt,jsonAt,
        serverTiming:response.headers.get("server-timing")?.slice(0,8192), timingId:response.headers.get("x-nexpoly-timing-id")})};
    },entryTiming);
    const t=await p.evaluate(()=>window.loginCompletionProbe);
    assert.ok(t.click && t.released && t.submit && timing.input>=t.click && timing.input<=timing.listStarted);
    Object.assign(result,{submit_epoch_ms:Math.round(t.submit),click_epoch_ms:Math.round(t.click),submit_to_visible_ms:Math.round(t.released-t.submit),
      click_after_visible_ms:Math.round(t.click-t.released), click_to_input_ms:Math.round(timing.input-t.click),
      click_to_verified_ms:t.verifiedAfterClick ? Math.round(t.verifiedAfterClick-t.click) : null,
      click_to_animation_end_ms:t.animationEnd ? Math.round(t.animationEnd-t.click) : null,
      input_to_followup_read_ms:Math.round(timing.listStarted-timing.input),
      followup_list_ms:Math.round(timing.complete-timing.listStarted),click_to_interactive_ms:Math.round(timing.complete-t.click),
      prepared_before_visible:!!t.prepared&&t.prepared<=t.released,
      verified_before_visible:!!t.verified&&t.verified<=t.released,
      history_before_visible:!!t.history&&t.history<=t.released,preparation_dialog:!!t.preparing});
    if (entryTiming) {
      const ms=value=>Number(value.toFixed(2));
      result.driver_commands_ms = Object.fromEntries(Object.entries(commands).map(([k,at]) => [k,ms(at-t.click)]));
      result.followup_list_timing={
        fetch_start_ms:ms(timing.listStarted-t.click),headers_received_ms:ms(timing.headersAt-t.click),json_complete_ms:ms(timing.jsonAt-t.click),
        fetch_to_headers_ms:ms(timing.headersAt-timing.listStarted),headers_to_json_ms:ms(timing.jsonAt-timing.headersAt),
        server_timing_ms:readDurations(timing.serverTiming),timing_id:/^[0-9a-f]{16}$/.test(timing.timingId??"") ? timing.timingId : null,
      };
      result.entry_timing=await readEntryTiming(p,box,t.click,t.animationEnd);
      result.entry_authority_requests=liveChecks.flatMap(({req,status,validate})=>{
        const {startTime,responseEnd}=req.timing();
        if(startTime<t.click-1 || startTime>timing.input+1) return [];
        return [{request_start_ms:Math.round(startTime-t.click), response_end_ms:responseEnd>=0 ? Math.round(startTime+responseEnd-t.click) : null,
          status, validate_call_ms:validate??null}];
      });
      assert.ok(result.entry_authority_requests.some(r=>r.status===200 && Number.isFinite(r.validate_call_ms)),
        "Missing live authorization for the measured click");
    }
    assert.ok(result.preparation_dialog && result.verified_before_visible && result.prepared_before_visible,
      "The portal released login before the workspace completed its authenticated preparation");
    result.ok=true;
  } catch(e) {
    result.error=safeErrorKind(e);
    result.responses=responses;
    result.portal=await p.evaluate(()=>{
      const t=window.loginCompletionProbe??{};
      return {received:Object.keys(t),visibility:document.visibilityState,visibilityChanges:t.visibilityChanges??0,
        failure:t.workspaceFailure??null,failure_reason:t.workspaceFailureReason??null,
        click_epoch_ms:Number.isFinite(t.click) ? Math.round(t.click) : null,
        submit_epoch_ms:t.submit ? Math.round(t.submit) : null,
        failure_after_submit_ms:t.workspaceFailureAt && t.submit ? Math.round(t.workspaceFailureAt-t.submit) : null,
        preparation:document.querySelector("[data-workspace-login-status]")?.textContent??null,
        dialog:document.querySelector("[role=dialog]")?.getAttribute("aria-label")??null};
    }).catch(()=>null);
    if (Number.isFinite(result.portal?.click_epoch_ms)) result.click_epoch_ms=result.portal.click_epoch_ms;
    const workspace=p.frames().find(f=>f.url().startsWith(stack.agent+"/"));
    result.workspace=workspace ? await workspace.evaluate(selector=>{
      const input=document.querySelector(selector);
      return {visibility:document.visibilityState,authorizedDocument:!!history.state?.npPage,
        documentVisible:document.documentElement.style.visibility!=="hidden",
        releaseMounted:!!document.querySelector('script[src*="index-production"]'),
        editor:!!input,editable:!!input?.isContentEditable,disabled:input?.getAttribute("aria-disabled")==="true"};
    },editor).catch(()=>null) : null;
  }
  finally {await context.close();}
  return result;
}
try { report.accounts=await Promise.all(members.map(visit)); }
finally {await suite.browser.close(); report.end=new Date().toISOString(); await output.writeFile(JSON.stringify(report,null,2)+"\n"); await output.close();}
if(report.accounts.some(r=>!r.ok))process.exitCode=1;
