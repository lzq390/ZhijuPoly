// Exercise lifecycle events unique to long-running model streams, without invoking a model.
import assert from "node:assert/strict";
import { createHash, randomUUID } from "node:crypto";
import { once } from "node:events";
import { chmod, mkdtemp, rename, rm, symlink, writeFile } from "node:fs/promises";
import http from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { execFileSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { services } from "./services.mjs";
import { waveDrained } from "../../scripts/ci/openscience_model_queue_status.mjs";

// Run the station acceptance accounting on the relay's own trace lines.
const acceptance = fileURLToPath(new URL("../../scripts/ci", import.meta.url));
function waveActivity(traces) {
  const script = "import json, sys\nsys.path.insert(0, sys.argv[1])\nimport openscience_model_queue_ledger as ledger\n" +
    "events = json.load(sys.stdin)\nprint(json.dumps(ledger.wave_activity([(e, 'station') for e in events], [], set())))";
  const events = traces.filter(trace => trace.event.startsWith("local_model_"));
  return JSON.parse(execFileSync("python3", ["-c", script, acceptance], {input:JSON.stringify(events)}));
}
const drained = activity => waveDrained({queue_activity:activity, states:{}}, {queue_activity:activity, states:{}});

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

const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));

// Several owners behind one DeepSeek station router. The authority mirrors
// ModelLedger.reserve: it reads the same tier and counts open reservations.
async function stationRelay(t, {requeueDelayMs = 20, unseen: hidden = 0} = {}) {
  let unseen = hidden;
  const dir = await mkdtemp(join(tmpdir(), "np-m4-station-"));
  t.after(() => rm(dir, {recursive:true, force:true}));
  const capacity = join(dir, "streams");
  const config = {
    model_key_file: join(dir, "model"),
    knowledge_key_file: join(dir, "kb"),
    authority_socket: join(dir, "test.sock"),
    deepseek_capacity_file: capacity,
  };
  const tokenFile = join(dir, "generation");
  await Promise.all([
    writeFile(config.model_key_file, "model-secret"),
    writeFile(config.knowledge_key_file, "knowledge-secret"),
    writeFile(tokenFile, "first"),
    writeFile(capacity, "5", {mode:0o600}),
  ]);
  let tier = 5;
  async function setTier(value) {
    await writeFile(capacity + ".new", String(value), {mode:0o600});
    await rename(capacity + ".new", capacity);
    tier = value;
  }
  const generation = createHash("sha256").update("first").digest("hex");
  const turns = new Map(), revoked = new Set(), streams = new Map(), attempts = [];
  let hold;
  // Pause one owner's check between its queue grant and its authority request.
  function pauseAfterGrant(owner) {
    let reached, open;
    hold = {owner, skip:1, reached:new Promise(resolve => { reached = resolve; }),
      gate:new Promise(resolve => { open = resolve; })};
    Object.assign(hold, {arrive:reached, open});
    return hold;
  }
  async function validate(page) {
    if (revoked.has(page.user)) throw Object.assign(Error("workspace_login_expired"), {status:401});
    if (hold?.owner === page.user && hold.skip-- === 0) {
      const current = hold;
      hold = undefined;
      current.arrive();
      await current.gate;
    }
  }
  const authority = http.createServer((req, res) => {
    req.resume();
    const id = req.headers["x-m4-request"];
    // `unseen` stands for reservations this router cannot know about.
    if (streams.size + unseen >= tier) {
      attempts.push([id, "global"]);
      res.writeHead(429, {"retry-after":"5", "x-nexpoly-model-capacity":"global"});
      return res.end("{}");
    }
    attempts.push([id, "reserved"]);
    streams.set(id, res);
    res.writeHead(200, {"content-type":"text/event-stream"});
    res.write("data: start\n\n");
  });
  const service = await services(config, validate, {requeueDelayMs});
  const server = http.createServer((req, res) => {
    const turn = turns.get(req.headers["x-test-owner"]);
    service.model(req, res, turn, async () => Buffer.from("{}")).catch(() => res.destroy());
  });
  for (const [s, addr] of [[authority, [config.authority_socket]], [server, [0, "127.0.0.1"]]]) {
    s.listen(...addr);
    await once(s, "listening");
    t.after(() => {
      s.closeAllConnections();
      return new Promise(done => s.close(done));
    });
  }
  function open(owner, {until = Date.now() + 60000, background = false} = {}) {
    const id = randomUUID();
    turns.set(owner, {session:"ses_" + owner, credential:generation, until,
      page:{user:owner, grant:"synthetic-login", active:new Set(), route:{tokenFile}}});
    const req = http.request({host:"127.0.0.1", port:server.address().port, path:"/v1/chat/completions",
      method:"POST", headers:{"x-test-owner":owner, "x-m4-session":"ses_" + owner, "x-m4-turn":"msg_current",
        "x-m4-request":id, "x-m4-turn-expires-ms":String(until), ...(background && {"x-m4-background":"1"})}});
    req.on("error", () => {});
    const response = once(req, "response").then(([r]) => { r.resume(); return r; });
    response.catch(() => {});
    req.end();
    return {id, req, response};
  }
  async function finish(id) {
    const res = streams.get(id);
    streams.delete(id);
    res.end();
    await sleep(30);
  }
  const of = id => attempts.filter(([request]) => request === id).map(([, outcome]) => outcome);
  return {open, finish, setTier, pauseAfterGrant, revoked, of, streams, setUnseen: n => { unseen = n; }};
}

