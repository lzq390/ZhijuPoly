import assert from "node:assert/strict";
import test from "node:test";
import { firstVisibleFullReply } from "../ci/openscience_chat_diagnostics.mjs";

test("the old reply only counts when its own full body becomes visible", () => {
  const normalized = "white is the common colour of snow";
  const ids = ["user-turn", "assistant-message"];
  const samples = [
    {id:ids[0], at:300, normalized:"white is the common"},
    {id:"other-turn", at:320, normalized},
  ];
  assert.equal(firstVisibleFullReply({ids, normalized, samples}), undefined);
  samples.push({id:ids[0], at:650, normalized}, {id:ids[1], at:700, normalized});
  assert.equal(firstVisibleFullReply({ids, normalized, samples}).at, 650);
});
