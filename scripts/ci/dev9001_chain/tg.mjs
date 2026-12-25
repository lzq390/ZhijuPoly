// Explicit, same-origin test client. No prompt, message, assistant-secret transfer or external inference.
import assert from 'node:assert/strict'
import {createHash, randomUUID} from 'node:crypto'
import {prefix} from './origins.mjs'
import {writeFileSync} from 'node:fs'

const property = 'Glass transition temperature'
const inputs = ['CC'.repeat(84), 'CCO'.repeat(56)]
// Public baseline from scripts/tests/fixtures/station-rf-reference.json. Never supplied to the server.
const reference = [75.46383333333334, 69.10529333333336]
const uuid = /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/
const sha = value => createHash('sha256').update(value).digest('hex')
let saved, revoked = false

async function authorized({probe, key}, active = true) {
  // Force a fresh authority check. The dev router also checks the active
  // workspace generation and transport credential for this exact page.
  const result = await probe.evaluate(async ({id,prefix}) => {
    const r = await fetch(prefix + '/_nexpoly/status', {cache:'no-store', redirect:'error',
      headers:{'X-Nexpoly-Page':id, 'X-Nexpoly-Entry-Check':'1'}})
    return r.ok && (await r.json()).authorized !== true ? 0 : r.status
  }, {id:key,prefix})
  assert.equal(result, active ? 200 : 401)
}

async function workspace({frame, key}, method, path, data) {
  return frame.evaluate(async ({key, method, path, data, prefix}) => {
    if (history.state.npPage !== key) throw Error('Assistant page changed')
    const query = new URLSearchParams({directory:'/openscience/files/general'})
    if (method === 'GET' && path === '/file/content') query.set('path', data.path)
    const init = {method, cache:'no-store', redirect:'error'}
    if (method !== 'GET') {
      init.headers = {'Content-Type':'application/json'}
      init.body = JSON.stringify(data)
    }
    const r = await fetch(prefix + '/openscience-api' + path + '?' + query, init)
    if (!r.ok) throw Error('Assistant session or receipt failed ' + r.status)
    if (method === 'GET' || method === 'POST') return r.json()
  }, {key, method, path, data, prefix})
}

// Prepare the real portal identity independently in each browser. Return a
// handle to a one-shot closure, never a CSRF token or a serialized credential.
async function preparePrediction(account, index, handoff, active = true, queue = null) {
  const {page, owner, loginId} = account
  return page.evaluateHandle(async ({owner, loginId, handoff, smiles, property, active, queue, submissionKey}) => {
    const init = {credentials:'same-origin', cache:'no-store', redirect:'error'}
    const state = await (await fetch('/api/v1/auth/session', init)).json()
    if (!state.authenticated || state.user.id !== owner || state.session_id !== loginId ||
        state.account_type !== 'member' || state.capabilities['openscience.use'] !== true ||
        state.capabilities['openscience.private'] !== active || !state.csrf_token) {
      throw Error('Unexpected portal identity or grant')
    }
    const submission = {...init, method:'POST', headers:{
      'Content-Type':'application/json', 'X-CSRF-Token':state.csrf_token,
      'X-Session-Context':loginId, 'Idempotency-Key':submissionKey,
      'X-Dev9001-Tg-Handoff':handoff,
      ...(queue && {'X-Prediction-Request-Id':queue.rf_id}),
    }, body:JSON.stringify({smiles, properties:[property]})}
    let submitted = false
    return async command => {
      if (queue && command) {
        const {method,id} = command
        if (!['GET','DELETE'].includes(method) || (method === 'DELETE' && id !== queue.rf_id))
          throw Error('Unexpected queue command')
        const response = await fetch('/api/v1/predict/queue/' + encodeURIComponent(id), {...init, method,
          signal:AbortSignal.timeout(8000), headers:{'X-CSRF-Token':state.csrf_token,
            'X-Session-Context':loginId,'X-Dev9001-Tg-Handoff':handoff}})
        const data = await response.json()
        return {status:response.status, state:data.state, partial:data.partial, position:data.position,
          metered:[...response.headers.keys()].some(h => h.startsWith('x-usage-'))}
      }
      if (submitted) throw Error('Tg request already submitted')
      submitted = true
      const start = performance.now()
      let r, body
      try {
        r = await fetch('/api/v1/predict', submission)
        body = await r.json()
      } catch {
        if (!queue) throw Error('Prediction request or JSON failed')
        return {status:r?.status ?? 0,code:r ? 'invalid_response' : 'request_failed'}
      }
      const end = performance.now()
      const timings = Object.fromEntries(Object.entries(body).filter(([key]) => key.endsWith('_ms')))
      return {status:r.status, value:body.predictions?.[property],
        code:typeof body.detail === 'string' ? body.detail : body.detail?.code,
        operation:r.headers.get('x-usage-operation-id'), request:r.headers.get('x-usage-request-id'),
        state:r.headers.get('x-usage-state'), replay:r.headers.has('x-usage-replayed'),
        metered:[...r.headers.keys()].some(h => h.startsWith('x-usage-')),
        start:performance.timeOrigin + start, end:performance.timeOrigin + end, timings, elapsed_ms:end - start}
    }
  }, {owner, loginId, handoff, smiles:inputs[index % inputs.length], property, active, queue,
    submissionKey:queue?.key ?? 'tg-' + randomUUID()})
}

