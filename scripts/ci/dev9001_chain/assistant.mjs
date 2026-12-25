// Offline UI exercise. Only a user's real composer can initiate a model turn.
// The private test observer receives opaque digests, never stream bytes or grants.
import assert from 'node:assert/strict'
import {createHash} from 'node:crypto'
import {writeFileSync} from 'node:fs'
import {setTimeout as sleep} from 'node:timers/promises'
import {isDeepStrictEqual} from 'node:util'
import {isSingleTestPrompt, newChatComposer} from '../openscience_chat_diagnostics.mjs'
import {observeModelAnswer, predictionEvidence, predictionWorkload} from '../openscience_model_queue_status.mjs'
import {readPredictionAnswer} from '../openscience_prediction_answer.mjs'
import {expectedFact, modelWorkload} from '../openscience_model_workload.mjs'

import {agent, assistantPath, prefix, chatPath, httpDev} from './origins.mjs'

const model = 'qwen2.5-7b-instruct'
const sha = text => createHash('sha256').update(text).digest('hex')
const fingerprint = text => sha(text).slice(0,16)
const directory = '?directory=%2Fopenscience%2Ffiles%2Fgeneral'
const checks = new WeakMap()
const saved = ({session, turn}) => ({session, turn})

async function waitUntil(predicate, timeout = 60000) {
  const end = performance.now() + timeout
  do {
    const value = await predicate()
    if (value) return value
    await sleep(80)
  } while (performance.now() < end)
  throw Error('Missing assistant transition')
}

// For the two refusal checks only, pause delivery of a real response while the
// corresponding foreground stream still holds its actual model queue place.
// Every reservation has a bounded wait and cancellation releases it immediately.
export function observeAssistant() {
  const events = [], holds = new Map()
  function observer(event) {
    events.push({...event, time:performance.now()})
    if (!event.background && event.phase === 'response' && event.status === 200)
      return holds.get(event.session)?.promise
  }
  function hold(row) {
    const key = fingerprint(row.session)
    assert.ok(!holds.has(key))
    const gate = Promise.withResolvers()
    // A held turn can fail before receiving headers. Its timeout must still
    // reject any observer already waiting, without an unhandled rejection.
    gate.promise.catch(() => {})
    holds.set(key, gate)
    const timer = setTimeout(() => {
      holds.delete(key)
      gate.reject(Error('Assistant test barrier timed out'))
    }, 120000).unref()
    return () => {
      clearTimeout(timer)
      holds.delete(key)
      gate.resolve()
    }
  }
  function selected(row, phase, all = false) {
    const key = fingerprint(row.session)
    const turn = row.prior && row.turn ? fingerprint(row.turn) : null
    return events.filter(e => e.session === key && (!turn || e.turn === turn) && (all || !e.background) && e.phase === phase)
  }
  async function wait(row, phase) {
    const event = await waitUntil(() => selected(row, phase)[0], 180000)
    assert.ok(event.turn === fingerprint(row.turn))
    if (phase === 'response') assert.equal(event.status, 200)
    return event
  }
  function drained(row) {
    const left = new Set(selected(row, 'leave', true).map(e => e.request))
    return ['dispatch','queued'].every(phase => selected(row, phase, true).every(e => left.has(e.request)))
  }
  function verifyCapacity() {
    assert.equal(events.filter(e => e.phase === 'rejected' || e.status === 429).length, 0)
  }
  return {observer, hold, wait, selected, drained, verifyCapacity}
}

async function installGuard(account) {
  const guard = {allowed:null, blocked:0}
  checks.set(account, guard)
  await account.page.context().route('**/openscience-api/session/**', async route => {
    const req = route.request(), url = new URL(req.url())
    if (req.method() !== 'POST' || !/\/(?:message|prompt_async)$/.test(url.pathname)) return route.fallback()
    const row = guard.allowed
    let body
    try { body = req.postDataJSON() } catch {}
    if (!assistantPath(url)?.startsWith('/openscience-api/session/') || !row || row.sent || !isSingleTestPrompt(body, row.question, model) ||
        url.pathname.split('/').at(-2) !== row.session) {
      guard.blocked++
      return route.abort('blockedbyclient')
    }
    row.sent = true
    row.provider = body.model.providerID
    return route.fallback()
  })
}

