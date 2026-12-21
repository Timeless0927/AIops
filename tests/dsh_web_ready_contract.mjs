// Runs against the real pinned Host through its public carrier-facing Interface.
import assert from 'node:assert/strict'
export async function verifyReady(connection, gateway, expectedHome) {
  const results = {}
  for (const [kind, interactions] of [['owner', 'answer'], ['aiops-user', 'none'], ['ordinary-user', 'none']]) {
    const peer = connection.createPeer({principal: {kind}, interactions})
    const control = new AbortController()
    let iterator
    try {
      const stream = await gateway.wireStream.open('$events', {args: {}}, (async function* () {})(), peer, control.signal)
      iterator = stream[Symbol.asyncIterator]()
      const {value, done} = await iterator.next()
      assert.equal(done, false)
      assert.deepEqual(Object.keys(value).sort(), ['clientId', 'host', 'type'])
      assert.equal(value.type, 'ready')
      assert.deepEqual(Object.keys(value.host), ['home'])
      assert.equal(typeof value.host.home, 'string')
      assert.equal(value.host.home, kind === 'owner' ? expectedHome : '')
      assert.notEqual(kind, 'ordinary-user', 'ordinary principal must not receive ready')
      results[kind] = kind === 'owner' ? {original_home_preserved: true} : {home: '', real_home_absent: true}
    } catch (error) {
      if (kind !== 'ordinary-user') throw error
      const failure = gateway.wireStream.failure(error)
      assert.equal(failure.code, 'gateway/interactions-forbidden')
      results[kind] = {rejected: failure.code}
    } finally {
      control.abort()
      await iterator?.return?.()
      await peer.dispose()
    }
  }
  return results
}
