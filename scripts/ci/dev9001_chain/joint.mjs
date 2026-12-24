// Isolated 20-owner browser test. Each UI has its own real login and cookies.
import assert from 'node:assert/strict'
import {writeFileSync} from 'node:fs'
import {setTimeout as sleep} from 'node:timers/promises'
import {predictionWorkload} from '../openscience_model_queue_status.mjs'
import {installGuard,checkGuard,prepare,send,finish,native,waitUntil} from './assistant.mjs'
import {words,verifyWord,distribution} from './soak.mjs'
import {markSession,prepareEntry,measureEntry} from './joint_entry.mjs'
import {jointMetrics,continuousMetrics,supplementalGroup,foregroundReady,streamTimeline} from './joint_metrics.mjs'
import {prewarmTimeline} from './prewarm.mjs'
import {entrySchedule} from './supplement.mjs'
import {portalPlan} from './nine.mjs'

async function together(items,phase,fn) {
  return Promise.all(items.map(async (item,index) => {
    try { return await fn(item,index) }
    catch (error) {
      const at = String(error?.stack).match(/\w+\.mjs:\d+:\d+/g)?.slice(0,4)
      console.error('Joint failure',JSON.stringify({phase,index,stage:item.phase,at}))
      throw error
    }
  }))
}

function credential(a) { return [a.loginId,a.handoffId] }
function receipt(name,data,max) {
  const bytes = JSON.stringify(data)
  assert.ok(Buffer.byteLength(bytes) <= max)
  writeFileSync('/run/dev9001/'+name+'-receipts.json',bytes,{mode:0o600,flag:'wx'})
}

async function compose(accounts,phase) {
  const rows = await together(accounts,'compose',async (account,index) => {
    const question = 'Remember my code word for this conversation: '+words[index]+'. '+
      (phase === 'history' ? 'Reply with just that one word.' :
        phase === 'extra' && index < 2 ? 'Give a numbered list from 1 to 44. On each line write the number, a period, a space and my code word. No other text.' :
        'Repeat my code word exactly 24 times, separated by spaces. No explanation.')
    const task = phase === 'first' ? predictionWorkload(String.fromCharCode(97+index)) :
      {kind:'recall',question,verifyAnswer:text => verifyWord(text,index)}
    return prepare(account,{...task,index},true)
  })
  assert.equal(new Set(rows.map(r => r.session)).size,20)
  await together(rows,'foreign',({account},i) => native(account,'/session/'+rows[(i+1)%20].session,404))
  return rows
}

async function converse(rows,observer,phase) {
  // Submit the long pair first. The remaining owners share a single
  // observation of successful foreground headers, excluding title jobs.
  const headers = phase === 'extra' ?
    waitUntil(() => rows.slice(0,2).some(r=>foregroundReady(r,observer)),30000) : null
  await together(rows,phase,async row => {
    if (headers && row.index >= 2) await headers
    await send(row)
    await finish(row,observer)
    checkGuard(row.account)
  })
  observer.verifyCapacity()
  const clicks = rows.map(r => r.clicked)
  console.log('Joint model',JSON.stringify({phase,verified:rows.length,foreign404:rows.length,
    click_spread_ms:Math.max(...clicks)-Math.min(...clicks),first_ms:distribution(rows.map(r=>r.first)),
    complete_ms:distribution(rows.map(r=>r.elapsed)),headers_ms:distribution(rows.map(r=>r.headers))}))
  assert.ok(rows.every(r => [r.first,r.elapsed,r.headers].every(Number.isFinite) && r.elapsed <= 120000))
}

