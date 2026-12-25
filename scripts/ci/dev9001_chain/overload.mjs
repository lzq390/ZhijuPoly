// P09 runs in the disposable portal after the P08 smoke and before revocation.
// Each stage reads the same 20 records and logins. Never emit the records,
// account IDs, headers, or response bodies in public timing output.
import assert from 'node:assert/strict'
import {portal} from './origins.mjs'
import {lstatSync,readFileSync} from 'node:fs'
import {businessCommand,businessPlan,businessSummary,verifyBusiness} from './business.mjs'

const users = 20, cadence = 3000, recoveryDeadline = 60000
const reads = ['session','subscription','orders','allowances','operations','usage_records',
  'library_list','knowledge_sources','overview','detail','foreign']
const profiles = ['mixed','overview','library_list']
const round = n => Number.isFinite(n) ? Math.round(n*1000)/1000 : null
const now = () => performance.timeOrigin+performance.now()

export function overloadPlan(count,profile) {
  assert.ok([20,40,80].includes(count) && profiles.includes(profile))
  return Array.from({length:count},(_,i) => ({
    index:i%users,slot:Math.floor(i/users),route:profile === 'mixed' ? reads[i%reads.length] : profile,
    phase:'final',tick:0,
  }))
}

// Invoke once per browser context. Each GET has its own URL so even four
// simultaneous identical reads cannot share a cache entry or timing record.
export async function readBatch({loginId,handoffId,commands,release,portal='https://app.dev.test:9001'}) {
  const active = () => location.origin === portal &&
    window.abEvents?.handoffId === handoffId && !window.abEvents.expired && !window.abEvents.failed
  if (!active()) throw Error('Portal unavailable')
  performance.clearResourceTimings()
  const urls = commands.map(({method,path,tag}) => {
    const url = new URL('/api/v1/'+path,location.origin)
    if (method !== 'GET' || url.origin !== location.origin || !url.pathname.startsWith('/api/v1/'))
      throw Error('Expected a local portal read')
    url.searchParams.set('overload_sample',tag)
    return url.href
  })
  const clock = () => performance.timeOrigin+performance.now()
  while (clock() < release) await new Promise(done => setTimeout(done,Math.max(1,release-clock())))
  if (!active()) throw Error('Grant changed')
  return Promise.all(urls.map(async (url,i) => {
    const start = clock()
    let response
    try {
      response = await fetch(url,{headers:{'X-Session-Context':loginId},credentials:'same-origin',
        cache:'no-store',redirect:'error',signal:AbortSignal.timeout(10000)})
      const data = await response.json(), end = clock()
      if (commands[i].path === 'auth/session') {
        data.hasToken = typeof data.csrf_token === 'string' && !!data.csrf_token
        delete data.csrf_token
      }
      // requestStart excludes browser-side connection queuing. responseEnd
      // excludes JSON parsing, Node validation and waiting for sibling reads.
      const entries = performance.getEntriesByName(url,'resource')
      const entry = entries[0]
      const real = entries.length === 1 && entry.initiatorType === 'fetch' && entry.transferSize > 0 &&
        entry.requestStart > 0 && entry.requestStart <= entry.responseStart && entry.responseStart <= entry.responseEnd
      return {start,end,data,status:response.status,...(real && {
        sent:performance.timeOrigin+entry.requestStart,received:performance.timeOrigin+entry.responseEnd})}
    } catch (err) {
      return {start,end:clock(),status:response?.status ?? 0,
        error:err.name === 'TimeoutError' ? 'timeout' : response ? 'invalid_json' : 'transport'}
    }
  }))
}

function overlap(rows,first,last) {
  const edges = []
  for (const r of rows) {
    if (Number.isFinite(r[first]) && Number.isFinite(r[last]) && r[first]<r[last])
      edges.push([r[first],1],[r[last],-1])
  }
  let current = 0, peak = 0
  for (const [,direction] of edges.sort((a,b) => a[0]-b[0] || a[1]-b[1])) {
    current += direction
    peak = Math.max(peak,current)
  }
  return peak
}

