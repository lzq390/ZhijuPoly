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

test("each remote capacity tier bounds a 20-owner wave and each owner stays within two streams", async () => {
  let limit = 3;
  const queue = localModelQueue(20, () => limit, 2);
  for (const n of [3, 5, 10, 20, 30]) {
    limit = n;
    const owners = Array.from({length:20}, (_, i) => String(i));
    const running = [];
    const jobs = [false, true].flatMap(background => owners.map(owner =>
      enter(queue, owner, owner + "-" + background, {background}).then(done => running.push(done))));
    await Promise.resolve();
    assert.equal(queue.streams(), n);
    assert.equal(running.length, n);
    assert.throws(() => enter(queue, "0", "extra"), error => error.status === 429);
    while (running.length) {
      running.pop()();
      await Promise.resolve();
      assert.ok(running.length <= n);
    }
    await Promise.all(jobs);
  }
});

test("a remote capacity change applies to new admissions while streams are running", async () => {
  let limit = 3;
  const queue = localModelQueue(20, () => limit, 2);
  const running = new Map();
  const pending = [];
  const join = owner => pending.push(enter(queue, owner, owner).then(done => running.set(owner, done)));
  const finish = async owner => {
    running.get(owner)();
    running.delete(owner);
    await Promise.resolve();
    await Promise.resolve();
  };
  for (const owner of ["a", "b", "c", "d", "e", "f"]) join(owner);
  await Promise.resolve();
  assert.deepEqual([...running.keys()], ["a", "b", "c"]);

  // Raising the tier lets the next admission dispatch waiting owners at once.
  limit = 5;
  join("g");
  await Promise.resolve();
  assert.equal(queue.streams(), 5);
  assert.deepEqual([...running.keys()], ["a", "b", "c", "d", "e"]);

  // Lowering it never interrupts a stream, and no new one starts until fewer
  // than three are active.
  limit = 3;
  join("h");
  await Promise.resolve();
  assert.equal(queue.streams(), 3);
  await finish("a");
  await finish("b");
  assert.equal(running.size, 3);
  assert.ok(!running.has("f"));
  await finish("c");
  assert.deepEqual([...running.keys()], ["d", "e", "f"]);
  for (const owner of ["d", "e", "f"]) await finish(owner);
  for (const owner of ["g", "h"]) await finish(owner);
  await Promise.all(pending);
  assert.equal(running.size, 0);
});

test("a second remote title waits while a foreground stream uses the owner's second slot", async () => {
  const queue = localModelQueue(20, () => 3, 2);
  const first = await enter(queue, "A", "title1", {background:true});
  let dispatched = false;
  const second = enter(queue, "A", "title2", {background:true}).then(done => {dispatched = true; return done;});
  const foreground = await enter(queue, "A", "question");
  assert.equal(dispatched, false);
  first();
  (await second)();
  foreground();
});

test("a 20-owner foreground burst wins over earlier titles while the remaining capacity is bounded", async () => {
  for (const slots of [20, 30]) {
    const queue = localModelQueue(20, () => slots, 2, {backgroundDelayMs:15});
    const ids = Array.from({length:20}, (_,i) => "owner-" + i);
    const running = [];
    const tasks = ids.map(id => enter(queue, id, "title-" + id, {background:true}).then(end => running.push(end)));
    const answers = await Promise.all(ids.map(id => enter(queue, id, "answer-" + id)));
    assert.equal(running.length, 0);
    await new Promise(resolve => setTimeout(resolve, 30));
    assert.equal(running.length, slots - 20);
    for (const end of answers) end();
    await Promise.resolve();
    const cap = slots === 20 ? 5 : 10;
    assert.equal(running.length, cap);
    let titles = 0;
    while (running.length) {
      titles++;
      running.pop()();
      await Promise.resolve();
      assert.ok(running.length <= cap);
    }
    assert.equal(titles, 20);
    await Promise.all(tasks);
  }
});

test("aborting deferred work clears the wake-up and leaves the tier changeable", async () => {
  let slots = 20;
  const queue = localModelQueue(20, () => slots, 2, {backgroundDelayMs:15});
  const controller = new AbortController();
  const pending = enter(queue, "a", "title", {background:true, controller});
  controller.abort();
  await assert.rejects(pending, e => e.status === 401);
  slots = 30;
  await new Promise(resolve => setTimeout(resolve, 30));
  (await enter(queue, "a", "title"))();
  assert.equal(queue.streams(), 30);
});
