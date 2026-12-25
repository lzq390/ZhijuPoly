// Browser driver for the offline shared RF pool. The external runner observes
// the actual RF admission/forest boundaries before acknowledging each signal.
import assert from 'node:assert/strict'
import {writeFileSync} from 'node:fs'
import {predictionWorkload} from '../openscience_model_queue_status.mjs'
import {installGuard, checkGuard, prepare, send, finish, verifyDispatch, history,
  checkQuestion, cancel, native, waitUntil} from './assistant.mjs'
import {prefix} from './origins.mjs'
import {preparePortal, portalCommand, finishPortal} from './tg.mjs'

const isAssistant = row => row.assistant
const sessionId = row => isAssistant(row) ? row.session : row.row.id
const keyPair = ({session,turn}) => ({session,turn})

async function collect(rows, phase, action) {
  const outcomes = await Promise.allSettled(rows.map(action))
  const failures = outcomes.flatMap((outcome,i) => {
    if (outcome.status === 'fulfilled') return []
    const row = rows[i], error = outcome.reason
    const status = row.result?.status
    const code = row.result?.code
    return [{index:row.index,channel:isAssistant(row) ? 'assistant' : 'portal',stage:row.phase ?? phase,
      ...(Number.isInteger(status) && {status}),
      ...(['user_capacity','channel_capacity','prediction_queue_timeout','request_failed','invalid_response',
        'prediction_authorization_unavailable','usage_metering_unavailable','usage_entitlements_unavailable',
        'usage_policy_unavailable','usage_result_unconfirmed'].includes(code) && {code}),
      at:String(error?.stack).match(/(?:mixed|assistant|tg)\.mjs:\d+:\d+/)?.[0],
      category:status === 429 ? 'capacity_refused' :
        error?.name === 'AssertionError' ? 'assertion' : error?.name === 'TimeoutError' ? 'timeout' : 'unexpected'}]
  })
  if (failures.length) {
    console.error('Mixed browser failures', JSON.stringify({phase,failures}))
    throw Error('Mixed wave incomplete')
  }
}

async function prepared(accounts, measure, select = i => i < 6) {
  const rows = accounts.map((account,index) => ({account,index,assistant:select(index)}))
  await collect(rows,'prepare',async row => {
    const {account,index} = row
    Object.assign(row,isAssistant(row) ?
      await prepare(account,predictionWorkload(String.fromCharCode(97 + index)),measure) :
      await preparePortal(account,index))
  })
  assert.equal(new Set(rows.map(sessionId)).size,20)
  await collect(rows,'foreign_session',row =>
    native(row.account,'/session/' + sessionId(rows[(row.index+1)%20]),404))
  return rows
}

function startPortal(row) {
  assert.ok(!row.post)
  row.post = row.handle.evaluate(submit => submit())
  // Controlled requests intentionally outlive several barriers. finishPortal
  // always awaits this same promise and propagates any failure.
  row.post.catch(() => {})
}

async function complete(row,observer,wave) {
  if (isAssistant(row)) {
    await finish(row,observer)
    row.proof = {...keyPair(row),call:row.call,tg_sha256:row.tg_sha256}
  } else row.proof = await finishPortal(row,wave)
}

// Browser-level overlap only. It includes model generation before/after an
// assistant's tool call and is independent of the actual RF worker intervals.
function sameOwnerInFlight(rows) {
  const edges = []
  const overlap_ms = rows.filter(isAssistant).map(assistant => {
    const portal = rows.find(row => !isAssistant(row) && row.index === assistant.index)
    assert.ok(portal && portal.account === assistant.account)
    const {start,end} = portal.result
    const {clicked,elapsed} = assistant
    if (![start,end,clicked,elapsed].every(Number.isFinite)) return null
    const left = Math.max(start,clicked), right = Math.min(end,clicked + elapsed)
    if (left >= right) return 0
    edges.push([left,1],[right,-1])
    return right-left
  })
  let current = 0, peak = 0
  for (const [,change] of edges.sort((a,b) => a[0]-b[0] || a[1]-b[1])) {
    current += change
    peak = Math.max(peak,current)
  }
  assert.equal(current,0)
  return {observed:overlap_ms.filter(Number.isFinite).length,
    owners:overlap_ms.filter(ms => ms > 0).length,peak_owners:peak,overlap_ms}
}

