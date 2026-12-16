import assert from "node:assert/strict";
import { createHash, X509Certificate } from "node:crypto";
import { lstatSync, readFileSync } from "node:fs";
import { readFile } from "node:fs/promises";
import { createRequire } from "node:module";
import { resolve } from "node:path";
import { setTimeout as sleep } from "node:timers/promises";
const require = createRequire(new URL("../../frontend/package.json", import.meta.url));
const { chromium } = require("playwright");
const profiles = JSON.parse(await readFile(new URL("../../backend/app/auth/openscience_candidates.json", import.meta.url)));

function browserProfile(stack) {
  const profile = profiles[stack.environment ?? "dev-m1"];
  const capacities = ["capacity_five", "capacity_ten", "capacity_twenty"].filter(key => stack[key] === true);
  assert.ok(capacities.length <= 1 && (!capacities.length || stack.environment === "deploy-m6"));
  return capacities.length ? profile[capacities[0]] : profile;
}

export function enrolledMembers(stack) {
  if (stack.environment === "deploy-m6") {
    const count = browserProfile(stack).member_count ?? 2;
    assert.equal(stack.members?.length, count);
    for (const member of stack.members) assert.equal(member.workspace_user_id, member.user_id);
    for (const key of ["user_id", "username"]) assert.equal(new Set(stack.members.map(m => m[key])).size, count);
    return stack.members;
  }
  return ["a", "b"].map((tag, i) => ({
    username: "test-user-" + tag, workspace_user_id: "test-user-" + tag, user_id: "10000000-0000-4000-8000-00000000000" + (i + 1),
  }));
}

export function retainedBindings(stack, registry) {
  const environment = stack.environment ?? "dev-m1";
  const users = enrolledMembers(stack).map(m => m.workspace_user_id);
  assert.deepEqual(Object.keys(stack.user_volumes).sort(), [...users].sort());
  const bindings = {};
  const mountRows = registry.format === 7 ? readFileSync("/proc/self/mountinfo", "utf8").trim().split("\n").map(r => r.split(" ")) : [];
  for (const user of users) {
    const owner = environment + "/" + user;
    const row = registry.workspaces[owner], volume = stack.user_volumes[user];
    assert.ok(row.initialized && row.uid > 0);
    if (stack.quota_files) {
      const pin = registry.quota_storage[owner];
      assert.deepEqual([pin.environment, pin.user_id, pin.workspace, pin.uid], [environment, user, row.id, row.uid]);
      let role = user.at(-1);
      if (environment === "deploy-m6") {
        role = Object.keys(registry.candidate_owners).find(k => registry.candidate_owners[k].user_id === user);
        assert.deepEqual([row.id, row.uid], [registry.candidate_owners[role].workspace, registry.candidate_owners[role].uid]);
      }
      if (registry.format === 7) {
        assert.ok(stack.capacity_twenty && environment === "deploy-m6" && users.length === 21);
        assert.equal(registry.nfs_endpoints, undefined);
        const direct = registry.direct_storage[owner], claim = registry.native_claim;
        assert.deepEqual([direct.uid, direct.user_id, direct.workspace, direct.role], [row.uid, user, row.id, role]);
        assert.match(pin.filesystem_uuid, /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/);
        assert.equal(direct.source, resolve(pin.mount, "workspace"));
        assert.equal(direct.filesystem_uuid, pin.filesystem_uuid);
        assert.equal(claim.phase, "src");
        assert.equal(claim.deployment, registry.deployment);
        assert.equal(direct.deployment, claim.deployment);
        assert.equal(direct.registry_sha256, claim.registry_sha256);
        assert.equal(claim.registry_sha256, createHash("sha256").update(resolve(stack.registry)).digest("hex"));
        assert.equal(claim.filesystem_uuids[role], pin.filesystem_uuid);
        assert.deepEqual(registry.host_media[owner], {file: direct.file, device: direct.device, inode: direct.inode});
        const roots = mountRows.filter(fields => fields[4] === pin.mount);
        assert.equal(roots.length, 1);
        const mount = roots[0];
        assert.deepEqual(mount.slice(2, 4), [direct.workspace_device, "/"]);
        assert.equal(mount[mount.indexOf("-") + 1], "ext4");
        assert.ok(!mountRows.some(fields => fields[4] === direct.source || fields[4].startsWith(direct.source + "/")));
        const host = mountRows.filter(fields => direct.file.startsWith(fields[4] === "/" ? "/" : fields[4] + "/"))
          .sort((a, b) => b[4].length - a[4].length)[0];
        assert.ok(host && host[2] === direct.device && host[host.indexOf("-") + 1] === "ext4");
        const workspace = lstatSync(direct.source), image = lstatSync(direct.file);
        assert.ok(workspace.isDirectory() && image.isFile() && image.nlink === 1);
        assert.deepEqual([workspace.ino, workspace.uid, workspace.gid, workspace.mode & 0o777, image.ino],
          [direct.workspace_inode, row.uid, row.uid, 0o700, direct.inode]);
        assert.equal(volume, "ext4:" + pin.filesystem_uuid);
      } else {
        const endpoint = registry.nfs_endpoints[owner];
        assert.ok(["src-", "dst-"].some(prefix => endpoint.slot === prefix + role));
        assert.match(endpoint.run_id, /^[0-9a-f]{12}$/);
        assert.equal(endpoint.volume, "nexpoly-m5-" + endpoint.run_id + "-" + endpoint.slot);
        assert.equal(volume, endpoint.volume);
      }
    } else {
      assert.equal(volume, "nexpoly-m1-" + registry.deployment.slice(0, 12) + "-" + row.id + "-data");
    }
    bindings[user] = { workspace_id: row.id, uid: row.uid, volume };
  }
  for (const field of ["workspace_id", "uid", "volume"])
    assert.equal(new Set(users.map(user => bindings[user][field])).size, users.length);
  return bindings;
}

