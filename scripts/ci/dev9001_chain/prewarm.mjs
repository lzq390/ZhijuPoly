// The UI also reads /session. Never use an ordinary sidebar read as a
// scheduling signal, even if it has exactly the same URL.
import assert from 'node:assert/strict'

const instance = ['inspect','layout','ready','readback']
const storage = ['disk','mount','quota']
const pieces = ['lock',...instance,...storage,'reload','grant','other']
const metrics = new Set(['router_total','redeem','attach','final_recheck','transport_check','interim_recheck',
  'ensure_rpc','bind','instance','storage','ensure_total',...pieces.map(x=>'ensure_'+x)])

// The outer exchange overlaps any intermediate grant refresh. Never
// double-count that refresh, or the nested supervisor and storage spans.
export function exchangeStages(header, networkMs) {
  assert.ok(typeof header === 'string' && header.length < 4096, 'Missing private exchange timings')
  const out = {}
  for (const field of header.split(',')) {
    const m = /^\s*([a-z_]+);dur=(\d+(?:\.\d{1,3})?)\s*$/.exec(field)
    assert.ok(m && metrics.has(m[1]) && !Object.hasOwn(out,m[1]), 'Unexpected private exchange timing')
    const value = Number(m[2])
    assert.ok(Number.isFinite(value) && value <= 1200000)
    out[m[1]] = value
  }
  assert.equal(Object.keys(out).length,metrics.size,'Incomplete private exchange timings')
  const sum = names => names.reduce((s,k)=>s+out['ensure_'+k],0)
  assert.ok(Math.abs(out.instance-sum(instance)) <= .01 && Math.abs(out.storage-sum(storage)) <= .01)
  assert.ok(Math.abs(out.ensure_total-sum(pieces)) <= .02)
  assert.ok(out.ensure_rpc+.01 >= out.ensure_total && out.attach+.01 >= out.ensure_rpc+out.bind)
  assert.ok(out.router_total+.01 >= out.redeem+out.attach+out.final_recheck+out.transport_check)
  assert.ok(out.router_total <= networkMs+1 && out.interim_recheck <= out.router_total)
  return out
}

export function markedHistory(url, headers) {
  return url.pathname === '/openscience-api/session' &&
    url.searchParams.get('directory') === '/openscience/files/general' &&
    headers['x-nexpoly-login-history'] === '1'
}

export function networkTimes({startTime,requestStart,responseStart}) {
  assert.ok(Number.isFinite(startTime) && startTime > 0 && Number.isFinite(requestStart) && requestStart >= 0 &&
    Number.isFinite(responseStart) && responseStart >= requestStart)
  return {sent:startTime+requestStart,headers:startTime+responseStart}
}

export function prewarmTimeline(phase,accounts,entries = null,base = null) {
  assert.equal(accounts.length,20)
  if (entries) assert.equal(entries.length,20)
  const origin = base ?? Math.min(...accounts.map(a=>networkTimes(a.trace.warm.logins).sent))
  assert.ok(Number.isFinite(origin))
  const samples = accounts.map(({trace:{warm:w}},index) => {
    const entry = entries?.[index]
    if (entries) assert.equal(entry?.index,index)
    const x = {index,gzip:w.gzip === true}
    function record(key,value) {
      assert.ok(Number.isFinite(value), 'Missing prewarm clock: '+key)
      x[key+'_ms'] = value-origin
    }
    const network = {}
    for (const key of ['logins','tickets','exchanges','auth','history']) {
      network[key] = networkTimes(w[key])
      record(key+'_sent',network[key].sent)
      record(key+'_headers',network[key].headers)
    }
    x.exchange = exchangeStages(w.exchangeTiming,network.exchanges.headers-network.exchanges.sent)
    // Renderer, browser and controller have different clock precision.
    // Keep signed intervals and the original order of events in each clock.
    const clocks = ['prepare','fetch','headers','history','editor','posted']
    for (const [i,k] of clocks.entries()) {
      record(k,w.frame[k])
      if (i) assert.ok(w.frame[k]>=w.frame[clocks[i-1]])
    }
    record('prepared',w.prepared)
    if (entry) {
      for (const k of ['login','button','clicked']) record(k,entry[k])
    }
    assert.ok(network.auth.headers<=network.history.sent && w.frame.fetch<=network.history.sent+1 &&
      network.history.headers<=w.frame.headers+1 && w.frame.posted<=w.prepared+1)
    return x
  })
  const spread = key => {
    const xs = samples.map(x=>x[key+'_ms'])
    return Math.max(...xs)-Math.min(...xs)
  }
  return {phase,samples,prepared_span_ms:spread('prepared'),
    ...(entries ? {button_span_ms:spread('button'),click_span_ms:spread('clicked')} : {})}
}
