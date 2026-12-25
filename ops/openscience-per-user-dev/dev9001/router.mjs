/** Transport for the explicitly enabled dev-9001 router behind edge.py. */
import http from "node:http"
import {createHash} from "node:crypto"
import {isIP} from "node:net"
import {once} from "node:events"
import {constants} from "node:fs"
import {lstat, open, realpath, readFile as readSystemFile} from "node:fs/promises"
import {basename, resolve} from "node:path"

const hex32 = id => typeof id === "string" && /^[0-9a-f]{32}$/.test(id)
const uuid = id => typeof id === "string" && /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/.test(id) &&
  !/^00000000-0000-0000-0000-00000000000[01]$/.test(id)
const exactKeys = (obj, keys) => obj && typeof obj === "object" && !Array.isArray(obj) &&
  Object.keys(obj).length === keys.length && keys.every(k => Object.hasOwn(obj, k))

async function readFile(path, isRegistry, bytes = false) {
  if (typeof path !== "string" || resolve(path) !== path || await realpath(path) !== path)
    throw Error("Invalid 9001 file path")
  const file = await open(path, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK)
  try {
    const info = await file.stat()
    if (!info.isFile() || info.size > (isRegistry ? 65536 : 128) ||
        (isRegistry && (info.uid !== process.getuid() || info.nlink !== 1 || (info.mode & 0o7777) !== 0o600)))
      throw Error("Invalid 9001 file permissions or size")
    return await file.readFile(bytes ? undefined : "utf8")
  } finally {
    await file.close()
  }
}

async function registry(path, runtime) {
  // Mirror dev9001_registry.py, including safe conversion of MiB to bytes.
  const bytes = await readFile(path, true, true)
  if (runtime && createHash("sha256").update(bytes).digest("hex") !== process.env.NEXPOLY_DEV9001_REGISTRY_SHA256)
    throw Error("Unexpected 9001 registry digest")
  const raw = bytes.toString("utf8")
  const data = JSON.parse(raw)
  const keys = ["environment","deployment","backing_uuid","low_mib","recover_mib","max_active","owners"]
  const fields = ["environment","user_id","workspace","uid","gid","filesystem_uuid"]
  const roles = [..."abcdefghijklmnopqrstu"].slice(0, data?.max_active === 2 ? 2 : 21)
  // No valid key or string value contains a colon. Extra members (including
  // duplicate JSON keys silently collapsed by JSON.parse) must fail closed.
  if (!exactKeys(data, keys) || data.environment !== "dev-9001" || !hex32(data.deployment) ||
      !uuid(data.backing_uuid) || !Number.isSafeInteger(data.low_mib) || data.low_mib < 1 ||
      !Number.isSafeInteger(data.recover_mib) || data.recover_mib <= data.low_mib ||
      data.recover_mib > Number.MAX_SAFE_INTEGER / 2**20 ||
      ![2,20].includes(data.max_active) || !exactKeys(data.owners, roles) ||
      /:\s*\d+[.eE]/.test(raw) || raw.split(":").length - 1 !== keys.length + roles.length * (1 + fields.length))
    throw Error("Invalid 9001 registry")
  const users = new Set(), volumes = new Set([data.backing_uuid]), uids = new Set(), workspaces = new Set()
  for (const row of Object.values(data.owners)) {
    if (!exactKeys(row, fields) || row.environment !== data.environment || !uuid(row.user_id) ||
        !hex32(row.workspace) || !uuid(row.filesystem_uuid) || !Number.isInteger(row.uid) ||
        row.uid < 210000 || row.uid >= 100210000 || row.gid !== row.uid ||
        users.has(row.user_id) || volumes.has(row.filesystem_uuid) || uids.has(row.uid) || workspaces.has(row.workspace))
      throw Error("Invalid 9001 registry owner")
    users.add(row.user_id)
    volumes.add(row.filesystem_uuid)
    uids.add(row.uid)
    workspaces.add(row.workspace)
  }
  // Validate every disk above, including the capacity control. Only the
  // active role set may enter a workspace, obtain cleanup access or use tools.
  return {deployment:data.deployment, activeOwners:roles.slice(0, data.max_active).map(k => data.owners[k])}
}

async function credential(route) {
  // The two filesystem walks are independent. Still open the token afresh
  // with NOFOLLOW and check the live socket after reading the credential.
  const [raw, socket] = await Promise.all([readFile(route.tokenFile, false), realpath(route.socket)])
  const token = raw.trim()
  if (!/^[a-f0-9]{64}$/.test(token) || createHash("sha256").update(token).digest("hex") !== route.digest ||
      socket !== route.socket || !(await lstat(route.socket)).isSocket())
    throw Error("Stale 9001 workspace")
  return token
}