async function native(account, path, expected = 200, method = 'GET') {
  const result = await account.frame.evaluate(async ({path, method, key}) => {
    if (history.state?.npPage !== key) throw Error('Workspace page changed')
    const response = await fetch(path, {method, cache:'no-store', redirect:'error', signal:AbortSignal.timeout(15000)})
    return {status:response.status, data:method === 'GET' && response.ok ? await response.json() : null}
  }, {path:prefix + '/openscience-api' + path + directory, method, key:account.key})
  assert.equal(result.status, expected)
  return result.data
}

async function prepare(account, workload, measure = false) {
  const {page, frame} = account
  const before = new Set((await native(account, '/session')).map(s => s.id))
  const {id:session, editor} = await newChatComposer(page, frame, agent, prefix)
  assert.ok(!before.has(session))
  return fillComposer(account,session,editor,workload,measure)
}

export async function followup(account,session,workload) {
  const frame = account.frame
  assert.ok(await frame.evaluate(path => location.pathname === path,chatPath(session)))
  const editor = frame.locator('[data-component="prompt-input"][role="textbox"][contenteditable="true"]')
  return fillComposer(account,session,editor,workload,true)
}

async function fillComposer(account,session,editor,workload,measure) {
  const {frame} = account
  await editor.fill(workload.question)
  assert.ok((await editor.innerText()).trim() === workload.question)
  const button = editor.locator('xpath=ancestor::form').locator('button[type="submit"]')
  await button.waitFor({state:'visible'})
  assert.ok(await button.isEnabled())
  if (measure) {
    await frame.evaluate(observeModelAnswer, {session,prefix})
    await button.evaluate(element => element.addEventListener('click', event => {
      if (!event.isTrusted) return
      const sample = window.__npLocalModelObservation
      sample.clicked = Date.now()
      sample.armed = true
    }, {capture:true, once:true}))
  }
  return {...workload, account, session, button, measure}
}

async function history(row) {
  const messages = await native(row.account, '/session/' + row.session + '/message')
  return row.prior ? row.prior(messages) : messages
}

// The workspace persists the message row before its parts. Retry only the
// missing data. A different turn, an extra message or a wrong text is final.
function checkQuestion(row, messages, initial = false) {
  const users = messages.filter(m => m.info.role === 'user')
  const turn = users[0]
  const parts = turn?.parts ?? []
  const texts = parts.filter(p => p.type === 'text' && !p.synthetic)
  row.persisted = {users:users.length, parts:parts.length, texts:texts.length,
    matching:texts.length === 1 && texts[0].text === row.question}
  if (initial && !users.length) return false
  assert.equal(users.length,1)
  assert.ok(/^msg_[\w-]+$/.test(turn.info.id) && (!row.turn || row.turn === turn.info.id))
  row.turn = turn.info.id
  if (initial && !texts.length) {
    row.awaitedParts = true
    return false
  }
  assert.ok(row.persisted.matching)
  return true
}

async function send(row) {
  const guard = checks.get(row.account)
  assert.ok(!guard.allowed)
  guard.allowed = row
  try {
    row.phase = 'submit'
    await row.button.click()
    await waitUntil(() => row.sent, 15000)
    row.phase = 'question'
    await waitUntil(async () => checkQuestion(row,await history(row),true),30000)
  } finally {
    guard.allowed = null
  }
  return row
}

async function idle(row) {
  const status = (await native(row.account, '/session/status'))[row.session]
  return !status || status.type === 'idle'
}

