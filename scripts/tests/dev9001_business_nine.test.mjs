import test from 'node:test'
import assert from 'node:assert/strict'
import {createHash} from 'node:crypto'
import {observeAssistant} from '../ci/dev9001_chain/assistant.mjs'
import {businessPlan,verifyBusiness} from '../ci/dev9001_chain/business.mjs'
import {businessJoint} from '../ci/dev9001_chain/soak.mjs'

test('three recall and nine-property waves keep the complete business plan and three dual Tg waves',() => {
  const plan = businessPlan(false,true)
  assert.deepEqual(plan.map(({nine,...slot}) => slot),businessPlan(false))
  assert.equal(plan.flatMap(s => s.rows).length,12360)
  assert.deepEqual(plan.filter(t => t.nine).map(t => t.tick),[60,260,460])
  assert.deepEqual(plan.filter(t => t.tg).map(t => t.tick),[100,300,500])
  assert.throws(() => businessPlan(true,true))
})

const id = n => '00000000-0000-4000-8000-'+String(n).padStart(12,'0')
test('combined usage requires six portal receipts and one task per prediction, including assistant Tg',() => {
  const actor = {index:0,identities:new Map(),predictions:[id(1),id(2),id(3)],
    nine:[id(4),id(5),id(6)],standardized:46}
  const check = (route,data,a=actor) =>
    verifyBusiness(a,{phase:'final',route},{status:200,data},1)
  const operations = Array.from({length:9},(_,i) =>
    ({operation_id:id(i+1),module:'predict',state:'succeeded',qualified:true}))
  const ops = items => ({offset:0,limit:25,has_more:false,items})
  check('operations',ops(operations))
  assert.throws(() => check('operations',ops(operations),{...actor,nine:undefined}))
  assert.throws(() => check('operations',ops(operations.slice(0,-1))))
  assert.throws(() => check('operations',ops(operations.with(4,{...operations[4],operation_id:id(25)}))))
  assert.throws(() => check('operations',ops(operations),{...actor,index:1}))
  const items = Array.from({length:55},(_,i) => ({module:i<9 ? 'predict' : 'structure',
    task_id:'request:'+id(i+20),kind:'task',attempt_id:'1',status:'completed'}))
  const data = {page:1,page_size:100,total:55,items}
  check('usage_records',data)
  assert.throws(() => check('usage_records',{...data,items:items.with(8,{...items[8],module:'structure'})}))
  assert.throws(() => check('usage_records',{...data,items:items.with(1,{...items[1],kind:'execution'})}))
})

function fixture() {
  const digest = key => createHash('sha256').update(key).digest('hex').slice(0,16)
  const observer = observeAssistant()
  const offset = 780000
  const at = n => performance.timeOrigin+offset+n
  const rows = Array.from({length:20},(_,index) => ({
    index,account:{},session:'ses_'+index,turn:'msg_'+index,prior:() => {},kind:'recall',clicked:at(5)}))
  function stream(row,a,b,background=false) {
    const {session,turn} = row
    for (const [phase,time] of [['dispatch',a-1],['response',a],['leave',b]]) {
      observer.observer({phase,background,session:digest(session),turn:digest(turn),
        request:digest(turn+background),status:phase === 'response' ? 200 : undefined})
      observer.selected(row,phase,true).at(-1).time = offset+time
    }
  }
  for (const row of rows) {
    stream({...row,turn:row.turn+'-prior'},10,200)
    stream(row,10,200,true)
    stream(row,100+100*row.index,150+100*row.index)
  }
  const forecasts = rows.map(({index,account}) => ({index,account,wave:4,
    result:{start:at(5),end:at(240),http:{start:at(50+index),end:at(140)}}}))
  const timeline = () => businessJoint(1,13,performance.timeOrigin,at(2),rows,forecasts,observer)
  return {rows,forecasts,observer,timeline,at}
}

test('joint evidence uses actual HTTP and the current foreground turn only, with half-open intervals',() => {
  const {forecasts,timeline,at} = fixture()
  const result = timeline()
  assert.equal(result.scheduled_ms,780000)
  assert.equal(result.start_ms,780002)
  assert.equal(result.wave,5)
  assert.equal(result.common_http_ms,71)
  assert.equal(result.overlap_owners,20)
  assert.deepEqual(result.samples[0],{index:0,click_ms:780005,headers_ms:780100,leave_ms:780150,
    sent_ms:780050,received_ms:780140,stream_overlap:true})
  assert.doesNotMatch(JSON.stringify(result),/ses_|msg_|[0-9a-f]{16}|[0-9]{12}/)
  forecasts[2].result.http.end = at(100)
  assert.equal(timeline().overlap_owners,19)
  forecasts[3].result.http.start = at(150)
  forecasts[3].result.http.end = at(200)
  assert.equal(timeline().overlap_owners,18)
  assert.equal(timeline().common_http_ms,-50)
})

test('joint evidence rejects missing network clocks, wrong-owner results and interrupted streams',() => {
  const {forecasts,rows,timeline,observer} = fixture()
  forecasts[0].account = rows[1].account
  assert.throws(timeline)
  forecasts[0].account = rows[0].account
  const {http} = forecasts[0].result
  forecasts[0].result.http = undefined
  assert.throws(timeline)
  forecasts[0].result.http = http
  observer.selected(rows[0],'leave')[0].reason = 'cancelled'
  assert.throws(timeline)
})