const stages = ["redeem", "attach", "interim_recheck", "final_recheck", "transport_check", "ensure_rpc", "bind"]
const ensureStages = ["total", "lock", "inspect", "layout", "disk", "mount", "quota", "ready", "reload",
  "readback", "grant", "other"]

// Only an observed, offline joint run uses this header. Never reflect a
// supervisor key, route, credential, owner or user-supplied timing ID.
export function exchangeHeader(timing) {
  const {ensure, durations} = timing
  const valid = x => Number.isFinite(x) && x >= 0 && x <= 1200000
  if (!exactKeys(ensure, ensureStages) || !ensureStages.every(k => valid(ensure[k])) ||
      !stages.every(k => valid(durations[k]))) return
  const parts = {
    router_total:performance.now()-timing.start,
    ...Object.fromEntries(stages.map(k => [k,durations[k]])),
    instance:ensure.inspect + ensure.layout + ensure.ready + ensure.readback,
    storage:ensure.disk + ensure.mount + ensure.quota,
    ...Object.fromEntries(ensureStages.map(k => ["ensure_" + k,ensure[k]])),
  }
  return Object.entries(parts).map(([key, ms]) => key + ";dur=" + ms.toFixed(3)).join(", ")
}

// Mirror app.auth.dev9001_origins. URL normalization alone accepts aliases.
function domain(origin) {
  if (typeof origin !== "string" || origin.length > 256) return
  const host = origin.slice(8, -5)
  const labels = host.split(".")
  if (origin === "https://" + host + ":9001" && labels.length >= 3 &&
      labels.every(label => /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/.test(label)) &&
      !/^\d+$/.test(labels.at(-1))) return labels.slice(1).join(".")
}

function edgeRequest(req, host, httpDev) {
  const h = req.headersDistinct
  const exact = (name, value) => h[name]?.length === 1 && h[name][0] === value
  const ip = h["x-real-ip"]?.[0]
  return exact("host", host) && exact("x-forwarded-host", host) &&
    exact("x-forwarded-proto", httpDev ? "http" : "https") && exact("x-forwarded-port", "9001") &&
    isIP(ip) && exact("x-real-ip", ip) && exact("x-forwarded-for", ip) &&
    !h.forwarded && !h["x-forwarded-prefix"] && !h["x-original-url"] && !h["x-rewrite-url"] &&
    !h["x-openscience-delegation"] && (!h.origin || h.origin.length === 1)
}

async function authority(socketPath, path, options, assistant) {
  if ((!["tickets/redeem", "sessions/validate"].includes(path) && !(assistant && path === "delegations")) ||
      !(await lstat(socketPath)).isSocket())
    throw Error("Invalid 9001 authority")
  const request = http.request({
    socketPath, path:"/internal/openscience/" + path, method:"POST", agent:false,
    signal:options.signal, headers:options.headers,
  })
  request.on("error", () => {}) // once() and the response iterator observe failures, including late aborts.
  const ready = once(request, "response")
  request.end(options.body)
  const [response] = await ready
  if (response.statusCode !== 200) {
    response.destroy()
    return {ok:false, status:response.statusCode}
  }
  const chunks = []
  let bytes = 0
  for await (const chunk of response) {
    bytes += chunk.length
    if (bytes > 16384) throw Error("Invalid 9001 authority response")
    chunks.push(chunk)
  }
  // Authority responses have already been bounded and fully read. For
  // mixed launches avoid allocating and draining another readable stream
  // for each small JSON grant, retaining the independent socket per call.
  const payload = Buffer.concat(chunks, bytes)
  if (assistant?.mixed_gate) return {ok:true, status:200, json:() => JSON.parse(payload.toString("utf8"))}
  return new Response(payload)
}

// The registry determines every routable owner and peer. No arbitrary
// adapter, TCP URL or key path, including in the real development namespace.
async function privateCredential(path, runtime) {
  const raw = await readFile(path, true)
  const secret = runtime ? raw.replace(/\n$/, "") : raw.trim()
  if (!/^[a-zA-Z0-9_-]{32,256}$/.test(secret)) throw Error("Invalid assistant credential")
  return secret
}

