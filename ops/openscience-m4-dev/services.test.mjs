// Exercise lifecycle events unique to long-running model streams, without invoking a model.
import assert from "node:assert/strict";
import { createHash, randomUUID } from "node:crypto";
import { once } from "node:events";
import { chmod, mkdtemp, rename, rm, symlink, writeFile } from "node:fs/promises";
import http from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { services } from "./services.mjs";

async function modelRelay(t, respond, queued = false) {
  const dir = await mkdtemp(join(tmpdir(), "np-m4-stream-"));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const config = {
    model_key_file: join(dir, "model"),
    knowledge_key_file: join(dir, "kb"),
    authority_socket: join(dir, "test.sock"),
    ...(typeof queued === "string" ? {deepseek_capacity_file:queued} : queued && {local_queue_owners:20}),
  };
  const tokenFile = join(dir, "generation");
  await Promise.all([
    writeFile(config.model_key_file, "model-secret"),
    writeFile(config.knowledge_key_file, "knowledge-secret"),
    writeFile(tokenFile, "first"),
  ]);
  const generation = createHash("sha256").update("first").digest("hex");
  const turn = {
    session: "ses_current",
    credential: generation,
    until: Date.now() + 60000,
    page: { user: "enrolled-A", grant: "synthetic-login", active: new Set(), route: { tokenFile } },
  };
  const upstream = http.createServer(respond);
  const service = await services(config, async () => {});
  const server = http.createServer((req, res) => {
    service.model(req, res, turn, async () => Buffer.from("{}")).catch(() => res.destroy());
  });
  for (const [s, addr] of [
    [upstream, [config.authority_socket]],
    [server, [0, "127.0.0.1"]],
  ]) {
    s.listen(...addr);
    await once(s, "listening");
    t.after(() => {
      s.closeAllConnections();
      return new Promise((done) => s.close(done));
    });
  }
  async function open(requestId, path = "/v1/chat/completions") {
    const req = http.request({
      host: "127.0.0.1",
      port: server.address().port,
      path,
      method: "POST",
      headers: {
        "x-m4-session": turn.session, "x-m4-turn": "msg_current", "x-m4-request": requestId,
        "x-m4-turn-expires-ms": String(turn.until + 10000),
      },
    });
    const connected = once(req, "response");
    req.end();
    const [response] = await connected;
    return response;
  }
  return { turn, tokenFile, open };
}

test("remote streams reload owner-only limits and trace the authority 429 without exposing a session", async t => {
  const dir = await mkdtemp(join(tmpdir(), "np-m4-limit-"));
  t.after(() => rm(dir, {recursive:true, force:true}));
  const path = join(dir, "streams");
  await writeFile(path, "3\n", {mode:0o600});
  const traces = [];
  t.mock.method(console, "info", line => traces.push(JSON.parse(line)));
  const {open, turn} = await modelRelay(t, (req, res) => {
    req.resume();
    res.writeHead(429);
    res.end();
  }, path);
  const id = randomUUID();
  await writeFile(path + ".new", "30", {mode:0o600});
  await rename(path + ".new", path);
  const result = await open(id);
  result.resume();
  await once(result, "end");
  assert.equal(result.statusCode, 429);
  assert.deepEqual(traces.map(t => t.event), [
    "local_model_queue_enter", "local_model_dispatch", "local_model_response", "local_model_queue_leave",
  ]);
  assert.equal(traces[2].status, 429);
  assert.ok(traces.slice(1).every(t => t.streams === 30));
  assert.ok(traces.every(t => t.session === createHash("sha256").update(turn.session).digest("hex").slice(0,16)));
  assert.ok(!JSON.stringify(traces).includes(id));
  await chmod(path, 0o644);
  await assert.rejects(open(randomUUID()));
  await chmod(path, 0o600);
  await writeFile(path, "4");
  await assert.rejects(open(randomUUID()));
  await writeFile(path, "5");
  await rename(path, path + ".old");
  await symlink(path + ".old", path);
  await assert.rejects(open(randomUUID()));
  assert.equal(traces.length, 13);
  for (let i = 4; i < traces.length; i += 3) {
    const group = traces.slice(i, i + 3);
    assert.deepEqual(group.map(t => t.event), [
      "local_model_queue_enter", "local_model_rejected", "local_model_queue_leave",
    ]);
    assert.equal(group[1].status, 503);
    assert.equal(new Set(group.map(t => t.request)).size, 1);
  }
});

test("the model stream closes when its workspace generation changes", { timeout: 12000 }, async (t) => {
  let requestHeaders;
  const { turn, tokenFile, open } = await modelRelay(t, (req, res) => {
    requestHeaders = req.headers;
    req.resume();
    res.writeHead(200, { "content-type": "text/event-stream" });
    res.write("data: first\n\n");
  });
  const requestId = randomUUID();
  const stream = await open(requestId);
  const closed = once(stream, "aborted");
  const [first] = await once(stream, "data");
  assert.equal(first.toString(), "data: first\n\n");
  assert.equal(requestHeaders.authorization, "Bearer model-secret");
  assert.equal(requestHeaders["x-m4-handoff"], turn.page.grant);
  assert.equal(requestHeaders["x-m4-request"], requestId);
  assert.equal(requestHeaders["x-m4-turn-expires-ms"], String(turn.until));
  const start = Date.now();
  await writeFile(tokenFile, "restarted");
  await closed;
  assert.ok(Date.now() - start < 10000);
  assert.equal(turn.page.active.size, 0);
});

test("the relay forwards the unconfirmed request ID only for the matching model dispatch and status", async t => {
  const header = "x-nexpoly-unconfirmed-model-request";
  const matching = randomUUID(), other = randomUUID(), unrelatedStatus = randomUUID();
  const { open } = await modelRelay(t, (req, res) => {
    req.resume();
    const request = req.headers["x-m4-request"];
    res.writeHead(request === unrelatedStatus ? 401 : 422, { [header]: request === other ? matching : request });
    res.end("{}");
  });
  for (const [id, status, expected] of [[matching, 422, matching], [other, 422, undefined], [unrelatedStatus, 401, undefined]]) {
    const response = await open(id);
    assert.equal(response.statusCode, status);
    assert.equal(response.headers[header], expected);
    response.resume();
    await once(response, "end");
  }
});

test("a waiting Responses call loses its slot when the workspace is revoked during a chat stream", {timeout:12000}, async t => {
  const dispatched=[];
  const {open,tokenFile}=await modelRelay(t,(req,res)=>{
    dispatched.push(req.url);
    req.resume();
    res.writeHead(200,{"content-type":"text/event-stream"});
    res.write("data: active\n\n");
  },true);
  const first=await open(randomUUID());
  first.resume();
  const closed=once(first,"aborted");
  const waiting=assert.rejects(open(randomUUID(),"/v1/responses"));
  await writeFile(tokenFile,"restarted");
  await Promise.all([closed,waiting]);
  assert.deepEqual(dispatched,["/internal/openscience/m4/model/v1/chat/completions"]);
});