export function overloadStats(rows,release,limit) {
  const summary = businessSummary(rows)
  const size = rows.length
  assert.ok([20,40,80].includes(size))
  assert.equal(new Set(rows.map(r => r.index+':'+r.slot)).size,size)
  const over = Array(users).fill(0)
  for (const r of rows) {
    assert.ok(Number.isInteger(r.index) && r.index >= 0 && r.index < users &&
      Number.isInteger(r.slot) && r.slot >= 0 && r.slot < size/users)
    if (!r.verified || r.ms > limit) over[r.index]++
  }
  const wire = rows.filter(r => Number.isFinite(r.sent) && r.received > r.sent)
  const peak = overlap(rows,'sent','received')
  const common = peak === size ? Math.min(...wire.map(r => r.received))-Math.max(...wire.map(r => r.sent)) : 0
  const wall = Math.max(...rows.map(r => r.ms ?? 0))
  return {...summary,target_ms:limit,over_target_or_failed:over,within_p95:over.reduce((a,b) => a+b,0)<=Math.floor(size*.05),
    peak_fetch:overlap(rows,'start','end'),peak_http:peak,common_http_ms:round(common),
    http_start_spread_ms:wire.length ? round(Math.max(...wire.map(r=>r.sent))-Math.min(...wire.map(r=>r.sent))) : null,
    wall_ms:round(wall),verified_per_s:round(wall ? 1000*summary.verified/wall : null),
    samples:rows.map(r => ({index:r.index,slot:r.slot,route:r.route,status:r.status ?? 0,error:r.error ?? null,
      start_ms:round(r.start-release),sent_ms:round(r.sent-release),received_ms:round(r.received-release),
      fetch_ms:round(r.elapsed),scheduled_ms:round(r.ms)}))}
}

export function acceptOverloadRead(actor,row,result,release) {
  const {status,start,end,sent,received,error} = result
  Object.assign(row,{status,start,end,sent,received,elapsed:end-start,ms:end-release})
  if (error) {
    row.error = error
    return
  }
  try {
    verifyBusiness(actor,row,result,actor.revision)
    // Clocks are quantized independently in the browser.
    assert.ok(release <= start && start < end && start-1 <= sent && sent < received && received <= end+1)
    row.verified = true
  } catch (e) {
    row.error = e.constructor.name === 'ForeignData' ? 'foreign' : 'invalid'
  }
}

async function wave(actors,stage,phase,number,release,limit) {
  const profile = phase === 'stress' ? profiles[number-1] : 'mixed'
  const rows = overloadPlan(phase === 'stress' ? stage : users,profile)
  await Promise.all(actors.map(async actor => {
    const batch = rows.filter(r => r.index === actor.index)
    const commands = batch.map(r => ({...businessCommand(actor,r,actors),
      tag:[stage,phase,number,r.index,r.slot].join('-')}))
    const {page,loginId,handoffId} = actor
    try {
      const results = await page.evaluate(readBatch,{loginId,handoffId,commands,release,portal})
      assert.equal(results.length,batch.length)
      batch.forEach((r,i) => acceptOverloadRead(actor,r,results[i],release))
    } catch {
      for (const r of batch) if (!r.verified) r.error = 'browser'
    }
  }))
  const stats = overloadStats(rows,release,limit)
  console.log('Overload wave',JSON.stringify({stage,phase,number,profile,...stats}))
  assert.equal(stats.verified,rows.length,'Unverified business read')
  assert.equal(stats.peak_http,rows.length,'Incomplete network overlap')
  return stats
}

// Compare the same mixed request distribution to the three pre-stage
// probes. Freeze a 20% jitter margin, always bounded by the normal 2 s SLO.
export function recoveryLimit(values) {
  assert.ok(values.length === 3 && values.every(n => Number.isFinite(n) && n > 0 && n <= 2000))
  return Math.min(2000,Math.ceil(1.2*Math.max(...values)))
}

async function stage(actors,count) {
  const baseline = []
  const first = now()+200
  for (let n=0; n<3; n++) {
    const sample = await wave(actors,count,'baseline',n+1,first+n*cadence,2000)
    assert.ok(sample.within_p95)
    baseline.push(sample.p95_ms)
  }
  const limit = recoveryLimit(baseline)
  const stress = []
  for (let i=1; i<=profiles.length; i++) {
    const stats = await wave(actors,count,'stress',i,now()+200,count===40 ? 4000 : 7000)
    stress.push(stats)
    if (!stats.within_p95) break
  }
  // No cooldown between the stressful wave and the return to the original
  // 20-user read mix. Preserve every attempt, including slow transient waves.
  const done = now(), deadline = done+recoveryDeadline
  let consecutive = 0, probes = 0, finished
  while (consecutive<2 && now()+200<deadline) {
    const release = done+200+probes*cadence
    if (release>=deadline) break
    const stats = await wave(actors,count,'recovery',++probes,release,limit)
    finished = now()-done
    consecutive = stats.within_p95 ? consecutive+1 : 0
  }
  const recovered = consecutive===2 && finished<=recoveryDeadline
  const result = {stage:count,baseline_p95_ms:baseline,threshold_ms:limit,probes,
    recovered,recovery_ms:round(finished),deadline_ms:recoveryDeadline}
  console.log('Overload recovery',JSON.stringify(result))
  assert.ok(recovered && stress.length===3 && stress.every(s=>s.within_p95))
  return result
}

