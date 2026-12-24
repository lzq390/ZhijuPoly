import assert from "node:assert/strict";
import { createRequire } from "node:module";
import test from "node:test";
import { rememberTurn, toolsForTurn, withToolTurn } from "../openscience-m3-dev/instance.mjs";
import { literalTgAnswer, predictionCard, turnPredictions } from "./workspace-ui.mjs";

const { JSDOM } = createRequire(new URL("../../frontend/package.json", import.meta.url))("jsdom");
const property = "Glass transition temperature";
const tool = "predict_polymer_properties", key = "capability_gateway_" + tool;
const input = { smiles: "*CC*", properties: [property] };
const data = { predictions: { [property]: -1.005 }, units: { [property]: "°C" } };
const result = { content: [{ type: "text", text: JSON.stringify(data) }], metadata: { original: true } };
const message = { role: "assistant", id: "tool", sessionID: "session", parentID: "turn", providerID: "m4local" };

async function call(t, { enabled = true, args = input, response = result, providerID = message.providerID } = {}) {
  const operations = [];
  const mock = t.mock.method(globalThis, "fetch", async (url, init) => {
    assert.equal(init.headers.authorization, "Bearer current-turn");
    const body = JSON.parse(init.body);
    assert.equal(body.session, message.sessionID);
    assert.equal(body.turn, message.parentID);
    operations.push(url);
    return Response.json(url.endsWith("/catalog") ? { tools: [{ name: tool, inputSchema: {} }] } : response);
  });
  try {
    withToolTurn({ req: { header: () => "current-turn" } }, () => rememberTurn(message.sessionID, message.parentID));
    const tools = await toolsForTurn({ session: { id: message.sessionID },
      processor: { message: { ...message, providerID } } }, schema => schema, enabled);
    const reply = await tools[key].execute(args, { toolCallId: "call" });
    assert.deepEqual(operations, ["http://localhost/catalog", "http://localhost/call"]);
    return reply;
  } finally { mock.mock.restore(); }
}

async function nativeTurn(t) {
  const reply = await call(t);
  return { tool: [{ type: "tool", tool: key, callID: "call", messageID: message.id, sessionID: message.sessionID,
    state: { status: "completed", input: structuredClone(input), metadata: reply.metadata, output: reply.content[0].text } }] };
}

test("the capacity overlay only tags successful single Tg calls and preserves the original model input", async t => {
  const reply = await call(t);
  const { nexpolyTg, ...metadata } = reply.metadata;
  assert.deepEqual({ ...reply, metadata }, result);
  assert.deepEqual(nexpolyTg, { session: "session", turn: "turn", message: "tool", call: "call",
    smiles: input.smiles, celsius: -1.005 });
  assert.deepEqual((await call(t, { response: { structuredContent: data }, providerID: "m4local-responses" }))
    .metadata.nexpolyTg, nexpolyTg);
  for (const options of [
    { enabled: false }, { providerID: "other" }, { args: { ...input, properties: [property, property] } },
    { response: { ...result, isError: true } }, { args: { ...input, smiles: "" } },
    { response: { structuredContent: { ...data, predictions: { [property]: "1.005" } } } },
    { response: { structuredContent: { ...data, units: { [property]: "K" } } } },
  ]) assert.deepEqual(await call(t, options), options.response ?? result);
});

test("the native reading survives a later streaming, completed or failed explanation, never borrowing its text", async t => {
  const parts = await nativeTurn(t);
  const expected = [{ turn: "turn", message: "tool", call: "call", property, value: "-1.01", unit: "°C", smiles: input.smiles }];
  assert.deepEqual(turnPredictions("session", "turn", [message], parts), expected);
  const explanation = { ...message, id: "explanation" };
  parts.explanation = [{ type: "text", text: "Tg is 80.00 °C" }];
  for (const terminal of [{}, { finish: "stop" }, { error: { name: "APIError" } }]) {
    assert.deepEqual(turnPredictions("session", "turn", [message, { ...explanation, ...terminal }], parts), expected);
  }
  assert.deepEqual(turnPredictions("session", "turn", [explanation], parts), []);
  assert.deepEqual(turnPredictions("other", "turn", [message], parts), []);
  assert.deepEqual(turnPredictions("session", "other", [message], parts), []);
  for (const patch of [{ role: "user" }, { providerID: "different" }, { parentID: "other" }]) {
    assert.deepEqual(turnPredictions("session", "turn", [{ ...message, ...patch }], parts), []);
  }
});