function diagnostic(row, reply, visible) {
  const tool = reply.tools[0], state = tool?.state, input = state?.input
  const property = 'Glass transition temperature'
  let result
  try { result = JSON.parse(state.output) } catch {}
  const value = result?.predictions?.[property]
  function reading(text) {
    const normalized = text.normalize('NFKC').replaceAll('−', '-')
    const numbers = normalized.match(/[+-]?\d+(?:\.\d+)?/g) || []
    let location = 'ok'
    try { readPredictionAnswer(text, value, reply.finish, row.smiles) }
    catch (error) { location = error.stack?.match(/openscience_prediction_answer\.mjs:\d+/)?.[0] ?? 'invalid' }
    return {length:text.length, numbers:numbers.length, exact:numbers.includes(String(value)),
      rounded:Number.isFinite(value) && numbers.includes(value.toFixed(2)), location,
      celsius:/°\s*C|degrees?\s+Celsius|摄氏度/i.test(normalized),
      label:/\bT[_\s]?g\b|glass[\s-]+transition[\s-]+temperature|玻璃化转变温度/i.test(normalized)}
  }
  // Only report the public fixture's numeric result and structural checks.
  // Never log raw responses, model prompts, credentials or tool arguments.
  return {calls:reply.tools.length, finish:reply.finish,
    tool:tool?.tool === 'capability_gateway_predict_polymer_properties' ? 'predict_polymer_properties' : 'other',
    status:['pending','running','completed','error'].includes(state?.status) ? state.status : 'other',
    args:Object.keys(input ?? {}).length, smiles:input?.smiles === row.smiles,
    properties:input?.properties?.length, tg:input?.properties?.[0] === property,
    native_c:Number.isFinite(value) ? value : null, celsius:result?.units?.[property] === '°C',
    saved:reading(reply.text), rendered:reading(visible)}
}

// History and idle status are independent reads. A completed assistant message
// can be observed before the last text part. Only allow a suffix on that turn.
export function continueRfHistory(previous, next) {
  const [a] = previous.tools, [b] = next.tools
  assert.ok(previous.ids.length && previous.ids.every(id => typeof id === 'string' && id) &&
    isDeepStrictEqual(previous.ids,next.ids) && previous.finish === 'stop' && next.finish === 'stop' &&
    previous.tools.length === 1 && next.tools.length === 1 && a.callID && a.callID === b.callID &&
    a.tool === b.tool && a.state.status === 'completed' && b.state.status === 'completed' &&
    isDeepStrictEqual(a.state.input,b.state.input) && a.state.output === b.state.output &&
    next.text.startsWith(previous.text), 'RF history changed during answer verification')
  return next
}

