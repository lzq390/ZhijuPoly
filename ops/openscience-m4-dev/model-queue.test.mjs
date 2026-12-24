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

test("offline Tg admits one foreground and three auxiliary jobs but only runs one per owner", async () => {
  const queue = localModelQueue(20, 2, 1, {isolatedTg:true});
  const title = await enter(queue, "A", "title1", {background:true});
  const prompt = enter(queue, "A", "question");
  const title2 = enter(queue, "A", "title2", {background:true});
  const title3 = enter(queue, "A", "title3", {background:true});
  for (const background of [true,false])
    assert.throws(() => enter(queue,"A","extra",{background}), e => e.status === 429 && e.owner_jobs === 4);
  const other = await enter(queue, "B", "other");
  for (const id of ["question","title2","title3"]) assert.ok(queue.isWaiting("A",id));
  title();
  const finish = await prompt;
  assert.ok(queue.isWaiting("A","title2") && queue.isWaiting("A","title3"));
  assert.throws(() => enter(queue,"A","second"), e => e.status === 429);
  finish();
  (await title2)();
  (await title3)();
  other();
  assert.throws(() => localModelQueue(20, () => 2, 1, {isolatedTg:true}), /offline/);
  assert.throws(() => localModelQueue(2, 1, 2, {isolatedTg:true}), /offline/);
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

const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));

// Records every dispatched stream. Nothing below submits a request to apply a tier.
function tracked(queue) {
  const running = new Map(), outcomes = new Map(), controllers = new Map();
  return {
    running,
    outcomes,
    join(owner, id, background = false) {
      const controller = new AbortController();
      controllers.set(id, controller);
      outcomes.set(id, enter(queue, owner, id, {background, controller})
        .then(done => { running.set(id, done); return "ran"; }, error => error));
    },
    abort: id => controllers.get(id).abort(),
    async finish(id) {
      const done = running.get(id);
      running.delete(id);
      done();
      await sleep(0);
    },
  };
}

test("a lower tier admits nothing new until fewer than the new limit are active", async () => {
  let limit = 5;
  const queue = localModelQueue(20, () => limit, 2, {capacityPollMs:10});
  const q = tracked(queue);
  for (const owner of "abcdefgh") q.join(owner, owner);
  await sleep(0);
  assert.deepEqual([...q.running.keys()], [..."abcde"]);
  limit = 3;
  await q.finish("a");
  await sleep(30);
  assert.deepEqual([...q.running.keys()], [..."bcde"]);
  await q.finish("b");
  await sleep(30);
  assert.deepEqual([...q.running.keys()], [..."cde"]);
  await q.finish("c");
  assert.deepEqual([...q.running.keys()], [..."def"]);
  await sleep(30);
  assert.equal(q.running.size, 3);
  while (q.running.size) await q.finish(q.running.keys().next().value);
  assert.deepEqual(new Set(await Promise.all(q.outcomes.values())), new Set(["ran"]));
});

test("a higher tier fills waiting streams without a new request or a finished stream", async () => {
  for (const pollMs of [10, undefined]) {
    let limit = 3;
    const queue = localModelQueue(20, () => limit, 2, pollMs ? {capacityPollMs:pollMs} : {});
    const q = tracked(queue);
    for (const owner of "abcdef") q.join(owner, owner);
    await sleep(0);
    assert.equal(q.running.size, 3);
    limit = 5;
    // The default bounded poll applies a new tier within a quarter second.
    await sleep(pollMs ? 40 : 300);
    assert.equal(queue.streams(), 5);
    assert.deepEqual([...q.running.keys()], [..."abcde"]);
    while (q.running.size) await q.finish(q.running.keys().next().value);
    await Promise.all(q.outcomes.values());
  }
});

