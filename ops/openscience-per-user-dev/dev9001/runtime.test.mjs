// Only temporary Unix sockets. Map the fixed release paths to a per-test
// filesystem so a developer's actual /run/dev9001 is never consulted.
import assert from "node:assert/strict"
import {createHash, randomBytes, randomUUID} from "node:crypto"
import {once} from "node:events"
import fs from "node:fs"
import fsp from "node:fs/promises"
import {syncBuiltinESMExports} from "node:module"
import net from "node:net"
import test from "node:test"
import {startRouter} from "../m2-router.mjs"
import {dev9001Transport, prepareLoginTheme} from "./router.mjs"
import {gatewayRuntime, requireTg} from "../../capability-gateway-per-user-dev/dev9001.mjs"
import {toolRouter} from "../../openscience-m3-dev/tool-router.mjs"
import {services} from "../../openscience-m4-dev/services.mjs"

const dir = "/run/dev9001", base = dir + "/assistant"
const parent = "https://app.dev.example.org:9001", agent = "https://agent.dev.example.org:9001"
const config = {enabled:true, environment:"dev-9001", assistant:true, mixed_gate:true,
  public_origin:agent, parent_origins:[parent], ui_root:"/srv/dev9001/assistant-ui", quota_files:true, registry_json:dir + "/plan.json",
  supervisor_socket:dir + "/workspaces/supervisor.sock", service_token_file:dir + "/router.key"}
const gateway = {
  OPENSCIENCE_M3_AUTH_SOCKET: dir + "/authority.sock",
  OPENSCIENCE_M3_GATEWAY_SOCKET: base + "/gateway/gateway.sock",
  OPENSCIENCE_M3_INGRESS_KEY_FILE: base + "/ingress.key",
  OPENSCIENCE_M3_GATEWAY_KEY_FILE: dir + "/gateway.key",
}
const secret = () => randomBytes(32).toString("base64url")

function runtimeEnv(t, extra = {}) {
  const env = {...process.env}
  for (const k of Object.keys(env))
    if (/^(DEV9001_|OPENSCIENCE_|M3_|M4_|NEXPOLY_CAPACITY20_)/.test(k)) delete env[k]
  t.mock.property(process, "env", {...env, NEXPOLY_DEV9001_RUNTIME:"1", OPENSCIENCE_DEV9001_PARENT_ORIGIN:parent,
    OPENSCIENCE_DEV9001_AGENT_ORIGIN:agent, ...extra})
}

async function fixture(t) {
  const tmp = await fsp.mkdtemp("/tmp/d9.")
  const local = path => typeof path === "string" && path.startsWith(dir) ? tmp + path.slice(dir.length) : path
  const canonical = path => path.startsWith(tmp) ? dir + path.slice(tmp.length) : path
  const servers = []
  t.after(async () => {
    t.mock.restoreAll()
    syncBuiltinESMExports()
    await Promise.all(servers.map(server => new Promise(resolve => server.close(resolve))))
    await fsp.rm(tmp, {recursive:true,force:true})
  })
  // A root CI runner must also exercise the production non-root checks.
  const uid = process.getuid()
  const owner = stat => {
    if (uid === 0 && stat.uid === 0) stat.uid = 999
    return stat
  }
  if (uid === 0) t.mock.method(process, "getuid", () => 999)
  let network = "first\nsecond\n lo: 0\n"
  for (const [api, methods] of [[fs, ["lstatSync","realpathSync","readFileSync","openSync","fstatSync"]],
                                  [fsp, ["lstat","realpath","readFile","open"]]]) {
    for (const method of methods) {
      const fn = api[method]
      t.mock.method(api, method, (path,...args) => {
        if (path === "/proc/net/dev") return network
        const value = fn(local(path),...args)
        if (method === "realpathSync") return canonical(value)
        if (method === "realpath") return value.then(canonical)
        if (method === "lstatSync" || method === "fstatSync") return owner(value)
        if (method === "lstat") return value.then(owner)
        if (method === "open" && uid === 0) return value.then(file => {
          const stat = file.stat.bind(file)
          file.stat = async () => owner(await stat())
          return file
        })
        return value
      })
    }
  }
  syncBuiltinESMExports()
  const write = (path, value) => fsp.writeFile(local(path),value,{mode:0o600})
  for (const path of ["workspaces","assistant","assistant/gateway","assistant/peers"])
    await fsp.mkdir(tmp + "/" + path,{mode:0o700})
  for (const path of [config.supervisor_socket,gateway.OPENSCIENCE_M3_AUTH_SOCKET,gateway.OPENSCIENCE_M3_GATEWAY_SOCKET]) {
    const server = net.createServer()
    servers.push(server)
    server.listen(local(path))
    await once(server, "listening")
  }
  const keys = {router:secret(), model:secret(), ingress:secret(), gateway:secret()}
  for (const [name, path] of Object.entries({router:config.service_token_file, model:base + "/model.key",
    ingress:gateway.OPENSCIENCE_M3_INGRESS_KEY_FILE, gateway:gateway.OPENSCIENCE_M3_GATEWAY_KEY_FILE}))
    await write(path,keys[name] + "\n")
  const plan = {environment:config.environment, deployment:randomBytes(16).toString("hex"),
    backing_uuid:randomUUID(), low_mib:1, recover_mib:2, max_active:20, owners:{}}
  for (const [i, role] of [..."abcdefghijklmnopqrstu"].entries()) {
    const workspace = randomBytes(16).toString("hex")
    plan.owners[role] = {environment:config.environment, user_id:randomUUID(), workspace,
      uid:210000+i, gid:210000+i, filesystem_uuid:randomUUID()}
    if (role !== "u") {
      const path = local(base + "/peers/" + workspace)
      await fsp.mkdir(path)
      await fsp.chmod(path,0o711)
    }
  }
  const pin = async data => {
    const raw = JSON.stringify(data) + "\n"
    await write(config.registry_json,raw)
    process.env.NEXPOLY_DEV9001_REGISTRY_SHA256 = createHash("sha256").update(raw).digest("hex")
  }
  await pin(plan)
  return {keys, plan, pin, write, external:() => {network += " eth0: 0\n"}}
}