async function readLoop(accounts,stopped) {
  const samples = []
  for (let start=performance.now(); !stopped.done; start+=3000) {
    const times = await together(accounts,'platform',async ({page,owner,loginId}) => page.evaluate(async ids => {
      const start = performance.now()
      const response = await fetch('/api/v1/auth/session',{cache:'no-store',redirect:'error',signal:AbortSignal.timeout(5000)})
      const data = await response.json()
      if (!response.ok || !data.authenticated || data.user?.id !== ids.owner || data.session_id !== ids.loginId ||
          data.account_type !== 'member' || data.capabilities?.['openscience.private'] !== true ||
          data.capabilities?.['openscience.use'] !== true) throw Error('Invalid platform session')
      return performance.now()-start
    },{owner,loginId}))
    samples.push(...times)
    if (!stopped.done) await sleep(Math.max(0,start+3000-performance.now()))
  }
  return distribution(samples)
}

function measured(phase,entries) {
  const keys = Object.keys(entries[0]).filter(k => k.endsWith('_ms'))
  const metrics = Object.fromEntries(keys.map(k => [k,distribution(entries.map(r=>r[k]))]))
  const samples = entries.map(r => Object.fromEntries(['index',...keys].map(k => [k,r[k]])))
  console.log('Joint entry',JSON.stringify({phase,...metrics,samples}))
}

