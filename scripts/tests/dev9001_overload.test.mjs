// Pure plans, browser clock specimens and response validation. No HTTP listener.
import test from 'node:test'
import assert from 'node:assert/strict'
import {runInNewContext} from 'node:vm'
import {acceptOverloadRead,overloadPlan,overloadStats,readBatch,recoveryLimit,runOverload,
  verifyOverloadSmoke} from '../ci/dev9001_chain/overload.mjs'
import {businessCommand,businessPlan,verifyBusiness} from '../ci/dev9001_chain/business.mjs'

const id = n => '00000000-0000-4000-8000-'+String(n).padStart(12,'0')
const actors = Array.from({length:20},(_,index) => ({
  index,id:id(index+1),loginId:id(index+21),owner:id(index+41),revision:3,writing:false,
}))

function smoke() {
  const regular = businessPlan(true).flatMap(t => t.rows.filter(r => r.phase === 'regular'))
    .map(row => ({...row,verified:true,ms:2000}))
  const samples = actors.flatMap(({index}) => [
    {index,channel:'portal',http_ms:index === 0 ? 5001 : 5000},
    {index,channel:'assistant',first_visible_ms:index === 0 ? 45001 : 45000,
      visible_answer_ms:index === 0 ? 120000 : 60000},
  ])
  return {wall_ms:60000,regular,waves:[{wave:'burst-1',samples,verified:40,foreign404:40,
    same_owner_browser_inflight:{observed:20,owners:20,peak_owners:20,overlap_ms:Array(20).fill(1)}}]}
}

test('overload requires the full smoke minute and accepts one outlier per 20 dual samples',() => {
  const evidence = smoke()
  const first = evidence.regular.find(row => row.route === 'overview')
  first.ms = 2000.01
  const result = verifyOverloadSmoke(evidence)
  assert.equal(result.portal_ms,5000)
  assert.equal(result.first_ms,45000)
  assert.equal(result.complete_ms,60000)
  assert.equal(result.regular_ms,2000)
  assert.equal(Object.keys(result.route_ms).length,13)
  assert.equal(result.route_ms.overview,2000)
})

test('a second slow dual sample blocks overload before any baseline request, without rounding',async () => {
  for (const [i,key,limit,label] of [[2,'http_ms',5000,/portal Tg/],
    [3,'first_visible_ms',45000,/tool first/],[3,'visible_answer_ms',60000,/tool answer/]]) {
    const evidence = smoke()
    evidence.waves[0].samples[i][key] = limit + 0.01
    await assert.rejects(runOverload([],[],new Map(),evidence),label)
  }
})

test('each of the 13 regular routes must meet its own unrounded two-second P95',() => {
  const routes = new Set(smoke().regular.map(row => row.route))
  assert.equal(routes.size,13)
  for (const route of routes) {
    const evidence = smoke()
    const rows = evidence.regular.filter(row => row.route === route)
    for (const row of rows.slice(0,Math.floor(rows.length/20)+1)) row.ms = 2000.01
    assert.throws(() => verifyOverloadSmoke(evidence),new RegExp(route+' smoke P95'))
  }
  const slow = smoke()
  for (const row of slow.regular.slice(0,21)) row.ms = 2000.01
  assert.throws(() => verifyOverloadSmoke(slow),/regular business/)
})

test('missing, mistimed, duplicated or failed smoke evidence blocks overload',() => {
  for (const change of [
    e => { e.wall_ms = 59999.9 }, e => e.waves.pop(), e => e.waves.push(e.waves[0]),
    e => { e.waves[0].samples[1].visible_answer_ms = 120001 },
    e => { e.waves[0].samples[1].first_visible_ms = null },
    e => { e.waves[0].samples[1].first_visible_ms = 120001 },
    e => { e.waves[0].samples[0].index = 1 }, e => e.waves[0].samples.pop(),
    e => { e.waves[0].same_owner_browser_inflight.peak_owners = 19 },
    e => { e.regular[0].phase = 'extra' }, e => { e.regular[0] = e.regular[1] },
    e => { e.regular[0].verified = false }, e => { e.regular[0].ms = NaN }, e => e.regular.pop(),
  ]) {
    const evidence = smoke()
    change(evidence)
    assert.throws(() => verifyOverloadSmoke(evidence))
  }
})

