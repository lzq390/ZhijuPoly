import assert from "node:assert/strict";
import test from "node:test";
import { messageTitle, rememberTurn, withToolTurn } from "./instance.mjs";

const context = (handle, fn) => withToolTurn({ req: { header: () => handle } }, fn);

test("only the same turn shares a message title across overlapping and late summaries", async t => {
  const logs = [];
  t.mock.method(console, "info", line => logs.push(JSON.parse(line)));
  await context("private-handle", async () => {
    rememberTurn("ses_a", "msg_a");
    rememberTurn("ses_b", "msg_a");
    rememberTurn("ses_a", "msg_b");
    let calls = 0;
    const task = () => messageTitle("ses_a", "msg_a", () => {
      calls++;
      return "private-title";
    });
    assert.deepEqual(await Promise.all([task(), task(), task()]), Array(3).fill("private-title"));
    assert.equal(await task(), "private-title");
    assert.equal(calls, 1);
    assert.equal(await messageTitle("ses_b", "msg_a", () => "other"), "other");
    assert.equal(await messageTitle("ses_a", "msg_b", () => "other-turn"), "other-turn");
  });
  assert.equal(logs.length, 3);
  assert.ok(logs.every(t => t.event === "m4_message_title_join" && /^[0-9a-f]{16}$/.test(t.session)));
  assert.doesNotMatch(JSON.stringify(logs), /private|ses_a|msg_a/);
  await context("other-handle", async () => {
    await assert.rejects(messageTitle("ses_a", "msg_a", assert.fail), /turn changed/);
    rememberTurn("ses_a", "msg_a");
    assert.equal(await messageTitle("ses_a", "msg_a", () => "new"), "new");
  });
});

test("an uncertain title failure is not automatically sent again and stale completions are discarded", async t => {
  t.mock.method(console, "info", () => {});
  await context("current", async () => {
    rememberTurn("ses_turn", "msg_1");
    const error = new Error("unconfirmed");
    await assert.rejects(messageTitle("ses_turn", "msg_1", () => {throw error;}), error);
    await assert.rejects(messageTitle("ses_turn", "msg_1", assert.fail), error);
    rememberTurn("ses_turn", "msg_2");
    const stale = messageTitle("ses_turn", "msg_2", () => {
      context("new", () => rememberTurn("ses_turn", "msg_2"));
      return "old";
    });
    await assert.rejects(stale, /turn changed/);
  });
  await assert.rejects(messageTitle("missing", "missing", assert.fail), /current workspace/);
});