test("runtime enforces real sibling origins, fixed UDS and separate launch options", async t => {
  runtimeEnv(t)
  for (const change of [{assistant:false}, {mixed_gate:undefined}, {socket_dir:"/tmp/dev9001"},
    {registry_json:dir + "/other"}, {service_token_file:dir + "/gateway.key"}, {ui_root:dir},
    {parent_origins:[agent]}, {public_origin:"https://other.dev.example.org:9001"}])
    await assert.rejects(startRouter({...config,...change}), /Invalid 9001 runtime/)
  await assert.rejects(startRouter({...config,environment:"dev-m1"}),/runtime entry/)
  await assert.rejects(startRouter(config,async () => ({})),/runtime entry/)
  await assert.rejects(startRouter(config,undefined,() => {}),/runtime entry/)
  for (const name of ["DEV9001_DISPOSABLE_CI","DEV9001_CHAIN_ASSISTANT","OPENSCIENCE_M3_OVERLAY","M4_LOCAL_MODEL"]) {
    process.env[name] = "1"
    await assert.rejects(startRouter(config), /Invalid 9001 runtime/)
    delete process.env[name]
  }
  for (const domain of ["test","invalid","localhost"]) {
    const public_origin = process.env.OPENSCIENCE_DEV9001_AGENT_ORIGIN = "https://agent.dev." + domain + ":9001"
    const parent = process.env.OPENSCIENCE_DEV9001_PARENT_ORIGIN = "https://app.dev." + domain + ":9001"
    await assert.rejects(startRouter({...config,public_origin,parent_origins:[parent]}),/Invalid 9001 runtime/)
  }
  process.env.NEXPOLY_DEV9001_RUNTIME = "0"
  await assert.rejects(startRouter(config),/router profile/)
})

test("runtime prepares the pinned synchronous login hook exactly once", async () => {
  const index = Buffer.from('<head><script src="/openscience-theme-preload.js"></script></head>')
  const theme = Buffer.from("/* upstream theme */")
  const script = await fsp.readFile(new URL("../login-ready.js", import.meta.url))
  const digest = bytes => createHash("sha256").update(bytes).digest("hex")
  const pins = {index:digest(index), theme:digest(theme)}
  const suffix = Buffer.concat([Buffer.from("\n// NexPoly isolated login preparation\n"),script])
  const expected = Buffer.concat([theme,suffix])
  for (const input of [theme,expected])
    assert.deepEqual(prepareLoginTheme(index,input,script,pins),expected)
  for (const input of [Buffer.from("changed"), Buffer.concat([expected,suffix]), Buffer.concat([expected,Buffer.from("stale")])])
    assert.throws(() => prepareLoginTheme(index,input,script,pins),/Unexpected 9001 login/)
  assert.throws(() => prepareLoginTheme(Buffer.from("<head>"),theme,script,pins),/login UI release/)
  assert.throws(() => prepareLoginTheme(index,theme,Buffer.alloc(0),pins),/login UI release/)
})

