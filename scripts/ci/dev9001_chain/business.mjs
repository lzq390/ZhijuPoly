// Disposable P08 browser exercise. Only the already authenticated portal pages
// issue HTTP. No credentials, record IDs or response text enter public reports.
import assert from 'node:assert/strict'
import {portal} from './origins.mjs'
import {createHash,randomUUID} from 'node:crypto'
import {writeFileSync} from 'node:fs'
import {setTimeout as sleep} from 'node:timers/promises'
import {isDeepStrictEqual} from 'node:util'

const cadence = 3000, users = 20, ticksPerMinute = 20
const extra = ['overview','library_list','rename']
const library = 'structure-library/records'
const paths = {
  session:'auth/session',subscription:'billing/subscription',orders:'billing/orders',
  allowances:'usage/entitlements',operations:'usage/operations',usage_records:'usage/records',
  library_list:library,knowledge_sources:'knowledge/sources',overview:'overview',
  detail:library,foreign:library,standardize:'structure/standardize-smiles',rename:library,
}
const routes = Object.keys(paths)
const ket = {root:{nodes:[{$ref:'m'}]},m:{type:'molecule',atoms:[{label:'C'}],bonds:[]}}
const uuid = /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/
const marker = (actor,revision) => 'biz-' + String.fromCharCode(65+actor.index) + '-' + revision
const integer = n => Number.isSafeInteger(n) && n >= 0
const empty = a => Array.isArray(a) && a.length === 0

export function businessPlan(smoke,withNine=false) {
  assert.ok(!withNine || smoke === false)
  const ticks = smoke ? 20 : 600
  return Array.from({length:ticks},(_,tick) => {
    const rows = Array.from({length:users},(_,index) => {
      const at = n => routes[(index+n)%routes.length]
      // At a burst boundary the regular and extra PATCH cannot both use the
      // same revision. Swap two regular slots in that same 13-request cycle.
      const route = tick%100 === 0 && at(tick) === 'rename' ? at(tick+1) :
        tick%100 === 1 && at(tick-1) === 'rename' ? 'rename' : at(tick)
      return {tick,index,route,phase:'regular'}
    })
    if (tick%100 === 0) {
      for (const route of extra)
        for (let index=0; index<users; index++) rows.push({tick,index,route,phase:'extra'})
    }
    return {tick,rows,tg:smoke ? tick === 0 : [100,300,500].includes(tick),
      ...(withNine && {nine:[60,260,460].includes(tick)})}
  })
}

// The closure remains in one independent browser context for the entire run.
// Every write uses this session's own CSRF token. Each auth/session read is
// itself a measured request, including the initial check before creating data.
function portalClient({owner,loginId,portal}) {
  if (location.origin !== portal) throw Error('Unexpected portal')
  let csrf
  return async ({path,method,body}) => {
    const headers = {'X-Session-Context':loginId}
    if (body) {
      if (!csrf) throw Error('Missing browser session')
      headers['X-CSRF-Token'] = csrf
      headers['Content-Type'] = 'application/json'
    }
    const start = performance.now()
    let response
    try {
      response = await fetch('/api/v1/' + path,{method,headers,body:JSON.stringify(body),
        cache:'no-store',redirect:'error',credentials:'same-origin',signal:AbortSignal.timeout(10000)})
      const data = await response.json()
      const elapsed = performance.now()-start
      if (path === 'auth/session') {
        const token = data.csrf_token
        delete data.csrf_token
        data.hasToken = typeof token === 'string' && !!token
        if (response.ok && data.hasToken && data.user?.id === owner && data.session_id === loginId)
          csrf = token
      }
      return {status:response.status,data,elapsed,start:performance.timeOrigin+start,
        request:response.headers.get('x-usage-request-id'),operation:response.headers.get('x-usage-operation-id')}
    } catch (err) {
      return {status:response?.status ?? 0,elapsed:performance.now()-start,start:performance.timeOrigin+start,
        error:err.name === 'TimeoutError' ? 'timeout' : response ? 'invalid_json' : 'transport'}
    }
  }
}

