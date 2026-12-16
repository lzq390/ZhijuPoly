// Verify fresh native session lists through the twenty-user station's public portal.
import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { readFile, writeFile } from "node:fs/promises";
import { resolve } from "node:path";
import { parseArgs } from "node:util";
import { developmentBrowser, enrolledMembers } from "./openscience_dev_browser.mjs";

const { values } = parseArgs({ options: { state: { type: "string" }, output: { type: "string" } } });
assert.ok(values.state && values.output, "Pass the isolated station state and a new output path");
const state = resolve(values.state);
const stack = JSON.parse(await readFile(resolve(state, "running.json"), "utf8"));
assert.ok(stack.capacity_twenty && stack.platform_server_tls && stack.environment === "deploy-m6");

const members = enrolledMembers(stack).slice(0, 20);
assert.equal(members.length, 20);
const prefix = "list-consistency-" + randomUUID();
const accounts = members.map((member, index) => ({ member, role: String.fromCharCode(97 + index), checks: [] }));
const output = { planned: accounts.length, run: prefix, started: new Date().toISOString() };
await writeFile(values.output, JSON.stringify(output), { flag: "wx", mode: 0o600 });
const suite = await developmentBrowser(state, stack, [], { nativeCache: true });

function probeTitle(account, suffix) {
  return prefix + "-" + account.role + "-" + suffix;
}

async function api(account, method, { id, search, title } = {}) {
  return account.frame.evaluate(async ({ method, id, search, title, origin }) => {
    if (location.origin !== origin) throw Error("Unexpected workspace origin");
    const url = new URL("/openscience-api/session" + (id ? "/" + id : ""), origin);
    url.searchParams.set("directory", "/openscience/files/general");
    if (search) url.searchParams.set("search", search);
    const response = await fetch(url, {
      method, cache: "no-store", credentials: "same-origin", redirect: "error", signal: AbortSignal.timeout(45_000),
      ...(title && { headers: { "Content-Type": "application/json" }, body: JSON.stringify({ title }) }),
    });
    if (!response.ok) throw Error("Session API HTTP " + response.status);
    return response.json();
  }, { method, id, search, title, origin: stack.agent });
}

async function stage(name, actors, operation) {
  const attempts = await Promise.allSettled(actors.map(async account => {
    await operation(account);
    account.checks.push(name);
  }));
  const errors = attempts.flatMap((attempt, i) =>
    attempt.status === "rejected" ? [actors[i].role + " " + attempt.reason.message] : []);
  if (errors.length) throw Error(name + " failed for " + errors.join(", "));
}

async function checkList(account, suffix) {
  const rows = await api(account, "GET");
  assert.ok(Array.isArray(rows));
  const isProbe = row => typeof row.title === "string" && row.title.startsWith(prefix);
  const matches = rows.filter(isProbe).map(({ id, title }) => ({ id, title }));
  const expected = suffix ? [{ id: account.id, title: probeTitle(account, suffix) }] : [];
  assert.deepEqual(matches, expected);
  const originalIds = new Set(rows.filter(row => !isProbe(row)).map(row => row.id));
  if (account.originalIds) assert.deepEqual(originalIds, account.originalIds, "Existing history changed during the probe");
  else account.originalIds = originalIds;
}

async function cleanupProbe(account) {
  // A successful POST whose reply was lost is still identifiable by this run's unique owner/title.
  const rows = await api(account, "GET", { search: probeTitle(account, "") });
  const titles = [probeTitle(account, "created"), probeTitle(account, "renamed")];
  for (const row of rows.filter(row => titles.includes(row.title))) {
    assert.match(row.id, /^ses_[A-Za-z0-9_-]+$/);
    assert.ok(!account.originalIds.has(row.id));
    assert.equal(await api(account, "DELETE", { id: row.id }), true);
  }
}

try {
  for (let i = 0; i < accounts.length; i += 5) {
    await stage("login", accounts.slice(i, i + 5), async account => {
      const page = await suite.app(await suite.device());
      const who = await suite.login(page, account.member.username, account.role);
      assert.equal(who.user_id, account.member.user_id);
      await page.locator(".np-sidebar-desktop").getByRole("button", { name: "智能助手", exact: true }).click();
      account.frame = await suite.workbench(page);
    });
  }
  // Finish each stage across all owners before starting the next simultaneous operation.
  await stage("initial", accounts, account => checkList(account));
  await stage("create", accounts, async account => {
    const title = probeTitle(account, "created");
    account.attemptedCreate = true;
    const created = await api(account, "POST", { title });
    assert.match(created.id, /^ses_[A-Za-z0-9_-]+$/);
    assert.ok(!account.originalIds.has(created.id));
    account.id = created.id;
    assert.equal(created.title, title);
  });
  assert.equal(new Set(accounts.map(account => account.id)).size, accounts.length);
  await stage("latest_create", accounts, account => checkList(account, "created"));
  await stage("rename", accounts, async account => {
    const title = probeTitle(account, "renamed");
    const row = await api(account, "PATCH", { id: account.id, title });
    assert.equal(row.title, title);
  });
  await stage("latest_rename", accounts, account => checkList(account, "renamed"));
  await stage("search_renamed", accounts, async account => {
    const rows = await api(account, "GET", { search: probeTitle(account, "renamed") });
    assert.deepEqual(rows.map(row => row.id), [account.id]);
  });
  await stage("delete", accounts, async account => {
    assert.equal(await api(account, "DELETE", { id: account.id }), true);
    account.deleted = true;
  });
  await stage("latest_delete", accounts, account => checkList(account));
  output.passed = true;
} catch (error) {
  output.passed = false;
  output.error = error.message;
  throw error;
} finally {
  try {
    await stage("cleanup", accounts.filter(account => account.attemptedCreate && !account.deleted), cleanupProbe);
  } finally {
    output.accounts = Object.fromEntries(accounts.map(account => [account.role, account.checks]));
    output.finished = new Date().toISOString();
    await writeFile(values.output, JSON.stringify(output, null, 2) + "\n", { mode: 0o600 });
    await suite.browser.close();
  }
}
