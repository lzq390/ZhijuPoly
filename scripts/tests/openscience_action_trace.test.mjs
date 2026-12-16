import assert from "node:assert/strict";
import { test } from "node:test";
import { actionMark, actionSpan, traceChatRequest, userMessagePublished } from "../../ops/openscience-m3-dev/action-trace.mjs";

test("request-local native timings stop at the first published user event", async t => {
  const entries = [];
  t.mock.method(console,"log", line => entries.push(JSON.parse(line.slice("NP_CHAT_STAGE ".length))));
  const req = (id,method,path) => ({req:{header:() => id,method,path}});
  const path = "/session/ses_a/message";
  async function work() {
    actionMark("enter_prompt");
    await Promise.all([actionSpan("read_json", () => Promise.resolve(1)),
      actionSpan("read_json", () => Promise.resolve(2))]);
    userMessagePublished();
    await actionSpan("later_model", () => Promise.resolve());
    userMessagePublished();
  }
  await Promise.all([
    traceChatRequest(req("0000000000000001","POST",path), work),
    traceChatRequest(req("0000000000000002","GET",path), () => actionSpan("read_parts", async () => 1)),
    traceChatRequest(req("","POST",path), work),
    traceChatRequest(req("unexpected","POST","/session"), work),
    traceChatRequest(req("0000000000000003","GET","/session"), work),
  ]);
  assert.equal(entries.length,2);
  const send = entries.find(e => e.kind === "send"), body = entries.find(e => e.kind === "body");
  assert.equal(send.id,"0000000000000001");
  assert.equal(send.event,"user_event_published");
  assert.equal(send.spans.read_json.count,2);
  assert.deepEqual(Object.keys(send.spans),["read_json"]);
  assert.ok(send.marks.enter_prompt >= 0 && send.elapsed_ms >= send.marks.enter_prompt);
  assert.equal(body.id,"0000000000000002");
  assert.equal(body.event,"response");
  assert.equal(body.spans.read_parts.count,1);
});
