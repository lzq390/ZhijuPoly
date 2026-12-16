import assert from "node:assert/strict";
import test from "node:test";
import {readEntryTiming} from "../ci/openscience_entry_timing.mjs";

test("entry timing ties the four observed events to the measured click", async () => {
  const page = {evaluate: async () => 105};
  const editor = {evaluate: async () => ({focus: 114, input: 120})};
  assert.deepEqual(await readEntryTiming(page, editor, 100, 110), {
    authorization_receipt_ms: 5, animation_end_ms: 10, editor_focus_ms: 14, first_trusted_input_ms: 20,
  });
  await assert.rejects(readEntryTiming(page, editor, 100, 80), /preceded the measured click/);
  await assert.rejects(readEntryTiming(page, editor, 100, 140), /Trusted input preceded/);
  await readEntryTiming(page, editor, 100, 120.5);
});