async function finish(row, observer) {
  row.phase = 'model_headers'
  const response = await observer.wait(row, 'response')
  row.phase = 'answer_history'
  const readReply = async () => {
    const messages = await history(row)
    checkQuestion(row,messages)
    const answers = messages.filter(m => m.info.role === 'assistant')
    assert.ok(answers.every(m => m.info.parentID === row.turn && m.info.modelID === model &&
      m.info.providerID === row.provider && !m.info.error))
    const last = answers.at(-1)
    if (!last?.info.time?.completed || !await idle(row)) {
      await sleep(400)
      return
    }
    const text = last.parts.filter(p => p.type === 'text' && !p.synthetic).map(p => p.text).join('\n').trim()
    assert.ok(last.info.finish === 'stop' && text)
    return {text, finish:last.info.finish, ids:answers.map(m => m.info.id),
      tools:answers.flatMap(m => m.parts.filter(p => p.type === 'tool'))}
  }
  let reply = await waitUntil(readReply, 720000)
  row.phase = 'answer_visible'
  const rendered = row.account.frame.locator('[data-message-id="' + row.turn +
    '"] [data-slot="session-turn-markdown"]').last()
  await rendered.waitFor({state:'visible', timeout:20000})
  let visible = await rendered.innerText()
  if (row.kind === 'rf') {
    row.phase = 'tool_and_answer'
    assert.equal(reply.tools.length, 1)
    let historyUpdates = 0
    let evidence = predictionEvidence(row.smiles, reply.tools[0], reply.text, visible, reply.finish)
    const deadline = performance.now() + 10000
    while (evidence && !evidence.matched && performance.now() < deadline) {
      await sleep(200)
      if (performance.now() >= deadline) break
      try {
        readPredictionAnswer(reply.text, evidence.tg_c, reply.finish, row.smiles)
      } catch {
        const next = await readReply()
        if (!next) continue
        if (reply.text !== next.text) historyUpdates++
        reply = continueRfHistory(reply,next)
      }
      visible = await rendered.innerText()
      if (performance.now() >= deadline) break
      evidence = predictionEvidence(row.smiles, reply.tools[0], reply.text, visible, reply.finish)
    }
    console.log('Assistant Tg', JSON.stringify({index:row.index, historyUpdates, ...diagnostic(row,reply,visible)}))
    assert.ok(evidence?.matched && /^[\w-]{1,128}$/.test(evidence.call))
    row.call = evidence.call
    row.tg_sha256 = sha(evidence.tg_c.toFixed(6))
  } else {
    assert.equal(reply.tools.length, 0)
    if (row.verifyAnswer) {
      row.verifyAnswer(reply.text)
      row.verifyAnswer(visible)
      row.answer = reply.text
    } else assert.ok(expectedFact(row.kind, reply.text) && expectedFact(row.kind, visible))
  }
  if (row.measure) {
    row.phase = 'timings'
    // The browser and its router run on the same machine. Use the trusted
    // click rather than Playwright's scheduling or a later HTTP polling time.
    const timing = await row.account.frame.evaluate(({turn,visible}) => {
      const sample = window.__npLocalModelObservation
      sample.armed = false
      const own = sample.turns.get(turn)
      // The general observer also tracks step text. Count only a visible
      // streaming answer or the final Markdown in this exact turn.
      const first = Math.min(own?.liveFirst ?? Infinity, own?.summaryFirst ?? Infinity)
      const elapsed = at => Number.isFinite(at) && at >= sample.clicked ? at - sample.clicked : null
      return {clicked:sample.clicked, first:elapsed(first),
        complete:own?.text === visible.trim() ? elapsed(own.last_text_epoch_ms) : null}
    }, {turn:row.turn, visible})
    assert.ok(Number.isFinite(timing.clicked))
    row.clicked = timing.clicked
    row.first = timing.first
    row.elapsed = timing.complete
    const headers = Math.round(performance.timeOrigin + response.time - timing.clicked)
    row.headers = headers >= 0 ? headers : null
  }
  row.phase = 'queue_drain'
  await waitUntil(() => observer.drained(row))
  row.phase = 'dispatch_count'
  verifyDispatch(observer,row)
}

function verifyDispatch(observer,row,request) {
  const calls = observer.selected(row,'dispatch')
  assert.equal(calls.length,row.kind === 'rf' ? 2 : 1)
  assert.equal(new Set(calls.map(e => e.request)).size,calls.length)
  assert.ok(calls.every(e => e.turn === fingerprint(row.turn)))
  if (request) assert.ok(calls[0].request === request)
}