export async function developmentBrowser(state, stack, additional = [], {loopbackIp = "127.0.0.1", nativeCache = false} = {}) {
  assert.ok(["127.0.0.1", "127.0.0.2"].includes(loopbackIp));
  const candidates = [{ state, stack }, ...additional];
  const origins = [], pins = [];
  for (const site of candidates) {
    const profile = browserProfile(site.stack);
    assert.ok(profile && site.stack.parent === profile.parent && site.stack.agent === profile.agent);
    origins.push(profile.parent, profile.agent);
    const file = site.stack.platform_server_tls ? "portal-chain.pem" : "tls.crt";
    const cert = new X509Certificate(await readFile(resolve(site.state, file)));
    for (const origin of [profile.parent, profile.agent]) assert.ok(cert.checkHost(new URL(origin).hostname));
    pins.push(createHash("sha256").update(cert.publicKey.export({type:"spki",format:"der"})).digest("base64"));
  }
  assert.equal(new Set(origins).size, origins.length);
  assert.equal(new Set(pins).size, pins.length);
  const hosts = origins.map(origin => new URL(origin).hostname);
  const browser = await chromium.launch({
    args: [
      ...(nativeCache ? [] : ["--no-proxy-server"]),
      "--host-resolver-rules=" + [...hosts.map(h => "MAP " + h + " " + loopbackIp), "MAP * ~NOTFOUND"].join(", "),
      "--ignore-certificate-errors-spki-list=" + pins.join(","),
    ],
  });
  async function device() {
    const c = await browser.newContext({
      viewport: { width: 1550, height: 1000 },
      serviceWorkers: "block",
      locale: "zh-CN",
      proxy: { server: "http://127.0.0.1:1", bypass: nativeCache
        ? [...origins.map(origin => new URL(origin).host), "<-loopback>"].join(",") : hosts.join(",") },
    });
    // Playwright disables the HTTP cache whenever request routing is installed.
    // Timing comparisons instead use a dead proxy with exact test host:port bypasses.
    if (!nativeCache) await c.route(/^https?:\/\//, route => origins.includes(new URL(route.request().url()).origin)
      ? route.continue() : route.abort());
    return c;
  }
  const sites = candidates.map(site => siteControls(site.state, site.stack));
  return { browser, device, sites, ...sites[0] };
}