export function businessCommand(actor,row,actors) {
  const {route,tick,phase,index} = row
  const get = {method:'GET',path:paths[route]}
  switch (route) {
    case 'create':
      return {method:'POST',path:library,body:{name:marker(actor,1),smiles:'C',ket,
        editor_version:'capacity-test',client_request_id:randomUUID()}}
    case 'standardize':
      return {method:'POST',path:get.path,body:{smiles:'OCC'}}
    case 'rename':
      return {method:'PATCH',path:library+'/'+actor.id,body:{
        name:marker(actor,actor.revision+1),metadata_revision:actor.revision}}
    case 'detail': get.path += '/'+actor.id; break
    case 'foreign': {
      // Rotate targets each cycle. Every directed pair is checked at least
      // twice in a full run, against a record read by its real owner first.
      const other = actors[(index+1+Math.floor(tick/routes.length)%(users-1))%users]
      assert.ok(other !== actor && uuid.test(other.id))
      get.path += '/'+other.id
      break
    }
    case 'overview': {
      const end = new Date(), start = new Date(end)
      start.setUTCDate(start.getUTCDate()-6)
      start.setUTCHours(0,0,0,0)
      get.path += '?' + new URLSearchParams({start:start.toISOString(),end:end.toISOString()})
      break
    }
    case 'usage_records': if (phase === 'final') get.path += '?page_size=100'; break
  }
  return get
}

class ForeignData extends Error {}
function own(condition) {
  if (!condition) throw new ForeignData()
}

function checkEnvelope(data,actor) {
  if (!data || typeof data !== 'object') return
  for (const [key,value] of Object.entries(data)) {
    if (['owner_user_id','owner_id','user_id'].includes(key)) own(value === actor.owner)
    if (['error','errors','detail'].includes(key)) assert.ok(!value || empty(value))
    if (['ok','success'].includes(key)) assert.notEqual(value,false)
    if (key === 'status') assert.notEqual(value,'error')
    checkEnvelope(value,actor)
  }
}

function knowledge(data) {
  assert.equal(data.sources.length,2)
  const legacy = data.sources.find(s => s.data_source === 'legacy')
  const papers = data.sources.find(s => s.data_source === 'extracted_literature')
  assert.ok(legacy.enabled === true && legacy.ready === true && legacy.total === 2000 && !legacy.reason)
  assert.ok(papers.enabled === false && papers.ready === false && papers.total === 0 &&
    papers.reason === 'LITERATURE_DISABLED')
}

function allowances(data) {
  assert.ok(data.enabled === true && data.tier === 'member' && data.mode === 'example' &&
    data.request_observation_degraded === false && data.unknown_across_periods === 0)
  assert.ok(Array.isArray(data.pools) && data.pools.length > 0)
  assert.equal(new Set(data.pools.map(p => p.pool_id)).size,data.pools.length)
  for (const p of data.pools) {
    assert.ok(p.pool_id && integer(p.success_used) && integer(p.reserved) && p.unknown === 0)
    assert.ok(p.limit === null ? p.remaining === null :
      integer(p.limit) && p.remaining === p.limit-p.success_used-p.reserved && p.remaining >= 0)
  }
}

function structure(item,actor,revision,overview=false) {
  own(item.id === actor.id && item.name.startsWith(marker(actor,'')))
  // A list and the extra rename intentionally overlap. Only revisions that
  // existed during this read, or the one actually being written, are legal.
  const rev = overview ? Number(item.name.split('-').at(-1)) : item.metadata_revision
  assert.ok(integer(rev) && rev >= revision && rev <= actor.revision + Number(actor.writing))
  assert.ok(item.name === marker(actor,rev))
  if (!overview) assert.ok(item.canonical_smiles === 'C' && item.smiles === 'C' && item.editor_version === 'capacity-test')
}

function overview(data) {
  for (const key of ['monomerMd','monomerDft','polymerMd','polymerizationBatch']) {
    const page = data.tasks[key]
    assert.ok(page && Array.isArray(page.items))
    own(empty(page.items) && page.total === 0)
  }
  knowledge(data.knowledge)
  assert.ok(empty(data.summary.daily) && empty(data.recent.items))
  for (const warnings of [data.summary.coverage.warnings,data.recent.warnings])
    assert.ok(Array.isArray(warnings) && warnings.length && warnings.every(w =>
      typeof w === 'string' && !w.includes('计量写入出现异常')))
}

function bind(actor,key) {
  if (actor.identities.has(key)) own(actor.identities.get(key) === actor.index)
  actor.identities.set(key,actor.index)
}

