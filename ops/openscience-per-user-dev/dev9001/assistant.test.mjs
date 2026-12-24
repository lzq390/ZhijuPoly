// Transport boundary tests. Private Unix listeners deliberately send no model
// or prediction results. Only the disposable browser rehearsal tests inference.
import assert from 'node:assert/strict'
import {randomUUID} from 'node:crypto'
import {once} from 'node:events'
import {mkdtemp, rm, writeFile} from 'node:fs/promises'
import http from 'node:http'
import {join} from 'node:path'
import test from 'node:test'
import {setTimeout as sleep} from 'node:timers/promises'
import {toolRouter} from '../../openscience-m3-dev/tool-router.mjs'
import {services} from '../../openscience-m4-dev/services.mjs'
import {startRouter} from '../m2-router.mjs'

const tool = 'predict_polymer_properties', property = 'Glass transition temperature'
const catalog = [tool, 'polymerize_monomers', 'dft_job_submit', 'dft_job_status', 'dft_job_list', 'dft_job_result']
const model = 'qwen2.5-7b-instruct'

async function waitFor(condition) {
  const deadline = Date.now() + 3000
  while (!condition()) {
    assert.ok(Date.now() < deadline, 'Missing queue transition')
    await sleep(10)
  }
}

async function testPeers(t, observe, mixed = false) {
  const root = await mkdtemp('/tmp/np-asst-')
  t.after(() => rm(root, {recursive:true, force:true}))
  const config = {isolated_tg:true, authority_socket:join(root,'authority.sock'), modelCredential:'test-model',
    gateway_socket:join(root,'gateway.sock'), ingressCredential:'test-ingress', local_queue_owners:2, local_batch_size:1,
    peer_sockets:{a:join(root,'a.sock'), b:join(root,'b.sock')}}
  if (mixed) {
    Object.assign(config, {mixed_gate:true, local_queue_owners:20, local_batch_size:2})
    for (const owner of 'cdefghijklmnopqrst') config.peer_sockets[owner] = join(root, owner + '.sock')
  }
  const events = [], models = [], grants = [], invocations = [], held = []
  const authority = http.createServer((req,res) => {
    assert.equal(req.url,'/internal/openscience/m4/model/v1/chat/completions')
    assert.equal(req.headers.authorization,'Bearer test-model')
    models.push(req.headers['x-m4-handoff'])
    req.resume()
    res.writeHead(200, {'Content-Type':'text/event-stream'})
    res.flushHeaders() // Never complete a turn, wait for the original user's cancellation.
  })
  const gateway = http.createServer(async (req,res) => {
    assert.equal(req.headers.authorization,'Bearer test-ingress')
    const chunks = []
    for await (const chunk of req) chunks.push(chunk)
    const body = JSON.parse(Buffer.concat(chunks))
    if (body.method === 'tools/list') {
      res.end(JSON.stringify({result:{tools:catalog.map(name => ({name}))}}))
    } else {
      invocations.push(body.params)
      if (mixed) held.push(res)
      else res.writeHead(403).end()
    }
  })
  for (const [server, file] of [[authority,config.authority_socket],[gateway,config.gateway_socket]]) {
    server.listen(file)
    await once(server,'listening')
    t.after(() => {server.closeAllConnections();server.close()})
  }
  const validate = async page => {
    if (page.revoked) throw Object.assign(Error('Expired'),{status:401})
  }
  const relay = await services(config, validate, {rehearsalObserver:event => { events.push(event); return observe?.(event) }})
  const router = await toolRouter(config, async (path, grant) => {
    assert.equal(path,'delegations')
    grants.push(grant)
    return {valid_until:Date.now()/1000+60, operation_token:'opaque-test-operation'}
  }, validate, relay, mixed ? {predictionOwners:20, predictionSlots:8} : {predictionOwners:2})
  t.after(() => router.close())
  const accounts = {}
  for (const owner of ['a','b']) {
    const tokenFile = join(root,owner+'.generation')
    await writeFile(tokenFile,owner)
    const page = {user:owner,owner, grant:'grant-'+owner, login:randomUUID(),active:new Set(),route:{tokenFile}}
    const session = 'ses_'+owner, turn = 'msg_'+owner
    accounts[owner] = {page,session,turn,handle:router.begin(page,session,owner)}
  }
  async function call(owner, path, payload, actor = owner, background = false, signal = AbortSignal.timeout(8000)) {
    const {handle,session,turn} = accounts[actor]
    const req = http.request({socketPath:config.peer_sockets[owner], path, method:'POST',
      signal, headers:{authorization:'Bearer '+handle,
        'x-m4-request':randomUUID(),'x-m4-turn':turn,'x-m4-session':session,'x-m4-background':background ? '1' : '0'}})
    const response = once(req,'response')
    req.end(JSON.stringify({session,turn,...payload}))
    const [res] = await response
    const chunks = []
    for await (const chunk of res) chunks.push(chunk)
    return {status:res.statusCode, text:Buffer.concat(chunks).toString()}
  }
  return {call,events,accounts,models,grants,invocations,router,config,relay,held}
}

