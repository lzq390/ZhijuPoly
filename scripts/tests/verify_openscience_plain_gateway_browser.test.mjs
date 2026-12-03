import assert from "node:assert/strict";
import test from "node:test";
import { checkColourAnswer, plainReply } from "../ci/openscience_plain_answer.mjs";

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

test("a released, failed or completed tool upstream disqualifies an otherwise correct ordinary reply", () => {
  for (const status of ["error", "completed", "running"]) {
    const prior = assistant("", { parts: [{ type: "tool", tool: "capability_gateway_predict_polymer_properties", state: { status } }] });
    assert.throws(() => plainReply([prior, assistant("Grass is green.")], "b", "m4local"), /attempted a tool/);
  }
});