function siteControls(state, stack) {
  const authorizedContexts = [];
  const { parent, agent } = stack;
  async function app(c) {
    const p = await c.newPage();
    await p.goto(parent + "/", { waitUntil: "domcontentloaded" });
    return p;
  }
  async function login(p, user, credential, beforeSubmit) {
    const members = enrolledMembers(stack);
    const index = members.findIndex(member => member.username === user);
    assert.notEqual(index, -1, "Login needs a member registered on this station");
    const slot = "abcdefghijklmnopqrstu"[index];
    if (credential !== undefined) assert.equal(credential, slot);
    const sidebar = p.locator(".np-sidebar-desktop");
    await sidebar.getByRole("button", { name: "游客账号菜单", exact: true }).click({ timeout: 25000 });
    await p.getByRole("menuitem", { name: "登录", exact: true }).click();
    const form = p.getByRole("dialog", { name: "登录工作空间" });
    await form.getByLabel("用户名", { exact: true }).fill(user);
    await form
      .getByLabel("密码", { exact: true })
      .fill((await readFile(resolve(state, "credentials", slot), "utf8")).trim());
    if (beforeSubmit) await beforeSubmit();
    await Promise.all([
      p.waitForResponse((r) => r.url() === parent + "/api/v1/auth/login" && r.status() === 200),
      form.getByRole("button", { name: "登录", exact: true }).click(),
    ]);
    const account = sidebar.getByRole("button", { name: "账号菜单：" + user, exact: true });
    if (stack.platform_dir && stack.capacity_twenty && index === members.length - 1) {
      const unavailable = p.getByText("智能助手暂时未就绪", {exact:true});
      await Promise.race([account.waitFor(), unavailable.waitFor()]);
      if (await unavailable.isVisible()) await p.getByRole("button", {name:"先使用其他功能"}).click();
    }
    await account.waitFor();
    authorizedContexts.push(p);
    return p.evaluate(async () => {
      const { session_id, user } = await (await fetch("/api/v1/auth/session")).json();
      return { session_id, user_id: user.id };
    });
  }
  async function logout(p, user) {
    await p
      .locator(".np-sidebar-desktop")
      .getByRole("button", { name: "账号菜单：" + user, exact: true })
      .click();
    await p.getByRole("menuitem", { name: "退出登录", exact: true }).click();
    await p
      .locator(".np-sidebar-desktop")
      .getByRole("button", { name: "游客账号菜单", exact: true })
      .waitFor();
  }
  async function workbench(p) {
    const startupMs = (stack.startup_timeout_seconds ?? 50) * 1000;
    const end = Date.now() + startupMs + 15000;
    while (Date.now() < end) {
      const f = p.frames().find((x) => x.url().startsWith(agent + "/") && !x.url().includes("/_nexpoly/"));
      if (
        f &&
        (await f
          .evaluate(() =>
            Boolean(
              history.state?.npPage &&
              document.querySelector('script[src*="index-production"]') &&
              document.documentElement.style.visibility !== "hidden",
            ),
          )
          .catch(() => false))
      )
        return f;
      const refused = p.getByRole("alert").filter({has:p.getByRole("button", {name:"重试", exact:true})});
      if (await refused.isVisible()) throw Error("Workspace handoff failed: " + (await refused.innerText()));
      await sleep(150);
    }
    throw Error("Authenticated November workspace did not render");
  }
  return { app, login, logout, workbench, authorizedContexts };
}
