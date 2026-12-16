// Run against the disposable capacity fixture. Only synthetic members 30–49 are used.
import assert from "node:assert/strict";
import { readFile, writeFile } from "node:fs/promises";
import { createRequire } from "node:module";

const require = createRequire(new URL("../../frontend/package.json", import.meta.url));
const { chromium } = require("playwright");
const [passwordFile, protocol, output, tasks = "0"] = process.argv.slice(2);
const expectedJobs = Number(tasks);
assert.ok(Number.isSafeInteger(expectedJobs) && expectedJobs >= 0 && expectedJobs <= 100);
assert.ok(passwordFile && output && ["legacy", "aggregate"].includes(protocol),
  "Expected fixture password file, legacy|aggregate, and a new result JSON path");
const origin = "http://localhost:5173";
const password = (await readFile(passwordFile, "utf8")).trim();
const legacy = ["structure-library/records", "monomer-md/jobs", "monomer-dft/jobs",
  "polymer-md/jobs", "monomer-polymerization/batch/jobs", "knowledge/sources", "usage/summary", "usage/activity"];
const expected = protocol === "legacy" ? legacy : ["overview"];
const overviewRoutes = new Set([...legacy, "overview"]);
const browser = await chromium.launch({args: ["--host-resolver-rules=MAP localhost 127.0.0.1, MAP * ~NOTFOUND", "--no-proxy-server"]});
const rows = [];
const cohorts = [];
function installObserver() {
  const refresh = document.querySelector('button[aria-label="刷新总览数据"]');
  const badge = document.querySelector(".ov-preview-tag");
  if (!refresh || refresh.disabled || badge?.textContent.trim() !== "数据已更新") throw Error("Overview is not ready");
  window.overviewTiming = null;
  const sent = (evt) => {
    if (!evt.isTrusted) return;
    const started = performance.now();
    let sawBusy = false;
    const observer = new MutationObserver(() => {
      if (refresh.disabled || badge.textContent.trim() === "正在同步数据") sawBusy = true;
      if (!sawBusy || refresh.disabled || badge.textContent.trim() === "正在同步数据") return;
      observer.disconnect();
      requestAnimationFrame(() => requestAnimationFrame(() => {
        window.overviewTiming = {
          started: performance.timeOrigin + started,
          elapsed: performance.now() - started,
          ready: badge.textContent.trim() === "数据已更新",
          knowledge: [...document.querySelectorAll(".ov-metric")].find(el => el.innerText.includes("知识库"))?.innerText.replaceAll(",", "").includes("2000"),
          jobs: document.querySelector(".ov-metric strong")?.textContent.trim(),
          markers: document.querySelector(".ov-notice-list")?.innerText.match(/overview-marker-\d+/g) ?? [],
        };
      }));
    });
    observer.observe(document.querySelector(".ov-page"), {attributes: true, childList: true, characterData: true, subtree: true});
  };
  refresh.addEventListener("click", sent, {once:true, capture:true});
}
async function prepare(index) {
  const suffix = String(index + 30);
  const context = await browser.newContext({locale:"zh-CN", viewport:{width:1500, height:960}, serviceWorkers:"block"});
  const page = await context.newPage();
  page.setDefaultTimeout(18000);
  const auth = await context.request.post(origin+"/api/v1/auth/login", {data:{username:"capacity-test-"+suffix, password}, headers:{Origin:origin}});
  assert.equal(auth.status(), 200);
  const session = await auth.json();
  assert.equal(session.account_type, "member");
  assert.equal(session.user.username, "capacity-test-"+suffix);
  await page.goto(origin+"/overview", {waitUntil:"domcontentloaded"});
  await page.waitForFunction(() => document.querySelector(".ov-preview-tag")?.textContent.trim() === "数据已更新");
  assert.ok((await page.locator(".ov-notice-list").innerText()).includes("overview-marker-"+suffix));
  return {page, suffix};
}
async function wave(group, load, iteration) {
  await Promise.all(group.map(({page}) => page.evaluate(installObserver)));
  const batch = await Promise.all(group.map(async ({page, suffix}) => {
    const status = [];
    let jobResponse;
    const track = response => {
      const {origin: host, pathname} = new URL(response.url());
      const route = pathname.replace(/^\/api\/v1\//, "");
      if (host === origin && overviewRoutes.has(route)) status.push([route, response.status()]);
      if (host === origin && route === (protocol === "legacy" ? "polymer-md/jobs" : "overview")) jobResponse = response;
    };
    page.on("response", track);
    try {
      await page.getByRole("button", {name:"刷新总览数据"}).click();
      await page.waitForFunction(() => window.overviewTiming);
      const t = await page.evaluate(() => window.overviewTiming);
      assert.ok(t.ready && t.knowledge, "Incomplete overview");
      assert.deepEqual(t.markers, ["overview-marker-"+suffix]);
      assert.equal(t.jobs, String(expectedJobs));
      const payload = await jobResponse.json();
      const pageJobs = protocol === "legacy" ? payload : payload.tasks.polymerMd;
      assert.equal(pageJobs.total, expectedJobs);
      assert.equal(pageJobs.items.length, expectedJobs);
      assert.equal(new Set(pageJobs.items.map(row => row.job_id)).size, expectedJobs);
      assert.ok(pageJobs.items.every(row => row.job_id.startsWith(suffix.padStart(8,"0")+"-")));
      assert.deepEqual(status.map(([route]) => route).sort(), [...expected].sort());
      assert.ok(status.every(([,code]) => code === 200));
      return {load, iteration, actor:Number(suffix), ok:true, start_ms: Math.round(t.started), elapsed_ms: Math.round(t.elapsed), reads:status.length};
    } catch (error) {
      return {load, iteration, actor:Number(suffix), ok:false, reason:String(error?.message).split("\n")[0].slice(0,180), reads:status.length};
    } finally {
      page.off("response", track);
    }
  }));
  rows.push(...batch);
}
try {
  for (let i=0; i<20; i+=2) cohorts.push(...await Promise.all([prepare(i), prepare(i+1)]));
  for (const actor of cohorts) await wave([actor], 1, 1);
  for (let n=1; n<=3; n++) await wave(cohorts, 20, n);
  await writeFile(output, JSON.stringify({protocol, chromium:browser.version(), rows},null,2)+"\n",{flag:"wx"});
  for (const load of [1,20]) {
    const sample=rows.filter(row => row.load===load);
    const done=sample.filter(row=>row.ok).map(row=>row.elapsed_ms).sort((a,b)=>a-b);
    console.log({load, scheduled:sample.length, completed:done.length, p95_ms:done[Math.ceil(sample.length*0.95)-1] ?? null,
      failures:sample.filter(row=>!row.ok).map(row=>row.reason).slice(0,3)});
  }
  assert.ok(rows.every(row => row.ok));
} finally {
  await browser.close();
}
