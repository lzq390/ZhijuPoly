/** Local development Agent origin. Browsers never choose an upstream address or workspace identity. */
import http from "node:http"
import https from "node:https"
import net from "node:net"
import { createHash, createHmac, randomBytes } from "node:crypto"
import { createReadStream } from "node:fs"
import { chmod, readFile, realpath, stat } from "node:fs/promises"
import { dirname, extname, resolve, sep } from "node:path"
import { fileURLToPath, pathToFileURL } from "node:url"
import { once } from "node:events"
import { gzipSync } from "node:zlib"
import { installDev9001HttpUi, patchUiAsset } from "./m2-ui.mjs"
import { readDurations, addDuration, timeOperation, sendTimings } from "./request-timing.mjs"

const HERE = dirname(fileURLToPath(import.meta.url))
const id = () => randomBytes(24).toString("base64url")
const opaque = value => typeof value === "string" && /^[a-zA-Z0-9_-]{12,160}$/.test(value)
const cookies = req => new Map((req.headers.cookie || "").split(/;\s*/).map(entry => entry.split("=")))
const mainJs = "/assets/index-production-52b20bca83f6.js"
const SESSION = "ses_[A-Za-z0-9_-]+"
// Fixed backend operations used by the pinned OpenScience UI and scoped project/files views.
const readRoutes = new Set([
  "/global/health", "/global/event", "/global/config", "/event", "/path", "/project", "/project/current",
  "/session", "/session/status", "/permission", "/question", "/config", "/config/providers", "/provider",
  "/provider/auth", "/agent", "/command", "/skill", "/lsp", "/formatter", "/vcs", "/mcp", "/file",
  "/file/status", "/file/content", "/find/file", "/api/resolve-folder/list", "/api/resolve-folder/probe",
])
const sessionDetails = new RegExp("^/session/" + SESSION + "(?:/(?:message(?:/msg_[A-Za-z0-9_-]+)?|children|todo|diff))?$")
const sessionRow = new RegExp("^/session/" + SESSION + "$")
const send = new RegExp("^/session/" + SESSION + "/(?:message|prompt_async|abort)$")

function allows(method, path) {
  switch (method) {
    case "GET": return readRoutes.has(path) || sessionDetails.test(path)
    case "POST": return ["/session","/api/resolve-folder/create","/api/resolve-folder/validate"].includes(path) || send.test(path)
    case "PUT": return path === "/file/content"
    case "PATCH":
    case "DELETE": return sessionRow.test(path)
    default: return false
  }
}
const MIME = {".js":"text/javascript", ".mjs":"text/javascript", ".css":"text/css", ".html":"text/html; charset=utf-8",
  ".woff2":"font/woff2", ".woff":"font/woff", ".ttf":"font/ttf", ".png":"image/png", ".svg":"image/svg+xml",
  ".ico":"image/x-icon", ".webmanifest":"application/manifest+json", ".wasm":"application/wasm", ".json":"application/json",
  ".jpg":"image/jpeg", ".jpeg":"image/jpeg", ".webp":"image/webp"}
class Refusal extends Error {
  constructor(status, message) { super(message); this.status = status }
}
function reply(res, status, data, type = "application/json") {
  if (res.destroyed || res.writableEnded) return
  sendTimings(res)
  res.writeHead(status, {"Content-Type":type, "Cache-Control":"no-store"})
  res.end(type === "application/json" ? JSON.stringify(data) : data)
}
async function body(req, limit) {
  const parts = []
  let total = 0
  for await (const data of req) {
    total += data.length
    if (total > limit) throw new Refusal(413, "request_too_large")
    parts.push(data)
  }
  return Buffer.concat(parts)
}
function rpc(socketPath, data, timeoutMs = 35000, signal) {
  return new Promise((accept, reject) => {
    signal?.throwIfAborted()
    const client = net.createConnection({path:socketPath, signal})
    let result = ""
    client.setEncoding("utf8")
    client.setTimeout(timeoutMs, () => client.destroy(new Refusal(503, "workspace_timeout")))
    client.on("connect", () => client.write(JSON.stringify(data) + "\n"))
    client.on("error", reject)
    client.on("data", chunk => {
      result += chunk
      if (result.length > (data.operation === "cleanup" ? 65536 : 16384)) return client.destroy(new Error("invalid_supervisor_reply"))
      if (!result.includes("\n")) return
      client.end()
      try {
        const r = JSON.parse(result)
        if (!r.ok) {
          if (["ensure", "attach"].includes(data.operation) && r.error === "workspace_capacity: global_disk (workspace_disk_low_watermark)")
            throw new Refusal(507, "workspace_disk_low_watermark")
          if (data.operation === "cleanup") {
            const status = {cleanup_invalid:400, cleanup_not_found:404, cleanup_changed:409,
              cleanup_unavailable:409, cleanup_expired:409, cleanup_busy:503}
            if (Object.hasOwn(status,r.error)) throw new Refusal(status[r.error],r.error)
          }
          if (data.operation === "check-write" && r.error === "workspace_disk_low_watermark")
            throw new Refusal(507, "workspace_disk_low_watermark")
          throw new Refusal(503, r.error?.includes("workspace_capacity") ? "workspace_capacity" : "workspace_unavailable")
        }
        accept(r.result)
      } catch (e) { reject(e) }
    })
    client.on("close", () => reject(new Error("workspace_unavailable")))
  })
}

