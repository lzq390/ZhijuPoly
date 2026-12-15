import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { EventEmitter, once } from "node:events";
import { mkdtemp, writeFile, rm } from "node:fs/promises";
import http from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { setTimeout as delay } from "node:timers/promises";
import { toolRouter } from "./tool-router.mjs";

async function waitFor(check) {
  const deadline = Date.now() + 3000;
  while (!check()) {
    assert.ok(Date.now() < deadline, "expected queue transition");
    await delay(2);
  }
}

async function candidate(t, beforeGrant = async () => {}, predictionOwners = 5, predictionSlots) {
  const root = await mkdtemp(join(tmpdir(), "np-pq-"));
  const peers = {}, pages = {}, turns = {}, grants = [], native = [], held = new Map();
  const gateway = http.createServer(async (req, res) => {
    const body = [];
    for await (const chunk of req) body.push(chunk);
    const msg = JSON.parse(Buffer.concat(body));
    const owner = req.headers["x-openscience-operation"];
    native.push(owner);
    assert.equal(msg.params.name, "predict_polymer_properties");
    held.set(owner, () => {
      held.delete(owner);
      res.end(JSON.stringify({ result: { owner } }));
    });
  });
  gateway.listen(join(root, "gateway"));
  await once(gateway, "listening");
  const keys = [..."abcdefghijklmnopqrstu"].slice(0, predictionOwners + 1);
  await writeFile(join(root, "ingress"), "secret");
  for (const owner of keys) {
    peers[owner] = join(root, owner);
    const tokenFile = join(root, owner + ".key");
    await writeFile(tokenFile, "generation-1");
    pages[owner] = { owner, grant: owner, active: new Set(), route: {tokenFile} };
  }
  const router = await toolRouter(
    {gateway_socket: join(root, "gateway"), ingress_file: join(root, "ingress"), peer_sockets: peers},
    async (method, grant) => {
      assert.equal(method, "delegations");
      grants.push(grant);
      await beforeGrant(grant);
      return {operation_token: grant.agent_session, valid_until: Date.now()/1000 + 30};
    },
    async page => { if (page.revoked) throw Object.assign(Error("login revoked"), {status:401}); },
    null, predictionOwners === 5 ? {capacityFive:true} : {predictionOwners, predictionSlots},
  );
  for (const owner of keys) turns[owner] = router.begin(pages[owner], owner, "generation-1");
  t.after(async () => {
    for (const release of held.values()) release();
    router.close();
    gateway.closeAllConnections();
    await new Promise(resolve => gateway.close(resolve));
    await rm(root, {recursive:true, force:true});
  });
  function call(owner, id = "one") {
    const req = http.request({socketPath:peers[owner], method:"POST", path:"/call",
      headers:{authorization:"Bearer " + turns[owner]}});
    const done = new Promise(resolve => {
      req.on("error", () => resolve({status:0}));
      req.on("response", async res => {
        const chunks = [];
        for await (const chunk of res) chunks.push(chunk);
        resolve({status:res.statusCode, body:Buffer.concat(chunks).toString()});
      });
    });
    req.end(JSON.stringify({session:owner, turn:"msg_turn", call:id,
      tool:"predict_polymer_properties", arguments:{smiles:"*CC*"}}));
    return {done, disconnect:() => req.destroy()};
  }
  async function active(owner) {
    const request = call(owner);
    await waitFor(() => held.has(owner));
    return request;
  }
  async function waiting(owner) {
    const request = call(owner);
    await waitFor(() => pages[owner].active.size === 1);
    return request;
  }
  return {router, pages, turns, grants, native, held, call, active, waiting};
}