async function lowerBetweenGrantAndReservation(t, options) {
  const traces = [];
  t.mock.method(console, "info", line => traces.push(JSON.parse(line)));
  const station = await stationRelay(t, options);
  const running = [];
  for (const owner of "ABCDE") {
    const call = station.open(owner);
    assert.equal((await call.response).statusCode, 200);
    running.push(call.id);
  }
  const paused = station.pauseAfterGrant("F");
  const f = station.open("F");
  let answered = false;
  f.response.then(() => { answered = true; }, () => {});
  await sleep(50);
  // A finishes and the queue grants F. The tier drops while F rechecks its login.
  await station.finish(running.shift());
  await paused.reached;
  await station.setTier(3);
  paused.open();
  await sleep(100);
  assert.equal(answered, false);
  assert.deepEqual(station.of(f.id), ["global"]);
  // While F waits again, acceptance still counts it and never sees a drained wave.
  const waiting = waveActivity(traces);
  assert.equal(waiting.router_active, 5);
  assert.equal(drained(waiting), false);
  return {station, f, running, traces, answered: () => answered};
}

test("a tier lowered after a queue grant queues the same call again until fewer streams run", async t => {
  const {station, f, running, traces, answered} = await lowerBetweenGrantAndReservation(t);
  // B-E still hold four reservations. Neither four nor three running admits F.
  await station.finish(running.shift());
  await sleep(100);
  assert.equal(answered(), false);
  await station.finish(running.shift());
  const response = await f.response;
  assert.equal(response.statusCode, 200);
  assert.deepEqual(station.of(f.id), ["global", "reserved"]);
  assert.deepEqual([...station.streams.keys()].sort(), [...running, f.id].sort());
  const mine = traces.filter(trace => trace.request === createHash("sha256").update(f.id).digest("hex").slice(0,16));
  assert.deepEqual(mine.map(trace => trace.event), [
    "local_model_queue_enter", "local_model_dispatch", "local_model_requeue", "local_model_dispatch",
    "local_model_response",
  ]);
  assert.equal(mine[2].status, 429);
  for (const id of [...station.streams.keys()]) await station.finish(id);
  const activity = waveActivity(traces);
  assert.equal(activity.attempts, 6);
  assert.equal(activity.router_active, 0);
  assert.equal(drained(activity), true);
});

for (const outcome of ["cancelled", "revoked"]) {
  test(`a call queued again after a lower tier stops at once when ${outcome}`, async t => {
    const {station, f, running, traces} = await lowerBetweenGrantAndReservation(t);
    if (outcome === "cancelled") f.req.destroy();
    else station.revoked.add("F");
    await sleep(50);
    await station.finish(running.shift());
    await station.finish(running.shift());
    await sleep(100);
    if (outcome === "revoked") await assert.rejects(f.response);
    // F never reached the authority again, so it was reserved, sent and billed zero times.
    assert.deepEqual(station.of(f.id), ["global"]);
    assert.ok(!station.streams.has(f.id));
    // Its place went back to the queue: a new owner still starts.
    const g = station.open("G");
    assert.equal((await g.response).statusCode, 200);
    for (const id of [...station.streams.keys()]) await station.finish(id);
    const activity = waveActivity(traces);
    assert.equal(activity.attempts, 7);
    assert.equal(activity.router_active, 0);
    assert.equal(drained(activity), true);
  });
}

