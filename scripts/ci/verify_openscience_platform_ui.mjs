// Exercise the member portal using the enrolled accounts, pinned HTTPS and the normal login dialog.
import assert from "node:assert/strict";
import {safeErrorKind, verifyOverviewSources} from "./openscience_platform_result.mjs";
import { open, readFile } from "node:fs/promises";
import { resolve } from "node:path";
import { parseArgs } from "node:util";
import { developmentBrowser, enrolledMembers } from "./openscience_dev_browser.mjs";
import { verifyFullSite } from "./openscience_m6_five_browser.mjs";

const {values} = parseArgs({options: {state:{type:"string"}, output:{type:"string"},
  users:{type:"string",default:"20"}, waves:{type:"string",default:"3"}, modules:{type:"string",default:"overview,database,knowledge,structure"}}});
const state = resolve(values.state), stack = JSON.parse(await readFile(resolve(state, "running.json")));
assert.ok(stack.capacity_twenty && stack.environment === "deploy-m6");
const members = enrolledMembers(stack), users = Number(values.users), waves = Number(values.waves);
assert.ok(Number.isInteger(users) && users > 0 && users <= 20 && Number.isInteger(waves) && waves > 0 && waves <= 10);
const modules = values.modules.split(","), paths = {overview:"/overview", database:"/database", knowledge:"/knowledge", structure:"/structure-workbench"};
assert.ok(modules.every(m => Object.hasOwn(paths,m) || (m === "workspace" && users === 20)));
const out = await open(resolve(values.output), "wx", 0o600);
const suite = await developmentBrowser(state, stack, [], {nativeCache:true});
const report = {started:new Date().toISOString(), groups:[], users, waves, modules};
const actors = [];
const response = (page, path) => page.waitForResponse(r => new URL(r.url()).origin === stack.parent
  && new URL(r.url()).pathname === "/api/v1/" + path && r.request().method() !== "OPTIONS");