function usage(actor,data,operations,final) {
  const items = data.items
  assert.ok(Array.isArray(items))
  if (operations) {
    assert.ok(data.has_more === false && data.offset === 0 && data.limit === 25 &&
      items.length <= (actor.nine ? 9 : 6))
  } else {
    assert.ok(integer(data.total) && data.page === 1 && data.page_size === (final ? 100 : 25))
    assert.equal(items.length,Math.min(data.total,data.page_size))
  }
  const seen = new Set()
  for (const item of items) {
    const id = operations ? item.operation_id : item.task_id
    if (operations) {
      assert.ok(uuid.test(id) && item.module === 'predict')
      assert.ok(item.state === 'succeeded' ? item.qualified === true :
        !final && ['reserved','dispatching','running'].includes(item.state))
    } else {
      assert.ok(id.startsWith('request:') && uuid.test(id.slice(8)) && item.attempt_id === '1')
      assert.ok(item.kind === 'task' && ['predict','structure'].includes(item.module))
      assert.ok(item.status === 'completed' || (!final && ['queued','running'].includes(item.status)))
    }
    // P09 samples only a subset of owners on these routes. Check against
    // the complete P08 final reads without learning new IDs during overload.
    if (actor.expectedUsage) {
      const expected = actor.expectedUsage.get(id)
      own(expected?.index === actor.index && expected.module === item.module)
    } else bind(actor,id)
    assert.ok(!seen.has(id))
    seen.add(id)
  }
  if (final) {
    // Each dual burst contributes an assistant and a portal task. Each
    // additional nine-property request is one task with nine executions.
    const count = 2*actor.predictions.length + (actor.nine?.length ?? 0)
    assert.equal(items.length,operations ? count : count+actor.standardized)
    if (operations) own([...actor.predictions,...(actor.nine ?? [])].every(id => seen.has(id)))
    else assert.equal(items.filter(i => i.module === 'predict').length,count)
    if (actor.captureUsage) for (const item of items)
      actor.captureUsage.set(operations ? item.operation_id : item.task_id,{index:actor.index,module:item.module})
  }
}

export function verifyBusiness(actor,row,result,revision) {
  const {route,phase} = row, {status,data} = result
  if (route === 'foreign') {
    own(status < 200 || status >= 300)
    assert.equal(status,404)
    own(isDeepStrictEqual(data,{detail:{code:'structure_not_found',message:'结构记录不存在或已删除。'}}))
    return
  }
  assert.equal(status,route === 'create' ? 201 : 200)
  assert.ok(data && typeof data === 'object' && !Array.isArray(data))
  checkEnvelope(data,actor)
  switch (route) {
    case 'session':
      own(data.user?.id === actor.owner && data.session_id === actor.loginId)
      assert.ok(data.authenticated === true && data.account_type === 'member' && data.hasToken === true &&
        data.capabilities?.['openscience.use'] === true && data.capabilities['openscience.private'] === true)
      break
    case 'subscription':
      assert.ok(data.account_type === 'member' && data.source === 'admin' && data.expires_at === null &&
        data.purchase_blocked === true && Number.isFinite(Date.parse(data.server_time)))
      break
    case 'orders': own(empty(data.items)); break
    case 'allowances': allowances(data); break
    case 'operations':
    case 'usage_records': usage(actor,data,route === 'operations',phase === 'final'); break
    case 'knowledge_sources': knowledge(data); break
    case 'create':
      assert.ok(uuid.test(data.id) && data.metadata_revision === 1 && !actor.id)
      bind(actor,data.id)
      actor.id = data.id
      actor.revision = 1
      structure(data,actor,1)
      assert.ok(isDeepStrictEqual(data.ket,ket))
      break
    case 'detail':
      structure(data,actor,revision)
      assert.ok(isDeepStrictEqual(data.ket,ket))
      break
    case 'library_list':
    case 'overview': {
      const list = route === 'overview' ? data.structures : data
      assert.ok(Array.isArray(list.items) && list.next_cursor === null)
      own(list.items.length === 1)
      structure(list.items[0],actor,revision,route === 'overview')
      if (route === 'overview') overview(data)
      break
    }
    case 'rename':
      structure(data,actor,revision+1)
      assert.equal(data.metadata_revision,revision+1)
      actor.revision++
      break
    case 'standardize':
      assert.ok(data.input_smiles === 'OCC' && data.standardized_smiles === 'CCO' &&
        data.changed === true && Number.isFinite(data.query_time_ms) && data.query_time_ms >= 0)
      assert.ok(uuid.test(result.request) && result.operation === null && !actor.identities.has(result.request))
      bind(actor,result.request)
      actor.requests.push(result.request)
      actor.standardized++
      break
    default: throw Error('Unknown business action')
  }
}

const round = v => Number.isFinite(v) ? Math.round(v*10)/10 : null