export async function ensureWorkspace(socketPath, request, timeoutMs, retryBusy, signal) {
  const deadline = performance.now() + timeoutMs
  while (true) {
    const remaining = Math.ceil(deadline - performance.now())
    if (remaining <= 0) throw new Refusal(503, "workspace_timeout")
    try {
      return await rpc(socketPath, request, remaining, signal)
    } catch (error) {
      // A full AF_UNIX listen queue on older supervisors rejects connect before
      // the RPC is sent. Never replay a request after writing to the socket.
      if (!retryBusy || error.code !== "EAGAIN" || error.syscall !== "connect") throw error
      await new Promise(done => setTimeout(done, Math.min(30, remaining)))
    }
  }
}
function expires(verified) {
  // Leave margin for transport delay and scheduling. Cache hits never extend this clock.
  if (!Number.isFinite(verified.valid_until) || !Number.isFinite(verified.expires_at)) return 0
  return Math.min(verified.valid_until * 1000 - 800, verified.expires_at * 1000, Date.now() + 25000)
}
function shell(res, origin, message, clean = false) {
  const nonce = id()
  res.setHeader("Content-Security-Policy", "default-src 'none'; frame-ancestors " + origin + "; script-src 'nonce-" + nonce + "'")
  const args = JSON.stringify([message, origin]).replaceAll("<","\\u003c")
  // This is a dedicated agent origin. The reviewed app uses Web Storage for
  // cached recents/drafts, and its scoped bootstrap keeps subsequent writes in this document.
  const reset = clean ? "try { localStorage.clear(); sessionStorage.clear() } catch {};" : ""
  reply(res, 200, '<!doctype html><meta charset=utf-8><script nonce="'+nonce+'">'+reset+'parent.postMessage(...'+args+')</script>', "text/html; charset=utf-8")
}
function staticPath(path) {
  if (/^\/(assets|fonts)\/(?:[a-zA-Z0-9@_.-]+\/)*[a-zA-Z0-9@_.-]+$/.test(path) ||
      /^\/(?:favicon[-\w.]*|apple-touch-icon[-\w.]*|atlas-favicon\.svg|openscience-theme-preload\.js|site\.webmanifest|openscience-logo\.png|web-app-manifest-[\w.-]+|social-share\.png)$/.test(path)) return path
  if (path === "/" || path === "/index.html" || path === "/projects" || /^\/chat\/ses_[A-Za-z0-9_-]+\/?$/.test(path)) return "/index.html"
  const project = /^\/([A-Za-z0-9_-]+)(?:\/session(?:\/ses_[A-Za-z0-9_-]+)?)?\/?$/.exec(path)
  if (project) {
    const directory = Buffer.from(project[1], "base64url").toString("utf8")
    if (directory === "/openscience/files/general" || directory.startsWith("/openscience/files/projects/")) return "/index.html"
  }
}
async function pinnedUi(uiRoot, parents, prioritizeSessions, phasedEntry, loginTheme) {
  const boot = await readFile(resolve(HERE, "m2-browser.js"))
  const patchedApp = patchUiAsset(mainJs, await readFile(resolve(uiRoot, "." + mainJs), "utf8"), parents, prioritizeSessions)
  const entryAttribute = phasedEntry ? ' data-np-phased-entry="1"' : ""
  const source = await readFile(resolve(uiRoot, "index.html"))
  const theme = await loginTheme?.(source)
  const index = source.toString("utf8").replace("<head>",
    '<head><script src="/_nexpoly/browser.js"' + entryAttribute + '></script>')
  return {boot, index, patchedApp, theme}
}
export async function startRouter(c, loadUi = pinnedUi, rehearsalObserver) {
  if ((process.env.NEXPOLY_DEV9001_RUNTIME ?? "0") !== "0" &&
      (c.environment !== "dev-9001" || loadUi !== pinnedUi || rehearsalObserver !== undefined))
    throw Error("Invalid 9001 runtime entry")
  const edge = c.environment === "dev-9001"
    ? await (await import("./dev9001/router.mjs")).dev9001Transport(c) : null
  const httpDev = edge?.httpDev === true
  if (!httpDev && c.http_dev !== undefined) throw Error("Unexpected HTTP switch")
  const assistant = edge?.assistant
  if ((c.assistant !== undefined && !assistant) || c.m3?.isolated_tg || c.m4?.isolated_tg ||
      (rehearsalObserver !== undefined && (!assistant || typeof rehearsalObserver !== "function")))
    throw Error("Invalid offline assistant configuration")
  const startupSeconds = c.startup_timeout_seconds ?? (edge ? 30 : 35)
  if (!Number.isInteger(startupSeconds) || startupSeconds < 1 || startupSeconds > 605)
    throw Error("Invalid supervisor startup deadline")
  const origin = new URL(c.public_origin)
  const parents = c.parent_origins
  if (!edge && (origin.origin !== c.public_origin || origin.port !== String(c.listen_port) ||
      !Array.isArray(parents) || !parents.length || parents.some(p => new URL(p).origin !== p || p === origin.origin) ||
      !["127.0.0.1","localhost","[::1]"].includes(new URL(c.authority_url).hostname))) throw Error("Invalid isolated router configuration")
  const capacityProfiles = ["capacity_five", "capacity_ten", "capacity_twenty"].filter(key => c[key] === true)
  if (capacityProfiles.length > 1 || (capacityProfiles.length && c.environment !== "deploy-m6")) throw Error("Invalid capacity environment")
  if (c.m4?.deepseek_capacity_file !== undefined &&
      (c.capacity_twenty !== true || c.m4.stream_answers !== true || c.m4.local_queue_owners !== undefined))
    throw Error("DeepSeek queuing requires the dedicated twenty-owner station")
  if (c.independent_entry_check && !c.m4?.deepseek_capacity_file)
    throw Error("Independent entry checks require the dedicated DeepSeek station")
  if (c.rf_slots !== undefined && (c.capacity_twenty !== true || !c.m3?.gateway_socket))
    throw Error("RF slots require the dedicated twenty-owner native gateway")
  const preparedStation = c.capacity_ten === true || c.capacity_twenty === true
  let predictionOwners = assistant?.local_queue_owners ?? 0
  if (!edge && c.environment !== "dev-m1") {
    const candidates = JSON.parse(await readFile(new URL("../../backend/app/auth/openscience_candidates.json", import.meta.url), "utf8"))
    if (!Object.hasOwn(candidates, c.environment)) throw Error("Invalid isolated router environment")
    const base = candidates[c.environment]
    const site = capacityProfiles.length ? base[capacityProfiles[0]] : base
    if (capacityProfiles.length) predictionOwners = site.member_count - 1
    if (c.public_origin !== site.agent || parents.length !== 1 || parents[0] !== site.parent ||
        c.authority_url !== "http://127.0.0.1:" + site.authority_port ||
        (c.environment === "dev-m6" && (c.m3 || c.m4 || c.quota_files)) ||
        (c.environment === "deploy-m6" && c.quota_files !== true))
      throw Error("Wrong origins, services or authority for the selected candidate")
  }
  if (!edge && (new URL(c.authority_url).port === "9011" || Number(c.listen_port) === 9011)) throw Error("Reserved production port")
  const authorityKey = edge?.authorityCredential() ?? (await readFile(c.service_token_file, "utf8")).trim()
  if (authorityKey.length < 32 || (edge && !/^[A-Za-z0-9_-]{32,256}$/.test(authorityKey))) throw Error("Missing trusted authority identity")
  const uiRoot = await realpath(c.ui_root)
  if (process.env.NEXPOLY_DEV9001_RUNTIME === "1" && uiRoot !== c.ui_root)
    throw Error("Unexpected 9001 runtime UI path")
  const {boot, index:baseIndex, patchedApp:baseApp, theme} = await loadUi(uiRoot, parents, preparedStation || !!edge,
    !!edge || (c.capacity_twenty === true && c.phased_entry_check === true), edge?.loginTheme)
  const developmentAssets = new Map()
  if (edge?.loginTheme) developmentAssets.set("/openscience-theme-preload.js", theme)
  let index = baseIndex
  if (c.m3?.adapters) {
    for (const file of ["results-controller.mjs","results-view.mjs","results-view.css"]) {
      developmentAssets.set("/assets/m3/"+file, await readFile(resolve(HERE,"../openscience-mcp-dev",file)))
    }
    index = baseIndex.replace("</head>", '<link rel="stylesheet" href="/assets/m3/results-view.css"><script type="module" src="/assets/m3/results-controller.mjs"></script></head>')
  }
  if (assistant) {
    const {knowledgeChunk, privateKnowledgeChunk} = await import("../openscience-m4-dev/workspace-ui.mjs")
    // Enable native streaming answers without mounting a knowledge service.
    developmentAssets.set(knowledgeChunk, await privateKnowledgeChunk(uiRoot, true, true, true))
  } else if (c.m4) {
    const {knowledgeChunk, privateKnowledgeChunk} = await import("../openscience-m4-dev/workspace-ui.mjs")
    developmentAssets.set(knowledgeChunk, await privateKnowledgeChunk(uiRoot, c.m4.stream_answers === true,
      c.m4.deepseek_capacity_file !== undefined))
    developmentAssets.set("/assets/m4/knowledge-ui.mjs", await readFile(resolve(HERE,"../openscience-m4-dev/knowledge-ui.mjs")))
    index = index.replace("</head>", '<script type="module" src="/assets/m4/knowledge-ui.mjs"></script></head>')
  }
  if (c.quota_files === true) {
    const {installQuotaUi} = await import("./quota-ui.mjs")
    await installQuotaUi(developmentAssets, uiRoot)
  }
  // Only the pinned application may run on the shared HTTP origin.
  const patchedApp = httpDev ? await installDev9001HttpUi(uiRoot, developmentAssets, baseApp) : baseApp
  if (httpDev) index = index.replace(/(["'])\/(?!\/)/g, "$1/assistant/")
  const importMap = httpDev && index.match(/<script\s+type=["']importmap["']>([\s\S]*?)<\/script>/i)
  const importPolicy = importMap ? " 'sha256-" + createHash("sha256").update(importMap[1]).digest("base64") + "'" : ""
  const mainGzip = edge ? gzipSync(patchedApp, {level:3}) : null
  const pages = new Map(), profiles = new Map(), startups = new Map()
  const supervisor = new AbortController()
  let draining = false
  const secure = origin.protocol === "https:"
  const cookieName = key => httpDev ? "np_os_dev9001_http_" + key : edge ? "__Host-np_os_dev9001_" + key : (secure ? "__Host-" : "") + "np_os_m2_" + key
  const cookieAttributes = httpDev ? "; Path=/assistant/; HttpOnly; SameSite=Strict" : "; Path=/; HttpOnly; SameSite=Lax" + (secure ? "; Secure" : "")
  function retire(page, reason) {
    pages.delete(page.key)
    for (const cancel of page.active) cancel.abort(reason)
    page.active.clear()
  }
  async function auth(path, data, timing, entry = false) {
    let r
    try {
      const options = {method:"POST", redirect:"error",
        headers:{"Authorization":"Bearer " + authorityKey, "Content-Type":"application/json",
          ...(entry ? {"X-Nexpoly-Entry-Check":"1"} : {}),
          ...(timing ? {"X-Nexpoly-Timing-Id":timing.id} : {})},
        body:JSON.stringify({...data, agent_origin:c.public_origin}), signal:AbortSignal.timeout(2500)}
      r = edge ? await edge.auth(path, options) : await fetch(c.authority_url + "/internal/openscience/" + path, options)
    } catch { throw new Refusal(503, "authority_unavailable") }
    if (timing) {
      const prefix = path === "tickets/redeem" ? "redeem_" : "validate_"
      for (const [name, duration] of Object.entries(readDurations(r.headers.get("server-timing"), true)))
        addDuration(timing, prefix + name, duration)
    }
    if (assistant && path === "sessions/validate" && [401,403].includes(r.status))
      throw Object.assign(new Refusal(401, "session_expired"), {authorityDenied:true})
    if (!r.ok) throw new Refusal(r.status === 401 || r.status === 403 || r.status === 409 || r.status === 410 ? 401 : 503,
      r.status < 500 ? "session_expired" : "authority_unavailable")
    return r.json()
  }
  function gate(page, fresh = true) {
    if (!page || pages.get(page.key) !== page || profiles.get(page.profile)?.login !== page.login ||
        (edge && !edge.current(page.route)) || Date.now() >= page.expiry || (fresh && Date.now() >= page.until)) {
      if (page) retire(page)
      throw new Refusal(401, "session_expired")
    }
  }
  async function edgeToken(page) {
    try {
      return await edge.credential(page.route)
    } catch {
      retire(page)
      throw new Refusal(401, "session_expired")
    }
  }
  async function checkGrant(page, timing, entry = false) {
    const sequence = page.checkSequence = (page.checkSequence ?? 0) + 1
    try {
      const r = await timeOperation(timing, "validate_call",
        () => auth("sessions/validate", {agent_session:page.grant}, timing, entry))
      if (edge && page.active.size) await edgeToken(page)
      // Retired pages cannot be revived by a concurrent successful response.
      gate(page, false)
      if (r.user_id !== page.user || r.workspace_user_id !== page.owner || r.session_id !== page.login || r.environment !== c.environment)
        throw new Refusal(401, "session_expired")
      const until = expires(r)
      if (until <= Date.now()) throw new Refusal(401, "session_expired")
      if (sequence > (page.acceptedCheck ?? 0)) {
        page.acceptedCheck = sequence
        page.checked = Date.now()
        page.until = until
      }
      gate(page)
    } catch (e) {
      if (e.status === 401) retire(page, assistant && e.authorityDenied ? e : undefined)
      throw e
    }
  }
  async function validate(page, timing, forceEntryCheck = false) {
    gate(page, false)
    // A login-prepared page must obtain a new authorization for this entry.
    // A heartbeat or validation started before the click cannot acknowledge it.
    if (forceEntryCheck && c.independent_entry_check)
      return timeOperation(timing, "validate_wait", () => checkGrant(page, timing, true))
    while (forceEntryCheck && page.check) await page.check
    if (!forceEntryCheck && Date.now() - page.checked < 2000 && Date.now() < page.until) {
      addDuration(timing, "validate_cached", 0)
      return
    }
    if (page.check) addDuration(timing, "validate_join", 0)
    if (!page.check) {
      page.check = checkGrant(page, timing).finally(() => { page.check = null })
    }
    return timeOperation(timing, "validate_wait", () => page.check)
  }
  function workspace(owner, exchangeTiming) {
    if (!startups.has(owner)) {
      const started = exchangeTiming && performance.now()
      startups.set(owner, ensureWorkspace(c.supervisor_socket, {operation:preparedStation ? "attach" : "ensure",environment:c.environment,user_id:owner},
        startupSeconds * 1000, preparedStation || !!edge, supervisor.signal)
        .then(async r => {
          if (exchangeTiming) {
            exchangeTiming.durations.ensure_rpc = performance.now() - started
            exchangeTiming.ensure = r.ensure_ms
            return timeOperation(exchangeTiming, "bind", () => edge.bind(owner, r))
          }
          if (edge) return edge.bind(owner, r)
          if (r.environment !== c.environment || r.user_id !== owner || r.state !== "running" || !/^[0-9a-f]{32}$/.test(r.workspace))
            throw new Refusal(503,"workspace_unavailable")
          const runtime = resolve(dirname(c.supervisor_socket), r.workspace)
          const socket = resolve(runtime, "transport/api")
          if (!(await stat(socket)).isSocket()) throw new Refusal(503,"workspace_transport_unavailable")
          const quotaVolume = ["nfs-ext4-user-quota","direct-ext4-user-quota"].includes(r.storage_backend)
          return {socket, tokenFile:resolve(runtime,"secret/token"), quotaVolume}
        }).finally(() => startups.delete(owner)))
    }
    return startups.get(owner)
  }
  function browserSession(req) {
    if (!httpDev) return undefined
    const values = (req.headers.cookie || "").split(/;\s*/).filter(v => v.startsWith("nexpoly_dev_9001_http="))
    const token = values[0]?.split("=")[1]
    if (values.length !== 1 || !/^[A-Za-z0-9_-]{43}$/.test(token ?? "") ||
        values[0] !== "nexpoly_dev_9001_http=" + token) throw new Refusal(401, "session_expired")
    return createHmac("sha256", token).update("nexpoly/dev9001/http/session/v1").digest("hex")
  }
  function validCookie(req, page) {
    const name = cookieName(page.key)
    if (httpDev && ((req.headers.cookie || "").split(/;\s*/).filter(s => s.startsWith(name+"=")).length !== 1 ||
        browserSession(req) !== page.sessionHash)) return false
    return cookies(req).get(name) === page.cookie
  }
  function scope(req, url) {
    const header = req.headers["x-nexpoly-page"], query = url.searchParams.get("np_page")
    if (header && query && header !== query) throw new Refusal(401,"page_mismatch")
    const key = header || query
    const page = opaque(key) && pages.get(key)
    if (!page || page.clientClosed || !validCookie(req, page)) throw new Refusal(401, "session_expired")
    gate(page, false)
    return page
  }
  async function leave(req, res) {
    const parent = req.headers.origin
    if (!parents.includes(parent) || (req.headers["content-type"] || "").split(";")[0] !== "application/x-www-form-urlencoded")
      throw new Refusal(403, "origin_denied")
    const form = new URLSearchParams((await body(req, 512)).toString())
    const key = form.get("page_context")
    const page = opaque(key) && pages.get(key)
    if (!page || !page.profile.startsWith(parent + "/") || !validCookie(req, page))
      throw new Refusal(401, "session_expired")
    // Retire browser access separately from work already accepted for this login.
    page.clientClosed = true
    for (const controller of page.active) controller.abort()
    res.writeHead(204, {"Cache-Control":"no-store", "Set-Cookie":cookieName(key) + "=; Max-Age=0" + cookieAttributes})
    res.end()
  }
  async function exchange(req, res) {
    // No timing flag from the browser can enable the offline measurements.
    // In particular do not send a timing ID or inject an authorization hint.
    const observed = assistant?.mixed_gate && rehearsalObserver && process.env.DEV9001_CHAIN_PROFILE === "nine"
      ? {start:performance.now(), durations:{interim_recheck:0}} : null
    const parent = req.headers.origin
    if (!parents.includes(parent) || (req.headers["content-type"] || "").split(";")[0] !== "application/x-www-form-urlencoded")
      throw new Refusal(403, "origin_denied")
    const form = new URLSearchParams((await body(req, 4096)).toString())
    const handoff = form.get("handoff_id")
    const profileId = form.get("browser_id")
    if (!opaque(handoff) || !opaque(profileId) || !opaque(form.get("ticket"))) throw new Refusal(400, "invalid_handoff")
    try {
      const timing = res.workspaceTiming
      const clock = observed ?? timing
      const sessionHash = browserSession(req)
      const r = await timeOperation(clock, "redeem", () => auth("tickets/redeem",
        {ticket:form.get("ticket"), handoff_id:handoff, parent_origin:parent, ...(httpDev && {http_session_hash:sessionHash})}, timing))
      if (r.handoff_id !== handoff || r.environment !== c.environment || !r.workspace_user_id || !r.session_id ||
          !r.agent_session || !Number.isFinite(r.issued_at) || !Number.isFinite(r.login_issued_at)) throw new Refusal(403, "invalid_handoff")
      if (edge && (r.user_id !== r.workspace_user_id || !edge.registered(r.user_id) ||
          !(expires(r) > Date.now()))) throw new Refusal(403, "invalid_handoff")
      const profile = parent + "/" + profileId
      const prior = profiles.get(profile)
      // Ticket issuance can race logout/re-login. A delayed ticket from an
      // older login cannot supersede the newer device login, even if issued last.
      if (prior && prior.login !== r.session_id && prior.loginIssued >= r.login_issued_at)
        throw new Refusal(401, "stale_handoff")
      if (!prior || prior.login !== r.session_id || r.issued_at >= prior.issued) {
        profiles.set(profile, {login:r.session_id, loginIssued:r.login_issued_at, issued:r.issued_at})
        if (prior && prior.login !== r.session_id)
          for (const page of pages.values()) if (page.profile === profile && page.login !== r.session_id) retire(page)
      }
      const recheck = async route => {
        const current = await timeOperation(clock, observed && !route ? "interim_recheck" : "final_recheck",
          () => auth("sessions/validate", {agent_session:r.agent_session}, timing))
        if (current.session_id !== r.session_id || current.user_id !== r.user_id || current.workspace_user_id !== r.workspace_user_id ||
            current.environment !== c.environment || profiles.get(profile)?.login !== r.session_id || !(expires(current) > Date.now()))
          throw new Refusal(401,"stale_handoff")
        return current
      }
      // No page or cookie exists while waiting. A shared ensure can finish even
      // when one login expires. Recheck each waiting login on its own deadline.
      const startup = timeOperation(clock, "attach", () => workspace(r.workspace_user_id, observed)).catch(error => {
        if (error instanceof Refusal && error.message === "workspace_disk_low_watermark") {
          if (c.quota_files === true) return {cleanupOnly:true}
          throw new Refusal(503,"workspace_capacity")
        }
        throw error
      })
      let grant = r, route
      while (!route) {
        let timer
        try {
          const interval = Math.max(100, Math.min(20000, expires(grant) - Date.now()))
          route = await Promise.race([startup, new Promise(done => {timer = setTimeout(done, interval)})])
        } finally { clearTimeout(timer) }
        grant = await recheck(route)
      }
      const current = grant
      if (edge && !route.cleanupOnly) {
        if (observed) await timeOperation(observed, "transport_check", () => edge.credential(route))
        else await edge.credential(route)
        if (!edge.current(route) || profiles.get(profile)?.login !== r.session_id || !(expires(current) > Date.now()))
          throw new Refusal(401,"stale_handoff")
      }
      const key = id(), cookie = id()
      pages.set(key, {key,cookie,sessionHash,grant:r.agent_session,login:r.session_id,user:r.user_id,owner:r.workspace_user_id,profile,
        checked:Date.now(),until:expires(current),expiry:Number(current.expires_at)*1000,route,active:new Set()})
      const prefix = cookieName("")
      const expired = [...cookies(req).keys()].filter(name => {
        const key = name.slice(prefix.length)
        return name.startsWith(prefix) && opaque(key) && (!pages.has(key) || pages.get(key).clientClosed)
      })
      res.setHeader("Set-Cookie", [...expired.map(name => name + "=; Max-Age=0" + cookieAttributes),
        cookieName(key) + "=" + cookie + "; Max-Age=" + Math.max(1, Math.floor(current.expires_at-Date.now()/1000)) + cookieAttributes])
      // A login joining another handoff's in-flight startup has no separate
      // RPC to attribute. Do not publish an incomplete breakdown.
      if (observed && !route.cleanupOnly) {
        const header = edge.exchangeHeader(observed)
        if (header) res.setHeader("Server-Timing",header)
      }
      shell(res,parent,{type:route.cleanupOnly ? "nexpoly:openscience:cleanup" : "nexpoly:openscience:ready",
        handoff_id:handoff,page_context:key},!httpDev)
    } catch (e) { shell(res,parent,{type:"nexpoly:openscience:error",handoff_id:handoff,reason:e instanceof Refusal ? e.message : "workspace_unavailable"}) }
  }
  let tools, formAdapter, m4
  const validateTool = assistant ? async page => {
    await validate(page, undefined, true)
    if (page.clientClosed || page.route.cleanupOnly) throw new Refusal(401, "session_expired")
    await edgeToken(page)
    gate(page)
  } : validate
  if (c.m4 || assistant) {
    const { services } = await import("../openscience-m4-dev/services.mjs")
    m4 = await services(assistant || c.m4, validateTool, {rehearsalObserver})
  }
  if (c.m3 || m4) {
    const { toolRouter } = await import("../openscience-m3-dev/tool-router.mjs")
    tools = await toolRouter(assistant || c.m3 || c.m4, auth, validateTool, m4,
      {predictionOwners, predictionSlots:assistant && predictionOwners === 20 ? 8 : c.rf_slots})
    if (c.m3?.adapters) ({formAdapter} = await import("../openscience-m3-dev/adapter-router.mjs"))
  }
  async function forward(req, res, url, path, page) {
    const toolRequest = tools && req.method === "POST"
    const permissionReply = !assistant && toolRequest && /^\/permission\/per_[a-zA-Z0-9_-]+\/reply$/.test(path)
    const form = toolRequest && formAdapter?.(path)
    const quotaDelete = c.quota_files === true && req.method === "DELETE" && path === "/file/content"
    if (!form && !permissionReply && !quotaDelete && !allows(req.method, path)) throw new Refusal(403, "route_disabled")
    const writing = !["GET","HEAD"].includes(req.method)
    // Folder validation only lists an existing directory, and abort cancels
    // in-flight work. Keep deletion available so users can release storage.
    const needsSpace = writing && req.method !== "DELETE" &&
      !(req.method === "POST" && (path === "/api/resolve-folder/validate" || /^\/session\/ses_[A-Za-z0-9_-]+\/abort$/.test(path)))
    if (writing && (req.headers.origin !== c.public_origin || req.headers["x-nexpoly-page"] !== page.key))
      throw new Refusal(403, "write_origin_denied")
    const payload = writing ? await body(req, 8 * 1024 * 1024) : null
    await validate(page, res.workspaceTiming)
    if (page.clientClosed) throw new Refusal(401, "session_expired")
    const headers = {host:"127.0.0.1:4096", connection:"close", "accept-encoding":"identity"}
    for (const k of ["accept","content-type","x-openscience-directory"]) if (typeof req.headers[k] === "string") headers[k] = req.headers[k]
    if (res.workspaceTiming?.action) headers["x-nexpoly-native-action-id"] = res.workspaceTiming.id
    if (payload) headers["content-length"] = String(payload.length)
    url.searchParams.delete("np_page")
    const controller = new AbortController()
    page.active.add(controller)
    const close = () => controller.abort()
    res.once("close",close)
    async function connect(allowRecovery) {
      let submitted = false
      try {
        const checkStarted = res.workspaceTiming ? performance.now() : 0
        const token = edge ? await edgeToken(page) : (await readFile(page.route.tokenFile,"utf8")).trim()
        if (!edge && !/^[a-f0-9]{64}$/.test(token)) throw new Refusal(503,"workspace_unavailable")
        if (!edge && !(await stat(page.route.socket)).isSocket()) throw new Refusal(503,"workspace_restarting")
        if (res.workspaceTiming) addDuration(res.workspaceTiming, "transport_check", performance.now() - checkStarted)
        gate(page)
        controller.signal.throwIfAborted()
        if (needsSpace && (page.route.quotaVolume || c.quota_files === true)) {
          try {
            const permit = await timeOperation(res.workspaceTiming?.action ? res.workspaceTiming : null, "write_admission", () =>
              rpc(c.supervisor_socket, {operation:"check-write", environment:c.environment, user_id:page.owner},
                undefined, supervisor.signal))
            if (permit?.write_allowed !== true) throw Error("Missing disk admission")
          } catch (error) {
            if (error instanceof Refusal && error.status === 507) throw error
            throw new Refusal(503, "workspace_disk_monitor_unavailable")
          }
          // Validation and transport recovery can outlive a page grant.
          await validate(page, res.workspaceTiming)
          if (edge) await edgeToken(page)
          gate(page)
          controller.signal.throwIfAborted()
        }
        if (form) Object.assign(headers, await tools.form(page, form, payload, token))
        if (permissionReply) await tools.confirm(page, path, url.search, payload)
        const prompt = toolRequest && /^\/session\/(ses_[a-zA-Z0-9_-]+)\/(?:message|prompt_async)$/.exec(path)
        if (prompt) headers["x-nexpoly-tool-turn"] = tools.begin(page, prompt[1], token, res)
        if (toolRequest && predictionOwners) {
          const abort = /^\/session\/(ses_[a-zA-Z0-9_-]+)\/abort$/.exec(path)
          if (abort) {
            // Revoke queued work immediately. Let the actual Abort request reach
            // the workspace before a refused queue entry can look like an API failure.
            const delivered = tools.cancelPredictions(page, abort[1], !!assistant)
            if (delivered) {
              res.once("finish", delivered)
              res.once("close", delivered)
            }
          }
        }
        const up = http.request({socketPath:page.route.socket,path:path+url.search,method:req.method,
          headers:{...headers,authorization:"Bearer " + token},agent:false,signal:controller.signal})
        up.on("error", () => {})  // The response iterator handles errors after headers arrive.
        const ready = once(up,"response")
        submitted = true
        up.end(payload)
        const [incoming] = await timeOperation(res.workspaceTiming, "upstream_headers", () => ready)
        if (incoming.statusCode !== 401) return incoming
        incoming.destroy()
        throw new Refusal(503,"workspace_restarting")  // The token may have rotated with the instance.
      } catch (error) {
        const restarting = error.message === "workspace_restarting" || ["ENOENT","ECONNREFUSED","ECONNRESET","EPIPE"].includes(error.code)
        if (!restarting) throw error
        // Never re-attach a prior dev-9001 page to a replacement instance.
        if (edge) {
          retire(page)
          if (writing && submitted) throw new Refusal(503,"workspace_write_unconfirmed")
          throw new Refusal(401, "session_expired")
        }
        if (!allowRecovery) throw new Refusal(503,"workspace_unavailable")
        gate(page)
        controller.signal.throwIfAborted()
        page.route = await workspace(page.owner)
        await validate(page, res.workspaceTiming)
        // A write may already have committed before the old transport closed.
        if (writing && submitted) throw new Refusal(503,"workspace_write_unconfirmed")
        return connect(false)
      }
    }
    try {
      const incoming = await connect(true)
      gate(page)
      if (incoming.statusCode >= 300 && incoming.statusCode < 400) {incoming.destroy(); throw new Refusal(502,"upstream_redirect_denied")}
      const out = {"Cache-Control":"no-store", "X-Accel-Buffering":"no", "Content-Type":incoming.headers["content-type"] || "application/octet-stream"}
      sendTimings(res)
      res.writeHead(incoming.statusCode, out)
      res.flushHeaders()
      for await (const chunk of incoming) {
        gate(page)
        if (!res.write(chunk)) await once(res, "drain", {signal:controller.signal})
      }
      res.end()
    } finally {
      controller.abort()
      page.active.delete(controller)
      res.removeListener("close",close)
    }
  }
  const heartbeat = setInterval(() => {
    for (const page of pages.values()) {
      if (page.expiry <= Date.now() || (page.until <= Date.now() && page.active.size)) retire(page)
      else if (page.active.size && Date.now() - page.checked >= 3000) validate(page).catch(() => {})
    }
    for (const [key, value] of profiles) if (Date.now() - value.issued * 1000 > 86400000 && ![...pages.values()].some(p => p.profile === key)) profiles.delete(key)
  }, 500).unref()
  async function handle(req, res) {
    if (draining) {
      res.setHeader("Connection","close")
      return reply(res,503,{error:"workspace_unavailable"})
    }
    if ((edge && !edge.accepts(req)) || req.headers.host !== origin.host || !req.url?.startsWith("/") || req.url.startsWith("//"))
      throw new Refusal(403,"origin_denied")
    if (httpDev) {
      if (!req.url.startsWith("/assistant/") || (req.headers.origin && req.headers.origin !== c.public_origin) ||
          /(?:\\|%2f|%5c|%2e|\/\.{1,2}(?:\/|$)|\/\/)/i.test(req.url.split("?")[0]))
        throw new Refusal(403, "origin_denied")
      // Cookies are not port scoped. Drop all unrelated cookies here, before
      // the HTTP request reaches the shared handler or any assistant code.
      req.headers.cookie = (req.headers.cookie || "").split(/;\s*/)
        .filter(value => value.startsWith("nexpoly_dev_9001_http=") || value.startsWith(cookieName("")))
        .join("; ")
      req.url = req.url.slice("/assistant".length)
    }
    const url = new URL(req.url, origin), path = url.pathname
    const action = c.capacity_twenty === true && c.chat_action_timing === true &&
      req.headers["x-nexpoly-action-timing"] === "1" && (
        (req.method === "POST" && path === "/openscience-api/session") ||
        (["GET","POST"].includes(req.method) && /^\/openscience-api\/session\/ses_[a-zA-Z0-9_-]+\/message$/.test(path))
      )
    if (preparedStation && (action || path === "/_nexpoly/auth/exchange" || path === "/_nexpoly/status" || path === "/openscience-api/session"))
      res.workspaceTiming = {id: randomBytes(8).toString("hex"), start: performance.now(), durations: {}, action}
    res.setHeader("Referrer-Policy","no-referrer")
    res.setHeader("X-Content-Type-Options","nosniff")
    res.setHeader("Content-Security-Policy","frame-ancestors " + parents.join(" ") + "; connect-src 'self'; object-src 'none'; base-uri 'self'")
    if (httpDev) {
      // API responses, including user-controlled file types, are never
      // executable documents. Only audited static paths can provide scripts.
      const api = /^\/(openscience-api|api|knowledge-api)\//.test(path)
      const base = c.public_origin + "/assistant/"
      if (api) {
        res.setHeader("Content-Security-Policy", "sandbox; default-src 'none'; frame-ancestors 'none'")
        res.setHeader("Content-Disposition", "attachment")
      } else {
        const scripts = ["assets/", "_nexpoly/browser.js", "_nexpoly/cleanup.js", "openscience-theme-preload.js"]
          .map(p => base + p).join(" ")
        res.setHeader("Content-Security-Policy", "default-src 'none'; frame-ancestors 'self'; base-uri 'none'; " +
          "form-action 'none'; connect-src " + base + "; img-src " + base + " data: blob:; media-src " + base +
          " blob:; font-src " + base + " data:; style-src 'self' 'unsafe-inline'; worker-src blob: " + base + "assets/; script-src 'wasm-unsafe-eval' " + scripts + importPolicy)
      }
    }
    if (path === "/_nexpoly/expired" && req.method === "GET") return reply(res,401,"<!doctype html><html lang=zh><meta charset=utf-8><title>会话已失效</title><p>工作区会话已失效，请从平台重新进入。</p></html>",MIME[".html"])
    if (path === "/_nexpoly/auth/exchange" && req.method === "POST") return exchange(req,res)
    if (path === "/_nexpoly/auth/leave" && req.method === "POST") return leave(req,res)
    if (path === "/_nexpoly/browser.js" && req.method === "GET") return reply(res,200,boot,MIME[".js"])
    if (path === "/_nexpoly/status" && req.method === "GET") {
      const page = scope(req,url)
      await validate(page, res.workspaceTiming, (preparedStation || !!edge) && req.headers["x-nexpoly-entry-check"] === "1")
      if (edge && !page.route.cleanupOnly) await edgeToken(page)
      gate(page)
      if (page.clientClosed) throw new Refusal(401,"session_expired")
      return reply(res,200,{authorized:true,valid_until_ms:page.until})
    }
    if (c.quota_files === true && path === "/_nexpoly/cleanup.js" && req.method === "GET")
      return reply(res,200,await readFile(resolve(HERE,"cold-cleanup.js")),MIME[".js"])
    if (c.quota_files === true && path === "/_nexpoly/cleanup" && req.method === "GET") {
      const page = scope(req,url)
      await validate(page)
      if (!page.route.cleanupOnly) throw new Refusal(403,"route_disabled")
      if (!httpDev) res.setHeader("Content-Security-Policy","default-src 'none'; frame-ancestors " + parents.join(" ") +
        "; script-src 'self'; connect-src 'self'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'")
      const cleanup = await readFile(resolve(HERE,"cold-cleanup.html"), "utf8")
      return reply(res,200,httpDev ? cleanup.replaceAll("/_nexpoly/","/assistant/_nexpoly/") : cleanup,MIME[".html"])
    }
    if (path.startsWith("/openscience-api/") || path.startsWith("/api/") || path.startsWith("/knowledge-api/")) {
      const page = scope(req,url)
      if (page.route.cleanupOnly) {
        const action = /^\/api\/workspace-cleanup\/(list|read|delete)$/.exec(path)?.[1]
        if (!action || req.method !== "POST") throw new Refusal(403,"route_disabled")
        if (req.headers.origin !== c.public_origin || req.headers["x-nexpoly-page"] !== page.key)
          throw new Refusal(403,"write_origin_denied")
        let data
        // The path and cursor are bounded again by the manager after JSON decoding.
        // Leave room for a full-length path containing JSON-escaped filename bytes.
        const payload = await body(req, 6144)
        try { data = JSON.parse(payload) } catch { throw new Refusal(400,"cleanup_invalid") }
        await validate(page)
        gate(page)
        if (page.clientClosed) throw new Refusal(401,"session_expired")
        const result = await rpc(c.supervisor_socket, {operation:"cleanup",environment:c.environment,
          user_id:page.owner,action,data,until_ms:Math.floor(page.until)}, undefined, supervisor.signal)
        await validate(page)
        gate(page)
        if (page.clientClosed) throw new Refusal(401,"session_expired")
        return reply(res,200,result)
      }
      if (m4 && (path.startsWith("/knowledge-api/") || path === "/openscience-api/m4/model/usage"))
        return m4.browser(req, res, url, page, body, c.public_origin)
      if (path.startsWith("/knowledge-api/")) throw new Refusal(403,"knowledge_disabled")
      const upstream = path.startsWith("/openscience-api/") ? path.slice("/openscience-api".length) : path
      return forward(req,res,url,upstream,page)
    }
    const fixed = req.method === "GET" && staticPath(path)
    if (!fixed) throw new Refusal(404,"not_found")
    if (fixed === "/index.html") return reply(res,200,index,MIME[".html"])
    if (developmentAssets.has(fixed)) return reply(res,200,developmentAssets.get(fixed),MIME[extname(fixed)])
    if (fixed === mainJs) {
      if (mainGzip) {
        res.setHeader("Vary","Accept-Encoding")
        if (req.headers["accept-encoding"]?.split(",").some(value => value.trim().toLowerCase() === "gzip")) {
          res.setHeader("Content-Encoding","gzip")
          res.setHeader("Content-Length",mainGzip.length)
          return reply(res,200,mainGzip,MIME[".js"])
        }
      }
      return reply(res,200,patchedApp,MIME[".js"])
    }
    const file = await realpath(resolve(uiRoot, "." + fixed)).catch(() => null)
    if (!file || !file.startsWith(uiRoot + sep) || !MIME[extname(file)] || !(await stat(file)).isFile()) throw new Refusal(404,"not_found")
    res.writeHead(200,{"Content-Type":MIME[extname(file)],"Cache-Control":"public, max-age=300"})
    const stream = createReadStream(file)
    res.once("close",()=>stream.destroy())
    stream.on("error",()=>res.destroy())
    stream.pipe(res)
  }
  const handler = (req,res) => handle(req,res).catch(e => {
    if (res.headersSent) return res.destroy()
    if (e.code === "DRAFT_NOT_IN_SESSION" || e.code === "INVALID_ACTION") return reply(res,e.status,{ok:false,error:{code:e.code}})
    reply(res,e.status || 502,{error:e instanceof Refusal ? e.message : "workspace_unavailable"})
  })
  const srv = secure && !edge ? https.createServer({key:await readFile(c.tls_key_file),cert:await readFile(c.tls_cert_file)},handler) : http.createServer(handler)
  let deadline
  srv.shutdown = () => {
    if (draining) return
    draining = true
    // Stop all listeners together. Bound the wait for streams and partial
    // requests before cancelling remaining work in the close handler.
    srv.close()
    tools?.drain()
    deadline = setTimeout(() => srv.closeAllConnections(), 2000).unref()
  }
  srv.on("close",() => {
    clearTimeout(deadline)
    clearInterval(heartbeat)
    supervisor.abort()
    tools?.close()
    for (const p of pages.values()) retire(p)
  })
  try {
    if (edge) srv.listen(edge.listener)
    else srv.listen(c.listen_port,"127.0.0.1")
    await once(srv,"listening")
  } catch (error) {
    clearInterval(heartbeat)
    tools?.close()
    throw error
  }
  if (edge) {
    try { await chmod(edge.listener, 0o660) }
    catch (error) { srv.close(); throw error }
  }
  return srv
}
if (process.argv[1] && import.meta.url === pathToFileURL(resolve(process.argv[1])).href) {
  if (process.argv[2] !== "--config" || !process.argv[3]) throw new Error("Usage: node m2-router.mjs --config <router.json>")
  // PID 1 must handle signals itself, including a stop during startup.
  let router, stopping = false
  const stop = () => {
    stopping = true
    router?.shutdown()
  }
  process.on("SIGTERM", stop)
  process.on("SIGINT", stop)
  const config = JSON.parse(await readFile(process.argv[3], "utf8"))
  router = await startRouter(config)
  if (stopping) router.shutdown()
  else console.log("Independent M2 router ready on " + config.public_origin)
}
