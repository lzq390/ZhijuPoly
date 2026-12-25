// P05 runs three rounds of three 20-member waves, using the same frozen serial
// reference as nine.py. The caller transfers the private receipts to PG.
import assert from 'node:assert/strict'
import {portal} from './origins.mjs'
import {createHash,randomUUID} from 'node:crypto'
import {lstatSync,readFileSync,readdirSync} from 'node:fs'

const referenceFile = '/run/dev9001/station-rf-reference.json'
const digest = '97f927f1aa4c59faa758c9080fde40c5c38da06f2f72667044c1af6f915291df'
const units = {
  'Glass transition temperature':'°C',
  'Melting temperature':'°C',
  'Thermal decomposition temperature':'°C',
  'Thermal decomposition weight loss':'%',
  'Elongation at break':'%',
  'Tensile stress strength at break':'MPa',
  'O2 Permeability Barrer':'Barrer',
  'Co2 Permeability Barrer':'Barrer',
  'H2 Permeability Barrer':'Barrer',
}
const properties = Object.keys(units)
const wavesPerRound = 3, rounds = 3
const propertyCount = wave => wave < wavesPerRound ? 1 : properties.length
const inputs = ['CC'.repeat(84),'CCO'.repeat(56),'CC(C)'.repeat(56),'CO'.repeat(84),'CC(C)C'.repeat(42)]
const uuid = /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/
const round = v => Number.isFinite(v) ? Math.round(v*100)/100 : null

function file(path) {
  const info = lstatSync(path)
  assert.ok(info.isFile() && info.size > 0 && info.size <= 65536)
  return readFileSync(path)
}

export function nineReference(bytes) {
  assert.ok(createHash('sha256').update(bytes).digest('hex') === digest)
  const {oligomer_nine:reference,weights_sha256:weights} = JSON.parse(bytes)
  assert.equal(Object.keys(reference).length,5)
  assert.equal(Object.keys(weights).length,9)
  for (const name of properties) {
    assert.ok(/^[a-f0-9]{64}$/.test(weights['rf_'+name+'_exp.pkl']))
    for (const smiles of inputs) {
      assert.ok(Object.keys(reference[smiles]).length === 9 && Number.isFinite(reference[smiles][name]))
    }
  }
  return reference
}

// PredictResponse supplies raw numbers. Check their display units in the
// actual mounted portal bundle, without executing code from the asset.
export function checkNineUnits(source) {
  const entries = [...source.matchAll(/\bkey:\s*"([^"]+)"\s*,\s*label:\s*"[^"]+"\s*,\s*unit:\s*"([^"]+)"/g)]
  assert.equal(entries.length,properties.length)
  entries.forEach(([,name,unit],i) => assert.ok(name === properties[i] && unit === units[name]))
}

export function nineInput(index,wave) {
  assert.ok(Number.isInteger(index) && index >= 0 && index < 20)
  assert.ok(Number.isInteger(wave) && wave >= 0 && wave < rounds*wavesPerRound)
  return {smiles:inputs[(index+wave)%inputs.length],properties:properties.slice(0,propertyCount(wave))}
}

// The login credential and CSRF value never leave the originating page.
// Prepare all twenty bodies and authorization checks before a single release.
export async function prepareNine({owner,loginId,handoffId,key,input,network,portal='https://app.dev.test:9001'}) {
  if (network) performance.setResourceTimingBufferSize(4096)
  const active = () => location.origin === portal &&
    window.abEvents?.handoffId === handoffId && !window.abEvents.expired && !window.abEvents.failed
  if (!active()) throw Error('Inactive handoff')
  const init = {credentials:'same-origin',redirect:'error',cache:'no-store'}
  const login = await fetch('/api/v1/auth/session',{...init,signal:AbortSignal.timeout(10000)})
  const session = await login.json()
  if (login.status !== 200 || session.authenticated !== true || session.user?.id !== owner ||
      session.session_id !== loginId || session.account_type !== 'member' || !session.csrf_token ||
      session.capabilities?.['openscience.use'] !== true || session.capabilities['openscience.private'] !== true)
    throw Error('Unexpected login identity')
  const submission = {...init,method:'POST',body:JSON.stringify(input),headers:{
    'Content-Type':'application/json','X-Session-Context':loginId,'X-CSRF-Token':session.csrf_token,
    'X-Dev9001-Tg-Handoff':handoffId,'Idempotency-Key':key,'X-Prediction-Request-Id':key}}
  let sent = false
  return async (previous = null) => {
    if (sent || !active()) throw Error('Invalid RF submission')
    sent = true
    // A successful response can arrive before the server releases the
    // owner's ticket. The next authenticated POST must verify its predecessor
    // at admission, without a separate status request or any POST retry.
    if (previous !== null) {
      if (!network || !previous || previous === key) throw Error('Invalid RF predecessor')
      submission.headers['X-Dev9001-Previous-Prediction'] = previous
    }
    const start = performance.now()
    let response, data, error
    try {
      response = await fetch('/api/v1/predict',{...submission,signal:AbortSignal.timeout(150000)})
      data = await response.json()
    } catch (err) {
      error = err.name === 'TimeoutError' ? 'timeout' : response ? 'invalid_json' : 'transport'
    }
    const end = performance.now()
    let http
    if (network && response?.ok) {
      const entry = performance.getEntriesByName(location.origin+'/api/v1/predict','resource').at(-1)
      if (!(entry?.startTime >= start-1 && entry.requestStart >= entry.startTime &&
          entry.responseEnd > entry.requestStart && entry.transferSize > 0))
        throw Error('Missing network timing')
      http = {start:performance.timeOrigin+entry.requestStart,end:performance.timeOrigin+entry.responseEnd}
    }
    const header = name => response?.headers.get(name)
    return {http,previous,status:response?.status ?? 0,data,error,active:active(),
      start:performance.timeOrigin+start,end:performance.timeOrigin+end,elapsed_ms:end-start,
      operation:header('x-usage-operation-id'),request:header('x-usage-request-id'),
      state:header('x-usage-state'),replayed:response?.headers.has('x-usage-replayed'),
      queue:header('x-dev9001-queue-wait-ms')}
  }
}