// Require the preceding minute on this station to pass before even the
// first 40-stage baseline. Compare unrounded samples at the nearest rank.
export function verifyOverloadSmoke(evidence) {
  assert.ok(evidence && Number.isFinite(evidence.wall_ms) && evidence.wall_ms >= 60000,
    'Incomplete smoke minute')
  const {regular,waves} = evidence
  assert.equal(waves.length,1)
  const [{wave,verified,foreign404,samples,same_owner_browser_inflight:overlap}] = waves
  assert.ok(wave === 'burst-1' && verified === 40 && foreign404 === 40 && samples.length === 40)
  assert.ok(overlap.observed === users && overlap.owners === users && overlap.peak_owners === users &&
    overlap.overlap_ms.length === users && overlap.overlap_ms.every(t => Number.isFinite(t) && t > 0))
  function channel(name) {
    const rows = samples.filter(r => r.channel === name).sort((a,b) => a.index-b.index)
    assert.ok(rows.length === users && rows.every((r,i) => r.index === i), 'Missing smoke owner')
    return rows
  }
  const portal = channel('portal'), assistant = channel('assistant')
  function p95(rows,field,limit,label) {
    const values = rows.map(row => row[field])
    assert.ok(values.length && values.every(t => Number.isFinite(t) && t >= 0), 'Missing smoke timing')
    const value = values.sort((a,b) => a-b)[Math.ceil(95*values.length/100)-1]
    assert.ok(value <= limit, label+' smoke P95')
    return value
  }
  const portal_ms = p95(portal,'http_ms',5000,'portal Tg')
  const first_ms = p95(assistant,'first_visible_ms',45000,'tool first')
  const complete_ms = p95(assistant,'visible_answer_ms',60000,'tool answer')
  assert.ok(assistant.every(r => r.first_visible_ms <= r.visible_answer_ms && r.visible_answer_ms <= 120000),
    'Invalid tool answer timing')

  const plan = businessPlan(true).flatMap(t => t.rows.filter(r => r.phase === 'regular'))
  assert.ok(regular.length === 400 && regular.length === plan.length && plan.every((slot,i) => {
    const row = regular[i]
    return row.verified === true && !row.error && row.phase === 'regular' && row.tick === slot.tick &&
      row.index === slot.index && row.route === slot.route
  }), 'Missing regular smoke request')
  const regular_ms = p95(regular,'ms',2000,'regular business')
  const routes = new Set(plan.map(r => r.route))
  assert.equal(routes.size,13)
  const route_ms = Object.fromEntries([...routes].map(route =>
    [route,p95(regular.filter(r => r.route === route),'ms',2000,route)]))
  return {portal_ms,first_ms,complete_ms,regular_ms,route_ms}
}

export async function runOverload(accounts,bursts,expectedUsage,smokeEvidence) {
  const smokeP95 = verifyOverloadSmoke(smokeEvidence)
  console.log('Overload smoke P95',JSON.stringify(smokeP95))
  assert.equal(accounts.length,users)
  for (const key of ['owner','loginId','handoffId']) assert.equal(new Set(accounts.map(a=>a[key])).size,users)
  assert.equal(new Set(accounts.map(a=>a.page.context())).size,users)
  const file = '/run/dev9001/business-receipts.json'
  const info = lstatSync(file)
  assert.ok(info.isFile() && info.nlink===1 && (info.mode & 0o777)===0o600 && info.size<=8192)
  const {members} = JSON.parse(readFileSync(file,'utf8'))
  assert.equal(members.length,users)
  assert.equal(new Set(members.map(r=>r.id)).size,users)
  assert.equal(bursts.length,1)
  assert.equal(bursts[0].dualPortal.length,users)
  // Each owner has two Tg operations, two prediction tasks, and the
  // standardization tasks. The snapshot stays in the Node process.
  assert.ok(expectedUsage instanceof Map)
  assert.equal(expectedUsage.size,members.reduce((n,r) => n+4+r.standardized,0))
  const actors = accounts.map(({page,loginId,owner,handoffId},index) => {
    const {id,revision,standardized} = members[index]
    const operation = bursts[0].dualPortal[index].operation
    assert.ok([id,operation].every(s => /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/.test(s)) &&
      Number.isSafeInteger(revision) && revision>1 && Number.isSafeInteger(standardized) && standardized>0)
    assert.deepEqual(expectedUsage.get(operation),{index,module:'predict'})
    return {index,page,loginId,owner,handoffId,id,revision,standardized,expectedUsage,predictions:[operation],writing:false}
  })
  const results = []
  for (const count of [40,80]) results.push(await stage(actors,count))
  console.log('Overload verified',JSON.stringify({users,waves:6,read_requests:360,results}))
  return results
}
