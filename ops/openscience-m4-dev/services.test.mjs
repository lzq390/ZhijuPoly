// Exercise lifecycle events unique to long-running model streams, without invoking a model.
import assert from "node:assert/strict";
import { createHash, randomUUID } from "node:crypto";
import { once } from "node:events";
import { mkdtemp, rm, writeFile } from "node:fs/promises";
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
    ...(queued && {local_queue_owners: 20}),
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