test('new profile rejects mixed sites, adapter paths, remote capacity and changed model settings', async () => {
  const profile = {environment:'dev-9001', enabled:true, quota_files:true, registry_json:'/run/dev9001/registry.json',
    public_origin:'https://agent.dev.test:9001', parent_origins:['https://app.dev.test:9001'], assistant:true}
  for (const patch of [{assistant:{}}, {m4:{}}, {m3:{}}, {rf_slots:2}, {authority_url:'http://localhost'},
    {public_origin:'https://another.dev.test:9001'}, {parent_origins:['https://parent.dev.test:9001']}])
    await assert.rejects(startRouter({...profile,...patch}),/Invalid 9001 router profile/)
  for (const key of ['m3','m4'])
    await assert.rejects(startRouter({environment:'dev-m1',[key]:{isolated_tg:true}}),/Invalid offline/)
  const config = {isolated_tg:true, local_queue_owners:2, local_batch_size:1,
    authority_socket:'/tmp/authority.sock', modelCredential:'test-model'}
  for (const patch of [{deepseek_capacity_file:'unused'}, {local_batch_size:2}, {authority_socket:'http://localhost'}])
    await assert.rejects(services({...config,...patch},null),/Invalid offline/)
})

test('six-tool gateway exposes only Tg, bound to the actor and single original invocation', async t => {
  const c = await testPeers(t)
  const catalog = await c.call('a','/catalog')
  assert.deepEqual(JSON.parse(catalog.text).tools,[{name:tool}])
  const input = {tool,call:'first',arguments:{smiles:'*CC*',properties:[property]}}
  for (const patch of [{tool:'dft_job_list'}, {tool:'kb_search'}, {arguments:{...input.arguments,owner:'a'}},
    {arguments:{...input.arguments,properties:[property,'Density']}}])
    assert.equal((await c.call('a','/call',{...input,...patch})).status,403)
  assert.equal((await c.call('b','/call',input,'a')).status,401)
  assert.equal((await c.call('a','/call',{...input,turn:'msg_next'})).status,403)
  assert.equal(c.grants.length,0)
  assert.equal((await c.call('a','/call',input)).status,403)
  for (const call of ['first','second'])
    assert.equal((await c.call('a','/call',{...input,call})).status,409)
  assert.equal(c.grants.length,1)
  assert.deepEqual(c.invocations,[{name:tool,arguments:input.arguments}])
})

test('a dropped /call cancels exactly its signed pending prediction, including an abort race', async t => {
  const c = await testPeers(t, undefined, true)
  const input = {tool,call:'first',arguments:{smiles:'*CC*',properties:[property]}}
  const abort = new AbortController()
  const dropped = assert.rejects(c.call('a','/call',input,'a',false,abort.signal), {name:'AbortError'})
  await waitFor(() => c.held.length === 1)
  const first = c.grants[0]
  const other = c.call('b','/call',input)
  await waitFor(() => c.held.length === 2)
  abort.abort()
  await dropped
  await waitFor(() => c.grants.length === 3)
  const {page,session} = c.accounts.a
  c.router.cancelPredictions(page,session)
  for (const res of c.held) res.writeHead(403).end()
  assert.equal((await other).status,403)
  await waitFor(() => page.active.size === 0)
  assert.deepEqual(c.grants.filter(g => g.action === 'cancel'), [{
    action:'cancel',agent_session:page.grant,operation_id:first.operation_id,operation_token:'opaque-test-operation',
  }])
})

