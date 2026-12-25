// Private, loopback-only browser exercise. No credentials, prompts, account
// IDs or response text leave the browser in the public timing summaries.
import assert from 'node:assert/strict'
import {writeFileSync} from 'node:fs'
import {setTimeout as sleep} from 'node:timers/promises'
import {installGuard,checkGuard,prepare,followup,send,finish,verifyDispatch,native,waitUntil} from './assistant.mjs'
import {soakBurst} from './mixed.mjs'
import {foregroundReady,foregroundStreams} from './joint_metrics.mjs'
import {chatPath} from './origins.mjs'
import {markSession} from './joint_entry.mjs'

export const words = ['cactus','lantern','walnut','ocean','rabbit','bamboo','pencil','jacket','falcon','basket',
  'lemon','tunnel','velvet','pebble','guitar','castle','marble','island','saddle','pumpkin']
const interval = 3000, minutes = 30, perMinute = 60000 / interval
const privateFile = '/run/dev9001/assistant-receipts.json'

class ForeignData extends Error {}

function isolated(ok) {
  if (!ok) throw new ForeignData()
}

export function verifyWord(text,index) {
  const tokens = text.toLowerCase().match(/[a-z]+/g) ?? []
  isolated(!words.some((word,i) => i !== index && tokens.includes(word)))
  assert.ok(tokens.includes(words[index]) && !tokens.some(t => ['not','unknown','cannot','sorry'].includes(t)))
}

const textOf = message => message.parts.filter(p => p.type === 'text' && !p.synthetic)
  .map(p => p.text).join('\n').trim()

// The first n exchanges are immutable. The only records the regular composer
// checks may consume are those after this fully verified prefix.
function afterPrefix(story,messages) {
  const {index,turns,session} = story
  isolated(messages.every(message => message.info.sessionID === session))
  assert.ok(messages.length >= 2*turns.length)
  for (const [i,row] of turns.entries()) {
    const user = messages[2*i], answer = messages[2*i+1]
    isolated(user.info.sessionID === session && answer.info.sessionID === session &&
      user.info.id === row.turn && answer.info.parentID === row.turn)
    assert.ok(user.info.role === 'user' && textOf(user) === row.question)
    assert.ok(answer.info.role === 'assistant' && answer.info.finish === 'stop' &&
      !answer.info.error && !answer.parts.some(p => p.type === 'tool'))
    const text = textOf(answer)
    verifyWord(text,index)
    assert.ok(text === row.answer)
  }
  return messages.slice(2*turns.length)
}

export function distribution(values) {
  const sorted = values.filter(Number.isFinite).sort((a,b) => a-b)
  const at = p => {
    const n = sorted[Math.ceil(values.length*p)-1]
    return Number.isFinite(n) ? Math.round(n*10)/10 : null
  }
  return {observed:sorted.length,p50:at(.5),p95:at(.95),p99:at(.99),max:at(1)}
}

async function group(stories,stage,fn) {
  const results = await Promise.allSettled(stories.map(fn))
  const failed = results.flatMap((r,index) => r.status === 'fulfilled' ? [] : [{
    index,phase:stories[index].pending?.phase ?? stage, foreign:r.reason instanceof ForeignData,
    at:String(r.reason?.stack).match(/(?:assistant|soak)\.mjs:\d+:\d+/)?.[0]}])
  if (failed.length) {
    console.error('Soak failed',JSON.stringify({stage,failed}))
    throw Error('Incomplete conversation')
  }
}

async function compose(stories,n) {
  await group(stories,'compose',async story => {
    const {account,index,session} = story
    const question = [
      'Remember my code word for this conversation: ' + words[index] + '. Reply with just that one word.',
      'What code word did I give you in my first message? Reply with only that one word.',
      'Repeat my original code word once more, without any explanation.',
    ][n]
    const workload = {index,question,kind:'recall',verifyAnswer:text => verifyWord(text,index),
      prior:messages => afterPrefix(story,messages)}
    story.pending = n ? await followup(account,session,workload) : await prepare(account,workload,true)
    if (n) assert.ok(story.pending.session === session)
    else story.session = story.pending.session
  })
  assert.equal(new Set(stories.map(s => s.session)).size,stories.length)
  return stories.map(story => story.pending)
}