export function nineReceipt(row,reference,seen) {
  const {key,index,wave,result:r} = row
  const input = nineInput(index,wave)
  assert.ok(r.status === 200 && !r.error && r.active && r.state === 'succeeded' && r.replayed === false)
  const {data,operation,request,elapsed_ms} = r
  assert.ok(Number.isFinite(r.start) && Number.isFinite(r.end) && r.start > 0 && r.end > r.start &&
    Number.isFinite(elapsed_ms) && elapsed_ms > 0 && Math.abs(r.end-r.start-elapsed_ms) < .01)
  assert.ok(Number.isFinite(data.query_time_ms) && data.query_time_ms > 0 && data.query_time_ms <= elapsed_ms+1)
  assert.ok(Object.keys(data).every(name => name === 'predictions' || name === 'renew_count' || name.endsWith('_ms')))
  for (const [name,value] of Object.entries(data)) {
    if (name !== 'predictions') assert.ok(Number.isFinite(value) && value >= 0)
  }
  if (r.queue != null) assert.ok(r.queue.trim() && Number.isFinite(Number(r.queue)) && Number(r.queue) >= 0)
  const predictions = data.predictions
  assert.ok(predictions && typeof predictions === 'object' && !Array.isArray(predictions) &&
    Object.keys(predictions).length === input.properties.length)
  for (const name of input.properties) {
    const expected = reference[input.smiles][name], value = predictions[name]
    assert.ok(Number.isFinite(value) && Math.abs(value-expected) <= 1e-10*Math.max(1,Math.abs(expected),Math.abs(value)))
  }
  const ids = [key,request,operation]
  assert.ok(new Set(ids).size === 3 && ids.every(id => uuid.test(id) && !seen.has(id)))
  for (const id of ids) seen.add(id)
  return {key,request,operation,...input,predictions,elapsed_ms}
}

export function nineSummary(rows) {
  const wave = rows[0].wave
  assert.ok(rows.length === 20 && rows.every((r,index) => r.index === index && r.wave === wave))
  const good = rows.filter(r => r.receipt)
  const distribution = select => {
    const values = good.map(r => select(r.result)).filter(Number.isFinite).sort((a,b) => a-b)
    const at = p => round(values[Math.ceil(rows.length*p)-1])
    return {observed:values.length,p50:at(.5),p95:at(.95),p99:at(.99),max:at(1)}
  }
  // Half-open intervals measured across the independent Chromium contexts.
  // This is browser request overlap. RF process overlap comes from nine.py.
  const edges = good.flatMap(({result:r}) => [[r.start,1],[r.end,-1]])
  let active = 0, peak = 0
  for (const [,delta] of edges.sort((a,b) => a[0]-b[0] || a[1]-b[1])) {
    active += delta
    peak = Math.max(peak,active)
  }
  assert.equal(active,0)
  const starts = good.map(r => r.result.start)
  const sample = r => r.queue == null ? r.data.queue_wait_ms : Number(r.queue)
  const queue = distribution(sample)
  const http = distribution(r => r.elapsed_ms)
  const limit = propertyCount(wave) === 1 ? 5000 : 8000
  return {round:Math.floor(wave/wavesPerRound)+1,wave_in_round:wave%wavesPerRound+1,properties:propertyCount(wave),
    planned:rows.length,verified:good.length,values:good.reduce((n,r) => n+r.receipt.properties.length,0),
    peak_browser_inflight:peak,start_spread_ms:starts.length ? round(Math.max(...starts)-Math.min(...starts)) : null,
    http_ms:http,query_ms:distribution(r => r.data.query_time_ms),queue_wait_ms:queue,
    queue_source:queue.observed ? 'response' : 'separate_gate_audit',target_ms:limit,
    over_target_or_failed:rows.filter(r => !r.receipt || r.result.elapsed_ms > limit).length,
    samples:good.map(({index,result:r}) => ({index,http_ms:round(r.elapsed_ms),
      query_ms:round(r.data.query_time_ms),queue_wait_ms:round(sample(r))}))}
}