test("a shared-capacity 429 passes through when the turn would expire before another attempt", async t => {
  const station = await stationRelay(t, {requeueDelayMs:5000});
  const running = [];
  for (const owner of "ABCDE") {
    const call = station.open(owner);
    assert.equal((await call.response).statusCode, 200);
    running.push(call.id);
  }
  const paused = station.pauseAfterGrant("F");
  const f = station.open("F", {until:Date.now() + 3000});
  await sleep(50);
  await station.finish(running.shift());
  await paused.reached;
  await station.setTier(3);
  paused.open();
  const response = await f.response;
  assert.equal(response.statusCode, 429);
  assert.equal(response.headers["retry-after"], "5");
  assert.equal(response.headers["x-nexpoly-model-capacity"], undefined);
  assert.deepEqual(station.of(f.id), ["global"]);
  for (const id of [...station.streams.keys()]) await station.finish(id);
});

test("calls refused by reservations the router cannot see back off and fail before their turn ends", async t => {
  const traces = [];
  t.mock.method(console, "info", line => traces.push(JSON.parse(line)));
  const station = await stationRelay(t, {unseen:5});
  const started = Date.now();
  const f = station.open("F", {until:started + 700});
  const response = await f.response;
  assert.equal(response.statusCode, 429);
  assert.ok(Date.now() < started + 700);
  const waits = traces.filter(trace => trace.event === "local_model_requeue").map(trace => trace.wait_ms);
  assert.ok(waits.length >= 3);
  assert.deepEqual(waits, [20, 40, 80, 160, 320].slice(0, waits.length));
  assert.deepEqual(station.of(f.id), Array(waits.length + 1).fill("global"));
});

test("a later title cannot take the place of the owner's call that is waiting again", async t => {
  const traces = [];
  t.mock.method(console, "info", line => traces.push(JSON.parse(line)));
  const station = await stationRelay(t);
  const running = [];
  for (const owner of "ABCD") {
    const call = station.open(owner);
    assert.equal((await call.response).statusCode, 200);
    running.push(call.id);
  }
  const first = station.open("F");
  assert.equal((await first.response).statusCode, 200);
  running.push(first.id);
  // F's second answer waits behind five streams, is granted when A ends and
  // meets a lower tier before its reservation.
  const paused = station.pauseAfterGrant("F");
  const second = station.open("F");
  await sleep(50);
  await station.finish(running.shift());
  await paused.reached;
  await station.setTier(3);
  paused.open();
  await sleep(50);
  assert.deepEqual(station.of(second.id), ["global"]);
  // A title from the same owner while the answer waits again is refused, not admitted in its place.
  const title = station.open("F", {background:true});
  await assert.rejects(title.response);
  const refusal = traces.find(trace => trace.event === "local_model_rejected" &&
    trace.request === createHash("sha256").update(title.id).digest("hex").slice(0,16));
  assert.equal(refusal.status, 429);
  assert.equal(refusal.reason, "model_owner_queue_full");
  await station.finish(running.shift());
  await station.finish(running.shift());
  assert.equal((await second.response).statusCode, 200);
  assert.deepEqual(station.of(second.id), ["global", "reserved"]);
  assert.deepEqual(station.of(title.id), []);
  for (const id of [...station.streams.keys()]) await station.finish(id);
  const activity = waveActivity(traces);
  assert.equal(activity.router_active, 0);
  assert.equal(drained(activity), true);
});

test("several requeues of one call count as one attempt and drain only after it ends", async t => {
  const traces = [];
  t.mock.method(console, "info", line => traces.push(JSON.parse(line)));
  const station = await stationRelay(t, {unseen:5});
  const f = station.open("F");
  while (traces.filter(trace => trace.event === "local_model_requeue").length < 3) await sleep(10);
  const waiting = waveActivity(traces);
  assert.equal(waiting.router_active, 1);
  assert.equal(drained(waiting), false);
  station.setUnseen(0);
  assert.equal((await f.response).statusCode, 200);
  const requeues = station.of(f.id).filter(outcome => outcome === "global").length;
  assert.ok(requeues >= 3);
  assert.deepEqual(station.of(f.id), [...Array(requeues).fill("global"), "reserved"]);
  await station.finish(f.id);
  const activity = waveActivity(traces);
  assert.equal(activity.attempts, 1);
  assert.equal(activity.router_active, 0);
  assert.equal(drained(activity), true);
});