test('router shutdown cancels an outstanding mixed delegation once and releases the gateway', async t => {
  const c = await testPeers(t, undefined, true)
  const input = {tool,call:'first',arguments:{smiles:'*CC*',properties:[property]}}
  const pending = assert.rejects(c.call('a','/call',input), {code:'ECONNRESET'})
  await waitFor(() => c.held.length === 1)
  c.router.drain()
  assert.equal(c.grants.length,1)
  c.router.close()
  c.router.close()
  await pending
  await waitFor(() => c.held[0].destroyed && !c.accounts.a.page.active.size)
  assert.deepEqual(c.grants.slice(1), [{
    action:'cancel',agent_session:c.accounts.a.page.grant,operation_id:c.grants[0].operation_id,
    operation_token:'opaque-test-operation',
  }])
})

test('leaving the browser keeps an already delegated prediction alive', async t => {
  const c = await testPeers(t, undefined, true)
  const input = {tool,call:'first',arguments:{smiles:'*CC*',properties:[property]}}
  const response = c.call('a','/call',input)
  await waitFor(() => c.held.length === 1)
  const {page} = c.accounts.a
  page.clientClosed = true
  for (const controller of page.active) controller.abort()
  c.held[0].writeHead(403).end()
  assert.equal((await response).status,403)
  assert.equal(c.grants.length,1)
})

test('a queued model turn cancels before dispatch and a foreign login cannot cancel it', async t => {
  const c = await testPeers(t)
  const path = '/v1/chat/completions'
  assert.equal((await c.call('a',path,{model:'remote'})).status,403)
  const busy = c.call('b',path,{model}).catch(() => undefined)
  await waitFor(() => c.events.some(e => e.phase === 'response'))
  const waiting = c.call('a',path,{model})
  await waitFor(() => c.events.some(e => e.phase === 'queued'))
  const {page,session} = c.accounts.a
  c.router.cancelPredictions({...page,login:randomUUID()},session)
  assert.equal(page.active.size,1)
  const done = c.router.cancelPredictions(page,session,true)
  let rejected = false
  waiting.then(() => { rejected = true })
  await waitFor(() => page.active.size === 0)
  await sleep(20)
  assert.equal(rejected,false)
  assert.equal((await c.call('a',path,{model},'a',true)).status,409)
  done()
  assert.equal((await waiting).status,401)
  assert.equal((await c.call('a',path,{model})).status,409)
  assert.equal((await c.call('a',path,{model},'a',true)).status,409)
  assert.equal(page.active.size,0)
  c.router.cancelPredictions(c.accounts.b.page,c.accounts.b.session)
  await busy
  await waitFor(() => c.accounts.b.page.active.size === 0)
  assert.deepEqual(c.models,['grant-b'])
  assert.ok(c.events.every(e => /^[0-9a-f]{16}$/.test(e.turn) && /^[0-9a-f]{16}$/.test(e.session)))
  assert.equal(c.events.filter(e => e.phase === 'leave').length,2)
})

test('a revoked waiting member loses the stream when the occupied slot opens', async t => {
  const c = await testPeers(t)
  const path = '/v1/chat/completions'
  const busy = c.call('b',path,{model}).catch(() => undefined)
  await waitFor(() => c.events.some(e => e.phase === 'response'))
  const waiting = c.call('a',path,{model})
  await waitFor(() => c.events.some(e => e.phase === 'queued'))
  c.accounts.a.page.revoked = true
  c.router.cancelPredictions(c.accounts.b.page,c.accounts.b.session)
  await busy
  assert.equal((await waiting).status,401)
  assert.equal((await c.call('a',path,{model},'a',true)).status,401)
  assert.deepEqual(c.models,['grant-b'])
})

test('an abort releases the model place even while the private observer holds response forwarding', async t => {
  const barrier = Promise.withResolvers()
  t.after(() => barrier.resolve())
  let held
  const c = await testPeers(t, event => {
    if (event.phase === 'response' && !held) {
      held = event.request
      return barrier.promise
    }
  })
  const path = '/v1/chat/completions'
  const busy = c.call('b',path,{model}).catch(() => undefined)
  await waitFor(() => held)
  const next = c.call('a',path,{model}).catch(() => undefined)
  await waitFor(() => c.events.some(e => e.phase === 'queued'))
  c.router.cancelPredictions(c.accounts.b.page,c.accounts.b.session)
  await waitFor(() => c.events.some(e => e.phase === 'response' && e.request !== held))
  assert.ok(c.events.some(e => e.phase === 'leave' && e.request === held))
  assert.equal(c.accounts.b.page.active.size,0)
  assert.deepEqual(c.models,['grant-b','grant-a'])
  c.router.cancelPredictions(c.accounts.a.page,c.accounts.a.session)
  await Promise.all([busy,next])
})