async function wave(accounts, workload, observer) {
  const rows = accounts.map((account,index) => ({account, index, phase:'prepare', ...workload(String.fromCharCode(97 + index))}))
  async function collect(action) {
    const results = await Promise.allSettled(rows.map(action))
    const failures = results.flatMap((result,index) => {
      if (result.status === 'fulfilled') return []
      const row = rows[index], error = result.reason
      return [{index, phase:row.phase, persisted:row.persisted, sent:!!row.sent,
        blocked:checks.get(row.account).blocked, dispatched:row.session ? observer.selected(row,'dispatch').length : 0,
        category:error?.name === 'AssertionError' ? 'assertion' : error?.name === 'TimeoutError' ||
          error?.message === 'Missing assistant transition' ? 'timeout' : 'unexpected',
        at:String(error?.stack).match(/assistant\.mjs:\d+:\d+/)?.[0]}]
    })
    if (failures.length) {
      console.error('Assistant wave failures', JSON.stringify({kind:rows[0].kind, total:rows.length, failures}))
      throw Error('Assistant wave failed')
    }
  }
  await collect(async row => Object.assign(row,await prepare(row.account,row,true)))
  const start = performance.now()
  await collect(async row => {
    await send(row)
    await finish(row, observer)
  })
  assert.equal(new Set(rows.map(r => r.session)).size, rows.length)
  await collect(async (row, i) => {
    row.phase = 'foreign_session'
    const other = rows[(i+1) % rows.length]
    await native(row.account, '/session/' + other.session, 404)
  })
  function stats(key) {
    const values = rows.map(row => row[key]).filter(Number.isFinite).sort((a,b) => a - b)
    const at = q => values[Math.ceil(q * rows.length)-1] ?? null
    return {observed:values.length, p50:at(.5), p95:at(.95), max:at(1)}
  }
  console.log('Assistant UI', JSON.stringify({kind:rows[0].kind, verified:rows.length, foreign404:rows.length,
    awaited_parts:rows.filter(row => row.awaitedParts).length,
    model_headers_ms:stats('headers'), first_visible_ms:stats('first'), visible_answer_ms:stats('elapsed'),
    wall_ms:Math.round(performance.now()-start), samples:rows.map((row,index) => ({
      index, model_headers_ms:row.headers, first_visible_ms:row.first, visible_answer_ms:row.elapsed,
    }))}))
  return rows
}

async function cancel(row, observer, request, toolCall) {
  const start = performance.now()
  if (!toolCall) assert.ok(!observer.selected(row,'leave').some(e => e.request === request))
  if (httpDev) {
    const {stopFromComposer} = await import('./stop.mjs')
    await stopFromComposer(row)
  } else {
    await native(row.account, '/session/' + row.session + '/abort', 200, 'POST')
  }
  await waitUntil(async () => observer.drained(row) && await idle(row))
  // The native abort acknowledgement can precede storage of the terminal
  // message by several event-loop ticks. Never accept an ordinary completion.
  let records, answers, aborted, stopped
  const deadline = performance.now() + 10000
  do {
    records = await history(row)
    checkQuestion(row,records)
    answers = records.filter(m => m.info.role === 'assistant')
    assert.ok(answers.every(m => m.info.parentID === row.turn))
    aborted = answers.some(m => ['MessageAbortedError','AbortError'].includes(m.info.error?.name))
    stopped = answers.some(m => m.info.finish === 'stop')
    if (stopped || aborted) break
    await sleep(150)
  } while (performance.now() < deadline)
  const category = (value, known) => !value ? 'missing' : known.includes(value) ? value : 'other'
  console.log('Assistant stop', JSON.stringify({abort_http:200, drain_ms:Math.round(performance.now()-start),
    aborted, stopped, answers:answers.length,
    errors:answers.map(m => category(m.info.error?.name,['MessageAbortedError','AbortError','APIError','UnknownError'])),
    finish:answers.map(m => category(m.info.finish,['stop','length','error','tool-calls','unknown']))}))
  assert.ok(aborted && !stopped)
  const tools = records.flatMap(m => m.parts.filter(p => p.type === 'tool'))
  if (toolCall) {
    assert.equal(tools.length,1)
    assert.ok(tools[0].callID === toolCall && tools[0].state.status !== 'completed' && !tools[0].state.output)
  } else assert.equal(tools.length,0)
}

export function checkGuard(account) {
  assert.equal(checks.get(account).blocked,0)
  assert.equal(checks.get(account).allowed,null)
}

export {installGuard, prepare, send, finish, verifyDispatch, history, checkQuestion, cancel, native, waitUntil}