async function converse(stories,observer,n) {
  const start = performance.now()
  await group(stories,'recall',async story => {
    const row = await send(story.pending)
    await finish(row,observer)
    checkGuard(story.account)
    story.turns.push(row)
    story.pending = null
  })
  await group(stories,'history',async ({account,session,index}) => {
    const history = await native(account,'/session/' + session + '/message')
    assert.equal(afterPrefix(stories[index],history).length,0)
    await native(account,'/session/' + stories[(index+1)%stories.length].session,404)
  })
  observer.verifyCapacity()
  const rows = stories.map(story => story.turns[n])
  console.log('Soak conversation', JSON.stringify({round:n+1,verified:rows.length,foreign404:rows.length,
    first_visible_ms:distribution(rows.map(row => row.first)),visible_answer_ms:distribution(rows.map(row => row.elapsed)),
    model_headers_ms:distribution(rows.map(row => row.headers)),wall_ms:Math.ceil(performance.now()-start)}))
}

function verifyTurns(stories,observer) {
  assert.ok(stories.every(story => story.turns.length === 3))
  const turns = stories.flatMap(s => s.turns)
  assert.equal(new Set(turns.map(row => row.turn)).size,3 * stories.length)
  for (const row of turns) verifyDispatch(observer,row)
}

export async function verifyRecall(stories,observer) {
  assert.ok([2,20].includes(stories.length))
  for (let n=0; n<3; n++) {
    await compose(stories,n)
    await converse(stories,observer,n)
  }
  verifyTurns(stories,observer)
}

// Each dual Tg burst opens fresh workspaces' sessions. Re-enter the original
// chat from the portal sidebar without navigating the page serving business
// requests. Check both the rendered answer and the immutable history first.
async function reopen(story) {
  const {session,marker,account:{frame,page,owner}} = story
  const last = story.turns.at(-1)
  isolated(marker.id === session && marker.owner === owner)
  assert.ok(await frame.evaluate(path => location.pathname !== path,chatPath(session)))
  await page.locator('.np-sidebar-desktop').getByRole('button',{name:marker.title,exact:true}).click()
  await frame.waitForFunction(path => location.pathname === path && !document.hidden,chatPath(session))
  const answer = frame.locator('[data-message-id="' + last.turn +
    '"] [data-slot="session-turn-markdown"]').last()
  await answer.waitFor({state:'visible',timeout:20000})
  verifyWord(await answer.innerText(),story.index)
  const history = await native(story.account,'/session/'+session+'/message')
  assert.equal(afterPrefix(story,history).length,0)
}

// The browser and edge use separate monotonic clocks on the same host.
// Translate each actual network or stream interval to the business epoch.
// Neither the elapsed time of fetch() nor a queued model counts as in flight.
export function businessJoint(n,minute,origin,started,rows,forecasts,observer) {
  assert.ok([3,13,23][n] === minute && rows.length === 20 && forecasts.length === 20)
  const streams = foregroundStreams(rows,observer)
  assert.equal(streams.length,20)
  const round = value => Math.round(value*1000)/1000
  const fromStart = value => round(value-origin)
  const samples = rows.map((row,index) => {
    const {start,end} = streams[index], forecast = forecasts[index]
    const {http} = forecast.result
    assert.ok(row.index === index && row.kind === 'recall' && streams[index].index === index &&
      forecast.index === index && forecast.account === row.account && forecast.wave === n+3)
    assert.ok(Number.isFinite(row.clicked) && row.clicked+1 >= started && start+1 >= row.clicked &&
      http.start >= started && http.end > http.start && http.end <= forecast.result.end+1)
    const overlap = streams.some(s => s.start < http.end && http.start < s.end)
    return {index,click_ms:fromStart(row.clicked),headers_ms:fromStart(start),leave_ms:fromStart(end),
      sent_ms:fromStart(http.start),received_ms:fromStart(http.end),stream_overlap:overlap}
  })
  const common = Math.min(...samples.map(s => s.received_ms))-Math.max(...samples.map(s => s.sent_ms))
  return {round:n+1,wave:n+4,minute,scheduled_ms:minute*60000,start_ms:fromStart(started),
    common_http_ms:round(common),overlap_owners:samples.filter(s => s.stream_overlap).length,samples}
}