test("runtime requires the raw pinned plan, twenty private peers and independent identities", async t => {
  runtimeEnv(t)
  const {keys, plan, write, pin, external} = await fixture(t)
  const edge = await dev9001Transport(config)
  assert.equal(typeof edge.loginTheme,"function")
  assert.equal(edge.authorityCredential(),keys.router)
  assert.equal(edge.listener,dir + "/router.sock")
  assert.equal(edge.assistant.gateway_socket,gateway.OPENSCIENCE_M3_GATEWAY_SOCKET)
  assert.equal(edge.assistant.authority_socket,gateway.OPENSCIENCE_M3_AUTH_SOCKET)
  assert.equal(edge.assistant.local_queue_owners,20)
  assert.equal(edge.assistant.local_batch_size,2)
  assert.equal(edge.assistant.ingressCredential,keys.ingress)
  assert.equal(edge.assistant.modelCredential,keys.model)
  assert.equal(edge.assistant.isolated_tg,true)
  assert.equal(edge.assistant.mixed_gate,true)
  assert.equal(Object.keys(edge.assistant.peer_sockets).length,20)
  assert.equal(edge.registered(plan.owners.t.user_id),true)
  assert.equal(edge.registered(plan.owners.u.user_id),false)
  assert.equal(edge.assistant.peer_sockets[plan.owners.u.user_id],undefined)
  const model = await services(edge.assistant, async () => {})
  for (const patch of [{authority_socket:"/tmp/other"}, {local_queue_owners:2,local_batch_size:1},
    {local_batch_size:1}, {deepseek_capacity_file:"/tmp/external"}])
    await assert.rejects(services({...edge.assistant,...patch},async () => {}),/model/)
  await assert.rejects(services(edge.assistant,async () => {},{rehearsalObserver:() => {}}),/model/)
  await assert.rejects(toolRouter(edge.assistant,null,null,model,{predictionOwners:20,predictionSlots:7}),/shared RF/)
  for (const patch of [{mixed_gate:false}, {gateway_socket:"/tmp/other"}])
    await assert.rejects(toolRouter({...edge.assistant,...patch},null,null,model,
      {predictionOwners:20,predictionSlots:8}),/shared RF/)
  await write(config.registry_json, JSON.stringify(plan))
  await assert.rejects(dev9001Transport(config), /registry digest/)
  const {a,b} = plan.owners
  await pin({...plan,max_active:2,owners:{a,b}})
  await assert.rejects(dev9001Transport(config), /20 registered/)
  await pin(plan)
  await write(config.service_token_file, keys.ingress)
  await assert.rejects(dev9001Transport(config), /independent/)
  await write(config.service_token_file, keys.router)
  external()
  await assert.rejects(dev9001Transport(config), /offline network/)
})

test("runtime gateway is offline, only accepts single Tg and pins both role keys", async t => {
  runtimeEnv(t, gateway)
  const {keys, write, external} = await fixture(t)
  const service = gatewayRuntime()
  assert.equal(service.parent, parent)
  assert.equal(service.credential("OPENSCIENCE_M3_GATEWAY_KEY_FILE"),keys.gateway)
  assert.equal(service.credential("OPENSCIENCE_M3_INGRESS_KEY_FILE"),keys.ingress)
  assert.throws(() => service.credential("model"))
  const args = {smiles:"*CC*",properties:["Glass transition temperature"]}
  requireTg("predict_polymer_properties",args)
  for (const change of [{smiles:" "}, {properties:["density"]}, {properties:args.properties.concat(args.properties)}, {extra:true}])
    assert.throws(() => requireTg("predict_polymer_properties",{...args,...change}),/Tg/)
  assert.throws(() => requireTg("dft_job_list",args),/Tg/)
  for (const key of [...Object.keys(gateway),"OPENSCIENCE_DEV9001_AGENT_ORIGIN","DEV9001_CHAIN_PROFILE"]) {
    const previous = process.env[key]
    process.env[key] = "bad"
    assert.throws(gatewayRuntime,/profile/)
    if (previous === undefined) delete process.env[key]
    else process.env[key] = previous
  }
  await write(gateway.OPENSCIENCE_M3_GATEWAY_KEY_FILE,keys.ingress)
  assert.throws(gatewayRuntime,/independent/)
  external()
  assert.throws(gatewayRuntime,/offline/)
  process.env.NEXPOLY_DEV9001_RUNTIME = "0"
  assert.equal(gatewayRuntime(),null)
})

test("only an explicitly configured HTTP router accepts the fixed 9001 host", async t => {
  const ip = "http://114.214.255.154:9001"
  const settings = {OPENSCIENCE_DEV9001_PARENT_ORIGIN:ip, OPENSCIENCE_DEV9001_AGENT_ORIGIN:ip}
  runtimeEnv(t, settings)
  const {plan} = await fixture(t)
  const http = {...config,http_dev:true,public_origin:ip,parent_origins:[ip]}
  await assert.rejects(dev9001Transport(http), /Invalid 9001 runtime/)
  process.env.OPENSCIENCE_DEV9001_HTTP = "1"
  await assert.rejects(dev9001Transport({...http,http_dev:false}), /HTTP profile/)
  const router = await dev9001Transport(http)
  assert.ok(router.registered(plan.owners.a.user_id))
  assert.ok(!router.registered(plan.owners.u.user_id))
  assert.equal(router.assistant.local_queue_owners,20)
  const host = new URL(ip).host
  const accepts = changes => router.accepts({headersDistinct:{
    host:[host],"x-forwarded-host":[host],"x-forwarded-port":["9001"],"x-forwarded-proto":["http"],
    "x-real-ip":["127.0.0.1"],"x-forwarded-for":["127.0.0.1"],...changes,
  }})
  assert.ok(accepts({}))
  for (const change of [{host:[host,host]},{"x-forwarded-proto":["https"]},{"x-forwarded-port":["9011"]}])
    assert.ok(!accepts(change))
  Object.assign(process.env,gateway)
  assert.equal(gatewayRuntime().parent,ip)
  for (const value of ["0", "true", "http"]) {
    process.env.OPENSCIENCE_DEV9001_HTTP = value
    assert.throws(gatewayRuntime, /profile/)
  }
})