async function normal(rows,observer,wave = 'normal') {
  const started = performance.now()
  await collect(rows,wave,async row => {
    if (isAssistant(row)) await send(row)
    else startPortal(row)
    await complete(row,observer,wave)
  })
  const starts = rows.map(row => isAssistant(row) ? row.clicked : row.result.start)
  const samples = rows.map(row => {
    if (isAssistant(row)) return {index:row.index,channel:'assistant',model_headers_ms:row.headers,
      first_visible_ms:row.first,visible_answer_ms:row.elapsed}
    const {elapsed_ms,timings} = row.result
    return {index:row.index,channel:'portal',http_ms:elapsed_ms,
      queue_wait_ms:timings.queue_wait_ms,execution_ms:timings.execution_ms,
      compute_queue_ms:timings.compute_queue_ms,compute_slot_ms:timings.compute_slot_ms}
  })
  const report = {wave,verified:rows.length,foreign404:rows.length,
    start_spread_ms:Math.ceil(Math.max(...starts)-Math.min(...starts)),
    ...((wave === 'dual' || wave.startsWith('burst-')) && {same_owner_browser_inflight:sameOwnerInFlight(rows)}),
    wall_ms:Math.ceil(performance.now()-started),samples}
  console.log('Mixed normal',JSON.stringify(report))
  return report
}

async function prepareDual(accounts) {
  // Both use the same workspace POST /session. Prepare portal receipts first
  // so the composer cannot mistake them for freshly created chat sessions.
  const dualPortal = await prepared(accounts,true,() => false)
  const dualAssistant = await prepared(accounts,true,() => true)
  const dual = dualAssistant.flatMap((assistant,i) => [assistant,dualPortal[i]])
  return {dual,dualAssistant,dualPortal}
}

export async function soakBurst(accounts,observer,index,sessions,smokeEvidence) {
  assert.ok([0,1,2].includes(index))
  const {dual,dualAssistant,dualPortal} = await prepareDual(accounts)
  for (const row of dual) {
    const id = sessionId(row)
    assert.ok(!sessions.has(id))
    sessions.add(id)
  }
  const report = await normal(dual,observer,'burst-' + (index+1))
  await Promise.all(dualPortal.map(r => r.handle.dispose()))
  for (const row of dualAssistant) verifyDispatch(observer,row)
  accounts.forEach(checkGuard)
  observer.verifyCapacity()
  smokeEvidence?.waves.push(report)
  return {dualAssistant:dualAssistant.map(row => row.proof),dualPortal:dualPortal.map(row => row.proof)}
}

async function pendingCall(row) {
  return waitUntil(async () => {
    const messages = await history(row)
    checkQuestion(row,messages)
    const answers = messages.filter(m => m.info.role === 'assistant')
    assert.ok(answers.every(m => m.info.parentID === row.turn && !m.info.error && m.info.finish !== 'stop'))
    const tools = answers.flatMap(m => m.parts.filter(p => p.type === 'tool'))
    if (!tools.length || tools[0].state.status === 'pending') return
    assert.equal(tools.length,1)
    const [tool] = tools, {input,status} = tool.state
    assert.ok(tool.tool === 'capability_gateway_predict_polymer_properties' &&
      tool.sessionID === row.session && /^[\w-]{1,128}$/.test(tool.callID) && status === 'running')
    assert.ok(input.smiles === row.smiles && input.properties?.length === 1 &&
      input.properties[0] === 'Glass transition temperature')
    return tool.callID
  },2000)
}

async function queueState(row,expected,partial = false) {
  const reply = await portalCommand(row,'GET')
  assert.equal(reply.status,200)
  assert.equal(reply.state,expected)
  if (expected === 'queued') assert.ok(reply.position >= 1 && reply.position <= 12)
  if (partial) assert.equal(reply.partial,true)
}

async function foreignQueue(viewer,other) {
  const result = await portalCommand(viewer,'GET',other.rf_id)
  // An unknown queue ID must reveal neither another user's state nor position.
  assert.ok((result.status === 200 && result.state === 'idle' || [403,404].includes(result.status) &&
    result.state === undefined) && !result.position && !result.partial)
}

async function stopPortal(row) {
  const start = performance.now()
  const response = await portalCommand(row,'DELETE')
  assert.ok(response.status === 200 && response.state === 'cancelled')
  row.proof = await finishPortal(row,'controlled',true)
  await queueState(row,'idle')
  return Math.ceil(performance.now()-start)
}