// Called only for a rejected owner. Its serial lane stopped at the
// first missing receipt, which need not be the first submission.
export function failureSample(rows,index,error,batches) {
  const step = batches?.findIndex(batch => !batch[index].receipt)
  const row = step === undefined ? rows[index] : batches[step]?.[index]
  const result = row?.result
  return {index,sequence:step >= 0 ? step+1 : undefined,status:result?.status,
    reason:result?.error ?? (error?.name === 'AssertionError' ? 'assertion' : 'unexpected'),
    at:String(error?.stack).match(/nine\.mjs:\d+:\d+/)?.[0]}
}

async function collect(rows,phase,fn,batches) {
  const outcomes = await Promise.allSettled(rows.map(fn))
  const failed = outcomes.flatMap((outcome,index) => {
    if (outcome.status === 'fulfilled') return []
    return [failureSample(rows,index,outcome.reason,batches)]
  })
  if (failed.length)
    console.error('Nine failures',JSON.stringify({phase,wave:rows[0].wave+1,failed}))
  return !failed.length
}

export async function continuousLane(batches,index,reference,seen) {
  let previous = null
  for (const batch of batches) {
    const row = batch[index]
    row.result = await row.handle.evaluate((submit,key) => submit(key),previous)
    assert.ok(row.result.previous === previous)
    row.receipt = nineReceipt(row,reference,seen)
    previous = row.receipt.key
  }
}

export function portalPlan(accounts,network=false) {
  assert.equal(accounts.length,20)
  for (const field of ['owner','loginId','handoffId']) assert.equal(new Set(accounts.map(a => a[field])).size,20)
  assert.equal(new Set(accounts.map(a => a.page.context())).size,20)
  const reference = nineReference(file(referenceFile))
  const dir = '/tmp/bundles/isolated/assets'
  const catalog = readdirSync(dir).filter(name => /^predictableProperties-[\w-]+\.js$/.test(name))
  assert.equal(catalog.length,1)
  checkNineUnits(file(dir+'/'+catalog[0]).toString('utf8'))
  const seen = new Set()
  async function prepareBatch(wave) {
    const rows = accounts.map((account,index) => ({account,index,wave,key:randomUUID()}))
    assert.ok(await collect(rows,'prepare',async row => {
      const {page,owner,loginId,handoffId} = row.account
      row.handle = await page.evaluateHandle(prepareNine,{portal,network,owner,loginId,handoffId,key:row.key,input:nineInput(row.index,wave)})
    }))
    return rows
  }
  return async (wave,continuous = false) => {
    if (continuous) {
      assert.ok(network && propertyCount(wave) === 9)
      const batches = []
      for (let i=0;i<4;i++) batches.push(await prepareBatch(wave))
      return async () => {
        try {
          // No cross-owner barrier between submissions. A fast owner can
          // start its next request while other owners are still computing.
          assert.ok(await collect(batches[0],'continuous',({index}) =>
            continuousLane(batches,index,reference,seen),batches))
          for (const [index,batch] of batches.entries()) {
            const stats = nineSummary(batch)
            assert.equal(stats.values,180)
            console.log('Continuous batch',JSON.stringify({sequence:index+1,...stats}))
          }
          return batches
        } finally {
          await Promise.all(batches.flat().map(row => row.handle.dispose()))
        }
      }
    }
    const rows = await prepareBatch(wave)
    return async (beforeSubmit = null) => {
      try {
        const start = performance.now()
        const passed = await collect(rows,'submit',async row => {
          if (beforeSubmit) await beforeSubmit(row.index)
          row.result = await row.handle.evaluate(submit => submit())
          row.receipt = nineReceipt(row,reference,seen)
        })
        const stats = nineSummary(rows)
        console.log('Nine wave',JSON.stringify({wave:wave+1,wall_ms:round(performance.now()-start),...stats}))
        assert.ok(passed && stats.verified === 20 && stats.values === 20*propertyCount(wave))
        assert.equal(stats.peak_browser_inflight,20)
        return rows
      } finally {
        await Promise.all(rows.map(r => r.handle.dispose()))
      }
    }
  }
}

export async function runNine(accounts) {
  const plan = portalPlan(accounts), waves = []
  for (let wave=0; wave<rounds*wavesPerRound; wave++) {
    const rows = await (await plan(wave))()
    waves.push(rows.map(r => r.receipt))
  }
  const receipts = waves.flat()
  const single = receipts.filter(r => r.properties.length === 1).length
  const allNine = receipts.filter(r => r.properties.length === 9).length
  const values = receipts.reduce((n,r) => n+Object.keys(r.predictions).length,0)
  assert.ok(waves.length === 9 && receipts.length === 180 && single === 60 && allNine === 120)
  assert.ok(values === 1140 && new Set(receipts.flatMap(r => [r.key,r.request,r.operation])).size === 3*receipts.length)
  console.log('Nine verified',JSON.stringify({rounds,waves:waves.length,requests:receipts.length,
    single_tg:single,all_nine:allNine,values,portal_catalog_units:properties.length}))
  return waves
}