test("wrong or missing call metadata, unfinished tools and mismatched outputs cannot render a reading", async t => {
  const parts = await nativeTurn(t);
  for (const change of [
    p => p.tool = "other", p => p.callID = "other", p => p.messageID = "other", p => p.sessionID = "other",
    p => p.state.status = "running", p => p.state.status = "error", p => p.state.metadata = {},
    p => p.state.metadata.truncated = true, p => p.state.metadata.nexpolyTg.turn = "other",
    p => p.state.input.properties.push("other"), p => p.state.input.smiles = "*CCC*",
    p => p.state.output = "invalid", p => p.state.output = JSON.stringify({ ...data, units: { [property]: "K" } }),
    p => p.state.output = JSON.stringify({ ...data, predictions: { [property]: -1.006 } }),
  ]) {
    const copy = structuredClone(parts);
    change(copy.tool[0]);
    assert.deepEqual(turnPredictions("session", "turn", [message], copy), [], String(change));
  }
});

test("only the original completed Tg turn escapes its own polymer stars before Markdown", async t => {
  const parts = await nativeTurn(t);
  const raw = "For SMILES *CC*, **Tg** is -1.01 °C. `*CC*` and *CCC* are unchanged.";
  const escaped = "For SMILES \\*CC\\*, **Tg** is -1.01 °C. `*CC*` and *CCC* are unchanged.";
  const render = Function("session", "turn", "messages", "parts", "text",
    `return (${literalTgAnswer})(session, turn, messages, parts, text)`);
  assert.equal(render("session", "turn", [message], parts, raw), escaped);
  assert.equal(render("session", "turn", [message], parts, escaped), escaped);
  assert.equal(render("other", "turn", [message], parts, raw), raw);
  assert.equal(render("session", "other", [message], parts, raw), raw);
  for (const edit of [p => p.messageID = "other", p => p.sessionID = "other", p => p.tool = "other",
    p => p.state.status = "error", p => p.state.input.properties = ["Density"]]) {
    const copy = structuredClone(parts);
    edit(copy.tool[0]);
    assert.equal(render("session", "turn", [message], copy, raw), raw);
  }
})

test("the embedded UI exposes a distinct card with literal SMILES and no model answer slots", async t => {
  const { window } = new JSDOM("<main></main>", { runScripts: "outside-only" });
  try {
    const parts = await nativeTurn(t);
    // Exercise the same closures that are embedded in the pinned browser chunk.
    const render = window.Function("messages", "parts",
      `return (${predictionCard})((${turnPredictions})("session","turn",messages,parts)[0],"zh-CN")`);
    const smiles = "<img src=x>";
    parts.tool[0].state.input.smiles = smiles;
    parts.tool[0].state.metadata.nexpolyTg.smiles = smiles;
    const card = render([message], parts);
    window.document.querySelector("main").append(card);
    assert.equal(card.dataset.slot, "session-turn-prediction");
    assert.equal(card.dataset.turnId, "turn");
    assert.equal(card.dataset.toolMessageId, "tool");
    assert.equal(card.dataset.callId, "call");
    assert.equal(card.querySelector('img,[data-slot="session-turn-markdown"],[data-slot="session-turn-streaming-answer"]'), null);
    const field = name => card.querySelector(`[data-slot="prediction-${name}"]`).textContent;
    assert.equal(field("property"), property);
    assert.equal(field("value"), "-1.01");
    assert.equal(field("unit"), "°C");
    assert.equal(field("smiles"), smiles);
  } finally { window.close(); }
});