test('P09 waves are reads from 20 owners, each issuing one, two or four requests',() => {
  for (const count of [20,40,80]) {
    for (const profile of ['mixed','overview','library_list']) {
      const rows = overloadPlan(count,profile)
      assert.equal(rows.length,count)
      assert.equal(new Set(rows.map(r => r.route)).size,profile === 'mixed' ? 11 : 1)
      for (const actor of actors) {
        const mine = rows.filter(r => r.index===actor.index)
        assert.equal(mine.length,count/20)
        assert.equal(new Set(mine.map(r => r.slot)).size,count/20)
        for (const row of mine) {
          const cmd = businessCommand(actor,row,actors)
          assert.equal(cmd.method,'GET')
          assert.equal(cmd.body,undefined)
          if (row.route === 'foreign') assert.ok(cmd.path.endsWith(actors[(row.index+1)%20].id))
        }
      }
    }
  }
  for (const count of [0,21,79,81]) assert.throws(() => overloadPlan(count,'mixed'))
  for (const profile of ['rename','create','standardize']) assert.throws(() => overloadPlan(40,profile))
})

const release = 500
function samples(n) {
  return overloadPlan(n,'overview').map((r,i) => ({...r,start:release+i,end:release+1000+i,
    sent:release+i+1,received:release+900+i,status:200,verified:true,elapsed:1000,ms:1000+i}))
}

test('peak counts only true HTTP overlap, excluding browser queue, parsing time and exact ties',() => {
  const rows = samples(80)
  const stats = overloadStats(rows,release,7000)
  assert.equal(stats.peak_http,80)
  assert.equal(stats.common_http_ms,820)
  assert.equal(stats.p50_ms,1039)
  assert.equal(stats.p95_ms,1075)
  assert.equal(stats.p99_ms,1079)
  assert.equal(stats.fetch_p95_ms,1000)
  assert.equal(stats.slowest_verified_index,19)
  assert.equal(stats.samples[0].sent_ms,1)
  assert.equal(stats.samples[79].scheduled_ms,1079)
  rows[0].received = rows[79].sent
  const split = overloadStats(rows,release,7000)
  assert.equal(split.peak_fetch,80)
  assert.equal(split.peak_http,79)
  assert.equal(split.common_http_ms,0)
  rows[78].slot = rows[58].slot
  assert.throws(() => overloadStats(rows,release,7000))
})

test('late or absent reads stay in the percentile denominator and per-owner counts',() => {
  const rows = samples(40)
  rows[0].ms = 4000
  rows[1].ms = 4000.01
  rows[2].verified = false
  rows[2].status = 429
  rows[2].error = 'invalid'
  const first = overloadStats(rows,release,4000)
  assert.equal(first.verified,39)
  assert.equal(first.p95_ms,4000)
  assert.ok(first.within_p95)
  assert.equal(first.http429,1)
  assert.equal(first.max_ms,null)
  assert.deepEqual(first.over_target_or_failed.slice(0,3),[0,1,1])
  Object.assign(rows[3],{verified:false,error:'timeout',status:0})
  Object.assign(rows[4],{verified:false,error:'invalid',status:503})
  const result = overloadStats(rows,release,4000)
  assert.equal(result.p95_ms,null)
  assert.ok(!result.within_p95)
  assert.equal(result.timeouts,1)
  assert.equal(result.http5xx,1)
})

test('an ID collision, changed revision, cached timing, wrong 404 or wrong login cannot pass',() => {
  function check(route,data,fields={}) {
    const row = {route,index:0,slot:0}
    acceptOverloadRead(actors[0],row,{data,status:200,start:release,end:release+450,
      sent:release+10,received:release+400,...fields},release)
    return row
  }
  const record = {id:id(1),metadata_revision:3,name:'biz-A-3',editor_version:'capacity-test',smiles:'C',canonical_smiles:'C'}
  const list = entry => ({items:[entry],next_cursor:null})
  assert.ok(check('library_list',list(record)).verified)
  assert.equal(check('library_list',list({...record,id:id(2)})).error,'foreign')
  assert.equal(check('library_list',list({...record,metadata_revision:4})).error,'invalid')
  assert.equal(check('library_list',list(record),{sent:undefined}).error,'invalid')
  assert.equal(check('foreign',list(record)).error,'foreign')
  assert.equal(check('foreign',{detail:'Not Found'},{status:404}).error,'foreign')
  assert.equal(check('session',{user:{id:id(41)},session_id:id(22)}).error,'foreign')
})

