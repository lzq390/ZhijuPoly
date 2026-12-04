// The lifecycle socket is private to the backend mount namespace. No management
// endpoint is exposed through the application listener or the model sidecar.
import { chmodSync, lstatSync, unlinkSync } from "node:fs"

const SOCKET = "/tmp/nexpoly-m1-activity.sock"
const CONTROL = "/run/nexpoly-m1-control"
const passiveMethods = new Set(["GET", "HEAD", "OPTIONS"])
const businessEvents = new Set(["session.status", "message.updated", "message.part.updated"])
// While draining, the original page may still cancel a running or waiting session so the
// workspace can become idle and be released. Every other business request is refused.
const cancellation = /^\/session\/(ses_[A-Za-z0-9_-]+)\/abort$/
const MAX_SESSION_DEPTH = 64
let probeServer

/**
 * Reject the unanswered questions and permission prompts of a cancelled session and of
 * its subtask sessions, in one workspace context. Only runs after the cancellation
 * succeeded and only for sessions that are no longer running: a rejection (without a
 * correction message) cannot approve a tool, and a cancelled loop stops at its abort
 * signal, so no new work starts. Prompts of unrelated sessions are left alone. Fails
 * unless every matching prompt is gone afterwards. Returns how many were rejected.
 */
export async function rejectPendingInput(sessionID, workspace) {
  async function owned(request) {
    if (!request || typeof request.id !== "string" || typeof request.sessionID !== "string") {
      throw new Error("Unreadable pending input")
    }
    const seen = new Set()
    for (let id = request.sessionID; id; id = await workspace.parent(id)) {
      if (id === sessionID) return true
      if (typeof id !== "string" || seen.has(id) || seen.size >= MAX_SESSION_DEPTH) {
        throw new Error("Unreadable session ancestry")
      }
      seen.add(id)
    }
    return false
  }
  async function pending() {
    const found = []
    for (const [kind, list] of [["question", await workspace.questions()], ["permission", await workspace.permissions()]]) {
      if (!Array.isArray(list)) throw new Error("Unreadable pending input")
      for (const request of list) if (await owned(request)) found.push({ kind, request })
    }
    return found
  }
  const found = await pending()
  const statuses = await workspace.statuses()
  if (!statuses || typeof statuses !== "object") throw new Error("Unreadable session status")
  for (const { request } of found) {
    const status = statuses[request.sessionID]
    if (status !== undefined && status?.type !== "idle") throw new Error("A session waiting for input is still running")
  }
  for (const { kind, request } of found) {
    if (kind === "question") await workspace.rejectQuestion(request.id)
    else await workspace.rejectPermission(request.id)
  }
  if ((await pending()).length) throw new Error("Pending input remains after cancellation")
  return found.length
}

async function cleanupUnavailable() {
  throw new Error("Pending input cleanup is unavailable")
}

/**
 * Add the sessions held up by unanswered prompts to one workspace context's snapshot.
 * A prompt holds up its session only while it belongs to the current turn: its tool
 * call is in the session's latest message and still running. A prompt left behind by
 * a cancelled turn holds up nothing, so a later turn of that session counts as other
 * work. A parent waits for a held-up subtask only while its own current turn does:
 * its latest message has a running, foreground task call for that subtask session.
 * Otherwise the parent (running a turn of its own, say) and the sessions above it are
 * not held up by the prompt. Messages and ancestry are only read while prompts are
 * pending. If they cannot be read, the snapshot is marked incomplete and the
 * workspace never counts as only waiting.
 */
export async function withWaitingSessions(snapshot, { parent, latest }) {
  const waiting = new Set()
  let complete = true
  const requests = [snapshot?.permissions, snapshot?.questions].flatMap(list => Array.isArray(list) ? list : [])
  try {
    for (const request of requests) {
      if (typeof request?.sessionID !== "string") throw new Error("Unreadable pending input")
      if (waiting.has(request.sessionID) || !(await currentTurn(request, latest))) continue
      waiting.add(request.sessionID)
      for (let id = request.sessionID, depth = 0; ; depth++) {
        const above = await parent(id)
        if (!above) break
        if (typeof above !== "string" || depth >= MAX_SESSION_DEPTH) throw new Error("Unreadable session ancestry")
        if (waiting.has(above) || !(await waitsForSubtask(above, id, latest))) break
        waiting.add(above)
        id = above
      }
    }
  } catch {
    complete = false
  }
  return { ...snapshot, waiting: [...waiting], complete }
}

async function currentTurn(request, latest) {
  const call = request.tool
  if (typeof call?.messageID !== "string" || typeof call?.callID !== "string") return false
  const message = await latest(request.sessionID)
  return message?.info?.id === call.messageID && Array.isArray(message.parts) && message.parts.some(part =>
    part?.type === "tool" && part.callID === call.callID && part.state?.status === "running")
}