async function assistantProfile(dir, rows, authoritySocket, serviceKey, runtime) {
  const interfaces = (await readSystemFile("/proc/net/dev", "utf8")).trim().split("\n").slice(2)
  if (interfaces.length !== 1 || interfaces[0].split(":")[0].trim() !== "lo")
    throw Error("Assistant requires an offline network namespace")
  const base = resolve(dir, "assistant"), gateway = resolve(base, "gateway/gateway.sock")
  const peers = resolve(base, "peers")
  for (const root of [base, peers]) {
    const info = await lstat(root)
    if (!info.isDirectory() || info.uid !== process.getuid() || (info.mode & 0o7777) !== 0o700 ||
        await realpath(root) !== root) throw Error("Expected private assistant directories")
  }
  for (const path of [gateway, authoritySocket]) {
    if (await realpath(path) !== path || !(await lstat(path)).isSocket())
      throw Error("Expected local assistant sockets")
  }
  const credentials = await Promise.all(["model.key","ingress.key"].map(name =>
    privateCredential(resolve(base, name), runtime)))
  if (new Set([...credentials, serviceKey]).size !== 3)
    throw Error("Expected independent assistant credentials")
  const peer_sockets = {}
  for (const row of rows) {
    const peer = resolve(peers, row.workspace), socket = resolve(peer, "tools.sock")
    const info = await lstat(peer)
    if (Buffer.byteLength(socket) > 107 || !info.isDirectory() || info.uid !== process.getuid() ||
        (info.mode & 0o7777) !== 0o711 || await realpath(peer) !== peer) throw Error("Invalid workspace peer directory")
    peer_sockets[row.user_id] = socket
  }
  return {isolated_tg:true, authority_socket:authoritySocket, gateway_socket:gateway, peer_sockets,
    modelCredential:credentials[0], ingressCredential:credentials[1],
    local_queue_owners:rows.length, local_batch_size:rows.length === 20 ? 2 : 1}
}

// Match the synchronous preload used in the joint browser run. The release
// may contain the upstream theme or our exact prepared copy, never a stale hook.
const loginPins = {
  index:"98d73cc0ab6b6504ec0ee2f9bba49f5a98f78486f2ca16fa37aa97ce6eb5fe71",
  theme:"72fdb9ad513c9411991c08261cb2b461d8b76f045946f83f335ab7610194582c",
}
export function prepareLoginTheme(index, theme, script, pins) {
  const digest = bytes => createHash("sha256").update(bytes).digest("hex")
  const marker = Buffer.from("\n// NexPoly isolated login preparation\n")
  const offset = theme.indexOf(marker)
  const original = offset === -1 ? theme : theme.subarray(0, offset)
  if (digest(index) !== pins.index || digest(original) !== pins.theme || !script.length)
    throw Error("Unexpected 9001 login UI release")
  const prepared = Buffer.concat([original, marker, script])
  if (offset !== -1 && !theme.equals(prepared)) throw Error("Unexpected 9001 login preparation")
  return prepared
}

