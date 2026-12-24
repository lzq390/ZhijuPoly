import test from 'node:test'
import assert from 'node:assert/strict'
import {createHash} from 'node:crypto'
import {jointMetrics,continuousMetrics,supplementalGroup} from '../ci/dev9001_chain/joint_metrics.mjs'
import {entrySchedule} from '../ci/dev9001_chain/supplement.mjs'
import {continueRfHistory,observeAssistant} from '../ci/dev9001_chain/assistant.mjs'
import {predictionEvidence} from '../ci/openscience_model_queue_status.mjs'

const at = n => performance.timeOrigin+n
const digest = s => createHash('sha256').update(s).digest('hex').slice(0,16)
const all = fn => Array.from({length:20},(_,i) => fn(i))

test('a partial RF history still requires the original turn, exact tool call and verified answer', () => {
  const property = 'Glass transition temperature'
  const input = {smiles:'*CC*',properties:[property]}
  const output = JSON.stringify({predictions:{[property]:89.02015},units:{[property]:'°C'}})
  const tool = {tool:'capability_gateway_predict_polymer_properties',callID:'call1',
    state:{status:'completed',input,output}}
  const original = {text:'Tg is 89.02',finish:'stop',ids:['a','b'],tools:[tool]}
  const complete = {...original,text:original.text+' °C.'}
  const check = r => predictionEvidence(input.smiles,r.tools[0],r.text,complete.text,r.finish).matched
  assert.equal(check(continueRfHistory(original,original)),false)
  assert.equal(check(continueRfHistory(original,complete)),true)
  assert.equal(check(continueRfHistory(original,{...original,text:original.text+' °F.'})),false)
  for (const overrides of [{text:'Tg is 88.00 °C.'},{ids:['a','c']},{finish:'length'},
    {tools:[]},{tools:[tool,tool]},{tools:[{...tool,callID:'call2'}]},
    ...[{input:{...input,smiles:'*CCC*'}},{status:'running'},{output:'{}'}].map(change =>
      ({tools:[{...tool,state:{...tool.state,...change}}]}))]) {
    assert.throws(() => continueRfHistory(original,{...complete,...overrides}),/RF history changed/)
  }
})

function scenario() {
  const observer = observeAssistant()
  const entries = all(index => ({index,clicked:at(150),ready:at(175)}))
  const portals = all(index => ({index,result:{start:at(110),end:at(195),
    status:200,active:true,state:'succeeded',replayed:false}}))
  const models = all(index => ({index,session:'ses_'+index,turn:'msg_'+index,kind:'ice'}))
  function send(row,start,end,suffix = '',background = false) {
    const {session,turn} = row
    const request = digest(turn+suffix)
    for (const [phase,time] of [['queued',1],['granted',2],['dispatch',3],['response',start],['leave',end]]) {
      observer.observer({phase,session:digest(session),turn:digest(turn),request,background,
        status:phase === 'response' ? 200 : undefined})
      // Replace the observer's real timestamp with a deterministic unit input.
      observer.selected(row,phase,true).at(-1).time = time
    }
  }
  for (const row of models) send(row,120+row.index*100,200+row.index*100)
  const result = () => jointMetrics(entries,portals,models,observer)
  return {entries,portals,models,observer,send,result}
}