// A background task returns before its subtask finishes, so it never holds up the parent.
async function waitsForSubtask(sessionID, subtask, latest) {
  const message = await latest(sessionID)
  return Array.isArray(message?.parts) && message.parts.some(part =>
    part?.type === "tool" && part.tool === "task" && part.state?.status === "running" &&
    part.state.metadata?.sessionId === subtask && part.state.metadata.background !== true)
}

// Whether every session that is not idle is held up by an unanswered prompt. Retries,
// compaction and sessions running independently of any prompt are other work.
function onlyWaiting(snapshot) {
  if (snapshot.complete !== true || !Array.isArray(snapshot.waiting)) return false
  const waiting = new Set(snapshot.waiting)
  return Object.entries(snapshot.statuses).every(([id, value]) =>
    value.type === "idle" || (value.type === "busy" && waiting.has(id)))
}

function draining() {
  try {
    lstatSync(CONTROL + "/draining")
    return true
  } catch (error) {
    if (error.code !== "ENOENT") return true
    try { return !lstatSync(CONTROL).isDirectory() } catch { return true }
  }
}

function directoryState(snapshot) {
  if (!snapshot || typeof snapshot.statuses !== "object" || !snapshot.statuses ||
      Array.isArray(snapshot.statuses) || !Array.isArray(snapshot.permissions) || !Array.isArray(snapshot.questions)) {
    throw new Error("Unreadable workspace status")
  }
  if (snapshot.permissions.length || snapshot.questions.length) return "pending_input"
  for (const value of Object.values(snapshot.statuses)) {
    if (!value || typeof value.type !== "string") throw new Error("Unreadable session status")
    if (value.type !== "idle") return "active_session"
  }
  return "idle"
}

export function createActivityTracker(inspectDirectories, isDraining = draining, rejectInput = cleanupUnavailable) {
  let inFlight = 0
  let revision = 0
  let lastActivity = null
  function mark() {
    revision++
    lastActivity = Date.now()
  }
  return {
    /**
     * The probe answer. reason is the first activity found. input_only tells an operator
     * wind-down whether unanswered prompts are all that keeps the workspace busy, across
     * every directory and session; it is false whenever that cannot be established.
     */
    async inspect() {
      const startRevision = revision
      let reason = "active_request"
      let inputOnly = false
      if (inFlight === 0) {
        try {
          const snapshots = await inspectDirectories()
          const states = snapshots.map(directoryState)
          reason = states.find(state => state !== "idle") ?? "idle"
          inputOnly = reason === "pending_input" && snapshots.every(onlyWaiting)
          if (inFlight || revision !== startRevision) {
            reason = "active_request"
            inputOnly = false
          }
        } catch {
          reason = "activity_unknown"
          inputOnly = false
        }
      }
      return { idle: reason === "idle", reason, input_only: inputOnly, last_activity_ms: lastActivity }
    },
    onEvent(event) {
      if (businessEvents.has(event?.payload?.type)) mark()
    },
    async middleware(c, next) {
      const method = c.req.method
      const path = c.req.path
      const business = (!passiveMethods.has(method) && !(method === "POST" && path === "/log")) ||
        (method === "GET" && path === "/file/content")
      if (!business) return next()
      const cancel = method === "POST" ? cancellation.exec(path) : null
      if (isDraining() && !cancel) {
        return c.json({ error: "workspace_draining" }, 503)
      }
      inFlight++
      mark()
      try {
        const result = await next()
        // Cancelling alone leaves the session's unanswered prompts pending, which keeps
        // the workspace from being released. While draining, clear them once the
        // cancellation succeeded; the request stays in flight until that finishes.
        if (cancel && c.res?.ok && isDraining()) {
          try {
            await rejectInput(cancel[1])
          } catch {
            c.res = undefined
            c.res = c.json({ error: "workspace_input_cleanup_failed" }, 503)
            return c.res
          }
        }
        return result
      } finally {
        inFlight--
        mark()
      }
    },
  }
}

export function createActivityMiddleware(inspectDirectories, onBusinessEvent, rejectInput) {
  if (probeServer) return probeServer.middleware
  const tracker = createActivityTracker(inspectDirectories, draining, rejectInput)
  try {
    if (!lstatSync(SOCKET).isSocket()) throw new Error("Unexpected lifecycle socket path")
    unlinkSync(SOCKET)
  } catch (error) {
    if (error.code !== "ENOENT") throw error
  }
  const server = Bun.serve({
    unix: SOCKET,
    fetch: async () => Response.json(await tracker.inspect()),
  })
  chmodSync(SOCKET, 0o600)
  onBusinessEvent(tracker.onEvent)
  probeServer = { server, middleware: tracker.middleware }
  return tracker.middleware
}

if (import.meta.main && process.argv[2] === "--probe") {
  const response = await fetch("http://localhost/activity", {
    unix: SOCKET, signal: AbortSignal.timeout(4500),
  })
  if (!response.ok) throw new Error("Workspace activity probe failed")
  console.log(JSON.stringify(await response.json()))
}