test("five owners share two native slots in FIFO order with one grant and dispatch each", async t => {
  const c = await candidate(t);
  const a = await c.active("a"), b = await c.active("b");
  const pending = [a, b];
  for (const owner of "cde") pending.push(await c.waiting(owner));
  for (const owner of "acf") assert.equal((await c.call(owner, "excess").done).status, 429);
  assert.deepEqual(c.grants.map(g => g.agent_session), ["a", "b"]);
  for (const [release, admitted] of [["a","c"], ["b","d"], ["c","e"]]) {
    c.held.get(release)();
    await waitFor(() => c.held.has(admitted));
    assert.equal(c.held.size, 2);
  }
  c.held.get("d")();
  c.held.get("e")();
  const results = await Promise.all(pending.map(request => request.done));
  assert.deepEqual(results.map(r => [r.status, JSON.parse(r.body).owner]), [..."abcde"].map(owner => [200, owner]));
  assert.equal((await c.call("a").done).status, 409);
  assert.deepEqual(c.native, [..."abcde"]);
  assert.deepEqual(c.grants.map(g => [g.agent_session, g.workspace_session, g.call_id]),
    [..."abcde"].map(owner => [owner, owner, "one"]));
  assert.equal(new Set(c.grants.map(g => g.operation_id)).size, 5);
});

for (const limit of [10, 20]) test(`${limit} owners keep two native slots and reject overflow before creating a grant`, async t => {
  const c = await candidate(t, undefined, limit);
  const labels = "abcdefghijklmnopqrstu";
  const owners = [...labels.slice(0, limit)];
  const pending = [await c.active("a"), await c.active("b")];
  for (const owner of owners.slice(2)) pending.push(await c.waiting(owner));
  for (const owner of [owners[0], owners.at(-1), labels[limit]]) assert.equal((await c.call(owner, "excess").done).status, 429);
  assert.deepEqual(c.native, ["a", "b"]);
  for (let i = 0; i < owners.length - 2; i++) {
    c.held.get(owners[i])();
    await waitFor(() => c.held.has(owners[i + 2]));
    assert.equal(c.held.size, 2);
  }
  for (const owner of owners.slice(-2)) c.held.get(owner)();
  const results = await Promise.all(pending.map(request => request.done));
  assert.deepEqual(results.map(r => [r.status, JSON.parse(r.body).owner]), owners.map(owner => [200, owner]));
  assert.deepEqual(c.grants.map(g => g.agent_session), owners);
  assert.deepEqual(c.native, owners);
});

test("explicit native slots require the twenty-owner profile, a gateway and a bounded integer", async () => {
  for (const predictionSlots of [null, "4", 0, 1, 3.5, 9, NaN, Infinity]) {
    await assert.rejects(toolRouter({gateway_socket:"unused"}, null, null, null,
      {predictionOwners:20, predictionSlots}), /Invalid twenty-owner RF slots/);
  }
  for (const predictionOwners of [0, 5, 10, 20]) {
    const config = predictionOwners === 20 ? {} : {gateway_socket:"unused"};
    await assert.rejects(toolRouter(config, null, null, null, {predictionOwners, predictionSlots:4}),
      /Invalid twenty-owner RF slots/);
  }
});

for (const slots of [4, 8]) test(`twenty-owner RF uses ${slots} slots, rechecks waiters and traces each RPC privately`, async t => {
  const events = [];
  t.mock.method(console, "info", line => events.push(JSON.parse(line)));
  const c = await candidate(t, undefined, 20, slots);
  const running = [];
  const labels = "abcdefghijklmnopqrst";
  for (const owner of labels.slice(0,slots)) running.push(await c.active(owner));
  const expired = await c.waiting(labels[slots]);
  const next = await c.waiting(labels[slots + 1]);
  c.pages[labels[slots]].revoked = true;
  assert.equal((await c.call("a","duplicate").done).status,429);
  assert.equal(c.grants.length,slots);
  assert.equal(c.held.size,slots);
  await delay(10);
  c.held.get("a")();
  assert.equal((await expired.done).status,401);
  await waitFor(() => c.held.has(labels[slots + 1]));
  assert.equal(c.held.size,slots);
  for (const release of [...c.held.values()]) release();
  for (const req of [...running,next]) assert.equal((await req.done).status,200);
  assert.equal(c.grants.length,slots+1);
  assert.equal(c.native.includes(labels[slots]),false);
  assert.equal(events.length,slots+3);
  assert.equal(events.find(e => e.status === 429).dispatch_ms,null);
  assert.equal(events.find(e => e.status === 401).mcp_ms,null);
  for (const event of events) {
    assert.equal(event.slots,slots);
    assert.equal(event.event,"rf_prediction");
    assert.deepEqual(Object.keys(event).sort(), ["event","request","at_ms","slots","status","queue_wait_ms",
      "dispatch_ms","recheck_ms","delegation_ms","pre_send_check_ms","mcp_ms","delivery_check_ms"].sort());
    assert.match(event.request,/^[0-9a-f]{16}$/);
    if (event.status !== 200) continue;
    const parts = ["recheck_ms","delegation_ms","pre_send_check_ms","mcp_ms","delivery_check_ms"];
    assert.ok(parts.every(name => Number.isFinite(event[name]) && event[name] >= 0));
    assert.ok(Math.abs(parts.reduce((n,k) => n+event[k],0)-event.dispatch_ms)<0.01);
  }
  const last = createHash("sha256").update(c.grants.at(-1).operation_id).digest("hex").slice(0,16);
  assert.ok(events.find(e => e.request === last).queue_wait_ms >= 5);
});