async function release(handle) {
  try {
    return await handle.evaluate(submit => submit())
  } finally {
    await handle.dispose()
  }
}

async function denied(account, index, handoff, active = true) {
  const result = await release(await preparePrediction(account, index, handoff, active))
  assert.equal(result.status, 403)
  assert.ok(!result.metered && result.code === 'workspace_denied' && result.value === undefined)
}

async function session(account, row) {
  const chat = await workspace(account, 'GET', '/session/' + row.id)
  assert.ok(chat.id === row.id && chat.title === row.title)
}

async function begin(account) {
  await authorized(account)
  const title = 'Tg · ' + randomUUID()
  const {id} = await workspace(account, 'POST', '/session', {title})
  assert.ok(/^ses_[a-zA-Z0-9_-]+$/.test(id))
  const row = {id, title, owner:account.owner, login:account.loginId, handoff:account.handoffId}
  await session(account, row)
  return row
}

async function submit(account, index) {
  await authorized(account)
  const result = await release(await preparePrediction(account, index, saved[index].handoff))
  await writeResult(account, index, result)
  return {tg_celsius:result.value, elapsed_ms:Math.round(result.elapsed_ms)}
}

async function writeResult(account, index, result, row = saved[index], path = 'tg-receipt.json') {
  const {status, operation, request, state, replay, value} = result
  assert.ok(account.owner === row.owner && account.loginId === row.login && account.handoffId === row.handoff)
  assert.equal(status, 200)
  assert.ok(uuid.test(operation) && uuid.test(request) && operation !== request && !replay && state === 'succeeded')
  assert.ok(Number.isFinite(value) && Math.abs(value - reference[index % reference.length]) < 1e-9)
  await authorized(account)
  await session(account, row)
  // The title is visible in the session list. The full receipt stays on the owner's
  // own data volume. All accounts deliberately use the same relative file name.
  row.title = 'Tg ' + value.toFixed(3) + ' °C · ' + operation
  row.receipt = JSON.stringify({session:row.id, property, value, unit:'°C', operation, request, state})
  row.digest = sha(operation + '/' + request)
  await workspace(account, 'PATCH', '/session/' + row.id, {title:row.title})
  await workspace(account, 'PUT', '/file/content', {path, content:row.receipt})
}

// One closure per authenticated browser, kept alive for native queue checks
// while the original prediction POST is still waiting for its response.
export async function preparePortal(account,index) {
  const row = await begin(account)
  const queue = {key:'tg-' + randomUUID(), rf_id:randomUUID()}
  const handle = await preparePrediction(account,index,row.handoff,true,queue)
  return {account,index,row,handle,...queue}
}

export async function portalCommand(portal,method,id=portal.rf_id) {
  assert.ok(uuid.test(id))
  const reply = await portal.handle.evaluate((submit,command) => submit(command),{method,id})
  assert.ok(!reply.metered)
  return reply
}

