/** Run with node --test ops/openscience-per-user-dev/dev9001/router.test.mjs. Unix sockets only. */
import assert from "node:assert/strict"
import {spawn} from "node:child_process"
import {createHash, createHmac, randomBytes, randomUUID} from "node:crypto"
import {once} from "node:events"
import {chmod, copyFile, link, mkdir, mkdtemp, rename, rm, stat, symlink, unlink, writeFile} from "node:fs/promises"
import http from "node:http"
import net from "node:net"
import {join} from "node:path"
import test from "node:test"
import {pathToFileURL} from "node:url"
import {gunzipSync} from "node:zlib"
import {startRouter} from "../m2-router.mjs"
import {dev9001Transport, exchangeHeader} from "./router.mjs"

const parent = "https://app.dev.test:9001", host = "agent.dev.test:9001", agent = "https://" + host
const profile = {environment:"dev-9001", public_origin:agent, parent_origins:[parent], enabled:true,
  quota_files:true, registry_json:"/run/dev9001/workspaces/plan.json"}
const headers = {host, "x-forwarded-host":host, "x-forwarded-proto":"https", "x-forwarded-port":"9001",
  "x-forwarded-for":"192.0.2.1", "x-real-ip":"192.0.2.1"}
const token = () => randomBytes(32).toString("base64url")
const digest = value => createHash("sha256").update(value).digest("hex")
const emptyUUID = "00000000-0000-0000-0000-000000000000"
const systemUUID = "00000000-0000-0000-0000-000000000001"

function registry(count) {
  const owners = {}
  for (const [i, role] of [..."abcdefghijklmnopqrstu"].slice(0,count).entries()) {
    owners[role] = {environment:profile.environment, user_id:randomUUID(), workspace:randomBytes(16).toString("hex"),
      uid:210000+i, gid:210000+i, filesystem_uuid:randomUUID()}
  }
  return {environment:profile.environment, deployment:randomBytes(16).toString("hex"), backing_uuid:randomUUID(),
    low_mib:1, recover_mib:2, max_active:Math.min(count,20), owners}
}

test("offline exchange timing contains only anonymous, finite measurements", () => {
  const ensure = {total:66,lock:1,inspect:2,layout:3,disk:4,mount:5,quota:6,ready:7,reload:8,
    readback:9,grant:10,other:11}
  const durations = {redeem:1,attach:72,interim_recheck:0,final_recheck:2,transport_check:1,ensure_rpc:70,bind:2,
    secret:42}
  const timing = {start:performance.now()-100, durations, ensure}
  const header = exchangeHeader(timing)
  const parts = header.split(", ").map(item => {
    assert.match(item,/^[a-z_]+;dur=\d+\.\d{3}$/)
    const [key,duration] = item.split(";dur=")
    return [key,Number(duration)]
  })
  const values = Object.fromEntries(parts)
  assert.equal(parts.length,22)
  assert.ok(values.router_total >= 100)
  assert.equal(values.secret,undefined)
  assert.equal(values.instance,21)
  assert.equal(values.storage,15)
  assert.equal(values.attach,values.ensure_rpc + values.bind)
  assert.equal(values.ensure_total,66)
  assert.equal(values.ensure_other,11)
  for (const bad of [undefined,{}, {...ensure, extra:1}, ...[-1,Infinity,NaN,1e7,"1",null].map(x => ({...ensure,quota:x}))])
    assert.equal(exchangeHeader({...timing,ensure:bad}),undefined)
  assert.equal(exchangeHeader({...timing,durations:{...durations,bind:null}}),undefined)
})

test("private transport requires explicit enablement and refuses mixed sites before listening", async () => {
  for (const change of [{enabled:undefined}, {enabled:false}, {quota_files:false}, {listen_port:9001}, {registry_json:undefined},
    {authority_url:"http://127.0.0.1"}, {m3:{}}, {m4:{}}, {capacity_twenty:true}, {rf_slots:8},
    {parent_origins:[agent]}, {parent_origins:[parent,agent]}, {parent_origins:["https://app.other.test:9001"]},
    ...["http://"+host, "https://agent.dev.test:9011", agent+"/", agent+"?x", "https://127.0.0.1:9001"].map(public_origin => ({public_origin}))]) {
    await assert.rejects(startRouter({...profile, ...change}), /Invalid 9001 router profile/)
  }
})

async function listen(t, server, path) {
  server.listen(path)
  await once(server, "listening")
  t.after(() => new Promise(resolve => server.close(resolve)))
}

