// Deterministic Host access contract: real plugin, controlled Host services/time.
import assert from 'node:assert/strict'
import {createHash, createHmac} from 'node:crypto'
import {readFileSync} from 'node:fs'
import {createInterface} from 'node:readline'
import {apply} from '../apps/aiops_dsh_runtime/web_access/index.mjs'

let now = 100, serial = 0
Date.now = () => now * 1000
const hosts = new Map()
// Request refresh is synchronous; periodic sweeps are not used as a barrier.
globalThis.setInterval = () => 1
globalThis.clearInterval = () => {}
const lines = createInterface({input: process.stdin, crlfDelay: Infinity})
for await (const line of lines) {
  try {
    const command = JSON.parse(line)
    let result
    if (command.action === 'host') {
      const host = {peers: [], invalidated: 0}
      apply({
        connection: {
          setExternalAdmission(callback) { host.admit = callback },
          createPeer({principal, interactions}) {
            assert.equal(interactions, 'none')
            const controller = new AbortController()
            const peer = {principal, signal: controller.signal, dispose: async () => controller.abort()}
            host.peers.push(peer); return peer
          },
        },
        remoteAccess: {
          registerPolicy(kind, policy) { assert.equal(kind, 'aiops-user'); host.policy = policy },
          invalidate() { host.invalidated++ },
        },
        sessionController: {setViewerProjector(callback) { host.projector = callback }},
        effect(callback) { host.close = callback() },
      }, command.config)
      hosts.set(command.name, host)
      result = {ready: true}
    } else if (command.action === 'admit') {
      const host = hosts.get(command.name)
      const p = {actor: command.actor, gsid: command.actor, grantsRev: command.rev, exp: now + 30,
        nonce: String(++serial).padStart(24, '0')}
      const encoded = Buffer.from(JSON.stringify(p)).toString('base64url')
      const digest = createHash('sha256').update('').digest('hex')
      const signature = createHmac('sha256', readFileSync(command.keyFile))
        .update(['GET', '/api/session/list', encoded, digest].join('\n')).digest('base64url')
      const admitted = host.admit({method: 'GET', url: '/api/session/list', headers: {
        'x-aiops-principal': encoded, 'x-aiops-principal-sig': signature, 'x-aiops-body-sha256': digest}})
      result = {status: admitted.peer ? 200 : admitted.rejection,
        sessions: admitted.peer ? host.policy.bindings(admitted.peer.principal)
          .filter(b => b.resource.kind === 'session').map(b => b.resource.id) : [],
        invalidated: host.invalidated, aborted: host.peers.filter(p => p.signal.aborted).length}
    } else if (command.action === 'time') { now = command.now; result = {now} }
    else if (command.action === 'close') {
      for (const host of hosts.values()) await host.close()
      result = {closed: true}
    } else throw Error('Unexpected command')
    process.stdout.write(JSON.stringify(result) + '\n')
  } catch (error) {
    process.stdout.write(JSON.stringify({error: String(error)}) + '\n')
    process.exitCode = 1
  }
}
