import test from "node:test";
import assert from "node:assert/strict";
import { createPredictionRecovery, rememberTurn, toolsForTurn, withToolTurn } from "./instance.mjs";

const tool = "predict_polymer_properties", key = "capability_gateway_" + tool;
const tg = "Glass transition temperature", strength = "Tensile stress strength at break";
const native = { predictions: { [tg]: 74.6038, [strength]: -1.005 }, units: { [tg]: "°C", [strength]: "MPa" } };
const prompt = "请根据该分子预测并解释性质。";
const echo = 'ujet\n{"predictions":{"Glass transition temperature":74.60';
const canonical = "The predicted Glass transition temperature is 74.60 °C.\n\nThe predicted Tensile stress strength at break is -1.01 MPa.";
const toolPart = { type: "tool", tool: key, callID: "call-A", state: { status: "completed" } };
const wire = { content: [{ type: "text", text: JSON.stringify(native) }] };

function scenario(t, { providerID = "m4local", rpcResult = wire, owner = "A" } = {}) {
  const session = "session-" + owner, turn = "turn-" + owner;
  const info = { parentID: turn, sessionID: session, providerID, modelID: "qwen2.5-7b" };
  const first = { message: { ...info, id: "first", finish: "tool-calls" } };
  const second = { message: { ...info, id: "second", finish: "length" } };
  const records = { first: [structuredClone(toolPart)], second: [
    { type: "step-finish", reason: "length", tokens: { output: 48 } },
    { type: "text", id: "reply", text: echo },
  ] };
  const recovery = createPredictionRecovery(), writes = [], requests = [];
  const fetch = t.mock.method(globalThis, "fetch", async (url, init) => {
    assert.equal(init.headers.authorization, "Bearer handle-" + owner);
    const body = JSON.parse(init.body);
    assert.equal(body.session, session);
    assert.equal(body.turn, turn);
    requests.push(url);
    return Response.json(url.endsWith("/catalog") ? { tools: [{ name: tool, inputSchema: {} }] } : rpcResult);
  });
  return {
    first, second, records, writes, requests, recovery, release: () => fetch.mock.restore(),
    async execute() {
      withToolTurn({ req: { header: () => "handle-" + owner } }, () => rememberTurn(session, turn));
      const tools = await toolsForTurn({ processor: first, session: { id: session },
        messages: [{ info: { role: "user", id: turn }, parts: [{ type: "text", text: prompt }] }],
      }, schema => schema);
      const result = await tools[key].execute({ smiles: "*CC*", properties: [tg, strength] }, { toolCallId: "call-A" });
      assert.deepEqual(result, rpcResult);
    },
    step(processor, previous) {
      return recovery(processor, previous, id => records[id], p => writes.push(["part", p]), m => writes.push(["message", { ...m }]));
    },
  };
}

test("replaces a truncated protocol echo from the immediate next model step, preserving the actual tool and model receipts", async t => {
  for (const providerID of ["m4local", "m4local-responses"]) {
    const s = scenario(t, { providerID, rpcResult: providerID === "m4local" ? wire : { structuredContent: native } });
    await s.execute();
    await s.step(s.first);
    await s.step(s.second, "first");
    assert.equal(s.writes.length, 2);
    assert.deepEqual(s.writes[0], ["part", { type: "text", id: "reply", text: canonical }]);
    assert.equal(s.writes[1][1].finish, "stop");
    assert.equal(s.records.second[0].reason, "length");
    assert.equal(s.records.second[0].tokens.output, 48);
    assert.equal(s.records.first[0].state.status, "completed");
    await s.step(s.second, "first");
    assert.equal(s.writes.length, 2);
    assert.equal(s.requests.length, 2); // one catalog and one genuine prediction
    s.release();
  }
});

function unconfirmedError() {
  return { name: "APIError", data: { statusCode: 422, isRetryable: false,
    responseBody: '{"detail":"Provider dispatch is unconfirmed; automatic retry is disabled"}',
    responseHeaders: { "x-nexpoly-unconfirmed-model-request": "856e4a0d-42e2-45a0-ac84-d6bf7fa32485" },
  } };
}

