import assert from "node:assert/strict";
import test from "node:test";
import { checkColourAnswer, plainReply } from "../ci/openscience_plain_answer.mjs";
import { isSingleTestPrompt } from "../ci/openscience_chat_diagnostics.mjs";

const assistant = (text, tags = {}) => ({
  info: { providerID: "m4local", modelID: "qwen2.5-7b", finish: "stop", time: { completed: 123 } },
  parts: [{ type: "text", text }], ...tags,
});

test("ordinary colour answers must answer the owner's question in the assistant and the page", () => {
  assert.equal(plainReply([assistant("Snow normally appears white.")], "a", "m4local"), "Snow normally appears white.");
  checkColourAnswer("Healthy grass is usually green.", "b");
  for (const answer of ["Sure!", "Not white.", "Grass is green.", '{"result":"white"}', "It could be green or white."])
    assert.throws(() => checkColourAnswer(answer, "a"));
  assert.throws(() => checkColourAnswer("Snow is white.", "b"));
  const incomplete = assistant("White.");
  incomplete.info.finish = "length";
  assert.throws(() => plainReply([incomplete], "a", "m4local"));
});

test("a DeepSeek candidate has to persist a reply from the selected model", () => {
  const reply = assistant("Snow is white.");
  const model = "deepseek-v4-flash-agent";
  assert.throws(() => plainReply([reply], "a", "m4local", model), /Unexpected provider/);
  reply.info.modelID = model;
  assert.equal(plainReply([reply], "a", "m4local", model), "Snow is white.");
});

test("only the single authorized synthetic prompt may leave the candidate browser", () => {
  const prompt = "Use the test prediction tool.";
  const modelID = "deepseek-v4-flash-agent";
  const part = { type: "text", text: prompt, id: "prt_synthetic" };
  const body = { model: { modelID, providerID: "m4local" }, parts: [part] };
  assert.ok(isSingleTestPrompt(body, prompt, modelID));
  for (const invalid of [
    { parts: [part, { type: "file", url: "file:test" }] }, { parts: [part, part] },
    { parts: [{ ...part, text: "different" }] }, { parts: [{ ...part, metadata: {} }] },
    { parts: [{ ...part, id: "foreign text" }] }, { parts: [] }, { system: "custom instruction" },
    { model: { ...body.model, modelID: "unexpected" } },
  ]) assert.equal(isSingleTestPrompt({ ...body, ...invalid }, prompt, modelID), false);
});

test("a released, failed or completed tool upstream disqualifies an otherwise correct ordinary reply", () => {
  for (const status of ["error", "completed", "running"]) {
    const prior = assistant("", { parts: [{ type: "tool", tool: "capability_gateway_predict_polymer_properties", state: { status } }] });
    assert.throws(() => plainReply([prior, assistant("Grass is green.")], "b", "m4local"), /attempted a tool/);
  }
});
