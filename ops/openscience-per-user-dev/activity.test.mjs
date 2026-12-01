import assert from "node:assert/strict"
import test from "node:test"
import { createActivityTracker, rejectPendingInput } from "./activity.mjs"

const blank = () => ({ statuses: {}, permissions: [], questions: [] })
const req = (method, path) => ({
  req: { method, path }, res: undefined,
  json: (body, status = 200) => Object.defineProperty(new Response(JSON.stringify(body), { status }), "payload", { value: body }),
})

test("examines all current directories, including prompts awaiting an answer", async () => {
  const project = blank()
  const tracker = createActivityTracker(async () => [blank(), project])
  for (const type of ["busy", "retry", "compacting"]) {
    project.statuses = { example: { type } }
    assert.equal((await tracker.inspect()).reason, "active_session")
  }
  project.statuses = {}
  for (const field of ["permissions", "questions"]) {
    project[field].push({})
    assert.equal((await tracker.inspect()).reason, "pending_input")
    project[field].pop()
  }
  assert.equal((await tracker.inspect()).idle, true)
})

test("a failed or malformed activity check keeps the workspace", async () => {
  for (const read of [async () => { throw Error("context changed") }, async () => [{ statuses: [] }]]) {
    assert.deepEqual(await createActivityTracker(read).inspect(), {
      idle: false, reason: "activity_unknown", last_activity_ms: null,
    })
  }
})

test("an open event stream and health polls do not extend the idle time", async () => {
  const tracker = createActivityTracker(async () => [blank()], () => false)
  let close
  const stream = tracker.middleware(req("GET", "/global/event"), () => new Promise(resolve => { close = resolve }))
  await tracker.middleware(req("GET", "/global/health"), async () => {})
  await tracker.middleware(req("GET", "/session/status"), async () => {})
  await tracker.middleware(req("POST", "/log"), async () => {})
  assert.deepEqual(await tracker.inspect(), { idle: true, reason: "idle", last_activity_ms: null })
  close()
  await stream
})

test("draining rejects new work and a write crossing the snapshot keeps the instance", async () => {
  let drain = false
  let finish
  let snapshot
  const tracker = createActivityTracker(
    () => new Promise(resolve => { snapshot = () => resolve([blank()]) }), () => drain,
  )
  const observing = tracker.inspect()
  const write = tracker.middleware(req("POST", "/session/example/message"),
    () => new Promise(resolve => { finish = resolve }))
  assert.equal((await tracker.inspect()).reason, "active_request")
  drain = true
  const denied = await tracker.middleware(req("PUT", "/file/content"), () => assert.fail("write admitted"))
  assert.equal(denied.status, 503)
  finish()
  await write
  snapshot()
  const result = await observing
  assert.equal(result.idle, false)
  assert.ok(result.last_activity_ms > 0)
  const next = tracker.inspect()
  snapshot()
  assert.equal((await next).idle, true)
})

test("draining still lets the original page cancel a waiting session but refuses new work", async () => {
  const cleared = []
  const tracker = createActivityTracker(async () => [blank()], () => true, async id => { cleared.push(id) })
  let aborted = false
  const context = req("POST", "/session/ses_waiting01/abort")
  await tracker.middleware(context, async () => {
    aborted = true
    context.res = context.json(true)
  })
  assert.equal(aborted, true)
  assert.equal(context.res.status, 200)
  assert.deepEqual(cleared, ["ses_waiting01"])
  for (const [method, path] of [["POST", "/session/ses_waiting01/message"], ["POST", "/session/ses_waiting01/prompt_async"],
    ["POST", "/permission/per_waiting01/reply"], ["POST", "/session"], ["PUT", "/file/content"],
    ["POST", "/session/ses_waiting01/abort/extra"], ["PUT", "/session/ses_waiting01/abort"],
    ["DELETE", "/session/ses_waiting01"]]) {
    const denied = await tracker.middleware(req(method, path), () => assert.fail(method + " " + path + " admitted"))
    assert.equal(denied.status, 503, method + " " + path)
  }
})

test("background turn completion resets idle time while heartbeat events do not", async () => {
  const tracker = createActivityTracker(async () => [])
  tracker.onEvent({ payload: { type: "server.heartbeat" } })
  assert.equal((await tracker.inspect()).last_activity_ms, null)
  tracker.onEvent({ payload: { type: "session.status", properties: { status: { type: "idle" } } } })
  assert.ok((await tracker.inspect()).last_activity_ms > 0)
})

// A fake workspace context: sessions with parents, pending prompts and session statuses.
function workspace({ parents = {}, statuses = {}, questions = [], permissions = [], ignoreRejects = false } = {}) {
  const calls = []
  return {
    calls, state: { statuses, questions, permissions },
    parent: async id => {
      if (!(id in parents)) throw Error("unknown session " + id)
      return parents[id]
    },
    questions: async () => questions.map(item => ({ ...item })),
    permissions: async () => permissions.map(item => ({ ...item })),
    statuses: () => statuses,
    rejectQuestion: async (...args) => {
      calls.push(["question", ...args])
      if (!ignoreRejects) questions.splice(questions.findIndex(item => item.id === args[0]), 1)
    },
    rejectPermission: async (...args) => {
      calls.push(["permission", ...args])
      if (!ignoreRejects) permissions.splice(permissions.findIndex(item => item.id === args[0]), 1)
    },
  }
}