test("tiers 20, 30 and 20 keep owner, foreground, title and cancel rules with no new request", async () => {
  let slots = 20;
  const queue = localModelQueue(20, () => slots, 2, {backgroundDelayMs:15, capacityPollMs:10});
  const q = tracked(queue);
  const owners = Array.from({length:20}, (_, i) => String(i));
  const titles = () => [...q.running.keys()].filter(id => id.startsWith("t"));
  for (const owner of owners) q.join(owner, "t" + owner, true);
  for (const owner of owners) q.join(owner, "a" + owner);
  await sleep(40);
  assert.equal(q.running.size, 20);
  assert.equal(titles().length, 0);

  // At 30 streams, ten titles start beside the twenty answers.
  slots = 30;
  await sleep(40);
  assert.equal(queue.streams(), 30);
  assert.equal(q.running.size, 30);
  assert.equal(titles().length, 10);
  const busy = owners.find(owner => q.running.has("t" + owner));
  assert.throws(() => enter(queue, busy, "extra"), error => error.status === 429);
  const waiting = owners.filter(owner => !q.running.has("t" + owner));
  const cancelled = "t" + waiting.pop();
  q.abort(cancelled);
  assert.equal((await q.outcomes.get(cancelled)).status, 401);

  // Back at 20, running streams go on and nothing starts at 25 or 20 active.
  slots = 20;
  for (const owner of owners.slice(0, 5)) await q.finish("a" + owner);
  await sleep(30);
  assert.equal(q.running.size, 25);
  for (const owner of owners.slice(5, 11)) await q.finish("a" + owner);
  await sleep(30);
  // 19 active, but ten titles exceed the title share of five at 20 streams.
  assert.equal(q.running.size, 19);
  assert.equal(titles().length, 10);
  // A new answer still starts at once.
  q.join(owners[0], "b0");
  await sleep(0);
  assert.ok(q.running.has("b0"));
  const before = new Set(titles());
  for (const id of [...before].slice(0, 5)) await q.finish(id);
  await sleep(30);
  assert.equal(titles().length, 5);
  assert.ok(titles().every(id => before.has(id)));
  await q.finish(titles()[0]);
  await sleep(30);
  assert.equal(titles().length, 5);
  assert.ok(titles().some(id => !before.has(id)));
  while (q.running.size) await q.finish(q.running.keys().next().value);
  const outcomes = await Promise.all(q.outcomes.values());
  assert.equal(outcomes.filter(outcome => outcome === "ran").length, 40);
});

test("an unreadable tier refuses new requests and starts nothing until it recovers", async () => {
  let limit = 3;
  const queue = localModelQueue(20, () => {
    if (limit === null) throw Object.assign(Error("model_capacity_unavailable"), {status:503});
    return limit;
  }, 2, {capacityPollMs:10});
  const q = tracked(queue);
  for (const owner of "abcde") q.join(owner, owner);
  await sleep(0);
  assert.equal(q.running.size, 3);
  limit = null;
  assert.throws(() => enter(queue, "x", "x"), error => error.status === 503);
  // Neither a finished stream nor the timer may throw or admit.
  await q.finish("a");
  await sleep(30);
  assert.deepEqual([...q.running.keys()], [..."bc"]);
  limit = 5;
  await sleep(30);
  assert.deepEqual([...q.running.keys()], [..."bcde"]);
  while (q.running.size) await q.finish(q.running.keys().next().value);
  await Promise.all(q.outcomes.values());
});