async function call(socketPath, path, extra={}, form) {
  const request = http.request({socketPath, path, headers:{...headers, ...extra},
    agent:false, method:form !== undefined ? "POST" : "GET", signal:AbortSignal.timeout(3000)})
  const ready = once(request, "response")
  request.end(form)
  const [response] = await ready
  const parts = []
  for await (const part of response) parts.push(part)
  const bytes = Buffer.concat(parts)
  return {status:response.statusCode, headers:response.headers, bytes, text:bytes.toString()}
}

test("CLI drains the main and twenty tool sockets, tolerates repeated signals and restarts", {timeout:15000}, async t => {
  const root = await mkdtemp("/tmp/np-")
  t.after(() => rm(root, {recursive:true,force:true}))
  const dir = join(root,"dev9001"), base = join(dir,"assistant"), peers = join(base,"peers")
  const main = join(dir,"router.sock"), supervisor = join(dir,"workspaces/supervisor.sock")
  const plan = registry(21), owner = plan.owners.a.user_id
  for (const path of [peers,join(base,"gateway"),join(dir,"workspaces"),join(root,"router/dev9001"),
      join(root,"openscience-m4-dev"),join(root,"assets")])
    await mkdir(path,{recursive:true,mode:0o700})
  const paths = [main]
  for (const {workspace} of Object.values(plan.owners).slice(0,20)) {
    const peer = join(peers,workspace)
    await mkdir(peer,{mode:0o711})
    await chmod(peer,0o711)
    paths.push(join(peer,"tools.sock"))
  }
  // Run the unmodified CLI in its own process with a tiny UI fixture and
  // loopback-only interface inventory. All actual listeners are Unix sockets.
  for (const file of ["m2-router.mjs","request-timing.mjs","dev9001/router.mjs","m2-browser.js"])
    await copyFile(new URL("../"+file, import.meta.url),join(root,"router",file))
  for (const module of ["openscience-m3-dev","openscience-m4-dev/services.mjs"])
    await symlink(new URL("../../"+module,import.meta.url),join(root,module))
  await writeFile(join(root,"router/m2-ui.mjs"),
    "export const patchUiAsset = () => 'ui', installDev9001HttpUi = () => { throw Error('Unexpected HTTP mode') }")
  await writeFile(join(root,"router/quota-ui.mjs"),"export function installQuotaUi() {}")
  await writeFile(join(root,"openscience-m4-dev/workspace-ui.mjs"),
    "export const knowledgeChunk = '/chunk', privateKnowledgeChunk = () => 'fixture'")
  await writeFile(join(root,"index.html"),"portal")
  await writeFile(join(root,"assets/index-production-52b20bca83f6.js"),"fixture")
  await writeFile(join(root,"loopback.mjs"), `
    import fs from 'node:fs/promises'
    import {syncBuiltinESMExports} from 'node:module'
    const read = fs.readFile
    fs.readFile = (file,...options) => file === '/proc/net/dev' ? 'interfaces\\nheaders\\nlo: 0' : read(file,...options)
    syncBuiltinESMExports()
  `)
  const config = {...profile, socket_dir:dir, registry_json:join(dir,"plan.json"), supervisor_socket:supervisor,
    service_token_file:join(dir,"router.key"), ui_root:root, assistant:true, mixed_gate:true}
  for (const file of [config.service_token_file,join(base,"model.key"),join(base,"ingress.key")])
    await writeFile(file,token(),{mode:0o600})
  await writeFile(config.registry_json,JSON.stringify(plan),{mode:0o600})
  await writeFile(join(root,"config.json"),JSON.stringify(config))
  const form = {ticket:token(),handoff_id:randomUUID(),browser_id:randomUUID()}
  await listen(t, http.createServer((req,res) => {
    req.resume()
    const now = Date.now()/1000
    res.end(JSON.stringify({handoff_id:form.handoff_id, environment:profile.environment, user_id:owner,
      workspace_user_id:owner, session_id:randomUUID(), agent_session:token(), issued_at:now, login_issued_at:now,
      valid_until:now+30, expires_at:now+3600}))
  }),join(dir,"authority.sock"))
  const held = Promise.withResolvers()
  await listen(t, net.createServer(socket => socket.once("data",held.resolve)), supervisor)
  await listen(t, net.createServer(), join(base,"gateway/gateway.sock"))

  async function launch(conflict = false) {
    const child = spawn(process.execPath,["--import","./loopback.mjs","router/m2-router.mjs","--config","config.json"],
      {cwd:root,env:{}, timeout:5000,killSignal:"SIGKILL"})
    t.after(() => {if (child.exitCode === null && child.signalCode === null) child.kill("SIGKILL")})
    let errors = ""
    child.stderr.on("data", chunk => { errors += chunk })
    const exit = once(child,"exit")
    if (conflict) {
      assert.deepEqual(await exit,[1,null])
      assert.match(errors,/EADDRINUSE/)
      return
    }
    const output = await Promise.race([once(child.stdout,"data"),exit.then(() => null)])
    assert.match(String(output),/Independent M2 router ready/,errors)
    assert.equal((await call(main,"/")).text,"portal")
    for (const peer of paths.slice(1)) assert.equal((await call(peer,"/")).status,405)
    return {child,exit}
  }
  const absent = path => assert.rejects(stat(path),{code:"ENOENT"})
  // A bind failure on the last peer must release the first nineteen and
  // leave the foreign listener and its original inode untouched.
  const foreign = http.createServer((req,res) => res.end("foreign"))
  foreign.listen(paths.at(-1))
  await once(foreign,"listening")
  try {
    const ino = (await stat(paths.at(-1))).ino
    await launch(true)
    assert.equal((await stat(paths.at(-1))).ino,ino)
    assert.equal((await call(paths.at(-1),"/")).text,"foreign")
    await Promise.all(paths.slice(0,-1).map(absent))
  } finally { foreign.close() }
  // Simulate a stale main socket without killing a process. Refuse startup
  // and leave the stale inode for the owner to investigate.
  const stale = net.createServer(), temporary = join(dir,"old.sock")
  stale.listen(temporary)
  await once(stale,"listening")
  try { await rename(temporary,main) } finally { stale.close() }
  const ino = (await stat(main)).ino
  await launch(true)
  assert.equal((await stat(main)).ino,ino)
  await Promise.all(paths.slice(1).map(absent))
  await unlink(main)
  const {child,exit} = await launch()
  const pending = assert.rejects(call(main,"/_nexpoly/auth/exchange",
    {origin:parent,"content-type":"application/x-www-form-urlencoded"},new URLSearchParams(form).toString()),
    {code:"ECONNRESET"})
  await held.promise
  child.kill("SIGTERM")
  child.kill("SIGINT")
  await pending
  assert.deepEqual(await exit,[0,null])
  await Promise.all(paths.map(absent))
  const restarted = await launch()
  restarted.child.kill("SIGINT")
  assert.deepEqual(await restarted.exit,[0,null])
  await Promise.all(paths.map(absent))
})

