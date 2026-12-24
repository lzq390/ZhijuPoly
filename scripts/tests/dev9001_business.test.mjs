import test from 'node:test'
import assert from 'node:assert/strict'
import {createHash} from 'node:crypto'
import {businessCommand,businessPlan,businessReceipt,businessSummary,verifyBusiness} from '../ci/dev9001_chain/business.mjs'

const id = n => '00000000-0000-4000-8000-'+String(n).padStart(12,'0')
const actor = (index=0,identities=new Map()) => ({
  index,identities,id:id(index+1),owner:id(index+21),loginId:id(index+41),revision:1,writing:false,
  standardized:0,requests:[],predictions:[id(100)],
})
const check = (a,route,data,options={}) => verifyBusiness(a,{route,phase:options.phase},
  {status:200,data,...options},a.revision)

for (const smoke of [true,false]) test(smoke ? 'smoke schedule' : 'full schedule and 380 directed pairs',() => {
  const plan = businessPlan(smoke)
  const actors = Array.from({length:20},(_,i) => actor(i))
  const steady = plan.flatMap(t => t.rows.filter(r => r.phase === 'regular'))
  const extra = plan.flatMap(t => t.rows.filter(r => r.phase === 'extra'))
  assert.equal(steady.length,smoke ? 400 : 12000)
  assert.equal(extra.length,smoke ? 60 : 360)
  assert.deepEqual(plan.filter(t => t.tg).map(t => t.tick),smoke ? [0] : [100,300,500])
  const foreign = new Set()
  for (const {tick,rows} of plan) {
    const batch = rows.filter(r => r.phase === 'extra')
    assert.equal(batch.length,tick%100 === 0 ? 60 : 0)
    for (const route of ['overview','library_list','rename'])
      assert.equal(new Set(batch.filter(r => r.route === route).map(r => r.index)).size,batch.length/3)
    const writes = rows.filter(r => r.route === 'rename')
    assert.equal(new Set(writes.map(r => r.index)).size,writes.length)
    for (const row of rows.filter(r => r.route === 'foreign')) {
      const from = actors[row.index]
      const target = businessCommand(from,row,actors).path.split('/').at(-1)
      assert.ok(target !== from.id && actors.some(a => a.id === target))
      foreign.add(from.id+'/'+target)
    }
  }
  if (!smoke) assert.equal(foreign.size,380)
  for (const a of actors) {
    const own = steady.filter(r => r.index === a.index)
    assert.equal(own.length,smoke ? 20 : 600)
    for (let n=0;n+13<=own.length;n+=13)
      assert.equal(new Set(own.slice(n,n+13).map(r => r.route)).size,13)
    for (const [column,name] of [[11,'standardize'],[12,'rename']])
      assert.equal(own.filter(r => r.route === name).length,own.filter(r => (r.tick+a.index)%13 === column).length)
  }
})

const sources = () => ({sources:[
  {data_source:'legacy',enabled:true,ready:true,total:2000},
  {data_source:'extracted_literature',enabled:false,ready:false,total:0,reason:'LITERATURE_DISABLED'}]})
const overview = () => ({
  structures:{items:[{id:id(1),name:'biz-A-1'}],next_cursor:null},
  tasks:Object.fromEntries(['monomerMd','monomerDft','polymerMd','polymerizationBatch']
    .map(k => [k,{items:[],total:0}])),
  knowledge:sources(),summary:{daily:[],coverage:{warnings:['coverage']}},recent:{items:[],warnings:['recent']},
})

test('all eight overview sources must be available without embedded errors',() => {
  const a = actor()
  check(a,'overview',overview())
  for (const name of ['structures','knowledge','summary','recent',...Object.keys(overview().tasks)]) {
    const data = overview()
    const part = name in data ? data : data.tasks
    part[name].error = 'unavailable'
    assert.throws(() => check(a,'overview',data))
    part[name] = null
    assert.throws(() => check(a,'overview',data))
  }
  const data = overview()
  data.knowledge.sources[0].ready = false
  assert.throws(() => check(a,'overview',data))
  data.knowledge = sources()
  data.tasks.monomerMd.items.push({job_id:id(20)})
  assert.throws(() => check(a,'overview',data))
})

test('owner, session, subscription and observed quota must match the isolated fixture',() => {
  const a = actor()
  const state = {authenticated:true,user:{id:a.owner},session_id:a.loginId,account_type:'member',hasToken:true,
    capabilities:{'openscience.use':true,'openscience.private':true}}
  check(a,'session',state)
  assert.throws(() => check(a,'session',{...state,session_id:id(42)}))
  assert.throws(() => check(a,'session',{...state,user:{id:id(22)}}))
  check(a,'subscription',{account_type:'member',source:'admin',expires_at:null,purchase_blocked:true,
    server_time:'2026-12-16T11:00:00Z'})
  check(a,'orders',{items:[]})
  assert.throws(() => check(a,'orders',{items:[{}]}))
  const data = {enabled:true,tier:'member',mode:'example',request_observation_degraded:false,unknown_across_periods:0,
    pools:[{pool_id:'chemistry',success_used:1,reserved:2,unknown:0,limit:10,remaining:7}]}
  check(a,'allowances',data)
  assert.throws(() => check(a,'allowances',{...data,request_observation_degraded:true}))
  data.pools[0].remaining++
  assert.throws(() => check(a,'allowances',data))
})