test("a cancelled session's prompts and those of its subtasks are rejected, others are kept", async () => {
  const fake = workspace({
    parents: { ses_main: undefined, ses_child: "ses_main", ses_grandchild: "ses_child", ses_other: undefined },
    statuses: { ses_other: { type: "busy" }, ses_child: { type: "idle" } },
    questions: [{ id: "que_main", sessionID: "ses_main" }, { id: "que_deep", sessionID: "ses_grandchild" },
      { id: "que_other", sessionID: "ses_other" }],
    permissions: [{ id: "per_child", sessionID: "ses_child" }, { id: "per_other", sessionID: "ses_other" }],
  })
  assert.equal(await rejectPendingInput("ses_main", fake), 3)
  // Only the rejection primitives are used, by request ID alone, so nothing is approved or answered.
  assert.deepEqual(fake.calls, [["question", "que_main"], ["question", "que_deep"], ["permission", "per_child"]])
  assert.deepEqual(fake.state.questions.map(item => item.id), ["que_other"])
  assert.deepEqual(fake.state.permissions.map(item => item.id), ["per_other"])
  assert.equal(await rejectPendingInput("ses_none", workspace()), 0)
})

test("prompt cleanup refuses a running session, unreadable records and prompts that stay pending", async () => {
  const running = workspace({ parents: { ses_main: undefined, ses_child: "ses_main" },
    statuses: { ses_child: { type: "busy" } }, questions: [{ id: "que_child", sessionID: "ses_child" }] })
  await assert.rejects(rejectPendingInput("ses_main", running), /still running/)
  assert.deepEqual(running.calls, [])
  const stuck = workspace({ parents: { ses_main: undefined }, questions: [{ id: "que_main", sessionID: "ses_main" }],
    ignoreRejects: true })
  await assert.rejects(rejectPendingInput("ses_main", stuck), /remains/)
  for (const fake of [
    workspace({ questions: [{ id: 7, sessionID: "ses_main" }] }),
    workspace({ parents: { ses_a: "ses_b", ses_b: "ses_a" }, permissions: [{ id: "per_a", sessionID: "ses_a" }] }),
    Object.assign(workspace(), { questions: async () => null }),
    Object.assign(workspace({ parents: { ses_main: undefined }, questions: [{ id: "que_main", sessionID: "ses_main" }] }),
      { statuses: () => null }),
  ]) {
    await assert.rejects(rejectPendingInput("ses_main", fake))
    assert.deepEqual(fake.calls, [])
  }
})

test("cleanup runs only after a successful cancellation while draining", async () => {
  for (const [drain, status] of [[false, 200], [true, 500]]) {
    const cleared = []
    const tracker = createActivityTracker(async () => [blank()], () => drain, async id => { cleared.push(id) })
    const context = req("POST", "/session/ses_waiting01/abort")
    await tracker.middleware(context, async () => { context.res = context.json(true, status) })
    assert.equal(context.res.status, status)
    assert.deepEqual(cleared, [], `draining=${drain} status=${status}`)
  }
})

test("a cleanup failure is reported and an unconfigured cleanup fails closed", async () => {
  for (const tracker of [
    createActivityTracker(async () => [blank()], () => true, async () => { throw Error("context changed") }),
    createActivityTracker(async () => [blank()], () => true),
  ]) {
    const context = req("POST", "/session/ses_waiting01/abort")
    const result = await tracker.middleware(context, async () => { context.res = context.json(true) })
    assert.equal(result.status, 503)
    assert.equal(context.res.status, 503)
    assert.deepEqual(context.res.payload, { error: "workspace_input_cleanup_failed" })
  }
})

test("a draining workspace waiting for an answer becomes idle after its page cancels the session", async () => {
  // Models the reported state: cancelling marks the session idle but leaves its question.
  const state = { statuses: { ses_main: { type: "busy" } }, questions: [{ id: "que_main", sessionID: "ses_main" }],
    permissions: [{ id: "per_main", sessionID: "ses_main" }] }
  const fake = workspace({ parents: { ses_main: undefined }, ...state })
  let release
  const tracker = createActivityTracker(async () => [{ ...state, statuses: { ...state.statuses } }], () => true,
    async id => {
      await new Promise(resolve => { release = resolve })
      return rejectPendingInput(id, fake)
    })
  assert.equal((await tracker.inspect()).reason, "pending_input")
  const context = req("POST", "/session/ses_main/abort")
  const cancelling = tracker.middleware(context, async () => {
    delete state.statuses.ses_main
    context.res = context.json(true)
  })
  await new Promise(resolve => setImmediate(resolve))
  // The cancellation stays in flight until its prompts are cleared.
  assert.equal((await tracker.inspect()).reason, "active_request")
  release()
  await cancelling
  assert.equal(context.res.status, 200)
  assert.deepEqual(fake.calls, [["question", "que_main"], ["permission", "per_main"]])
  const after = await tracker.inspect()
  assert.equal(after.reason, "idle")
  assert.equal(after.idle, true)
})