test('P06 uses foreground headers until leave, without counting queue time, prechecks or titles',() => {
  const {models,send,portals,entries,result} = scenario()
  for (const row of models) send(row,100,5000,'title',true)
  entries.reverse()
  portals.reverse()
  const {summary,streams} = result()
  assert.equal(streams.length,20)
  assert.deepEqual(streams[0],{index:0,request:digest('msg_0'),start:at(120),end:at(200)})
  assert.equal(summary.model_owners,20)
  assert.equal(summary.model_peak,1)
  assert.equal(summary.min_models_at_click,1)
  assert.equal(summary.max_models_at_click,1)
  assert.equal(summary.portal_peak,20)
  assert.equal(summary.interaction_peak,20)
  assert.equal(summary.joint_hits,20)
  assert.equal(summary.own_joint_hits,1)
  assert.equal(summary.overlap_passed,true)
  assert.equal(summary.samples[0].own_models,1)
  assert.equal(summary.samples[1].own_models,0)
  assert.doesNotMatch(JSON.stringify(summary),/ses_|msg_|[a-f0-9]{16}|request":|[0-9]{12}/)
})

test('P06 checks each click independently and retains misses at the end boundary',() => {
  const {portals,entries,result} = scenario()
  entries[8].clicked = at(120)
  portals[8].result.start = at(120)
  portals[6].result.end = at(150)
  const {summary} = result()
  assert.equal(summary.samples[6].portals,19)
  assert.ok(!summary.samples[6].own_portal && summary.samples[8].joint)
  assert.equal(summary.joint_hits,19)
  assert.equal(summary.overlap_passed,true)
  portals[7].result.end = at(149)
  assert.equal(result().summary.overlap_passed,false)
  for (const e of entries) Object.assign(e,{clicked:at(200),ready:at(210)})
  assert.equal(result().summary.model_hits,0)
})

test('the tool interval between the two streams is not inference time',() => {
  const {models,send,entries,portals,result} = scenario()
  for (const row of models) {
    row.kind = 'rf'
    send(row,3000+row.index*100,3080+row.index*100,'second')
  }
  for (const e of entries) Object.assign(e,{clicked:at(2500),ready:at(2600)})
  for (const r of portals) r.result.end = at(2700)
  const {summary} = result()
  assert.equal(summary.model_requests,40)
  assert.equal(summary.own_portal_hits,20)
  assert.equal(summary.joint_hits,0)
  assert.equal(summary.overlap_passed,false)
})

test('several turns on the same session are attributed to their own requests exactly once',() => {
  const {models,send,result} = scenario()
  const row = {...models[0],turn:'msg_extra',prior:true}
  models.push(row)
  send(row,100,190)
  const {summary} = result()
  assert.equal(summary.model_requests,21)
  assert.equal(summary.model_peak,2)
  assert.equal(summary.model_owner_peak,1)
  assert.equal(summary.own_joint_hits,1)
  row.index = 1
  assert.throws(result)
})

test('one delayed portal or one missing model owner fails the group even at 19 clicks',() => {
  const {portals,models,result} = scenario()
  portals[0].result.start = at(195)
  portals[0].result.end = at(220)
  assert.equal(result().summary.joint_hits,19)
  assert.equal(result().summary.overlap_passed,false)
  portals[0].result.start = at(100)
  models.pop()
  assert.equal(result().summary.joint_hits,20)
  assert.equal(result().summary.overlap_passed,false)
  models.length = 0
  assert.equal(result().summary.model_peak,0)
})

test('incomplete, misbound, replayed, denied or mistimed samples are not silently dropped',() => {
  for (const change of [
    s => s.entries.pop(),
    s => s.entries[2].index = 3,
    s => s.entries[1].clicked = NaN,
    s => s.entries[1].ready = at(149),
    s => s.portals[0].result.replayed = true,
    s => s.portals[0].result.end = at(110),
    s => s.models[2].turn = 'msg_1',
    s => s.models.push(s.models[1]),
    s => s.observer.selected(s.models[0],'leave')[0].reason = 'authority_denied',
    s => s.observer.selected(s.models[0],'leave')[0].time = 120,
    s => s.observer.selected(s.models[0],'response')[0].request = 'f'.repeat(16),
    s => s.observer.selected(s.models[0],'response')[0].status = 429,
  ]) {
    const state = scenario()
    change(state)
    assert.throws(state.result)
  }
})

test('supplemental group uses only ordered unique prewarm signals',() => {
  const group = supplementalGroup([17,17,16,5],Array.from({length:20},(_,i)=>i))
  assert.deepEqual([...group],[17,16,5,0,1,2,3,4,6,7])
  assert.deepEqual([...supplementalGroup([1],[2,1,3])],[1,2,3])
  assert.throws(()=>supplementalGroup([20],[0,1]))
})

function continuous() {
  const {entries,portals,models,observer} = scenario()
  for (const r of entries) r.login = at(60)
  const key = (index,i) => 'private-key-'+index+'-'+i
  const batches = Array.from({length:4},(_,i) => portals.map(({index,result}) => {
    const start = at(70+70*i), end = start+45
    return {index,key:key(index,i),result:{...result,start:start-2,end:end+3,http:{start,end},
      previous:i ? key(index,i-1) : null}}
  }))
  return {batches,entries,result:()=>continuousMetrics(entries,batches,models,observer)}
}

test('continuous diagnostic keeps gaps and half-open boundaries out of coverage',() => {
  const {entries,batches,result} = continuous()
  for (const [index,ms] of [115,139,140,69,325].entries()) {
    entries[index].clicked = at(ms)
    entries[index].ready = at(ms+1)
  }
  batches[1].reverse()
  const {summary,streams} = result()
  assert.equal(streams.length,20)
  assert.equal(summary.portal_hits,16)
  assert.equal(summary.portal_peak,20)
  assert.equal(summary.joint_hits,16)
  assert.equal(summary.requests,80)
  assert.deepEqual(summary.samples.slice(0,5).map(r=>r.miss),['gap','gap',null,'before','after'])
  assert.equal(summary.samples[2].step,2)
  assert.deepEqual(summary.samples[2].requests[0],{sent_ms:10,received_ms:55,linked:false,
    gap_ms:null,body_ms:null,handoff_ms:null,send_ms:null})
  assert.deepEqual(summary.samples[2].requests[1],{sent_ms:80,received_ms:125,linked:true,
    gap_ms:25,body_ms:3,handoff_ms:20,send_ms:2})
  assert.doesNotMatch(JSON.stringify(summary),/request":|private-key-/)
})

test('continuous diagnostic accepts touching real intervals and retains a measured zero gap',() => {
  const {entries,batches,result} = continuous()
  const first = batches[0][0].result, second = batches[1][0].result
  entries[0].clicked = first.end = second.start = second.http.start = first.http.end
  const sample = result().summary.samples[0]
  assert.equal(sample.step,2)
  for (const name of ['gap_ms','body_ms','handoff_ms','send_ms']) assert.equal(sample.requests[1][name],0)
})

test('continuous diagnostic rejects overlap, incomplete parsing, replay and broken owner links',() => {
  for (const mutate of [
    b=>b.pop(), b=>b[0].pop(), b=>b[1][2].index=0,
    b=>b[0][0].result.previous=b[0][1].key, b=>b[1][0].result.previous=null,
    b=>b[1][0].result.previous=b[0][1].key, b=>b[2][0].result.previous=b[0][0].key,
    b=>b[3][0].key=b[0][0].key, b=>b[2][0].result.replayed=true,
    b=>b[1][0].result.start=b[1][0].result.http.start=at(90),
    b=>b[0][0].result.end=at(139), b=>b[1][0].result.http.end=at(215),
    b=>b[3][0].result.status=429,
  ]) {
    const {batches,result} = continuous()
    mutate(batches)
    assert.throws(result)
  }
})

function scheduledEntries() {
  let now=at(120)
  const timers=[],active=new Set()
  const plan=entrySchedule(true,()=>now,(fn,delay)=>{
    const timer={fn,due:now+delay}
    timers.push(timer)
    return timer
  })
  plan.start()
  const tasks=all(i=>plan.dispatch(i).then(()=>active.add(i)))
  const signal=i=>plan.observe(i,{startTime:now-10,requestStart:1,responseStart:8})
  const advance=async ms=>{
    now=at(ms)
    for (const t of timers) if (!t.ran && t.due<=now) {
      t.ran=true
      t.fn()
    }
    await Promise.resolve()
    await Promise.resolve()
  }
  const summary=async ()=>{
    await Promise.all(tasks)
    await advance(2800)
    all(i=>signal(i))
    const entries=all(index=>({index,login:at(10),button:at(2900),clicked:at(2910)}))
    const rows=all(index=>({index,result:{start:at(2810),http:{start:at(2820),end:at(3300)}}}))
    const result=plan.summary(0,entries,rows)
    ;[rows[0],rows[1]]=[rows[1],rows[0]]
    assert.throws(()=>plan.summary(0,entries,rows))
    plan.close()
    return result
  }
  return {plan,active,advance,signal,summary}
}

test('missing history has a per-owner fallback that ignores prefetch and duplicates',async () => {
  const {plan,advance,active,signal,summary}=scheduledEntries()
  signal(9)
  await advance(220)
  signal(9)
  // Request sent before the entry response, even though headers arrived later.
  plan.history(9,{startTime:at(110),requestStart:1,responseStart:20})
  plan.prepared(9,at(190))
  await advance(819)
  assert.equal(active.size,0)
  await advance(820)
  assert.equal(active.size,0)
  await advance(1520)
  assert.deepEqual([...active],[9])
  await advance(1970)
  const result=await summary()
  assert.equal(result.leading,1)
  assert.equal(result.offset_ms,1520)
  assert.equal(result.cause,'timeout')
  assert.equal(result.samples[9].history_start_ms,null)
  assert.equal(result.samples[18].release_ms,1970)
  assert.equal(result.samples[18].observed_ms,2800)
})

test('a marked history response skips the join delay and duplicate headers do not release a second owner',async () => {
  const {plan,signal,advance,active,summary}=scheduledEntries()
  signal(9)
  signal(1)
  await advance(420)
  plan.history(9,{startTime:at(120),requestStart:2,responseStart:122})
  plan.history(9,{startTime:at(121),requestStart:2,responseStart:123})
  await advance(421)
  assert.deepEqual([...active],[9])
  await advance(820)
  assert.deepEqual([...active],[9,1])
  await advance(870)
  const result=await summary()
  assert.equal(result.samples[9].history_start_ms,122)
  assert.equal(result.samples[1].history_start_ms,null)
  assert.equal(result.cause,'history')
  assert.equal(result.firstChecks,2)
  assert.equal(result.join_ms,0)
  assert.equal(result.offset_ms,420)
  assert.equal(result.samples[1].source,'timeout')
  assert.equal(result.samples[1].release_ms,820)
  assert.equal(result.samples[7].release_ms,870)
})

test('two distinct timeouts can start a batch without waiting for history',async () => {
  const {signal,advance,active,summary}=scheduledEntries()
  signal(9)
  await advance(200)
  signal(4)
  await advance(820)
  assert.equal(active.size,0)
  await advance(900)
  assert.deepEqual([...active],[9,4])
  await advance(1350)
  const result=await summary()
  assert.equal(result.paired,true)
  assert.equal(result.join_ms,80)
  assert.equal(result.samples[7].release_ms,1350)
})

test('concentrated arrivals release no more than ten ahead of the last batch',async () => {
  const {plan,signal,advance,active,summary}=scheduledEntries()
  for(let i=0;i<10;i++) signal(i)
  await advance(320)
  for(let i=0;i<10;i++) plan.history(i,{startTime:at(150),requestStart:2,responseStart:55})
  await advance(321)
  assert.equal(active.size,10)
  await advance(770)
  assert.equal(active.size,10)
  await advance(870)
  const result=await summary()
  assert.equal(result.leading,10)
  assert.equal(result.spread_ms,550)
  assert.equal(result.samples[12].group,'deadline')
  assert.equal(result.samples[12].release_ms,870)
})

test('the eleventh eligible owner releases the whole remaining group, never a duplicate',async () => {
  const {plan,signal,advance,active,summary}=scheduledEntries()
  for(let i=0;i<12;i++) signal(i)
  await advance(210)
  const headers=i=>plan.history(i,{startTime:at(150),requestStart:2,responseStart:42})
  for(let i=0;i<10;i++) headers(i)
  await advance(270)
  headers(1)
  await advance(300)
  assert.equal(active.size,10)
  headers(10)
  await advance(301)
  assert.equal(active.size,20)
  headers(11)
  await advance(900)
  const result=await summary()
  assert.equal(result.leading,10)
  assert.deepEqual(result.overflow,{index:10,source:'history',signal_ms:300})
  assert.ok(result.samples.slice(10).every(r=>r.group==='deadline' && r.release_ms===300))
})

test('only the fourth distinct early release inside the initial window changes the deadline',async () => {
  for (const delay of [190,270,300,301]) {
    const {plan,signal,advance,active,summary}=scheduledEntries()
    for(let i=0;i<4;i++) signal(i)
    await advance(200)
    const headers=i=>plan.history(i,{startTime:at(150),requestStart:2,responseStart:42})
    headers(0)
    headers(1)
    headers(2)
    headers(2)
    await advance(200+delay)
    headers(3)
    await advance(650)
    assert.equal(active.size,delay<=300 ? 4 : 20)
    await advance(750)
    const result=await summary()
    assert.equal(result.spread_ms,delay<=300 ? 550 : 450)
    assert.equal(result.leading,4)
  }
})

test('the first owner can end its fallback wait with marked history but cannot form its own pair',async () => {
  const {plan,signal,advance,active,summary}=scheduledEntries()
  signal(3)
  await advance(820)
  assert.equal(active.size,0)
  await advance(840)
  plan.history(3,{startTime:at(150),requestStart:2,responseStart:675})
  await advance(841)
  assert.deepEqual([...active],[3])
  await advance(1290)
  const result=await summary()
  assert.equal(result.paired,false)
  assert.equal(result.firstChecks,1)
  assert.equal(result.join_ms,20)
  assert.equal(result.samples[3].signal_ms,820)
  assert.equal(result.samples[3].release_ms,840)
  assert.equal(result.samples[4].release_ms,1290)
})

test('deadline overrides a delayed fallback, later history cannot move the release',async () => {
  const {plan,signal,advance,summary}=scheduledEntries()
  signal(4)
  signal(5)
  await advance(250)
  plan.history(4,{startTime:at(150),requestStart:1,responseStart:90})
  await advance(350)
  await advance(910)
  signal(6)
  await advance(950)
  plan.history(6,{startTime:at(920),requestStart:1,responseStart:20})
  const result=await summary()
  assert.equal(result.leading,1)
  assert.equal(result.join_ms,0)
  assert.equal(result.samples[4].release_ms,250)
  assert.ok(result.samples.filter(r=>r.group==='deadline').every(r=>r.release_ms===910))
})

test('the simultaneous wave does not depend on prewarm responses, even late ones',async () => {
  const plan=entrySchedule(false,()=>at(110))
  plan.start()
  await Promise.all(all(i=>plan.dispatch(i)))
  const entries = all(index=>({index,login:at(10),button:at(1290),clicked:at(1300)}))
  const rows = all(index=>({index,result:{start:at(120),http:{start:at(130),end:at(1090)}}}))
  assert.throws(()=>plan.summary(0,entries,rows))
  all(index=>plan.observe(index,{startTime:at(100),requestStart:1,responseStart:8}))
  const result=plan.summary(0,entries,rows)
  assert.ok(result.samples.every(r=>r.group==='instant'))
  assert.equal(result.leading,0)
  plan.close()
})

test('a fixed pre-deadline wave takes only authorized logins in observation order',async () => {
  const {plan,signal,advance,active,summary}=scheduledEntries()
  signal(17)
  await advance(200)
  plan.history(17,{startTime:at(140),requestStart:1,responseStart:40})
  const early=[15,8,12,13,1,6,3]
  for (const [i,id] of [...early,2,9].entries()) {
    await advance(225+i*10)
    signal(id)
  }
  plan.prepared(2,at(350))
  await advance(569)
  assert.deepEqual([...active],[17])
  await advance(570)
  assert.deepEqual([...active],[17,...early])
  await advance(650)
  assert.equal(active.size,20)
  const result=await summary()
  assert.equal(result.leading,8)
  assert.ok(early.every(i=>result.samples[i].source==='authorized' && result.samples[i].release_ms===570))
  assert.equal(result.samples[2].release_ms,650)
  assert.equal(result.samples[19].release_ms,650)
})

test('rescheduling suppresses old timers and missing checks cannot fill an early wave',async () => {
  const {plan,signal,active,advance,summary}=scheduledEntries()
  for (const id of [0,1,2,3,4]) signal(id)
  await advance(220)
  for (let i=0;i<4;i++) plan.history(i,{startTime:at(145),requestStart:1,responseStart:50})
  await advance(590)
  assert.equal(active.size,4)
  await advance(690)
  assert.equal(active.size,5)
  await advance(770)
  const result=await summary()
  assert.equal(result.leading,5)
  assert.equal(result.samples[4].source,'authorized')
  assert.equal(result.samples[5].group,'deadline')
})