export async function verifyAssistant(accounts, observer, revoke) {
  assert.ok([2,20].includes(accounts.length))
  await Promise.all(accounts.map(installGuard))
  const short = role => modelWorkload(role, 'short')
  const chats = await wave(accounts, short, observer)
  const tools = await wave(accounts, predictionWorkload, observer)
  const members = tools.map((row,i) => ({...saved(row), call:row.call, tg_sha256:row.tg_sha256,
    chat_session:chats[i].session, chat_turn:chats[i].turn}))
  // Validate memory in one continuous conversation before any longer run.
  // Keep the original short and delegated Tg measurements independent.
  if (httpDev) {
    const {verifyRecall} = await import('./soak.mjs')
    const stories = accounts.map((account,index) => ({account,index,turns:[]}))
    await verifyRecall(stories,observer)
    for (const {index,session,turns} of stories) {
      members[index].recall_session = session
      members[index].recall_turns = turns.map(row => row.turn)
    }
  }
  const [a,b] = accounts
  // The pinned rich-text editor normalizes newlines. Use the same lengthy
  // question as a single paragraph and verify exact equality at every hop.
  const mixed = modelWorkload('b','mixed')
  const running = await send(await prepare(b, {...mixed, question:mixed.question.replaceAll('\n',' ')}))
  const response = await observer.wait(running, 'response')
  await cancel(running, observer, response.request)
  verifyDispatch(observer,running,response.request)
  assert.match(response.request,/^[a-f0-9]{16}$/)
  writeFileSync('/run/dev9001/running-request.json', JSON.stringify({request:response.request}), {mode:0o600,flag:'wx'})

  // Hold exactly the available foreground slots. A's two successive turns must
  // really wait and must never cross the dispatch boundary, even for a title.
  const retained = await Promise.all(accounts.slice(1, accounts.length === 2 ? 2 : 3).map(account => prepare(account,short('b'))))
  const releases = retained.map(observer.hold)
  let cancelled, revoked
  try {
    await Promise.all(retained.map(async row => {
      await send(row)
      await observer.wait(row, 'response')
    }))
    cancelled = await send(await prepare(a, short('a')))
    const queued = await observer.wait(cancelled, 'queued')
    await cancel(cancelled, observer, queued.request)
    revoked = await send(await prepare(a, short('a')))
    const pending = await observer.wait(revoked, 'queued')
    assert.ok(retained.every(row => !observer.drained(row)))
    for (const phase of ['granted','dispatch','leave'])
      assert.ok(!observer.selected(revoked,phase).some(e => e.request === pending.request))
    const revoking = performance.now()
    await revoke()
    await waitUntil(() => observer.drained(revoked))
    const left = observer.selected(revoked,'leave').filter(e => e.request === pending.request)
    assert.equal(left.length,1)
    assert.ok(left[0].time >= revoking && left[0].reason === 'authority_denied')
    assert.equal(observer.selected(revoked,'granted').length,0)
    const elapsed = performance.now() - revoking
    console.log('Assistant revoke', JSON.stringify({verified:accounts.length, revoke_to_verified_ms:Math.ceil(elapsed)}))
    assert.ok(elapsed <= 30000)
  } finally {
    releases.forEach(release => release())
  }
  await Promise.all(retained.map(row => finish(row, observer)))
  for (const row of [...chats,...tools]) verifyDispatch(observer,row)
  verifyDispatch(observer,running,response.request)
  for (const row of [cancelled, revoked]) assert.equal(observer.selected(row, 'dispatch', true).length, 0)
  for (const account of accounts) assert.equal(checks.get(account).blocked, 0)
  observer.verifyCapacity()
  const proof = {members, cancelled:saved(cancelled), revoked:saved(revoked),
    running_cancelled:saved(running), retained:retained.map(saved)}
  writeFileSync('/run/dev9001/assistant-receipts.json', JSON.stringify(proof), {mode:0o600,flag:'wx'})
  console.log('Assistant held-stream checks', JSON.stringify({held:retained.length, queued_cancelled:1,
    queued_revoked:1, cancelled_after_dispatch:1, held_completed:retained.length, measured_latency:false}))
}
