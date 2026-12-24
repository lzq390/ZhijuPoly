// Separate the load generators, not the server, the barriers or the identity
// checks. Each owner keeps the same Chromium instance across fresh logins.
import assert from 'node:assert/strict'

export async function launchClients(owners, count, launch) {
  assert.ok(Number.isInteger(count) && count >= 1 && count <= owners.length)
  const index = new Map(owners.map((key,i) => [key,i % count]))
  assert.equal(index.size,owners.length)
  const clients = [], contexts = Array(count).fill(0)
  const close = async () => {
    const results = await Promise.allSettled(clients.splice(0).map(async client => client.close()))
    if (results.some(r => r.status === 'rejected')) throw Error('Chromium shutdown failed')
  }
  try {
    for (let i = 0; i < count; i++) clients.push(await launch())
    assert.equal(new Set(clients).size,count)
    return {
      async newContext(owner,options) {
        const i = index.get(owner)
        assert.ok(i !== undefined && clients[i])
        const ctx = await clients[i].newContext(options)
        contexts[i]++
        return ctx
      },
      counts: () => contexts.slice(),
      close,
    }
  } catch (e) {
    await close()
    throw e
  }
}