test("the router and supervisor require the same private two- or twenty-slot registry", async t => {
  const root = await mkdtemp("/tmp/np-")
  t.after(() => rm(root, {recursive:true, force:true}))
  const dir = join(root,"dev9001"), work = join(dir,"workspaces")
  const file = join(work,"plan.json"), alias = join(root,"alias.json")
  const config = {...profile, socket_dir:dir, supervisor_socket:join(work,"supervisor.sock"),
    service_token_file:join(root,"service"), registry_json:file}
  await mkdir(work, {recursive:true, mode:0o700})
  await writeFile(config.service_token_file, token(), {mode:0o600})
  await listen(t, net.createServer(), config.supervisor_socket)
  await listen(t, net.createServer(), join(dir,"authority.sock"))
  const plan = registry(2), {a,b} = plan.owners
  const write = data => writeFile(file, typeof data === "string" ? data : JSON.stringify(data), {mode:0o600})
  await write(plan)
  const pair = await dev9001Transport(config)
  assert.ok(pair.registered(a.user_id))
  assert.ok(pair.registered(b.user_id))
  for (const registry_json of [undefined, "relative.json", file.replace("/plan", "/./plan")])
    await assert.rejects(dev9001Transport({...config, registry_json}))
  await symlink(file, alias)
  await assert.rejects(dev9001Transport({...config, registry_json:alias}))
  await unlink(alias)
  await link(file, alias)
  await assert.rejects(dev9001Transport(config))
  await unlink(alias)
  await chmod(file, 0o640)
  await assert.rejects(dev9001Transport(config))
  await chmod(file, 0o600)
  for (const change of [{extra:0},{environment:"deploy-m6"},{deployment:"invalid"},{backing_uuid:emptyUUID},
    {backing_uuid:a.filesystem_uuid},{low_mib:0},{low_mib:2},{recover_mib:2**33},{recover_mib:"2"},
    {max_active:20},{max_active:1},{owners:{a,c:b}},registry(20),
    ...[{extra:0},{environment:"deploy-m6"},{user_id:emptyUUID},{user_id:systemUUID},{user_id:a.user_id},
      {user_id:"invalid"},{uid:209999,gid:209999},{uid:100210000,gid:100210000},{uid:a.uid,gid:a.gid},
      {gid:210002},{workspace:a.workspace},{workspace:"abc"},{filesystem_uuid:a.filesystem_uuid},
      {filesystem_uuid:systemUUID}].map(drift => ({owners:{a,b:{...b,...drift}}}))]) {
    await write({...plan,...change})
    await assert.rejects(dev9001Transport(config), /Invalid 9001 registry/)
  }
  for (const raw of [JSON.stringify(plan).replace('"low_mib":1','"low_mib":1.0'),
      JSON.stringify(plan).replace('"uid":210000','"uid":210001,"uid":210000')]) {
    await write(raw)
    await assert.rejects(dev9001Transport(config), /Invalid 9001 registry/)
  }

  // Role names, not JSON insertion order, select the twenty routable owners.
  const full = registry(21), control = full.owners.u
  full.owners = Object.fromEntries(Object.entries(full.owners).reverse())
  await write(full)
  const edge = await dev9001Transport(config)
  for (const [role, row] of Object.entries(full.owners))
    assert.equal(edge.registered(row.user_id), role !== "u", role)
  await assert.rejects(edge.bind(control.user_id, {
    ...control, deployment:full.deployment, storage_backend:"direct-ext4-user-quota",
    quota:{filesystem_uuid:control.filesystem_uuid}, state:"running", generation:1,
  }), /Wrong 9001 workspace/)
  // The control must still have its own unique disk in the storage registry.
  control.filesystem_uuid = full.owners.a.filesystem_uuid
  await write(full)
  await assert.rejects(dev9001Transport(config), /Invalid 9001 registry/)
})

