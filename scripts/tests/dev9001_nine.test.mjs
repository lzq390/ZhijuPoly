import test from 'node:test'
import assert from 'node:assert/strict'
import {readFileSync} from 'node:fs'
import {runInNewContext} from 'node:vm'
import {continuousLane,failureSample,checkNineUnits,nineInput,nineReceipt,nineReference,nineSummary,
  prepareNine} from '../ci/dev9001_chain/nine.mjs'

const bytes = readFileSync(new URL('fixtures/station-rf-reference.json',import.meta.url))
const reference = nineReference(bytes)
const id = n => '10000000-0000-4000-8000-'+String(n).padStart(12,'0')

// Unit inputs exercise the receipt verifier only. No browser, authentication
// route, process pool, or inference adapter is invoked from these tests.
function sample(index,wave) {
  const input = nineInput(index,wave)
  const offset = wave*20 + index
  const predictions = Object.fromEntries(input.properties.map(name => [name,reference[input.smiles][name]]))
  const start = 1700000000000+index, elapsed_ms = 100+index+.125
  return {index,wave,key:id(offset),result:{status:200,active:true,state:'succeeded',replayed:false,
    operation:id(200+offset),request:id(400+offset),start,end:start+elapsed_ms,elapsed_ms,
    data:{predictions,query_time_ms:80+index}}}
}

test('the station fixture hash, frontend catalog units and property order are pinned',() => {
  assert.throws(() => nineReference(Buffer.concat([bytes,Buffer.from('\n')])))
  const source = readFileSync(new URL('../../frontend/src/constants/predictableProperties.ts',import.meta.url),'utf8')
  checkNineUnits(source)
  checkNineUnits(source.replace(/\s*([,:])\s*/g,'$1'))
  assert.throws(() => checkNineUnits(source.replace('"MPa"','"Pa"')))
  assert.throws(() => checkNineUnits(source.replace('Glass transition temperature','Melting temperature')))
  assert.throws(() => checkNineUnits(source+source))
})

test('P05 covers 20 members in each of nine waves with global input rotation and 1140 raw values',() => {
  const seen = new Set()
  const inputs = ['CC'.repeat(84),'CCO'.repeat(56),'CC(C)'.repeat(56),'CO'.repeat(84),'CC(C)C'.repeat(42)]
  const waves = Array.from({length:9},(_,wave) => {
    const rows = Array.from({length:20},(_,i) => sample(i,wave))
    for (const row of rows) row.receipt = nineReceipt(row,reference,seen)
    const proof = rows.map(r => r.receipt)
    const stats = nineSummary(rows)
    assert.equal(stats.round,Math.floor(wave/3)+1)
    assert.equal(stats.wave_in_round,wave%3+1)
    assert.equal(stats.verified,20)
    assert.equal(stats.peak_browser_inflight,20)
    assert.equal(stats.values,wave < 3 ? 20 : 180)
    assert.equal(stats.target_ms,wave < 3 ? 5000 : 8000)
    assert.equal(stats.properties,wave < 3 ? 1 : 9)
    const groups = Object.groupBy(proof,r => r.smiles)
    assert.deepEqual(Object.values(groups).map(group => group.length),[4,4,4,4,4])
    for (const [index,r] of proof.entries()) {
      assert.deepEqual(Object.keys(r).sort(),['elapsed_ms','key','operation','predictions','properties','request','smiles'])
      assert.equal(r.key,id(20*wave+index))
      assert.equal(r.elapsed_ms,rows[index].result.elapsed_ms)
      assert.equal(r.smiles,inputs[(index+wave)%5])
      assert.deepEqual(r.properties,wave < 3 ? ['Glass transition temperature'] : Object.keys(reference[r.smiles]))
      assert.deepEqual(r.predictions,rows[index].result.data.predictions)
    }
    return proof
  })
  assert.equal(seen.size,540)
  for (let i=0; i<20; i++) assert.equal(new Set(waves.map(wave => wave[i].smiles)).size,5)
  assert.equal(waves.flat().filter(r => r.properties.length === 1).length,60)
  assert.equal(waves.flat().filter(r => r.properties.length === 9).length,120)
  assert.equal(waves.flat().reduce((n,r) => n+Object.keys(r.predictions).length,0),1140)
  assert.ok(Buffer.byteLength(JSON.stringify(waves)) <= 262144)
  assert.throws(() => nineInput(20,0))
  for (const invalid of [-1,.5,9,NaN]) assert.throws(() => nineInput(0,invalid))
})

test('partial, rounded, substituted and nonnumeric predictions fail, including HTTP 200 errors',() => {
  const invalid = mutate => {
    const row = sample(4,8)
    mutate(row.result.data,row.result.data.predictions)
    assert.throws(() => nineReceipt(row,reference,new Set()))
  }
  const key = 'Tensile stress strength at break'
  invalid(data => {data.error = 'unavailable'})
  invalid((_,values) => {delete values[key]})
  invalid((_,values) => {values.extra = 0})
  invalid((_,values) => {values[key] = Number(values[key].toFixed(3))})
  invalid((_,values) => {values[key] = String(values[key])})
  invalid((_,values) => {values[key] = NaN})
  invalid((_,values) => {values[key] = Infinity})
  invalid(data => {data.predictions = reference[nineInput(3,8).smiles]})
  invalid(data => {data.queue_wait_ms = -1})
  invalid(data => {data.query_time_ms = 500})
})