test('overload pins both operations and all task IDs to the final smoke owner and module',() => {
  const identities = new Map(), expectedUsage = new Map()
  const snapshots = [0,1].map(index => {
    const base = 100+10*index
    const operations = {offset:0,limit:25,has_more:false,items:[base,base+1].map(n => ({
      operation_id:id(n),module:'predict',state:'succeeded',qualified:true}))}
    const usage_records = {page:1,page_size:100,total:3,items:['predict','predict','structure'].map((module,i) => ({
      task_id:'request:'+id(base+2+i),module,attempt_id:'1',status:'completed',kind:'task'}))}
    const actor = {...actors[index],predictions:[id(base)],standardized:1}
    const smoke = {...actor,identities,captureUsage:expectedUsage}
    for (const [route,data] of Object.entries({operations,usage_records}))
      verifyBusiness(smoke,{route,phase:'final'},{status:200,data},smoke.revision)
    return {actor,operations,usage_records}
  })
  assert.equal(expectedUsage.size,10)
  const before = structuredClone(expectedUsage)
  const [{actor,operations,usage_records},other] = snapshots
  const check = (route,data) => {
    const row = {route,phase:'final',index:0,slot:0}
    acceptOverloadRead({...actor,expectedUsage},row,{status:200,data,start:release,end:release+100,
      sent:release+1,received:release+90},release)
    return row
  }
  for (const [route,data,key] of [['operations',operations,'operation_id'],['usage_records',usage_records,'task_id']]) {
    assert.ok(check(route,{...data,items:data.items.toReversed()}).verified)
    for (const replacement of [other[route].items[1][key],(route==='operations'?'':'request:')+id(999)]) {
      const swapped = structuredClone(data)
      swapped.items[1][key] = replacement
      assert.equal(check(route,swapped).error,'foreign')
    }
  }
  const reassigned = structuredClone(usage_records)
  reassigned.items[0].module = 'structure'
  reassigned.items[2].module = 'predict'
  assert.equal(check('usage_records',reassigned).error,'foreign')
  assert.deepEqual(expectedUsage,before)
})

test('recovery uses all three healthy baseline waves and stays below the regular read budget',() => {
  assert.equal(recoveryLimit([200,500,380]),600)
  assert.equal(recoveryLimit([1300,1650,1870]),2000)
  for (const values of [[190,300],[2010,510,490],[null,40,50],[200,300,NaN]])
    assert.throws(() => recoveryLimit(values))
})

// Execute only the same serialized callback that Playwright receives, with
// an in-memory fetch implementation and a deterministic browser clock.
function browser({cache=false,phase='active',origin='https://app.dev.test:9001'}={}) {
  const requests = []
  const context = {
    window:{abEvents:{handoffId:'test',expired:phase==='expired'}},location:{origin},URL,AbortSignal,
    performance:{timeOrigin:0,now:()=>release,clearResourceTimings(){},
      getEntriesByName(url,type) {
        assert.equal(type,'resource')
        assert.ok(requests.some(r=>r.url===url))
        return [{initiatorType:'fetch',requestStart:release+1,responseStart:release+100,
          responseEnd:release+101,transferSize:cache?0:800}]
      }},
    fetch:async (url,options) => {
      requests.push({url,options})
      return {status:200,json:async()=>({csrf_token:'private',message:'ok'})}
    },
  }
  const fn = runInNewContext('('+readBatch.toString()+')',context)
  const run = (method='GET') => fn({release,loginId:'login',handoffId:'test',
    commands:Array.from({length:4},(_,i)=>({method,path:'auth/session',tag:String(i)}))})
  return {requests,run}
}

test('each simultaneous logical read has a unique no-store transport sample in its own login',async () => {
  const {requests,run} = browser()
  const rows = await run()
  assert.equal(rows.length,4)
  assert.equal(new Set(requests.map(r=>r.url)).size,4)
  for (const {url,options} of requests) {
    assert.equal(new URL(url).origin,'https://app.dev.test:9001')
    assert.equal(options.cache,'no-store')
    assert.equal(options.credentials,'same-origin')
    assert.equal(options.headers['X-Session-Context'],'login')
  }
  for (const r of rows) {
    assert.equal(r.sent,release+1)
    assert.equal(r.received,release+101)
    assert.equal(r.data.hasToken,true)
    assert.ok(!('csrf_token' in r.data))
  }
  assert.ok((await browser({cache:true}).run()).every(r => r.sent===undefined))
})

test('browser refuses another origin, an expired session and any write before calling fetch',async () => {
  for (const options of [{origin:'https://unexpected.invalid'},{phase:'expired'},{method:'POST'}]) {
    const {requests,run} = browser(options)
    await assert.rejects(run(options.method))
    assert.equal(requests.length,0)
  }
})