export async function dev9001Transport(c) {
  const httpDev = c.http_dev === true
  if ((Object.hasOwn(c, "http_dev") && !httpDev) ||
      (httpDev && (c.public_origin !== "http://114.214.255.154:9001" || c.parent_origins?.[0] !== c.public_origin)))
    throw Error("Invalid 9001 HTTP profile")
  const allowed = ["http_dev","environment","enabled","public_origin","parent_origins","socket_dir",
    "supervisor_socket","service_token_file","ui_root","quota_files","startup_timeout_seconds","registry_json","assistant","mixed_gate"]
  const parent = c.parent_origins?.[0]
  const runtime = process.env.NEXPOLY_DEV9001_RUNTIME === "1"
  const dir = c.socket_dir ?? "/run/dev9001"
  if (!["0","1"].includes(process.env.NEXPOLY_DEV9001_RUNTIME ?? "0") ||
      (runtime && ((process.env.OPENSCIENCE_DEV9001_HTTP ?? "0") !== (httpDev ? "1" : "0") ||
        process.getuid() === 0 || c.assistant !== true || c.mixed_gate !== true ||
        dir !== "/run/dev9001" || c.ui_root !== "/srv/dev9001/assistant-ui" || c.registry_json !== dir + "/plan.json" ||
        c.service_token_file !== dir + "/router.key" ||
        parent !== process.env.OPENSCIENCE_DEV9001_PARENT_ORIGIN ||
        c.public_origin !== process.env.OPENSCIENCE_DEV9001_AGENT_ORIGIN ||
        /\.(test|invalid|localhost):9001$/.test(parent) ||
        Object.keys(process.env).some(k => process.env[k] && /^(DEV9001_|OPENSCIENCE_|M3_|M4_|NEXPOLY_CAPACITY20_)/.test(k) &&
          !["OPENSCIENCE_DEV9001_HTTP","OPENSCIENCE_DEV9001_PARENT_ORIGIN","OPENSCIENCE_DEV9001_AGENT_ORIGIN"].includes(k)))))
    throw Error("Invalid 9001 runtime configuration")
  if (c.environment !== "dev-9001" || c.enabled !== true || c.quota_files !== true ||
      typeof c.registry_json !== "string" || resolve(c.registry_json) !== c.registry_json ||
      (Object.hasOwn(c,"mixed_gate") && (c.mixed_gate !== true || c.assistant !== true)) ||
      (Object.hasOwn(c,"assistant") && (c.assistant !== true || (!runtime && !httpDev &&
       (c.public_origin !== "https://agent.dev.test:9001" || parent !== "https://app.dev.test:9001")))) ||
      Object.keys(c).some(key => !allowed.includes(key)) || (c.startup_timeout_seconds ?? 30) !== 30 ||
      !Array.isArray(c.parent_origins) || c.parent_origins.length !== 1 ||
      (!httpDev && (!domain(parent) || domain(parent) !== domain(c.public_origin) || c.public_origin === parent)))
    throw Error("Invalid 9001 router profile")
  const listener = resolve(dir, "router.sock")
  const authoritySocket = resolve(dir, "authority.sock")
  if (resolve(dir) !== dir || basename(dir) !== "dev9001" ||
      Buffer.byteLength(resolve(dir, "workspaces", "0".repeat(32), "transport/api")) > 107 ||
      c.supervisor_socket !== resolve(dir, "workspaces/supervisor.sock") ||
      await realpath(c.supervisor_socket) !== c.supervisor_socket) throw Error("Invalid 9001 socket paths")
  const info = await lstat(dir)
  if (!info.isDirectory() || info.uid !== process.getuid() || (info.mode & 0o027) ||
      !(await lstat(authoritySocket)).isSocket() ||
      !(await lstat(c.supervisor_socket)).isSocket()) throw Error("Expected private 9001 sockets")
  const secret = await lstat(c.service_token_file)
  if (!secret.isFile() || secret.mode & 0o027 || secret.size > 258 || resolve(c.service_token_file) !== c.service_token_file)
    throw Error("Expected a private 9001 authority credential")
  const host = new URL(c.public_origin).host
  const {deployment, activeOwners} = await registry(c.registry_json, runtime)
  const routable = new Map(activeOwners.map(row => [row.user_id, row]))
  const serviceKey = runtime ? await privateCredential(c.service_token_file, true) :
    c.assistant ? (await readFile(c.service_token_file, false)).trim() : undefined
  const assistant = c.assistant ? await assistantProfile(dir, activeOwners, authoritySocket, serviceKey, runtime) : null
  if (c.mixed_gate) {
    if (activeOwners.length !== 20) throw Error("Shared RF requires 20 registered workspaces")
    assistant.mixed_gate = true
  }
  const active = new Map()
  return {
    listener, assistant, exchangeHeader,
    loginTheme:runtime ? async index => prepareLoginTheme(index,
      await readSystemFile(resolve(c.ui_root, "openscience-theme-preload.js")),
      await readSystemFile(new URL("../login-ready.js", import.meta.url)), loginPins) : undefined,
    authorityCredential:() => serviceKey,
    httpDev, accepts:req => edgeRequest(req, host, httpDev),
    auth:(path, options) => authority(authoritySocket, path, options, assistant),
    registered:owner => routable.has(owner),
    current:route => route.cleanupOnly || active.get(route.owner) === route,
    credential,
    async bind(owner, result) {
      const row = routable.get(owner)
      if (!row || result.deployment !== deployment || result.environment !== row.environment ||
          result.user_id !== owner || result.uid !== row.uid || result.gid !== row.gid ||
          result.workspace !== row.workspace || result.storage_backend !== "direct-ext4-user-quota" ||
          result.quota?.filesystem_uuid !== row.filesystem_uuid || result.state !== "running" ||
          !Number.isSafeInteger(result.generation) || result.generation < 1)
        throw Error("Wrong 9001 workspace")
      const root = resolve(dir, "workspaces", row.workspace)
      const route = {owner, generation:result.generation, digest:result.token_sha256, quotaVolume:true,
        socket:resolve(root, "transport/api"), tokenFile:resolve(root, "secret/token")}
      await credential(route)
      const prior = active.get(owner)
      if (prior && prior.generation > route.generation) throw Error("Stale 9001 generation")
      // A restart in place can rotate the credential without changing the generation.
      if (prior?.generation === route.generation && prior.digest === route.digest) return prior
      active.set(owner, route)
      return route
    },
  }
}