test('only a real concurrent revision is permitted and an unrelated 404 is insufficient',() => {
  const a = actor(), actors = [a]
  const create = businessCommand(a,{route:'create'},actors)
  const item = {id:a.id,name:'biz-A-1',metadata_revision:1,canonical_smiles:'C',smiles:'C',editor_version:'capacity-test'}
  a.id = null
  verifyBusiness(a,{route:'create'},{status:201,data:{...item,ket:create.body.ket}},0)
  check(a,'detail',{...item,ket:create.body.ket})
  const next = {...item,name:'biz-A-2',metadata_revision:2}
  const list = r => ({items:[r],next_cursor:null})
  assert.throws(() => check(a,'library_list',list(next)))
  a.writing = true
  check(a,'library_list',list(next))
  check(a,'library_list',list(item))
  assert.throws(() => check(a,'library_list',list({...item,id:id(2)})))
  assert.throws(() => check(a,'library_list',list({...next,name:'biz-B-2'})))
  assert.throws(() => check(a,'library_list',list({...next,name:'biz-A-7',metadata_revision:7})))
  assert.deepEqual(businessCommand(a,{route:'rename'},actors).body,{metadata_revision:1,name:'biz-A-2'})
  check(a,'rename',next)
  a.writing = false
  assert.equal(a.revision,2)
  assert.throws(() => check(a,'library_list',list(item)))
  assert.throws(() => check(a,'foreign',next))
  assert.throws(() => check(a,'foreign',{detail:'Not Found'},{status:404}))
  const denied = {detail:{code:'structure_not_found',message:'结构记录不存在或已删除。'}}
  check(a,'foreign',denied,{status:404})
  assert.throws(() => check(a,'foreign',{...denied,id:id(2)},{status:404}))
})

test('operation and task ownership, terminal state and counts survive all pages',() => {
  const a = actor(), b = actor(1,a.identities)
  const ops = {offset:0,limit:25,has_more:false,items:[id(100),id(101)].map(operation_id => ({
    operation_id,module:'predict',state:'succeeded',qualified:true}))}
  const records = {page:1,page_size:100,total:2,items:[1,2].map(i => ({module:'predict',kind:'task',
    task_id:'request:'+id(i),attempt_id:'1',status:'completed'}))}
  const last = {phase:'final'}
  check(a,'operations',ops,last)
  check(a,'usage_records',records,last)
  assert.throws(() => check(b,'operations',ops))
  assert.throws(() => check(b,'usage_records',records,last))
  assert.throws(() => check(a,'operations',{...ops,items:[]},last))
  assert.throws(() => check(a,'usage_records',{...records,total:3},last))
  records.items[0].status = 'failed'
  assert.throws(() => check(a,'usage_records',records,last))
  ops.items[0].state = 'running'
  assert.throws(() => check(a,'operations',ops,last))
})

test('standardization consumes no operation and private proof hashes sorted unique request IDs',() => {
  const a = actor()
  const data = {input_smiles:'OCC',standardized_smiles:'CCO',changed:true,query_time_ms:.2}
  const result = {request:id(901),operation:null}
  assert.throws(() => check(a,'standardize',{...data,changed:false},result))
  assert.throws(() => check(a,'standardize',data,{...result,operation:id(13)}))
  check(a,'standardize',data,result)
  assert.throws(() => check(a,'standardize',data,result))
  check(a,'standardize',data,{...result,request:id(900)})
  a.revision = 3
  assert.deepEqual(businessReceipt(a),{id:a.id,revision:3,standardized:2,
    requests_sha256:createHash('sha256').update(id(900)+'/'+id(901)).digest('hex')})
})

test('failures, absences and timeouts occupy the tail of the scheduled distribution',() => {
  const rows = Array.from({length:20},(_,index) => ({index,ms:index+1,elapsed:index,verified:true,
    route:index === 0 ? 'foreign' : 'detail'}))
  rows[19] = {index:19,error:'timeout',ms:10000}
  const result = businessSummary(rows)
  assert.equal(result.planned,20)
  assert.equal(result.verified,19)
  assert.equal(result.expected404,1)
  assert.equal(result.timeouts,1)
  assert.equal(result.p95_ms,19)
  assert.equal(result.p99_ms,null)
  assert.equal(result.max_ms,null)
  assert.equal(result.max_observed_ms,10000)
  rows[18] = {index:18,error:'missed'}
  rows[17] = {index:17}
  const partial = businessSummary(rows)
  assert.equal(partial.errors,1)
  assert.equal(partial.missed,1)
  assert.equal(partial.missing,1)
  assert.equal(partial.p95_ms,null)
  assert.equal(partial.over_2s_or_failed.reduce((a,b)=>a+b),3)
})
