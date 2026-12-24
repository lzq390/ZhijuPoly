import assert from "node:assert/strict";
import { EventEmitter } from "node:events";
import { mkdtemp, rm, writeFile } from "node:fs/promises";
import http from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { Readable } from "node:stream";
import test from "node:test";
import { setTimeout as delay } from "node:timers/promises";
import { toolRouter } from "./tool-router.mjs";

test("mixed admission hands off to one native FIFO and forwards only the matching abort", async t => {
  // No sockets. Hold all private MCP responses until the cancellation arrives.
  const root = await mkdtemp(join(tmpdir(), "mixed-tool-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const handlers = new Map(), calls = new Map(), issued = new Map(), cancelled = [];
  t.mock.method(http, "createServer", handler => {
    const server = new EventEmitter();
    server.listen = path => {
      handlers.set(path, handler);
      queueMicrotask(() => server.emit("listening"));
    };
    server.close = server.closeAllConnections = () => {};
    return server;
  });
  const tg = "Glass transition temperature";
  t.mock.method(http, "request", options => {
    const request = new EventEmitter();
    request.end = () => calls.set(options.headers["x-openscience-operation"], () => {
      const result = { structuredContent: { predictions: { [tg]: 72 }, units: { [tg]: "°C" } } };
      const incoming = Readable.from([Buffer.from(JSON.stringify({ result }))]);
      incoming.statusCode = 200;
      request.emit("response", incoming);
    });
    return request;
  });
  const auth = async (path, data) => {
    assert.equal(path, "delegations");
    if (data.action === "cancel") {
      cancelled.push(data);
      return { state: "cancelled" };
    }
    issued.set(data.agent_session, data.operation_id);
    return { operation_token: "grant-" + data.agent_session, valid_until: Date.now() / 1000 + 30 };
  };
  const peers = {};
  for (const owner of "abcdefghijklmnopqrst") {
    peers[owner] = join(root, owner);
    await writeFile(peers[owner], "fixture");
  }
  const config = { mixed_gate: true, isolated_tg: true, peer_sockets: peers, ingressCredential: "private",
    gateway_socket: join(root, "gateway") };
  const options = { predictionOwners: 20, predictionSlots: 8 };
  await assert.rejects(toolRouter({ ...config, isolated_tg: false }, auth, null, {}, options));
  const router = await toolRouter(config, auth, async () => {}, {}, options);
  t.after(() => router.close());
  const pages = {};
  const waiting = Object.keys(peers).map(owner => {
    const page = { owner, login: "login-" + owner, grant: owner, active: new Set(),
      route: { tokenFile: peers[owner] } };
    pages[owner] = page;
    const handle = router.begin(page, "ses_" + owner, "fixture");
    const request = Readable.from([Buffer.from(JSON.stringify({
      session: "ses_" + owner, turn: "msg_turn", call: "one", tool: "predict_polymer_properties",
      arguments: {smiles: "*CC*", properties: [tg]},
    }))]);
    Object.assign(request, {method: "POST", url: "/call", headers: {authorization: "Bearer " + handle}});
    const response = new EventEmitter();
    response.writeHead = status => { response.statusCode = status; };
    response.end = () => {};
    return handlers.get(peers[owner])(request, response).then(() => response.statusCode);
  });
  const until = Date.now() + 3000;
  while (calls.size < 20 && Date.now() < until) await delay(5);
  assert.equal(calls.size, 20);
  router.cancelPredictions(pages.a, "ses_b");
  router.cancelPredictions({...pages.b, login:"different"}, "ses_b");
  assert.deepEqual(cancelled, []);
  router.cancelPredictions(pages.b, "ses_b");
  router.cancelPredictions(pages.b, "ses_b");
  assert.deepEqual(cancelled, [{ action: "cancel", agent_session: "b",
    operation_id: issued.get("b"), operation_token: "grant-b" }]);
  for (const finish of calls.values()) finish();
  const statuses = await Promise.all(waiting);
  assert.equal(statuses[1], 409);
  assert.equal(statuses.filter(x => x === 200).length, 19);
  router.cancelPredictions(pages.c, "ses_c");
  assert.equal(cancelled.length, 1);
});