async function businessConversations(stories,observer,sessions) {
  const {portalPlan} = await import('./nine.mjs')
  const plan = portalPlan(stories.map(story => story.account),true)
  const waves = []
  async function launch(n,minute,origin) {
    const started = performance.timeOrigin+performance.now()
    assert.ok(n === waves.length && stories.every(s => s.turns.length === n))
    if (n) await group(stories,'reopen',reopen)
    const rows = await compose(stories,n)
    if (!n) for (const {session} of rows) {
      assert.ok(!sessions.has(session))
      sessions.add(session)
    }
    const submit = await plan(n+3)
    const forecast = async () => {
      // Start on the first authenticated foreground response, as in the
      // original joint profile. No wait for a particular owner or answer.
      await waitUntil(() => rows.some(r => foregroundReady(r,observer)),30000)
      return submit()
    }
    const [,predictions] = await Promise.all([converse(stories,observer,n),forecast()])
    const summary = businessJoint(n,minute,origin,started,rows,predictions,observer)
    console.log('Business joint',JSON.stringify(summary))
    assert.ok(summary.common_http_ms > 0)
    if (!n) await group(stories,'mark',async story => {
      const {account,session,turns:[first]} = story
      const marker = await markSession(account,session,first.question)
      isolated(marker.turn === first.turn && marker.answer === first.answer)
      story.marker = marker
    })
    const receipts = predictions.map(p => p.receipt)
    waves.push(receipts)
    return receipts
  }
  function save() {
    const receipts = waves.flat()
    const values = receipts.reduce((total,r) => total+Object.keys(r.predictions).length,0)
    assert.ok(waves.length === 3 && receipts.length === 60 && values === 540 &&
      new Set(receipts.flatMap(r => [r.key,r.request,r.operation])).size === 180)
    saveNine(waves)
    console.log('Nine verified',JSON.stringify({rounds:1,waves:waves.length,requests:receipts.length,
      single_tg:0,all_nine:receipts.length,values,portal_catalog_units:9}))
  }
  return {launch,save}
}

function saveNine(waves) {
  const rows = JSON.stringify(waves)
  assert.ok(Buffer.byteLength(rows) <= 262144)
  writeFileSync('/run/dev9001/nine-receipts.json',rows,{mode:0o600,flag:'wx'})
}

async function readSlot(story,sample,owners) {
  const {account,index,session} = story
  const {owner,loginId} = account
  const start = performance.now()
  sample.phase = 'login'
  try {
    const state = await account.page.evaluate(async ({owner,loginId}) => {
      const r = await fetch('/api/v1/auth/session',{credentials:'same-origin',redirect:'error',
        cache:'no-store',signal:AbortSignal.timeout(5000)})
      if (!r.ok) return 'unavailable'
      const s = await r.json()
      if (!s.authenticated) return 'expired'
      if (s.user?.id !== owner || s.session_id !== loginId) return 'foreign'
      return s.account_type === 'member' && s.capabilities?.['openscience.use'] === true &&
        s.capabilities?.['openscience.private'] === true ? 'active' : 'denied'
    },{owner,loginId})
    isolated(state !== 'foreign')
    assert.equal(state,'active')
    const logged = performance.now()
    sample.login_ms = logged-start
    sample.phase = 'sessions'
    const sessions = await native(account,'/session')
    for (const {id} of sessions) {
      assert.ok(/^ses_[\w-]+$/.test(id))
      if (!owners.has(id)) owners.set(id,index)
      isolated(owners.get(id) === index)
    }
    assert.ok(sessions.some(s => s.id === session))
    const listed = performance.now()
    sample.list_ms = listed-logged
    sample.phase = 'history'
    const messages = await native(account,'/session/' + session + '/message')
    assert.equal(afterPrefix(story,messages).length,0)
    sample.history_ms = performance.now()-listed
    sample.phase = 'verified'
  } catch (error) {
    sample.error = true
    sample.foreign = error instanceof ForeignData
    console.error('Soak failed check',JSON.stringify({index,phase:sample.phase,foreign:sample.foreign,
      at:String(error?.stack).match(/(?:assistant|soak)\.mjs:\d+:\d+/)?.[0]}))
  } finally {
    sample.total_ms = performance.now()-start
  }
}

function summary(samples) {
  const attempted = samples.filter(s => !s.missed)
  const count = flag => samples.filter(s => s[flag]).length
  const timings = ['login_ms','list_ms','history_ms','total_ms']
  return {scheduled:samples.length,verified:samples.filter(s => s.phase === 'verified').length,
    missed:count('missed'),errors:count('error'),foreign:count('foreign'),
    ...Object.fromEntries(timings.map(key => [key,distribution(attempted.map(s => s[key]))]))}
}