export async function finishPortal(portal, wave, cancelled = false) {
  const {account,index,row,key,rf_id} = portal
  const result = await portal.post
  portal.result = result
  const {operation,request,status,code,value,metered,replay} = result
  const receipt = {operation,request,key,rf_id}
  if (cancelled) {
    assert.equal(status,409)
    assert.ok(code === 'prediction_cancelled' && !replay && value === undefined)
    if (index === 10) assert.ok(!metered && operation === null && request === null)
    else assert.ok(index === 6 && metered && uuid.test(operation) && uuid.test(request) &&
      operation !== request && result.state === 'released')
    return receipt
  }
  const path = 'tg-' + wave + '-receipt.json'
  await writeResult(account,index,result,row,path)
  await session(account,row)
  assert.ok((await workspace(account,'GET','/file/content',{path})).content === row.receipt)
  return {...receipt,tg_sha256:sha(value.toFixed(6))}
}

async function denySession(account, other) {
  const foreign = await account.frame.evaluate(async ({id,prefix}) => {
    const query = new URLSearchParams({directory:'/openscience/files/general'})
    return (await fetch(prefix + '/openscience-api/session/' + id + '?' + query, {redirect:'error'})).status
  }, {id:other.id,prefix})
  assert.equal(foreign, 404)
}

async function readBack(account, index) {
  const row = saved[index], other = saved[(index + 1) % saved.length]
  assert.ok(account.owner === row.owner)
  await authorized(account)
  await session(account, row)
  const list = await workspace(account, 'GET', '/session')
  assert.ok(list.some(s => s.id === row.id && s.title === row.title))
  assert.ok(!list.some(s => saved.some(r => r !== row && (s.id === r.id || s.title === r.title))))
  await denySession(account, other)
  const file = await workspace(account, 'GET', '/file/content', {path:'tg-receipt.json'})
  assert.ok(file.content === row.receipt)
}

function saveReceipts() {
  const receipts_sha256 = saved.map(row => row.digest)
  assert.ok(receipts_sha256.every(Boolean) && new Set(receipts_sha256).size === saved.length)
  writeFileSync('/run/dev9001/tg-receipts.json', JSON.stringify({receipts_sha256}), {flag:'wx', mode:0o600})
}

export async function checkTg(stage, pair) {
  assert.ok(pair.length === 2 && pair[0].owner !== pair[1].owner)
  const [a, b] = pair
  if (stage === 'active') {
    assert.ok(!saved)
    saved = await Promise.all(pair.map(begin))
    assert.ok(saved[0].id !== saved[1].id)
    await Promise.all(pair.map((account, i) => denied(account, i, saved[1-i].handoff)))
    const measured = await Promise.all(pair.map(submit))
    await Promise.all(pair.map(readBack))
    const receipts_sha256 = saved.map(row => row.digest)
    assert.ok(receipts_sha256[0] !== receipts_sha256[1])
    console.log('AB Tg', JSON.stringify({measured, receipts_sha256, crossed_grants_denied:2}))
  } else if (stage === 'revoked') {
    assert.ok(!revoked && a.loginId === saved[0].login && b.loginId === saved[1].login)
    await authorized(a, false)
    await denied(a, 0, saved[0].handoff, false)
    await readBack(b, 1)
    revoked = true
    console.log('AB Tg revoked A denied before metering, B session and receipt intact')
  } else {
    assert.ok(stage === 'restored' && revoked)
    await Promise.all(pair.map(async (account, i) => {
      assert.ok(account.loginId !== saved[i].login && account.handoffId !== saved[i].handoff)
      await denied(account, i, saved[i].handoff)
      await readBack(account, i)
    }))
    saveReceipts()
    console.log('AB Tg restored both sessions and receipts, previous grants denied')
  }
}

function quantiles(values) {
  assert.ok(values.length === 20 && values.every(t => Number.isFinite(t) && t >= 0))
  const sorted = [...values].sort((a,b) => a-b)
  const nearest = p => Math.round(sorted[Math.ceil(sorted.length * p) - 1] * 100) / 100
  return {p50:nearest(.5), p95:nearest(.95), max:nearest(1)}
}