// Failed and missed samples are ordered after every verified result. A null
// percentile means there were too few verified responses to reach that rank.
export function businessSummary(rows) {
  const good = rows.filter(r => r.verified)
  const count = predicate => rows.filter(predicate).length
  const delay = good.toSorted((a,b) => a.ms-b.ms)
  const rank = p => round(delay[Math.ceil(rows.length*p)-1]?.ms)
  const wire = good.map(r => r.elapsed).sort((a,b) => a-b)
  const starts = rows.map(r => r.start).filter(Number.isFinite)
  const over = Array(users).fill(0)
  for (const row of rows) if (!row.verified || row.ms>2000) over[row.index]++
  const expected = count(r => r.verified && r.route === 'foreign')
  return {planned:rows.length,verified:good.length,success:good.length-expected,expected404:expected,
    missed:count(r => r.error === 'missed'),missing:count(r => !r.verified && !r.error),
    errors:count(r => r.error && r.error !== 'missed'),timeouts:count(r => r.error === 'timeout'),
    foreign:count(r => r.error === 'foreign'),http429:count(r => r.status === 429),
    http5xx:count(r => r.status >= 500),p50_ms:rank(.5),p95_ms:rank(.95),p99_ms:rank(.99),max_ms:rank(1),
    slowest_verified_index:delay.at(-1)?.index ?? null,max_verified_ms:round(delay.at(-1)?.ms),
    max_observed_ms:round(Math.max(...rows.map(r => r.ms).filter(Number.isFinite))),
    fetch_p95_ms:round(wire[Math.ceil(rows.length*.95)-1]),over_2s_or_failed:over,
    start_spread_ms:starts.length ? round(Math.max(...starts)-Math.min(...starts)) : null}
}

async function measured(actor,row,actors,target) {
  const {phase,route} = row
  const regular = phase === 'regular', write = route === 'rename'
  if ((regular && actor.busy) || (write && actor.writing) || performance.now() >= target+cadence) {
    row.error = 'missed'
    return
  }
  if (regular) actor.busy = true
  if (write) actor.writing = true
  const revision = actor.revision
  try {
    const result = await actor.handle.evaluate((call,input) => call(input),businessCommand(actor,row,actors))
    row.start = result.start
    row.elapsed = result.elapsed
    row.status = result.status
    if (result.error) row.error = result.error
    else {
      verifyBusiness(actor,row,result,revision)
      row.verified = true
    }
  } catch (error) {
    row.error = error instanceof ForeignData ? 'foreign' :
      error.name === 'AssertionError' ? 'assertion' : 'unexpected'
    row.at = String(error.stack).match(/business\.mjs:\d+:\d+/)?.[0]
  } finally {
    row.ms = performance.now()-target
    if (regular) actor.busy = false
    if (write) actor.writing = false
  }
}

export function businessReceipt({id,revision,standardized,requests}) {
  assert.ok(uuid.test(id) && integer(revision) && revision > 1 && standardized > 0)
  assert.ok(standardized === requests.length && new Set(requests).size === standardized && requests.every(v => uuid.test(v)))
  return {id,revision,standardized,
    requests_sha256:createHash('sha256').update(requests.toSorted().join('/')).digest('hex')}
}