test("HTTP exchange, workspace reads and leave require the same login and page cookies", async t => {
  const root = await mkdtemp("/tmp/np-")
  t.after(() => rm(root, {recursive:true, force:true}))
  const dir = join(root, "dev9001"), work = join(dir, "workspaces")
  const plan = registry(2), owner = plan.owners.a
  const workspace = join(work, owner.workspace)
  for (const sub of ["secret", "transport"]) await mkdir(join(workspace, sub), {recursive:true, mode:0o700})
  // Only the UI assets are stubbed. Exercise the actual HTTP router over private test sockets.
  for (const file of ["m2-router.mjs", "request-timing.mjs", "dev9001/router.mjs"])
    await copyFile(new URL("../"+file, import.meta.url), join(root, file))
  await writeFile(join(root, "quota-ui.mjs"), "export function installQuotaUi() {}")
  await writeFile(join(root, "m2-ui.mjs"),
    "export function patchUiAsset() {} export function installDev9001HttpUi() { return 'fixture' }")
  const {startRouter: start} = await import(pathToFileURL(join(root, "m2-router.mjs")))
  const host = "114.214.255.154:9001", origin = "http://" + host
  const socket = join(dir, "router.sock"), supervisor = join(work, "supervisor.sock")
  const registryFile = join(dir, "plan.json"), serviceFile = join(dir, "service")
  const serviceKey = token(), credential = randomBytes(32).toString("hex")
  await writeFile(registryFile, JSON.stringify(plan), {mode:0o600})
  await writeFile(serviceFile, serviceKey, {mode:0o600})
  await writeFile(join(workspace, "secret/token"), credential, {mode:0o600})
  const login = token(), cookie = "nexpoly_dev_9001_http=" + login, other = "nexpoly_dev_9001_http=" + token()
  const binding = createHmac("sha256", login).update("nexpoly/dev9001/http/session/v1").digest("hex")
  const form = {ticket:token(), handoff_id:randomUUID(), browser_id:randomUUID()}
  const now = Date.now()/1000
  const grant = {handoff_id:form.handoff_id, environment:profile.environment, user_id:owner.user_id,
    workspace_user_id:owner.user_id, session_id:randomUUID(), agent_session:token(),
    issued_at:now, login_issued_at:now, valid_until:now+30, expires_at:now+3600}
  let redeemed = false, ensures = 0, reads = 0
  await listen(t, http.createServer(async (req, res) => {
    assert.equal(req.headers.authorization, "Bearer " + serviceKey)
    assert.equal(req.headers.cookie, undefined)
    let body = ""
    for await (const chunk of req) body += chunk
    assert.ok(!body.includes(login))
    const data = JSON.parse(body)
    if (req.url === "/internal/openscience/tickets/redeem") {
      if (redeemed || data.http_session_hash !== binding) return res.writeHead(401).end()
      assert.deepEqual(data, {ticket:form.ticket, handoff_id:form.handoff_id, parent_origin:origin,
        agent_origin:origin, http_session_hash:binding})
      redeemed = true
    } else {
      assert.equal(req.url, "/internal/openscience/sessions/validate")
      assert.deepEqual(data, {agent_session:grant.agent_session, agent_origin:origin})
    }
    res.end(JSON.stringify(grant))
  }), join(dir, "authority.sock"))
  await listen(t, net.createServer(client => client.once("data", raw => {
    assert.deepEqual(JSON.parse(raw), {operation:"ensure", environment:profile.environment, user_id:owner.user_id})
    ensures++
    client.end(JSON.stringify({ok:true, result:{...owner, deployment:plan.deployment, state:"running",
      generation:1, token_sha256:digest(credential), storage_backend:"direct-ext4-user-quota",
      quota:{filesystem_uuid:owner.filesystem_uuid}}})+"\n")
  })), supervisor)
  await listen(t, http.createServer((req, res) => {
    assert.equal(req.url, "/session")
    assert.equal(req.headers.cookie, undefined)
    assert.equal(req.headers.authorization, "Bearer " + credential)
    reads++
    res.end("personal")
  }), join(workspace, "transport/api"))
  const router = await start({...profile, http_dev:true, public_origin:origin, parent_origins:[origin],
    socket_dir:dir, supervisor_socket:supervisor, service_token_file:serviceFile,
    registry_json:registryFile, ui_root:root}, async () => ({boot:"", index:"portal", patchedApp:"fixture"}))
  t.after(() => new Promise(resolve => router.close(resolve)))
  const edge = {host, "x-forwarded-host":host, "x-forwarded-proto":"http"}
  const post = (path, cookie, fields) => call(socket, "/assistant/_nexpoly/auth/" + path,
    {...edge, cookie, origin, "content-type":"application/x-www-form-urlencoded"}, new URLSearchParams(fields).toString())
  for (const invalid of ["", other, cookie + "; " + cookie, "nexpoly_dev_9001=" + login]) {
    const result = await post("exchange", invalid, form)
    assert.match(result.text, /session_expired/)
    assert.equal(result.headers["set-cookie"], undefined)
  }
  assert.equal(ensures, 0)
  const result = await post("exchange", "unrelated=x; " + cookie, form)
  assert.match(result.text, /openscience:ready/)
  assert.doesNotMatch(result.text, /Storage\.clear/)
  assert.equal(ensures, 1)
  const key = result.text.match(/"page_context":"([^"]+)"/)[1]
  assert.equal(result.headers["set-cookie"].length, 1)
  const [issued] = result.headers["set-cookie"]
  const page = issued.split(";")[0], both = cookie + "; " + page
  assert.ok(page.startsWith("np_os_dev9001_http_" + key + "="))
  assert.ok(issued.endsWith("; Path=/assistant/; HttpOnly; SameSite=Strict"))
  const read = cookie => call(socket, "/assistant/openscience-api/session", {...edge, cookie, "x-nexpoly-page":key})
  const wrongPage = cookie + "; np_os_dev9001_http_" + key + "=" + randomBytes(24).toString("base64url")
  for (const invalid of [cookie, page, other + "; " + page, wrongPage, both + "; " + cookie, both + "; " + page]) {
    assert.equal((await read(invalid)).status, 401)
    assert.equal((await post("leave", invalid, {page_context:key})).status, 401)
  }
  assert.equal(reads, 0)
  const session = await read(both)
  assert.equal(session.text, "personal")
  assert.equal(session.headers["content-disposition"], "attachment")
  assert.match(session.headers["content-security-policy"], /sandbox/)
  const leave = await post("leave", both, {page_context:key})
  assert.equal(leave.status, 204)
  assert.deepEqual(leave.headers["set-cookie"],
    ["np_os_dev9001_http_" + key + "=; Max-Age=0; Path=/assistant/; HttpOnly; SameSite=Strict"])
  assert.equal((await read(both)).status, 401)
  assert.equal(reads, 1)
})