export async function checkTwenty(stage, accounts) {
  assert.equal(accounts.length, 20)
  for (const key of ['owner', 'loginId', 'handoffId', 'key']) {
    assert.ok(accounts.every(a => a[key]) && new Set(accounts.map(a => a[key])).size === 20)
  }
  if (stage === 'active') {
    assert.ok(!saved)
    const prepare = performance.now()
    saved = await Promise.all(accounts.map(begin))
    assert.equal(new Set(saved.map(row => row.id)).size, 20)
    await Promise.all(accounts.map((a, i) => denied(a, i, saved[(i + 1) % accounts.length].handoff)))
    // The adjacent pair is checked during receipt readback. Check the other 18
    // directions before timing the actual prediction phase, at most 20 in flight.
    await Promise.all(accounts.map(async (a,i) => {
      for (let j=2; j<accounts.length; j++) await denySession(a,saved[(i+j)%accounts.length])
    }))
    const handles = await Promise.all(accounts.map(async (a, i) => {
      await authorized(a)
      await session(a, saved[i])
      return preparePrediction(a, i, saved[i].handoff)
    }))

    // Barrier: every real page is ready before any sends its authorized POST.
    // Concurrent HTTP overlap is measured, independently of the 8-slot limit.
    const launch = performance.now()
    const rows = await Promise.all(accounts.map(async (account, i) => {
      const result = await release(handles[i])
      const write = performance.now()
      await writeResult(account, i, result)
      const read = performance.now()
      await readBack(account, i)
      const end = performance.now()
      return {...result, write_ms:read-write, read_ms:end-read, total_ms:end-launch}
    }))
    const wall = performance.now() - launch
    const starts = rows.map(r => r.start), ends = rows.map(r => r.end)
    const overlap = Math.min(...ends) - Math.max(...starts)
    assert.ok(overlap > 0, 'Expected overlapping HTTP requests from all 20 owners')
    assert.equal(new Set(rows.map(r => r.operation)).size, 20)
    assert.equal(new Set(rows.map(r => r.request)).size, 20)
    console.log('TWENTY Tg', JSON.stringify({succeeded:20, crossed_grants_denied:20, foreign_sessions_denied:380,
      prepare_ms:Math.round(launch-prepare), start_spread_ms:Math.round(Math.max(...starts) - Math.min(...starts)),
      http_overlap_ms:Math.round(overlap), wall_ms:Math.round(wall)}))
    // Native RF fields are nested measurements. Do not add them as independent durations.
    const aggregate = fields => Object.fromEntries(fields.map(key => [key, quantiles(rows.map(r => r.timings[key]))]))
    console.log('TWENTY Tg HTTP', JSON.stringify({http_ms:quantiles(rows.map(r => r.elapsed_ms)),
      ...aggregate(['query_time_ms','queue_wait_ms','execution_ms','authorization_ms','metering_ms'])}))
    console.log('TWENTY Tg RF', JSON.stringify({...aggregate(['dispatch_hold_ms','compute_queue_ms','compute_slot_ms',
      'feature_slot_ms']), forest_slot_ms:quantiles(rows.map(r => r.timings.compute_slot_ms - r.timings.feature_slot_ms))}))
    console.log('TWENTY Tg workspace', JSON.stringify({write_ms:quantiles(rows.map(r => r.write_ms)),
      read_ms:quantiles(rows.map(r => r.read_ms)), total_ms:quantiles(rows.map(r => r.total_ms))}))
    return
  }
  assert.ok(stage === 'revoked' && !revoked && saved?.length === 20)
  assert.ok(accounts.every((a, i) => a.owner === saved[i].owner && a.loginId === saved[i].login &&
    a.handoffId === saved[i].handoff))
  await authorized(accounts[0], false)
  await denied(accounts[0], 0, saved[0].handoff, false)
  await Promise.all(accounts.slice(1).map((a, i) => readBack(a, i + 1)))
  revoked = true
  saveReceipts()
  console.log('TWENTY Tg revoked A denied before metering, 19 sessions and receipts intact')
}