test('fresh owner-specific request and operation UUIDs are required across waves',() => {
  const seen = new Set()
  const first = sample(1,0)
  nineReceipt(first,reference,seen)
  for (const bad of [{status:429},{active:false},{state:'released'},{replayed:true},{error:'timeout'},
    {operation:first.result.operation},{request:first.result.request},{operation:first.key},
    {request:'missing'},{elapsed_ms:2},{queue:''}]) {
    const next = sample(2,8)
    Object.assign(next.result,bad)
    assert.throws(() => nineReceipt(next,reference,seen))
  }
  const next = sample(4,8)
  next.key = first.key
  assert.throws(() => nineReceipt(next,reference,seen))
  assert.equal(seen.size,3)
})

test('browser overlap excludes touching intervals and absent queue data is never reported as zero',() => {
  const seen = new Set()
  const rows = Array.from({length:20},(_,i) => sample(i,3))
  for (const row of rows) row.receipt = nineReceipt(row,reference,seen)
  assert.throws(() => nineSummary(rows.slice(1)))
  assert.throws(() => nineSummary([...rows.slice(0,19),rows[0]]))
  assert.throws(() => nineSummary([...rows.slice(0,19),sample(19,4)]))
  const stats = nineSummary(rows)
  assert.equal(stats.peak_browser_inflight,20)
  assert.equal(stats.values,180)
  assert.equal(stats.http_ms.p95,118.13)
  assert.equal(stats.http_ms.max,119.13)
  assert.equal(stats.queue_wait_ms.p95,null)
  assert.equal(stats.queue_source,'separate_gate_audit')
  assert.equal(stats.start_spread_ms,19)
  assert.ok(!JSON.stringify(stats).includes(rows[0].key))
  for (const row of rows) row.result.queue = String(row.index)
  assert.equal(nineSummary(rows).queue_wait_ms.p95,18)
  const {start,end} = rows[0].result
  rows[0].result.end = rows[1].result.start
  assert.ok(start < rows[0].result.end && end > rows[0].result.end)
  assert.equal(nineSummary(rows).peak_browser_inflight,19)
  delete rows[0].receipt
  assert.equal(nineSummary(rows).http_ms.max,null)
  delete rows[1].receipt
  assert.equal(nineSummary(rows).http_ms.p95,null)
})

test('page links only the successor POST, preserving authentication without a queue GET',async () => {
  const requests = [], origin = 'https://app.dev.test:9001'
  let now = 50
  const options = {owner:'member',loginId:'login',handoffId:'handoff',network:true,input:nineInput(0,3)}
  const prepare = runInNewContext('('+prepareNine.toString()+')',{
    window:{abEvents:{handoffId:options.handoffId}},location:{origin},AbortSignal,
    performance:{timeOrigin:1000,now:()=>now,setResourceTimingBufferSize(){},
      getEntriesByName:()=>[{startTime:now-40,requestStart:now-39,responseEnd:now-5,transferSize:200}]},
    fetch:async (url,init) => {
      requests.push({url,init})
      if (url === '/api/v1/auth/session') return {status:200,json:async()=>({authenticated:true,
        user:{id:options.owner},session_id:options.loginId,account_type:'member',csrf_token:'token',
        capabilities:{'openscience.use':true,'openscience.private':true}})}
      now += 40
      return {status:200,ok:true,headers:new Headers(),json:async()=>({})}
    },
  })
  for (const [i,previous] of [null,id(0)].entries()) {
    const submit = await prepare({...options,key:id(i)})
    assert.equal((await submit(previous)).previous,previous)
    await assert.rejects(submit(previous))
    const {headers,method} = requests.at(-1).init
    assert.equal(method,'POST')
    assert.equal(headers['X-CSRF-Token'],'token')
    assert.equal(headers['X-Prediction-Request-Id'],id(i))
    assert.equal(headers['X-Dev9001-Previous-Prediction'],previous ?? undefined)
  }
  const pair = ['/api/v1/auth/session','/api/v1/predict']
  assert.deepEqual(requests.map(r=>r.url),[...pair,...pair])
})

test('continuous lane sends only a verified predecessor and stops at the first failure without retry',async () => {
  for (const fault of [null,'transport','numeric','predecessor']) {
    const submitted = [], seen = new Set()
    const batches = Array.from({length:4},(_,i) => {
      const {result,...row} = sample(0,4)
      row.key = id(i)
      result.operation = id(100+i)
      result.request = id(200+i)
      row.handle = {evaluate:(execute,key) => execute(previous => {
        submitted.push(previous)
        if (i === 1) {
          if (fault === 'transport') throw Error('transport')
          if (fault === 'numeric') result.data.predictions = {}
          if (fault === 'predecessor') previous = id(999)
        }
        return {...result,previous}
      },key)}
      return [row]
    })
    const run = continuousLane(batches,0,reference,seen)
    if (fault) await assert.rejects(run)
    else await run
    assert.deepEqual(submitted,fault ? [null,id(0)] : [null,id(0),id(1),id(2)])
    assert.equal(seen.size,fault ? 3 : 12)
    assert.equal(batches.filter(([r])=>r.receipt).length,fault ? 1 : 4)
  }
})

test('continuous failures identify the unfinished submission, never a preceding HTTP 200',() => {
  for (let failed=0;failed<4;failed++) {
    const batches = Array.from({length:4},(_,i)=>[
      {receipt:{},result:{status:200}},
      i < failed ? {receipt:{},result:{status:200}} : i === failed ? {result:{status:429}} : {}
    ])
    const sample = failureSample(batches[0],1,new Error('private detail'),batches)
    assert.equal(sample.sequence,failed+1)
    assert.equal(sample.status,429)
    assert.ok(!JSON.stringify(sample).includes('private detail'))
    delete batches[failed][1].result
    assert.equal(failureSample(batches[0],1,new Error(),batches).status,undefined)
  }
  const ordinary = failureSample([{result:{status:403}}],0,new Error())
  assert.equal(ordinary.status,403)
  assert.ok(!JSON.stringify(ordinary).includes('sequence'))
})