test("dev-9001 edge, authority, supervisor and twenty private workspace sockets", async t => {
  const root = await mkdtemp("/tmp/np-")
  t.after(() => rm(root, {recursive:true, force:true}))
  const dir = join(root, "dev9001"), work = join(dir, "workspaces")
  await mkdir(work, {recursive:true, mode:0o700})
  // Substitute only the pinned UI bundle and its intensive editor patch.
  for (const file of ["m2-router.mjs", "m2-ui.mjs", "request-timing.mjs", "dev9001/router.mjs"])
    await copyFile(new URL("../"+file, import.meta.url), join(root, file))
  await writeFile(join(root,"quota-ui.mjs"), "export async function installQuotaUi() {}")
  const {startRouter: start} = await import(pathToFileURL(join(root, "m2-router.mjs")))
  const secret = token(), serviceFile = join(root,"service")
  await writeFile(serviceFile, secret, {mode:0o600})
  const socket = join(dir,"router.sock"), supervisor = join(work,"supervisor.sock")
  const tickets = new Map(), grants = new Map(), instances = new Map()
  const plan = registry(21), registryFile = join(work,"plan.json")
  await writeFile(registryFile,JSON.stringify(plan,null,2),{mode:0o600})
  let calls = 0, ensures = 0, override, onEnsure
  await listen(t, http.createServer(async (req, res) => {
    calls++
    assert.equal(req.headers.authorization, "Bearer " + secret)
    assert.equal(req.method, "POST")
    for (const name of ["cookie","origin","x-forwarded-proto","x-forwarded-host","x-forwarded-for","x-real-ip"])
      assert.equal(req.headers[name], undefined)
    let body = ""
    for await (const chunk of req) body += chunk
    const data = JSON.parse(body)
    assert.equal(data.agent_origin, agent)
    let grant
    if (req.url === "/internal/openscience/tickets/redeem") {
      assert.equal(data.parent_origin, parent)
      grant = tickets.get(data.ticket)
      tickets.delete(data.ticket)
    } else {
      assert.equal(req.url, "/internal/openscience/sessions/validate")
      grant = grants.get(data.agent_session)
    }
    if (!grant) return res.writeHead(401).end()
    const now = Date.now()/1000
    res.end(JSON.stringify({...grant, valid_until:now+30, expires_at:now+3600}))
  }), join(dir,"authority.sock"))
  await listen(t, net.createServer(client => client.once("data", async raw => {
    const request = JSON.parse(raw)
    assert.equal(request.environment, profile.environment)
    const instance = instances.get(request.user_id)
    assert.ok(instance)
    if (request.operation === "check-write") {
      await instance.onWrite?.()
      return client.end(JSON.stringify({ok:true,result:{write_allowed:true}})+"\n")
    }
    if (request.operation === "cleanup") {
      assert.equal(instance.low,true)
      assert.equal(request.action,"list")
      return client.end(JSON.stringify({ok:true,result:{owner:request.user_id}})+"\n")
    }
    assert.equal(request.operation, "ensure")
    ensures++
    onEnsure?.()
    if (instance.low)
      return client.end(JSON.stringify({ok:false,error:"workspace_capacity: global_disk (workspace_disk_low_watermark)"})+"\n")
    const {workspace,uid,gid,filesystem_uuid} = instance.row
    client.end(JSON.stringify({ok:true, result:{...request, deployment:plan.deployment, workspace, uid, gid,
      state:"running", generation:instance.generation, token_sha256:digest(instance.auth),
      storage_backend:"direct-ext4-user-quota", quota:{filesystem_uuid}, ...override}})+"\n")
  })), supervisor)
  const config = {...profile, socket_dir:dir, supervisor_socket:supervisor, service_token_file:serviceFile,
    registry_json:registryFile, ui_root:root}
  await chmod(serviceFile, 0o644)
  await assert.rejects(start(config), /private 9001 authority credential/)
  await chmod(serviceFile, 0o600)
  await assert.rejects(start({...config,supervisor_socket:join(root,"supervisor.sock")}), /Invalid 9001 socket paths/)
  const main = "/assets/index-production-52b20bca83f6.js"
  const app = 'console.log("测试")\n'.repeat(100)
  const router = await start(config, async (_root, parents, prioritize, phased) => {
    assert.deepEqual(parents, [parent])
    assert.ok(prioritize && phased)
    return {boot:"",index:"portal",patchedApp:app}
  })
  t.after(() => new Promise(resolve => router.close(resolve)))
  assert.equal(router.address(), socket)
  assert.equal((await stat(socket)).mode & 0o777, 0o660)
  assert.equal((await call(socket, "/")).text, "portal")
  const compressed = await call(socket, main, {"accept-encoding":"br, gzip, deflate"})
  assert.equal(compressed.headers["content-encoding"],"gzip")
  assert.equal(compressed.headers["cache-control"],"no-store")
  assert.equal(compressed.headers.vary,"Accept-Encoding")
  assert.ok(compressed.bytes.length < Buffer.byteLength(app))
  assert.equal(gunzipSync(compressed.bytes).toString(),app)
  for (const accept of [{},{"accept-encoding":"br, gzip;q=0"},{"accept-encoding":"identity"}]) {
    const original = await call(socket, main, accept)
    assert.equal(original.headers["content-encoding"],undefined)
    assert.equal(original.text,app)
  }
  for (const wrong of [{host:"app.dev.test:9001"}, {"x-forwarded-host":"wrong"}, {"x-forwarded-port":"443"},
    {"x-forwarded-proto":"http"}, {"x-forwarded-proto":["https","https"]}, {"x-real-ip":"192.0.2.2"},
    {"x-forwarded-for":"192.0.2.1, 192.0.2.2"}, {forwarded:"for=wrong"}])
    assert.equal((await call(socket, "/", wrong)).status, 403)
  const exchange = (form, origin=parent) => call(socket, "/_nexpoly/auth/exchange",
    {origin,"content-type":"application/x-www-form-urlencoded"}, new URLSearchParams(form).toString())
  assert.equal((await exchange({}, agent)).status, 403)
  assert.equal(calls, 0)

  function issue(owner, workspace=owner) {
    const form = {ticket:token(), handoff_id:randomUUID(), browser_id:randomUUID()}
    const now = Date.now()/1000
    const grant = {handoff_id:form.handoff_id, environment:profile.environment, user_id:owner,
      workspace_user_id:workspace, session_id:randomUUID(), agent_session:token(), issued_at:now, login_issued_at:now}
    tickets.set(form.ticket, grant)
    grants.set(grant.agent_session, grant)
    return {form, grant}
  }
  const mixed = await exchange(issue(randomUUID(), randomUUID()).form)
  assert.match(mixed.text, /invalid_handoff/)
  assert.match((await exchange(issue(randomUUID()).form)).text, /invalid_handoff/)
  // Even a mistaken grant for the capacity control must never reach ensure
  // or issue a cleanup page when storage reports low water.
  const control = plan.owners.u.user_id
  instances.set(control, {low:true})
  const blocked = await exchange(issue(control).form)
  assert.match(blocked.text, /invalid_handoff/)
  assert.equal(blocked.headers["set-cookie"], undefined)
  assert.equal(ensures, 0)
  const pages = await Promise.all(Object.values(plan.owners).slice(0,20).map(async row => {
    const owner = row.user_id
    const runtime = join(work,row.workspace)
    const instance = {row, auth:randomBytes(32).toString("hex"), generation:1, hits:0, path:join(runtime,"secret/token")}
    instances.set(owner,instance)
    await mkdir(join(runtime,"transport"),{recursive:true})
    await mkdir(join(runtime,"secret"))
    await writeFile(instance.path,instance.auth+"\n")
    await listen(t, http.createServer((req,res) => {
      instance.hits++
      assert.equal(req.headers.authorization, "Bearer "+instance.auth)
      assert.equal(req.headers.cookie, undefined)
      assert.equal(req.headers["x-nexpoly-login-history"], undefined)
      if (req.url === "/event") {
        res.writeHead(200, {"content-type":"text/event-stream"})
        res.write(": ready\n\n")
        return
      }
      assert.equal(req.url, "/session")
      if (instance.reject) return res.writeHead(401).end()
      res.end(owner)
    }), join(runtime,"transport/api"))
    const {form,grant} = issue(owner)
    const result = await exchange(form)
    assert.match(result.text, /openscience:ready/)
    assert.equal(result.headers["server-timing"],undefined)
    assert.equal(result.headers["x-nexpoly-timing-id"],undefined)
    const key = result.text.match(/"page_context":"([^"]+)"/)[1]
    const cookie = result.headers["set-cookie"][0]
    assert.ok(cookie.startsWith("__Host-np_os_dev9001_" + key + "="))
    assert.ok(cookie.endsWith("; Path=/; HttpOnly; SameSite=Lax; Secure"))
    assert.ok(!cookie.includes("Domain="))
    const authHeaders = {cookie:cookie.split(";")[0], "x-nexpoly-page":key}
    const sessions = await call(socket, "/openscience-api/session",
      {...authHeaders,"x-nexpoly-login-history":"1","accept-encoding":"gzip"})
    assert.equal(sessions.headers["content-encoding"],undefined)
    assert.equal(sessions.text, owner)
    return {form, grant, authHeaders, instance}
  }))
  assert.equal(ensures, 20)
  const [a,b,c,d,e,f,g,h,i] = pages
  assert.match((await exchange(a.form)).text, /session_expired/)
  assert.equal((await call(socket, "/_nexpoly/status", {...a.authHeaders,cookie:b.authHeaders.cookie})).status, 401)
  grants.delete(a.grant.agent_session)
  assert.equal((await call(socket, "/_nexpoly/status", {...a.authHeaders,"x-nexpoly-entry-check":"1"})).status, 401)
  assert.equal((await call(socket, "/openscience-api/session", a.authHeaders)).status, 401)
  assert.equal((await call(socket, "/_nexpoly/status", b.authHeaders)).status, 200)

  const pending = issue(a.grant.user_id)
  onEnsure = () => grants.delete(pending.grant.agent_session)
  const expired = await exchange(pending.form)
  assert.match(expired.text,/session_expired/)
  assert.equal(expired.headers["set-cookie"], undefined)
  onEnsure = undefined

  // An otherwise valid grant must not select another owner's instance, volume or credential.
  const other = b.instance.row
  for (override of [{deployment:randomBytes(16).toString("hex")}, {user_id:other.user_id}, {environment:"deploy-m6"},
    {uid:other.uid}, {gid:other.gid}, {workspace:other.workspace}, {quota:{filesystem_uuid:other.filesystem_uuid}},
    {quota:undefined}, {state:"stopped"}, {storage_backend:"nfs-ext4-user-quota"}, {generation:0}, {generation:1.5},
    {token_sha256:undefined}, {token_sha256:digest(b.instance.auth)},
    {uid:other.uid, gid:other.gid, workspace:other.workspace, quota:{filesystem_uuid:other.filesystem_uuid},
      token_sha256:digest(b.instance.auth)}]) {
    const denied = await exchange(issue(a.grant.user_id).form)
    assert.match(denied.text, /workspace_unavailable/)
    assert.equal(denied.headers["set-cookie"], undefined)
  }
  override = undefined
  assert.equal(b.instance.hits,1)

  // Re-reading the live token after a restart must not authenticate an old page.
  c.instance.auth = randomBytes(32).toString("hex")
  await writeFile(c.instance.path,c.instance.auth)
  const before = ensures
  assert.equal((await call(socket, "/openscience-api/session", c.authHeaders)).status,401)
  assert.equal(c.instance.hits,1)
  assert.equal((await call(socket, "/_nexpoly/status", c.authHeaders)).status,401)
  d.instance.reject = true
  assert.equal((await call(socket, "/openscience-api/session", d.authHeaders)).status,401)
  assert.equal(d.instance.hits,2)
  assert.equal(ensures,before)
  assert.match((await exchange(issue(c.grant.user_id).form)).text,/openscience:ready/)
  e.instance.generation++
  assert.match((await exchange(issue(e.grant.user_id).form)).text,/openscience:ready/)
  assert.equal((await call(socket, "/openscience-api/session", e.authHeaders)).status,401)
  assert.equal(e.instance.hits,1)
  e.instance.generation--
  assert.match((await exchange(issue(e.grant.user_id).form)).text,/workspace_unavailable/)
  await rename(f.instance.path,f.instance.path+".old")
  await symlink(f.instance.path+".old",f.instance.path)
  assert.equal((await call(socket, "/openscience-api/session", f.authHeaders)).status,401)
  assert.equal(f.instance.hits,1)

  // A credential can be rotated while disk admission is pending.
  const write = () => call(socket,"/openscience-api/session",{...h.authHeaders,origin:agent},"{}")
  assert.equal((await write()).text,h.grant.user_id)
  h.instance.onWrite = async () => {
    h.instance.auth = randomBytes(32).toString("hex")
    await writeFile(h.instance.path,h.instance.auth)
  }
  assert.equal((await write()).status,401)
  assert.equal(h.instance.hits,2)

  // Low water admits only supervisor-mediated cleanup for the registered owner.
  i.instance.low = true
  const cold = await exchange(issue(i.grant.user_id).form)
  assert.match(cold.text,/openscience:cleanup/)
  const cleanup = {origin:agent,cookie:cold.headers["set-cookie"][0].split(";")[0],
    "x-nexpoly-page":cold.text.match(/"page_context":"([^"]+)"/)[1]}
  assert.equal((await call(socket,"/_nexpoly/status",cleanup)).status,200)
  assert.equal((await call(socket,"/openscience-api/session",cleanup)).status,403)
  assert.deepEqual(JSON.parse((await call(socket,"/api/workspace-cleanup/list",cleanup,"{}")).text),{owner:i.grant.user_id})

  // Revocation closes an already active stream, even without another browser request.
  const request = http.get({socketPath:socket,path:"/openscience-api/event",headers:{...headers,...g.authHeaders},
    agent:false,signal:AbortSignal.timeout(8000)})
  const [stream] = await once(request,"response")
  assert.equal(stream.statusCode,200)
  grants.delete(g.grant.agent_session)
  stream.resume()
  await Promise.race([once(stream,"aborted"),once(request,"error").then(([error])=>{throw error})])
  assert.equal((await call(socket, "/_nexpoly/status", g.authHeaders)).status,401)
  assert.equal((await call(socket, "/openscience-api/session", b.authHeaders)).text,b.grant.user_id)
  const after = ensures
  await rename(join(dir,"authority.sock"), join(dir,"disabled.sock"))
  assert.equal((await call(socket, "/_nexpoly/status", {...b.authHeaders,"x-nexpoly-entry-check":"1"})).status, 503)
  const denied = await exchange(issue(randomUUID()).form)
  assert.match(denied.text, /authority_unavailable/)
  assert.equal(denied.headers["set-cookie"], undefined)
  assert.equal(ensures, after)
})
