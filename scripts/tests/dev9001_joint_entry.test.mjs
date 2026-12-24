import test from 'node:test'
import assert from 'node:assert/strict'
import {oldAnswer,summarizeEntry} from '../ci/dev9001_chain/joint_entry.mjs'

const sample = {login:10,button:120,clicked:150,authorized:220,shown:260,input:305,
  list:310,snapshot:280,oldClick:400,oldBody:500}
const question = 'Remember the word cactus'
const messages = [
  {info:{sessionID:'ses_1',id:'msg_1',role:'user'},parts:[{type:'text',text:question}]},
  {info:{sessionID:'ses_1',role:'assistant',parentID:'msg_1',time:{completed:500},finish:'stop'},
   parts:[{type:'text',text:'cactus'}]}
]

test('Entry requires the fresh list and actual input, whichever comes last', () => {
  const r = summarizeEntry('first',sample)
  assert.equal(r.ready_ms,160)
  assert.equal(r.list_ms,160)
  assert.equal(r.input_ms,155)
  assert.equal(r.ready,310)
  assert.equal(summarizeEntry('first',{...sample,input:335}).ready_ms,185)
  assert.ok(!('button' in r) && !('old_click' in r))
})

test('Instant separates login preparation and mouse scheduling, with no premature input', () => {
  const r = summarizeEntry('instant',sample)
  assert.equal(r.login_to_button_ms,110)
  assert.equal(r.button_to_click_ms,30)
  assert.equal(r.login_to_ready_ms,300)
  for (const patch of [{button:undefined},{button:201},{login:121},{input:175},{list:210},
    {list:275},{foreign:true},{snapshot:undefined},{shown:0},{authorized:100}])
    assert.throws(() => summarizeEntry('instant',{...sample,...patch}))
})

test('History timing requires a separate real opening after fresh list and input', () => {
  const r = summarizeEntry('return',sample)
  assert.equal(r.old_body_ms,100)
  assert.equal(r.old_click,400)
  for (const patch of [{oldClick:250},{oldBody:320},{oldBody:null}])
    assert.throws(() => summarizeEntry('return',{...sample,...patch}))
})

test('Checks the exact persisted question and matching completed answer', () => {
  assert.deepEqual(oldAnswer('ses_1',question,messages),{turn:'msg_1',answer:'cactus'})
  assert.throws(() => oldAnswer('ses_1','different',messages))
  assert.throws(() => oldAnswer('ses_2',question,messages))
  assert.throws(() => oldAnswer('ses_1',question,[...messages,...messages]))
  for (const info of [{sessionID:'ses_2'},{parentID:'msg_3'},{time:{}},{finish:'length'},{error:'failed'}]) {
    const pair = structuredClone(messages)
    Object.assign(pair[1].info,info)
    assert.throws(() => oldAnswer('ses_1',question,pair))
  }
})
