import test from 'node:test'
import assert from 'node:assert/strict'
import {exchangeStages,markedHistory,networkTimes,prewarmTimeline} from '../ci/dev9001_chain/prewarm.mjs'

const sample = {
  router_total:1, redeem:.1, attach:.6, final_recheck:.15, transport_check:.05, interim_recheck:0,
  ensure_rpc:.5, bind:.05, instance:.2, storage:.12, ensure_total:.44, ensure_lock:.03,
  ensure_inspect:.04, ensure_layout:.04, ensure_disk:.05, ensure_mount:.04, ensure_quota:.03,
  ensure_ready:.07, ensure_reload:.03, ensure_readback:.05, ensure_grant:.03, ensure_other:.03,
}
const encode = values => Object.entries(values).map(([k,v])=>k+';dur='+v.toFixed(3)).join(', ')

test('only bounded nested timings cross the exchange; an interim recheck may overlap startup',()=>{
  assert.deepEqual(exchangeStages(encode(sample),1),sample)
  const slow = {...sample,interim_recheck:.4}
  assert.deepEqual(exchangeStages(encode(slow),1),slow)
  for (const bad of [undefined,'',encode(sample)+', owner;dur=1',encode(sample)+', attach;dur=1',
    encode(sample).split(', ').slice(1).join(', ')]) assert.throws(()=>exchangeStages(bad,1))
  for (const field of [{storage:.2},{ensure_total:.6},{ensure_mount:-1},{ensure_ready:.2},
    {ensure_rpc:.3},{bind:.2},{router_total:.8},{router_total:4},{instance:NaN}])
    assert.throws(()=>exchangeStages(encode({...sample,...field}),1))
})

test('only the explicit login preparation read is a history trigger', () => {
  const url = new URL('https://agent.dev.test:9001/openscience-api/session?directory=%2Fopenscience%2Ffiles%2Fgeneral')
  const marker = {'x-nexpoly-login-history':'1'}
  assert.ok(markedHistory(url,marker))
  assert.ok(!markedHistory(url,{}))
  assert.ok(!markedHistory(url,{'x-nexpoly-login-history':'0'}))
  url.searchParams.set('directory','/other')
  assert.ok(!markedHistory(url,marker))
  assert.throws(()=>networkTimes({startTime:100,requestStart:-1,responseStart:10}))
})

test('prewarm spans use window clocks, exclude identities and preserve independent milestones', () => {
  const network = n => ({startTime:n,requestStart:1,responseStart:2})
  const accounts = Array.from({length:20},(_,i) => ({trace:{warm:{
    logins:network(100),tickets:network(110),exchanges:network(120),auth:network(130),history:network(140),
    frame:{prepare:138,fetch:140,headers:143,history:145,editor:150+i,posted:151+i,nonce:'private'},
    prepared:154+i,gzip:true,exchangeTiming:encode(sample),
  }}}))
  const entries = accounts.map((a,index)=>({index,login:100,button:180+index,clicked:185+index*2}))
  const t = prewarmTimeline('extra',accounts,entries,100)
  assert.equal(t.prepared_span_ms,19)
  assert.equal(t.click_span_ms,38)
  assert.equal(t.samples[19].history_headers_ms,42)
  assert.equal(t.samples[19].editor_ms,69)
  assert.equal(t.samples[19].button_ms,99)
  assert.equal(t.samples[19].clicked_ms,123)
  assert.deepEqual(t.samples[19].exchange,sample)
  assert.ok(!JSON.stringify(t).includes('private'))
  assert.equal(prewarmTimeline('cold',accounts).samples[0].logins_sent_ms,0)
  assert.throws(()=>prewarmTimeline('instant',accounts,entries,NaN))
  assert.throws(()=>prewarmTimeline('instant',accounts,entries.slice(1),100))
  accounts[2].trace.warm.frame.editor=141
  assert.throws(()=>prewarmTimeline('instant',accounts,entries,100))
})