export async function runBusiness(accounts,onBurst,smoke=false,captureUsage,smokeEvidence,onNine) {
  assert.ok(accounts.length === users && typeof onBurst === 'function' && typeof smoke === 'boolean')
  assert.ok(onNine === undefined || (typeof onNine === 'function' && !smoke && !captureUsage && !smokeEvidence))
  for (const field of ['owner','loginId']) assert.equal(new Set(accounts.map(a => a[field])).size,users)
  assert.equal(new Set(accounts.map(a => a.page.context())).size,users)
  const identities = new Map()
  const actors = accounts.map(({owner,loginId},index) => ({index,owner,loginId,identities,captureUsage,
    revision:0,writing:false,standardized:0,requests:[],predictions:[],nine:onNine ? [] : undefined}))
  const plan = businessPlan(smoke,Boolean(onNine))
  const all = plan.flatMap(t => t.rows)
  const regular = all.filter(r => r.phase === 'regular')
  const bursts = [], nineWaves = [], reports = []
  const log = (label,fields) => console.log('Business ' + label,JSON.stringify({smoke,...fields}))
  const report = (label,rows,fields) => {
    const summary = businessSummary(rows)
    log(label,{...fields,...summary})
    return summary.verified === summary.planned
  }
  const failures = rows => {
    const failed = rows.filter(r => r.error)
    if (failed.length) log('failures',{count:failed.length,samples:failed.slice(0,20).map(
      ({index,phase,route,tick,status,error,at}) => ({index,phase,route,tick,status,error,at}))})
  }
  const check = async (phase,route) => {
    const rows = actors.map(({index}) => ({phase,route,index}))
    const target = performance.now()
    await Promise.all(rows.map(row => measured(actors[row.index],row,actors,target)))
    failures(rows)
    assert.ok(report(phase,rows,{route}))
  }
  log('plan',{planned:regular.length,extra:all.length-regular.length,tg:plan.filter(t => t.tg).length*40})
  try {
    await Promise.all(actors.map(async actor => {
      const {owner,loginId,index} = actor
      actor.handle = await accounts[index].page.evaluateHandle(portalClient,{owner,loginId,portal})
    }))
    for (const route of ['session','create','detail']) await check('initial',route)
    const start = performance.now()
    const waitFor = async deadline => {
      while (performance.now() < deadline) await sleep(Math.max(1,deadline-performance.now()))
    }
    let stopped = false, busy = false
    for (let first=0; first<plan.length && !stopped; first+=ticksPerMinute) {
      const minute = plan.slice(first,first+ticksPerMinute)
      const pending = []
      for (const {tick,rows,tg,nine} of minute) {
        const target = start+tick*cadence
        await waitFor(target)
        if (stopped) break
        if (tg || nine) {
          // The composer must never be shared between concurrently running
          // waves. Keep the regular requests on their original deadlines.
          if (onNine && (busy || performance.now() >= target+cadence)) {
            stopped = true
            break
          }
          busy = true
          const list = tg ? bursts : nineWaves
          const burst = tg ? onBurst(list.length) :
            onNine(list.length,tick/ticksPerMinute,performance.timeOrigin+start)
          burst.then(() => { busy = false },() => { stopped = true })
          list.push(burst)
        }
        const release = Promise.all(rows.map(async row => {
          await measured(actors[row.index],row,actors,target)
          if (row.error === 'foreign') stopped = true
        }))
        pending.push(release.then(() => {
          if (tick%100 === 0) for (const route of extra)
            report('burst',rows.filter(r => r.phase === 'extra' && r.route === route),{minute:tick/ticksPerMinute,route})
        }))
      }
      reports.push(Promise.all(pending).then(() =>
        report('minute',minute.flatMap(t => t.rows),{minute:first/ticksPerMinute+1})))
    }
    if (!stopped) await waitFor(start+plan.length*cadence)
    await Promise.all(reports)
    const wall = performance.now()-start
    const settled = await Promise.allSettled(bursts)
    const completed = await Promise.allSettled(nineWaves)
    failures(all)
    for (const route of routes) {
      const base = businessSummary(regular.filter(r => r.route === route))
      report('route',all.filter(r => r.route === route),{
        route,regular_p95_ms:base.p95_ms,regular_max_ms:base.max_ms})
    }
    report('regular',regular)
    report('extra',all.filter(r => r.phase === 'extra'))
    const passed = report('total',all,{wall_ms:round(wall),
      verified_per_s:round(all.filter(r => r.verified).length*1000/wall),bursts:settled.length})
    assert.ok(!stopped && passed && [...settled,...completed].every(s => s.status === 'fulfilled'))
    assert.equal(settled.length,smoke ? 1 : 3)
    assert.equal(completed.length,onNine ? 3 : 0)
    const result = settled.map(s => s.value)
    for (const actor of actors) {
      actor.predictions = result.map(b => b.dualPortal[actor.index].operation)
      if (onNine) actor.nine = completed.map(s => s.value[actor.index].operation)
      const operations = [...actor.predictions,...(actor.nine ?? [])]
      assert.equal(new Set(operations).size,result.length+completed.length)
      for (const id of operations) bind(actor,id)
    }
    for (const route of ['detail','operations','usage_records']) await check('final',route)
    // Keep raw scheduled-to-verified latencies in memory for the pre-load gate.
    // Extra requests still require verification, but have a separate latency report.
    if (smokeEvidence) {
      assert.ok(smoke)
      smokeEvidence.wall_ms = wall
      smokeEvidence.regular = regular
    }
    const data = JSON.stringify({members:actors.map(businessReceipt)})
    assert.ok(Buffer.byteLength(data) <= 8192)
    writeFileSync('/run/dev9001/business-receipts.json',data,{mode:0o600,flag:'wx'})
    return result
  } finally {
    await Promise.all(actors.map(a => a.handle?.dispose()))
  }
}
