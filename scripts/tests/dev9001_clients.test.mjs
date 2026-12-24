import assert from 'node:assert/strict'
import test from 'node:test'
import {launchClients} from '../ci/dev9001_chain/clients.mjs'

test('all logins use fresh contexts, balanced and stable per owner, with a separate control',async () => {
  const owners = Array.from({length:21},(_,i) => String(i))
  let serial = 0
  const closed = []
  const group = await launchClients(owners,4,async () => {
    const client = serial++
    return {async newContext(options) { return {client,options} },close(){ closed.push(client) }}
  })
  const contexts = new Set([await group.newContext(owners.at(-1),{})])
  for (let cohort=0;cohort<4;cohort++) {
    const options = {cohort}
    const fresh = await Promise.all(owners.slice(0,20).map(key => group.newContext(key,options)))
    fresh.forEach((c,i) => {
      assert.equal(c.client,i%4)
      assert.equal(c.options,options)
      contexts.add(c)
    })
  }
  assert.equal(contexts.size,81)
  assert.deepEqual(group.counts(),[21,20,20,20])
  await assert.rejects(group.newContext('missing',{}))
  await group.close()
  assert.deepEqual(closed,[0,1,2,3])
})

test('launch failure closes all previous Chromium instances',async () => {
  let opened=0,closed=0
  await assert.rejects(launchClients([0,1,2,3],4,async () => {
    if (opened===2) throw Error('launch failed')
    opened++
    return {close(){ closed++ }}
  }), /launch failed/)
  assert.equal(closed,2)
})

test('shutdown failure still attempts every close and fails the run',async () => {
  let closed=0
  const group=await launchClients([0,1,2],3,async () => ({close(){ if (++closed===1) throw Error() }}))
  await assert.rejects(group.close(),/shutdown failed/)
  assert.equal(closed,3)
})

test('single client retains ordinary isolation and rejects ambiguous owners before launch',async () => {
  let launched=0
  const open=async()=>{ launched++;return {newContext(){return {}},close(){}} }
  await assert.rejects(launchClients(['a','a'],1,open))
  const one=await launchClients(['a','b'],1,open)
  assert.notEqual(await one.newContext('a'),await one.newContext('b'))
  assert.deepEqual(one.counts(),[2])
  assert.equal(launched,1)
  await one.close()
})
