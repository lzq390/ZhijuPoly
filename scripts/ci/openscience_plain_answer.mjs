import assert from "node:assert/strict";

export function checkColourAnswer(text, tag) {
  assert.ok(tag === "a" || tag === "b", "Unknown colour question");
  const expected = tag === "a" ? /\bwhite\b/i : /\bgreen\b/i;
  assert.match(text, expected, "The answer did not give the expected colour");
  assert.doesNotMatch(text, /[{}]|<\/?tool|capability_gateway_|\bnot\b|\b(?:cannot|unable|unknown)\b/i,
    "Expected an affirmative plain-language colour answer");
  assert.doesNotMatch(text, tag === "a" ? /\bgreen\b/i : /\bwhite\b/i, "The answer contains the other question's colour");
}

export function plainReply(assistants, tag, provider, model = "qwen2.5-7b") {
  assert.ok(assistants.length, "Expected a persisted assistant reply");
  for (const { info, parts } of assistants) {
    assert.ok(!info.error && info.modelID === model && info.providerID === provider,
      "Unexpected provider or failed ordinary model turn");
    assert.ok(!parts.some(p => p.type === "tool"), "The ordinary model turn attempted a tool call");
  }
  const last = assistants.at(-1);
  const answer = assistants.flatMap(m => m.parts.filter(p => p.type === "text" && !p.synthetic).map(p => p.text)).join("").trim();
  assert.ok(last.info.time?.completed && last.info.finish === "stop",
    `Ordinary reply did not finish normally (finish=${last.info.finish}, characters=${[...answer].length}, sentence_end=${/[.!?。！？]$/.test(answer)})`);
  checkColourAnswer(answer, tag);
  return answer;
}
