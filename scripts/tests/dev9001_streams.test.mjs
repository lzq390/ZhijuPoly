import test from 'node:test'
import assert from 'node:assert/strict'
import {createHash} from 'node:crypto'
import {observeAssistant} from '../ci/dev9001_chain/assistant.mjs'
import {foregroundReady,jointMetrics,continuousMetrics,streamTimeline} from '../ci/dev9001_chain/joint_metrics.mjs'

const digest = value => createHash('sha256').update(value).digest('hex').slice(0,16)
const origin = performance.timeOrigin+100
const at = ms => origin+ms
const all = fn => Array.from({length:20},(_,index)=>fn(index))

function fixture(kind = 'recall') {
  const observer = observeAssistant()
  const models = all(index=>({index,session:'private-session-'+index,turn:'private-turn-'+index,
    kind,clicked:at(10+index)}))
  // Include a nested interval, touching intervals, a true gap, and both
  // sides of the half-open boundary with fractional browser timestamps.
  const clicks = [99.875,100,140,200,210,249.875,250,699.875,700,705]
  const entries = all(index=>({index,login:at(index/8),clicked:at(clicks[index] ?? 202),ready:at(730)}))
  const portal = all(index=>({index,result:{status:200,active:true,state:'succeeded',
    replayed:false,start:at(50),end:at(750)}}))
  function stream(row,step,start,end,background = false) {
    const session = digest(row.session), turn = digest(row.turn), request = digest(row.turn+'-'+step)
    for (const [phase,time] of [['dispatch',start-5],['response',start],['leave',end]]) {
      observer.observer({phase,session,turn,request,background,status:200})
      observer.selected(row,phase,true).at(-1).time = at(time)-performance.timeOrigin
    }
  }
  const windows = [[100,200],[110,120],[200,210],[250,300]]
  for (const row of models) {
    const i = row.index, [start,end] = windows[i] ?? [300+(i-4)*25,325+(i-4)*25]
    stream(row,0,30,999,true)
    stream(row,1,start,end)
    if (kind === 'rf') stream(row,2,start+1000,end+1000)
  }
  return {entries,models,portal,observer}
}

test('only successful foreground headers for the current session and turn release followers',() => {
  const {models,observer} = fixture()
  const row = models[0], event = observer.selected(row,'response')[0]
  assert.equal(foregroundReady(row,observer),true)
  assert.equal(foregroundReady({...row,turn:undefined},observer),false)
  assert.equal(foregroundReady({...row,turn:models[1].turn},observer),false)
  event.status = 403
  assert.equal(foregroundReady(row,observer),false)
  event.status = 200
  event.background = true
  assert.equal(foregroundReady(row,observer),false)
})

test('foreground intervals preserve fractional offsets, boundaries and only real gaps',() => {
  const {entries,models,portal,observer} = fixture()
  const {summary,streams} = jointMetrics(entries,portal,models,observer)
  const data = streamTimeline(origin,entries.reverse(),models.reverse(),streams.toReversed())
  assert.equal(data.first_header_ms,100)
  assert.equal(data.last_leave_ms,700)
  assert.deepEqual(data.gaps,[{start_ms:210,end_ms:250,gap_ms:40}])
  assert.deepEqual(data.samples.slice(0,10).map(q=>q.miss),
    ['before',null,null,null,'gap','gap',null,null,'after','after'])
  assert.equal(data.samples[5].click_ms,249.875)
  assert.deepEqual(data.samples.map(q=>[q.index,q.models,q.own_models]),
    summary.samples.map(q=>[q.index,q.models,q.own_models]))
  assert.deepEqual(data.streams[0],{index:0,step:1,model_click_ms:10,headers_ms:100,leave_ms:200})
  assert.ok(!JSON.stringify(data).includes('private-'))
  for (const s of streams) assert.ok(!JSON.stringify(data).includes(s.request))
})

test('two RF calls per owner are separate, with no coverage during the tool gap',() => {
  const {entries,models,portal,observer} = fixture('rf')
  const {streams} = jointMetrics(entries,portal,models,observer)
  const data = streamTimeline(origin,entries,models,streams)
  assert.equal(data.streams.length,40)
  assert.deepEqual(data.streams[20],{index:0,step:2,model_click_ms:10,headers_ms:1100,leave_ms:1200})
  assert.deepEqual(data.gaps[1],{start_ms:700,end_ms:1100,gap_ms:400})
  assert.equal(data.samples[8].miss,'gap')
  assert.throws(()=>streamTimeline(origin,entries,models,streams.slice(1)))
})

test('continuous stream clocks align exactly with the earliest login and coverage samples',() => {
  const {entries,models,portal,observer} = fixture()
  const batches = Array.from({length:4},(_,i)=>portal.map(({index,result})=>{
    const start = at(20+200*i), end = start+150
    return {index,key:index+'-'+i,result:{...result,start,end,http:{start,end},previous:i ? index+'-'+(i-1) : null}}
  }))
  const {summary,streams} = continuousMetrics(entries,batches,models,observer)
  const data = streamTimeline(Math.min(...entries.map(e=>e.login)),entries,models,streams)
  assert.deepEqual(data.samples.map(s=>[s.click_ms,s.models,Boolean(s.own_models)]),
    summary.samples.map(s=>[s.click_ms,s.models,s.own_model]))
  assert.deepEqual(data.streams.map(s=>[s.index,s.headers_ms,s.leave_ms]),
    summary.streams.map(s=>[s.index,s.start_ms,s.end_ms]))
})
