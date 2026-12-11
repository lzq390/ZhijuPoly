import assert from "node:assert/strict";
import test from "node:test";
import { localModelQueue } from "./model-queue.mjs";

function enter(
  queue,
  owner,
  id,
  { background = false, controller = new AbortController(), until = Date.now() + 10000 } = {},
) {
  return queue(owner, id, background, controller.signal, until);
}

test("other owners run before a second turn of the last active owner, even if the first owner keeps sending", async () => {
  const queue = localModelQueue(3);
  const first = await enter(queue, "A", "a1");
  const order = [];
  const items = [
    ["A", "a2"],
    ["B", "b1"],
    ["C", "c1"],
  ].map(([owner, id]) =>
    enter(queue, owner, id).then((release) => {
      order.push(id);
      release();
    }),
  );
  assert.throws(
    () => enter(queue, "A", "a3"),
    (error) => error.status === 429,
  );
  assert.throws(
    () => enter(queue, "D", "d1"),
    (error) => error.status === 429,
  );
  assert.throws(
    () => enter(queue, "B", "b1"),
    (error) => error.status === 409,
  );
  first();
  await Promise.all(items);
  assert.deepEqual(order, ["b1", "c1", "a2"]);
});

test("foreground wins over auxiliary work while an old auxiliary job gets a bounded turn", async () => {
  const queue = localModelQueue(3);
  const first = await enter(queue, "A", "a1");
  const order = [];
  const next = (owner, id, background) =>
    enter(queue, owner, id, { background }).then((done) => {
      order.push(id);
      done();
    });
  const tasks = [next("A", "a2", true), next("B", "b1", false), next("C", "c1", false), next("C", "c2", false)];
  first();
  await Promise.all(tasks);
  assert.deepEqual(order, ["b1", "c1", "a2", "c2"]);
});

test("cancelled or expired waiting turns release their owner slot without running", async () => {
  const queue = localModelQueue(2);
  const done = await enter(queue, "A", "a");
  const controller = new AbortController();
  const task = enter(queue, "B", "b", { controller });
  controller.abort();
  await assert.rejects(task, (error) => error.status === 401);
  const expired = enter(queue, "C", "c", { until: Date.now() + 15 });
  const timer = setTimeout(() => {}, 60);
  try {
    await assert.rejects(expired, (error) => error.status === 401);
  } finally {
    clearTimeout(timer);
  }
  const fresh = enter(queue, "B", "b");
  done();
  (await fresh)();
});

test("two outstanding titles leave room for one foreground without increasing same-owner streams", async () => {
  const queue = localModelQueue(3, 2);
  const title = await enter(queue, "A", "title1", {background: true});
  const second = enter(queue, "A", "title2", {background: true});
  const foreground = enter(queue, "A", "question1");
  for (const background of [false, true])
    assert.throws(() => enter(queue, "A", "more", {background}), error =>
      error.message === "model_owner_queue_full" && error.owner_jobs === 3);
  const neighbor = await enter(queue, "B", "first");
  let started = false;
  foreground.then(() => { started = true; });
  await Promise.resolve();
  assert.equal(started, false);
  title();
  const done = await foreground;
  done();
  (await second)();
  neighbor();
});