async function login(i) {
  const ctx = await suite.device();
  const page = await suite.app(ctx);
  page.setDefaultTimeout(45000);
  const tag = "abcdefghijklmnopqrst"[i];
  const id = await suite.login(page, members[i].username, tag);
  assert.equal(id.user_id, members[i].user_id);
  return {tag, page, ctx};
}
async function ready({page}, key) {
  await page.goto(stack.parent + paths[key], {waitUntil:"domcontentloaded"});
  if (key === "overview") {
    await page.waitForFunction(() => document.querySelector(".ov-preview-tag")?.textContent.trim() === "数据已更新");
  } else if (key === "database") {
    await page.waitForFunction(() => document.querySelector(".dba-refresh-button")?.getAttribute("aria-busy") === "false");
  } else if (key === "knowledge") {
    await page.getByRole("searchbox", {name:"本地知识库检索词"}).fill("polymer");
  } else {
    await page.waitForFunction(() => !!document.querySelector("[data-workbench-tool=sync]:enabled"));
  }
}
function armClick({selector, eventType, key}) {
  window.stationActionTime = null;
  window.stationRenderTime = null;
  document.querySelector(selector).addEventListener(eventType, e => {
    if (!e.isTrusted) return;
    window.stationActionTime = performance.now();
    if (!["database","overview"].includes(key)) return;
    const button = e.currentTarget;
    let busySeen = false;
    const observer = new MutationObserver(() => {
      const busy = key === "overview" ? !!button.disabled : button.getAttribute("aria-busy") === "true";
      if (busy) busySeen = true;
      if (!busySeen || busy || (key === "overview" &&
        document.querySelector(".ov-preview-tag")?.textContent.trim() !== "数据已更新")) return;
      observer.disconnect();
      requestAnimationFrame(()=>requestAnimationFrame(()=>{window.stationRenderTime=performance.now();}));
    });
    observer.observe(button.closest("main") ?? document.body, {subtree:true, childList:true, characterData:true, attributes:true});
  }, {once:true,capture:true});
}
async function measure({page,tag}, key, iteration) {
  try {
    const controls = {overview:['button[aria-label="刷新总览数据"]',"click"], database:[".dba-refresh-button","click"],
      knowledge:[null,"click"], structure:[null,"input"]};
    let selector = controls[key][0], target;
    if (key === "knowledge" || key === "structure") {
      target = key === "knowledge" ? page.getByRole("button",{name:"运行检索"})
        : page.getByRole("textbox",{name:"SMILES 输入，自动同步到画板"});
      await target.evaluate(el => el.setAttribute("data-station-action","true"));
      selector = "[data-station-action=true]";
    } else target = page.locator(selector);
    if (key === "knowledge") {
      const close = page.getByRole("button",{name:"关闭详情",exact:true});
      if (await close.isVisible()) await close.click();
      await page.getByRole("searchbox", {name:"本地知识库检索词"}).fill(iteration % 2 ? "polymer" : "polyimide");
    }
    await page.evaluate(armClick,{selector,eventType:controls[key][1],key});
    let details;
    if (key === "overview") {
      const [r] = await Promise.all([response(page,"overview"),target.click()]);
      assert.equal(r.status(),200);
      const body = await r.json();
      verifyOverviewSources(body);
      await page.waitForFunction(() => document.querySelector(".ov-preview-tag")?.textContent.trim() === "数据已更新"
        && !document.querySelector('button[aria-label="刷新总览数据"]').disabled
        && Number(document.querySelector(".ov-metrics article:last-child strong")?.textContent.replaceAll(",","")) > 0);
      details = {knowledge_rows:body.knowledge.sources.map(s=>s.total)};
    } else if (key === "database") {
      const [s,d] = await Promise.all([response(page,"database-browser/datasets/summary"),
        response(page,"database-browser/datasets/analytics"),target.click()]);
      assert.equal(s.status(),200); assert.equal(d.status(),200);
      const datasets = (await s.json()).datasets;
      assert.ok(datasets.length > 0);
      await page.waitForFunction(() => document.querySelector(".dba-refresh-button")?.getAttribute("aria-busy") === "false");
      details = {datasets:datasets.length};
    } else if (key === "knowledge") {
      const [r] = await Promise.all([response(page,"knowledge/search"),target.click()]);
      assert.equal(r.status(),200);
      const body = await r.json();
      assert.ok(body.total > 0 && body.results[0].knowledge_id);
      const card = page.locator(".ks-result-card").first();
      await page.waitForFunction(id => document.querySelector(".ks-result-card")?.innerText.includes("#" + id), body.results[0].knowledge_id);
      assert.ok(await card.isVisible());
      details = {matches:body.total};
    } else {
      const smiles = iteration % 2 ? "CCO" : "CCC";
      const [r] = await Promise.all([response(page,"structure/standardize-smiles"),target.fill(smiles)]);
      assert.equal(r.status(),200);
      const canonical = await r.json();
      assert.equal(canonical.standardized_smiles,smiles);
      await page.waitForFunction(() => !!document.querySelector("[data-workbench-tool=sync]:enabled") &&
        !/等待输入|正在校验/.test(document.querySelector(".np-sw-smiles")?.innerText ?? ""));
      await page.locator("[data-workbench-tool=sync]").click();
      await page.waitForFunction(() => document.querySelector(".np-sw-smiles")?.innerText.includes("SMILES 与画板布局已同步"));
      assert.equal(await target.inputValue(),smiles);
    }
    if (["overview","database"].includes(key)) await page.waitForFunction(() => window.stationRenderTime !== null);
    const timing = await page.evaluate(async () => {
      if (window.stationActionTime === null) throw Error("Trusted input event missing");
      await new Promise(done=>requestAnimationFrame(()=>requestAnimationFrame(done)));
      return {start_epoch_ms:Math.round(performance.timeOrigin + window.stationActionTime),
        elapsed_ms:Math.round((window.stationRenderTime ?? performance.now()) - window.stationActionTime)};
    });
    return {tag, ok:true, ...timing, ...details};
  } catch (err) {
    return {tag, ok:false, error:safeErrorKind(err)};
  }
}
async function wave(group,key,i) {
  const rows = await Promise.all(group.map(a=>measure(a,key,i)));
  report.groups.push({module:key, iteration:i, load:group.length, rows});
  console.log(key,i,rows.filter(r=>r.ok).length + "/" + group.length);
}
try {
  for (let i=0;i<users;i+=4) actors.push(...await Promise.all(members.slice(i,Math.min(i+4,users)).map((_,j)=>login(i+j))));
  report.logged_in = actors.length;
  for (const key of modules) {
    if (key === "workspace") {
      for (let i=0;i<users;i+=4) await Promise.all(actors.slice(i,i+4).map(async a => {
        await a.page.locator(".np-sidebar-desktop").getByRole("button",{name:"智能助手",exact:true}).click();
        a.frame = await suite.workbench(a.page);
      }));
      const registry = JSON.parse(await readFile(resolve(stack.registry, "registry.json")));
      const {control, ...capacity} = await verifyFullSite(suite, stack, registry, members[20], actors);
      assert.equal(control, members[20].user_id);
      report.capacity = {...capacity, control_role:"U"};
      assert.equal(report.capacity.simultaneous_private_read_writes,20);
      continue;
    }
    for (let i=0;i<users;i+=4) await Promise.all(actors.slice(i,i+4).map(a=>ready(a,key)));
    for (let i=1;i<=waves;i++) await wave(actors,key,i);
  }
  report.ok = report.groups.every(g=>g.rows.every(r=>r.ok));
} catch (err) {
  report.ok = false;
  report.error = safeErrorKind(err);
} finally {
  report.finished = new Date().toISOString();
  await out.writeFile(JSON.stringify(report,null,2)+"\n");
  await out.close();
  await suite.browser.close();
}
if (!report.ok) process.exitCode = 1;