async function controlled(rows,observer,revoke,signal) {
  const [a,b] = rows, g = rows[6], k = rows[10]
  const start = performance.now()
  await collect(rows.slice(2,6),'first_assistants',send)
  await signal('four')
  const four = performance.now()
  rows.slice(6,10).forEach(startPortal)
  await signal('eight')
  const eight = performance.now()
  const launched = collect([a,b],'queued_assistants',send)
  rows.slice(10).forEach(startPortal)
  await launched
  await signal('full')
  const full = performance.now()
  const [aCall,bCall] = await Promise.all([pendingCall(a),pendingCall(b),
    queueState(k,'queued'),queueState(g,'running'),foreignQueue(g,k),foreignQueue(k,g)])
  const [,queued_ms] = await Promise.all([cancel(b,observer,undefined,bCall), stopPortal(k)])
  const revoking = performance.now()
  const [revoke_ms,running_ms] = await Promise.all([
    (async () => {
      await revoke()
      await waitUntil(() => observer.drained(a),30000)
      const denied = await a.account.probe.evaluate(async ({id,key,prefix}) => {
        const path = prefix + '/openscience-api/session/' + id + '/message?directory=%2Fopenscience%2Ffiles%2Fgeneral'
        return (await fetch(path,{headers:{'X-Nexpoly-Page':key},cache:'no-store',redirect:'error'})).status
      },{id:a.session,key:a.account.key,prefix})
      assert.equal(denied,401)
      const elapsed = Math.ceil(performance.now()-revoking)
      assert.ok(elapsed <= 30000)
      return elapsed
    })(),
    (async () => {
      await signal('partial')
      await queueState(g,'running',true)
      return stopPortal(g)
    })(),
  ])
  await collect(rows.filter(r => ![a,b,g,k].includes(r)),'retained',row => complete(row,observer,'controlled'))
  for (const row of [a,b]) {
    const calls = observer.selected(row,'dispatch')
    assert.equal(calls.length,1)
    assert.ok(observer.drained(row))
    row.proof = {...keyPair(row),call:row === a ? aCall : bCall}
  }
  console.log('Mixed controlled',JSON.stringify({verified:16,held:8,waiting:12,foreign_queue_denied:2,
    assistant_cancelled:1,revoked:1,portal_cancelled:2,measured_latency:false,
    four_ms:Math.ceil(four-start),eight_ms:Math.ceil(eight-start),full_ms:Math.ceil(full-start),
    four_to_revoke_request_ms:Math.ceil(revoking-four),revoke_ms,queued_ms,running_ms}))
}

export async function verifyMixed(accounts,observer,revoke,signal) {
  assert.equal(accounts.length,20)
  for (const field of ['owner','loginId','handoffId','key'])
    assert.equal(new Set(accounts.map(a => a[field])).size,20)
  await Promise.all(accounts.map(installGuard))
  const first = await prepared(accounts,true)
  await normal(first,observer)
  observer.verifyCapacity()
  const {dual,dualAssistant,dualPortal} = await prepareDual(accounts)
  assert.equal(new Set([...first,...dual].map(sessionId)).size,60)
  // All forty original operations start from this one barrier. No queue
  // bypass, retry, or inter-channel pacing if the shared owner limit refuses.
  await normal(dual,observer,'dual')
  observer.verifyCapacity()
  await signal('controlled')
  const second = await prepared(accounts,false)
  const all = [...first,...dual,...second]
  assert.equal(new Set(all.map(sessionId)).size,80)
  const portals = all.filter(r => !isAssistant(r))
  for (const field of ['key','rf_id'])
    assert.equal(new Set(portals.map(r => r[field])).size,48)
  await controlled(second,observer,revoke,signal)
  for (const row of all) {
    if (isAssistant(row)) {
      if (row.proof.tg_sha256) verifyDispatch(observer,row)
    } else await row.handle.dispose()
  }
  accounts.forEach(checkGuard)
  observer.verifyCapacity()
  const proof = JSON.stringify({normal:first.map(row => row.proof),
    dualAssistant:dualAssistant.map(row => row.proof),dualPortal:dualPortal.map(row => row.proof),
    controlled:second.map(row => row.proof)})
  assert.ok(Buffer.byteLength(proof) <= 32768)
  writeFileSync('/run/dev9001/assistant-receipts.json',proof,{mode:0o600,flag:'wx'})
}