test("disconnected, revoked, cancelled and rotated waiters never obtain a grant or native call", async t => {
  const c = await candidate(t);
  const a = await c.active("a"), b = await c.active("b");
  const revoked = await c.waiting("c"), disconnected = await c.waiting("d"), cancelled = await c.waiting("e");
  c.pages.c.revoked = true;
  disconnected.disconnect();
  await waitFor(() => c.pages.d.active.size === 0);
  c.router.cancelPredictions(c.pages.e, "e");
  assert.equal((await cancelled.done).status, 409);
  const rotated = await c.waiting("f");
  await writeFile(c.pages.f.route.tokenFile, "new-generation");
  c.held.get("a")();
  c.held.get("b")();
  assert.deepEqual(await Promise.all([revoked, disconnected, rotated].map(async r => (await r.done).status)), [401,0,401]);
  await Promise.all([a.done,b.done]);
  assert.deepEqual(c.native, ["a","b"]);
  assert.deepEqual(c.grants.map(g => g.agent_session), ["a","b"]);
});

test("a waiter has a deadline and a closed login during delegation cannot dispatch", async t => {
  let grantStarted, releaseGrant;
  const started = new Promise(resolve => { grantStarted = resolve; });
  const barrier = new Promise(resolve => { releaseGrant = resolve; });
  const c = await candidate(t, async grant => {
    if (grant.agent_session === "d") { grantStarted(); await barrier; }
  });
  const a = await c.active("a"), b = await c.active("b");
  const nativeTimeout = globalThis.setTimeout;
  const timer = t.mock.method(globalThis, "setTimeout", (f, ms, ...args) => nativeTimeout(f, ms === 20000 ? 10 : ms, ...args));
  assert.equal((await c.call("c").done).status, 429);
  timer.mock.restore();
  c.held.get("a")();
  c.held.get("b")();
  await Promise.all([a.done,b.done]);
  const d = c.call("d");
  await started;
  c.pages.d.clientClosed = true;
  releaseGrant();
  assert.equal((await d.done).status, 409);
  assert.deepEqual(c.native, ["a","b"]);
});

test("a completed async submission survives its response close, an abandoned browser request cancels only its own turn", async t => {
  const c = await candidate(t);
  const a = await c.active("a"), b = await c.active("b");
  const closed = new EventEmitter(), delivered = new EventEmitter();
  c.turns.c = c.router.begin(c.pages.c, "c", "generation-1", closed);
  c.turns.d = c.router.begin(c.pages.d, "d", "generation-1", delivered);
  const cancelled = await c.waiting("c"), continued = await c.waiting("d");
  closed.writableFinished = false;
  closed.emit("close");
  delivered.writableFinished = true;
  delivered.emit("close");
  c.router.cancelPredictions(c.pages.c, "d");
  assert.equal((await cancelled.done).status, 409);
  c.held.get("a")();
  await waitFor(() => c.held.has("d"));
  c.held.get("b")();
  c.held.get("d")();
  await Promise.all([a.done,b.done]);
  assert.equal((await continued.done).status, 200);
  assert.deepEqual(c.native, ["a","b","d"]);
});