test("queue and ledger share each tier without extra refusals", async () => {
  let limit = 5;
  const reserved = new Set(), refusals = [];
  // Mirrors ModelLedger.reserve: it reads the same tier and counts open reservations.
  const ledger = id => {
    if (reserved.size >= limit) refusals.push([id, reserved.size, limit]);
    else reserved.add(id);
  };
  const queue = localModelQueue(20, () => limit, 2, {capacityPollMs:10});
  const running = new Map(), pending = [];
  for (const owner of "abcdefghij")
    pending.push(enter(queue, owner, owner).then(done => { ledger(owner); running.set(owner, done); }));
  const finish = async () => {
    const [id, done] = running.entries().next().value;
    running.delete(id);
    reserved.delete(id);
    done();
    await sleep(15);
  };
  await sleep(0);
  let started = 5;
  for (const [tier, finished] of [[3, 3], [5, 1], [3, 2], [5, 0]]) {
    const left = running.size - finished;
    limit = tier;
    for (let n = 0; n < finished; n++) await finish();
    await sleep(30);
    // A lower tier never refills above itself; a higher one fills up to it.
    const expected = Math.min(left + 10 - started, Math.max(left, tier));
    assert.equal(running.size, expected);
    started += expected - left;
  }
  while (running.size) await finish();
  await Promise.all(pending);
  assert.deepEqual(refusals, []);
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

test("a requeued call gives back only its stream and keeps its ID, owner place and turn", async () => {
  const queue = localModelQueue(20, () => 2, 2, {capacityPollMs:10});
  const first = await enter(queue, "X", "x1");
  const second = await enter(queue, "X", "x2");
  let y;
  const other = enter(queue, "Y", "y1").then(done => { y = done; });
  const again = second.requeue(30);
  // The freed stream goes to another owner at once; X keeps both of its places.
  await other;
  assert.equal(typeof y, "function");
  assert.throws(() => enter(queue, "X", "title", {background:true}), error => error.status === 429 &&
    error.message === "model_owner_queue_full" && error.owner_jobs === 2);
  assert.throws(() => enter(queue, "X", "x3"), error => error.status === 429);
  assert.throws(() => enter(queue, "Z", "x2"), error => error.status === 409);
  // The handle from before the requeue no longer releases anything.
  second();
  assert.throws(() => enter(queue, "X", "title", {background:true}), error => error.status === 429);
  await sleep(40);
  first();
  const resumed = await again;
  y();
  // The same handle releases fully once the call ends.
  resumed();
  (await enter(queue, "X", "x2"))();
});

for (const refusals of [["first", "second"], ["second", "first"]]) {
  test(`two retries for one owner keep arrival order when refused ${refusals.join(" then ")}`, async () => {
    let limit = 5;
    const queue = localModelQueue(20, () => limit, 2);
    const [a, b, c] = await Promise.all(["A", "B", "C"].map(owner => enter(queue, owner, owner)));
    const first = await enter(queue, "F", "first");
    const second = await enter(queue, "F", "second");
    const grants = { first, second };
    limit = 3;
    const resumed = [];
    const pending = refusals.map(id => grants[id].requeue(10).then(release => resumed.push({id, release})));
    // Both backoffs finish while A, B and C still occupy the lower tier.
    await sleep(30);
    assert.equal(resumed.length, 0);
    a();
    await Promise.resolve();
    assert.deepEqual(resumed.map(call => call.id), ["first"]);
    resumed[0].release();
    await Promise.all(pending);
    assert.deepEqual(resumed.map(call => call.id), ["first", "second"]);
    resumed[1].release();
    b();
    c();
  });
}

for (const ending of ["abort", "expiry", "aborted before"]) {
  test(`a requeued call ${ending === "aborted before" ? "already aborted" : "ending by " + ending} frees its owner place`, async () => {
    const queue = localModelQueue(20, () => 2, 2, {capacityPollMs:10});
    const controller = new AbortController();
    const until = Date.now() + (ending === "expiry" ? 60 : 10000);
    const call = await enter(queue, "X", "x1", {controller, until});
    if (ending === "aborted before") controller.abort();
    const again = call.requeue(ending === "expiry" ? 1000 : 30);
    if (ending === "abort") controller.abort();
    // The queue's own timers never hold the process open; this test's timer does.
    await Promise.all([sleep(100),
      assert.rejects(again, error => error.status === 401 && error.message === "model_queue_expired")]);
    // Nothing of the call remains: its ID and both owner places are free.
    const reused = await enter(queue, "X", "x1");
    const title = await enter(queue, "X", "title", {background:true});
    reused();
    title();
  });
}