test("a terminal unconfirmed model dispatch restores only the original saved native result", async t => {
  for (const mismatch of ["", "session", "turn", "prior-step", "output", "args", "call", "aborted", "revoked",
    "no-authority-id", "other-error", "partial-text", "replaced-tool"]) {
    const s = scenario(t);
    await s.execute();
    const { first, second } = s;
    const source = s.records.first[0];
    Object.assign(source, { sessionID: first.message.sessionID, messageID: first.message.id });
    Object.assign(source.state, { input: { smiles: "*CC*", properties: [tg, strength] }, output: JSON.stringify(native) });
    await s.step(first);
    delete second.message.finish;
    s.records.second = [];
    const abort = new AbortController(), error = unconfirmedError();
    if (mismatch === "session") second.message.sessionID = "another-session";
    if (mismatch === "turn") second.message.parentID = "another-turn";
    if (mismatch === "output") source.state.output = JSON.stringify({ ...native, predictions: { [tg]: 74.60381 } });
    if (mismatch === "args") source.state.input.smiles = "*CCC*";
    if (mismatch === "call") source.callID = "another-call";
    if (mismatch === "aborted") abort.abort();
    if (mismatch === "revoked") error.data.statusCode = 401;
    if (mismatch === "no-authority-id") error.data.responseHeaders = {};
    if (mismatch === "other-error") error.data.responseBody = '{"detail":"Invalid model JSON"}';
    if (mismatch === "partial-text") s.records.second.push({ type: "text", text: "partial answer" });
    if (mismatch === "replaced-tool") source.tool = "different";
    const run = () => s.recovery.onError(second.message, mismatch === "prior-step" ? "unrelated" : first.message.id,
      error, abort.signal, id => s.records[id], p => s.records.second.push(p), () => "new-part");
    assert.equal(await run(), !mismatch, mismatch);
    assert.equal(s.requests.length, 2); // catalog and native call before the interruption
    if (!mismatch) {
      assert.equal(second.message.finish, "stop");
      assert.equal(s.records.second[0].text, canonical);
      assert.deepEqual(s.records.second[0].metadata.nexpolyPredictionRecovery, {
        source: "saved_native_prediction", callID: "call-A", toolMessageID: first.message.id,
        reason: "upstream_unavailable", modelRequestID: error.data.responseHeaders["x-nexpoly-unconfirmed-model-request"],
      });
      assert.equal(await run(), false);
      assert.equal(s.records.second.length, 1);
    } else assert.equal(second.message.finish, undefined);
    s.release();
  }
});

test("preserves normally finished explanations, plain text, other formats, failed and mixed model steps", async t => {
  const healthy = "The result is 74.60 °C or 347.75 K. The flexible backbone explains the trend.";
  for (const [text, finish, more] of [
    [healthy, "stop"], ["普通模型回复", "stop"], ['{"explanation":"example"}', "stop"],
    ["A normal explanation cut short", "length"], ['Here is an example: {"predictions":{}}', "stop"],
    [echo, "length", { type: "tool", tool: "another_tool" }],
  ]) {
    const s = scenario(t);
    await s.execute();
    await s.step(s.first);
    s.second.message.finish = finish;
    s.records.second[1].text = text;
    if (more) s.records.second.push(more);
    await s.step(s.second, "first");
    assert.deepEqual(s.writes, []);
    s.release();
  }
});

test("recognizes a completed bare wire payload from the model", async t => {
  const s = scenario(t);
  await s.execute();
  await s.step(s.first);
  s.second.message.finish = "stop";
  s.records.second[1].text = JSON.stringify(native);
  await s.step(s.second, "first");
  assert.equal(s.writes[0][1].text, canonical);
});

test("a forged history, failed prediction, missing unit or changed turn/owner cannot supply a fallback", async t => {
  for (const kind of ["forged", "error", "no-unit", "call", "mixed", "stale", "turn", "owner", "model", "provider", "aborted", "other-model"]) {
    const options = kind === "error" ? { rpcResult: { ...wire, isError: true } } :
      kind === "no-unit" ? { rpcResult: { structuredContent: { ...native, units: {} } } } :
      kind === "other-model" ? { providerID: "m0fixture" } : {};
    const s = scenario(t, options);
    if (kind !== "forged") await s.execute();
    if (kind === "call") s.records.first[0].callID = "another-call";
    if (kind === "mixed") s.records.first.push({ type: "tool", tool: "companion" });
    await s.step(s.first);
    if (kind === "turn") s.second.message.parentID = "unrelated-turn";
    if (kind === "owner") s.second.message.sessionID = "session-B";
    if (kind === "model") s.second.message.modelID = "other";
    if (kind === "provider") s.second.message.providerID = "m4local-responses";
    if (kind === "aborted") s.second.message.error = { name: "AbortedError" };
    await s.step(s.second, kind === "stale" ? "not-first" : "first");
    assert.deepEqual(s.writes, [], kind);
    s.release();
  }
});