async function sustained(stories,observer) {
  const owners = new Map(stories.map(story => [story.session,story.index]))
  const sessions = new Set(owners.keys())
  const accounts = stories.map(story => story.account)
  const ticks = minutes*perMinute
  const samples = [], busy = new Set(), reports = [], bursts = []
  const start = performance.now()
  const waitFor = async deadline => {
    while (performance.now()<deadline) await sleep(Math.max(1,deadline-performance.now()))
  }
  let failed = false
  // Fixed deadlines. A slow response can miss the next slot, never cause
  // catch-up bursts or quietly shorten the denominator of 12,000 checks.
  for (let minute=0; minute<minutes; minute++) {
    const bucket = [], pending = []
    for (let i=0; i<perMinute; i++) {
      const tick = minute*perMinute + i
      const target = start + tick*interval
      await waitFor(target)
      if (failed) throw Error('Aborting after foreign response or failed prediction burst')
      if (i === 0 && [5,15,25].includes(minute)) {
        const burst = soakBurst(accounts,observer,bursts.length,sessions)
        burst.catch(() => { failed = true })
        bursts.push(burst)
      }
      for (const story of stories) {
        const sample = {index:story.index}
        samples.push(sample)
        bucket.push(sample)
        if (busy.has(story.index) || performance.now() >= target + interval) {
          sample.missed = true
          continue
        }
        busy.add(story.index)
        pending.push(readSlot(story,sample,owners).finally(() => {
          busy.delete(story.index)
          if (sample.foreign) failed = true
        }))
      }
    }
    reports.push(Promise.all(pending).then(() =>
      console.log('Soak minute',JSON.stringify({minute:minute+1,...summary(bucket)}))))
  }
  await waitFor(start + ticks*interval)
  await Promise.all(reports)
  const result = await Promise.all(bursts)
  const totals = summary(samples)
  console.log('Soak total',JSON.stringify({...totals,wall_ms:Math.ceil(performance.now()-start),bursts:result.length}))
  assert.equal(result.length,3)
  assert.equal(sessions.size,140)
  const portals = result.flatMap(burst => burst.dualPortal)
  for (const field of ['key','rf_id','operation','request'])
    assert.equal(new Set(portals.map(row => row[field])).size,60)
  assert.equal(totals.scheduled,12000)
  assert.equal(totals.verified,12000)
  assert.equal(totals.errors+totals.missed+totals.foreign,0)
  return result
}

export async function verifySoak(accounts,observer,revoke,signal) {
  assert.equal(accounts.length,20)
  const stories = accounts.map((account,index) => ({account,index,turns:[]}))
  await Promise.all(accounts.map(installGuard))
  const profile = process.env.DEV9001_CHAIN_PROFILE
  const withNine = process.env.DEV9001_CHAIN_BUSINESS_NINE === '1'
  if (withNine) assert.equal(profile,'business')
  else {
    await verifyRecall(stories,observer)
    await signal('multi-ok')
  }
  let bursts, predictions
  if (profile === 'business') {
    const {runBusiness} = await import('./business.mjs')
    const sessions = new Set(withNine ? [] : stories.map(story => story.session))
    const smoke = process.env.DEV9001_CHAIN_SMOKE === '1'
    const usage = process.env.DEV9001_CHAIN_OVERLOAD === '1' ? new Map() : undefined
    const smokeEvidence = usage && {waves:[]}
    const joint = withNine && await businessConversations(stories,observer,sessions)
    bursts = await runBusiness(accounts, index => soakBurst(accounts,observer,index,sessions,smokeEvidence),
      smoke,usage,smokeEvidence,joint ? joint.launch : undefined)
    if (joint) {
      verifyTurns(stories,observer)
      joint.save()
      await signal('multi-ok')
    }
    predictions = smoke ? 40 : 120
    assert.equal(sessions.size,20+predictions)
    if (usage) {
      assert.ok(smoke)
      await (await import('./overload.mjs')).runOverload(accounts,bursts,usage,smokeEvidence)
    }
  } else if (profile === 'nine') {
    const {runNine} = await import('./nine.mjs')
    saveNine(await runNine(accounts))
    bursts = []
    predictions = 180
  } else {
    assert.equal(profile,undefined)
    bursts = await sustained(stories,observer)
    predictions = 120
  }
  const start = performance.now()
  await revoke()
  const elapsed = Math.ceil(performance.now()-start)
  assert.ok(elapsed <= 30000)
  accounts.forEach(checkGuard)
  observer.verifyCapacity()
  const chats = stories.map(story => ({session:story.session,turns:story.turns.map(row => row.turn)}))
  const data = JSON.stringify({chats,bursts})
  assert.ok(Buffer.byteLength(data) <= 65536)
  writeFileSync(privateFile,data,{mode:0o600,flag:'wx'})
  console.log('Soak verified',JSON.stringify({turns:60,predictions,revoke_to_verified_ms:elapsed}))
}