export async function verifyJoint(accounts,observer,revoke,signal,enter,status,round,extra) {
  assert.equal(accounts.length,20)
  await Promise.all(accounts.map(installGuard))
  const continuous = process.env.DEV9001_CHAIN_CONTINUOUS === '1'
  if (continuous) {
    assert.ok(extra && (round === 2 || round === 3))
    console.log('Continuous diagnostic',JSON.stringify({round,owners:20,per_owner:4}))
  }
  const history = await compose(accounts,'history')
  await converse(history,observer,'history')
  const markers = await together(history,'mark',r => markSession(r.account,r.session,r.question))
  await signal('multi-ok')
  const groups = {first:await enter({})}
  console.log('Joint prewarm',JSON.stringify(prewarmTimeline('cold',accounts)))
  console.log('Joint prewarm',JSON.stringify(prewarmTimeline('resident',groups.first)))
  const plan = portalPlan(accounts,true), waves = [], streams = [], models = [history]
  const phases = ['first','return','instant']
  if (extra) phases.push('extra')
  const stopped = {done:false}
  let reads
  try {
    for (const [wave,phase] of phases.entries()) {
      const instant = wave >= 2
      console.log('Joint preparing',phase)
      const rows = await compose(accounts,phase)
      models.push(rows)
      const diagnostic = phase === 'extra' && continuous
      const submit = await plan(3*(round-1)+Math.min(wave,2),diagnostic)
      const start = Promise.withResolvers(), prepared = Promise.withResolvers()
      const timing = instant && !diagnostic && round > 1 ? entrySchedule(phase === 'extra') : null
      const trigger = phase === 'extra' && round === 1 ? {
        sessions:new Set(),exchanges:new Set(),first:Promise.withResolvers(),
        session(index) {
          this.sessions.add(index)
          this.first.resolve()
        }
      } : null
      let login
      if (instant) {
        login = enter({markers,prepared,start:start.promise,trigger:timing ?? trigger})
        login.catch(()=>{})
        await prepared.promise
      } else await together(groups.first,'arm',(a,i) => prepareEntry(a,markers[i],phase))
      if (!reads) {
        reads = readLoop(accounts,stopped)
        reads.catch(()=>{})
      }
      // A real model and a real RF request per owner in each wave. For an
      // immediate entry only the competing requests can be shifted in time.
      const epoch = performance.now()
      let offset_ms = 0, leading = 0
      // Start the long pair with the login wave, without waiting for prewarm
      // or holding the streams. The other phases retain their original start.
      const model_offset_ms = timing && phase === 'extra' ? Math.round(performance.now()-epoch) : 0
      const model = converse(rows,observer,phase)
      const interact = async () => {
        if (!instant) {
          await waitUntil(() => rows.some(r=>observer.selected(r,'response').length),30000)
        } else start.resolve()
        const release = (async () => {
          if (timing) {
            timing.start()
            try {
              return await submit(index => timing.dispatch(index))
            } finally { timing.close() }
          }
          if (trigger) {
            // Preserve the separate Tg session-list schedule.
            await trigger.first.promise
            await sleep(300)
            const early = supplementalGroup(trigger.sessions,trigger.exchanges)
            leading = early.size
            const rest = sleep(700)
            offset_ms = Math.round(performance.now()-epoch)
            return submit(async index => {
              if (!early.has(index)) await rest
            })
          }
          offset_ms = Math.round(performance.now()-epoch)
          return submit()
        })()
        const click = (async () => {
          if (instant) groups[phase] = await login
          else await sleep(150)
          return together(instant ? groups[phase] : groups.first,phase,async (a,index) =>
            ({index,...await measureEntry(a,instant ? 'instant' : phase)}))
        })()
        return Promise.all([release,click])
      }
      const [[portal,entries]] = await Promise.all([interact(),model])
      measured(phase,entries)
      if (instant) console.log('Joint prewarm',JSON.stringify(prewarmTimeline(phase,groups[phase],entries,
        diagnostic ? Math.min(...entries.map(e=>e.login)) : performance.timeOrigin+epoch)))
      if (diagnostic) {
        const result = continuousMetrics(entries,portal,rows,observer)
        const origin = Math.min(...entries.map(r => r.login))
        console.log('Joint streams',JSON.stringify({phase,...streamTimeline(origin,entries,rows,result.streams)}))
        console.log('Continuous coverage',JSON.stringify(result.summary))
        waves.push(...portal.map(batch => batch.map(r => r.receipt)))
        streams.push(...result.streams)
        continue
      }
      // Count only requests on the wire. Keep full fetch durations for the latency SLO.
      const network = portal.map(({index,result}) => {
        assert.ok(result.http && result.start <= result.http.start+1 && result.http.end <= result.end+1)
        return {index,result:{...result,...result.http}}
      })
      const result = jointMetrics(entries,network,rows,observer)
      const origin = performance.timeOrigin+epoch
      console.log('Joint streams',JSON.stringify({phase,...streamTimeline(origin,entries,rows,result.streams)}))
      if (timing) {
        const timeline = timing.summary(epoch,entries,portal)
        offset_ms = timeline.offset_ms
        leading = timeline.leading
        assert.equal(timeline.common_ms > 0,result.summary.portal_peak === 20)
        console.log('Joint timeline',JSON.stringify({phase,...timeline}))
      }
      console.log('Joint overlap',JSON.stringify({phase,offset_ms,model_offset_ms,leading,...result.summary}))
      waves.push(portal.map(r=>r.receipt))
      streams.push(...result.streams)
    }
  } finally { stopped.done = true }
  const read_ms = await reads
  const all = [accounts,...Object.values(groups)].flat()
  assert.equal(new Set(all.map(a=>a.page.context())).size,all.length)
  assert.equal(new Set(models.flat().map(r=>r.session)).size,models.flat().length)
  const chats = accounts.map(({loginId:login,handoffId:handoff,owner},index) => {
    const ids = Object.entries(groups).map(([name,group]) => {
      assert.equal(group[index].owner,owner)
      return [name,credential(group[index])]
    })
    const turns = models.map(rows => {
      const {session,turn,call,tg_sha256} = rows[index]
      return {session,turn,call,tg_sha256}
    })
    return {login,handoff,...Object.fromEntries(ids),turns}
  })
  const before = performance.now()
  await revoke()
  for (const group of Object.values(groups))
    await together(group,'revoke',async (a,i) => assert.equal(await status(a),i===0?401:200))
  const revoke_to_verified_ms = Math.ceil(performance.now()-before)
  assert.ok(revoke_to_verified_ms <= 30000)
  accounts.forEach(checkGuard)
  observer.verifyCapacity()
  receipt('assistant',{chats,streams},65536)
  receipt('nine',waves,262144)
  console.log('Joint verified',JSON.stringify({round,read_ms,contexts:all.length,revoke_to_verified_ms}))
}
