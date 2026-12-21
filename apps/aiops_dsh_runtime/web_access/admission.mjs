// Request-bound external identity. I/O, clock and Peer ownership are injected.
import {createHash, createHmac, timingSafeEqual} from 'node:crypto'

export const signatureInput = (method, path, encoded, digest) =>
  [method, path, encoded, digest].join('\n')

export class ExternalAdmission {
  constructor({key, clock, grants, createPeer, invalidate, observe = () => {}}) {
    Object.assign(this, {key, clock, grants, createPeer, invalidate, observe})
    this.nonces = new Map()
    this.requests = new WeakMap()
    this.peers = new Map()
    this.unary = new Map()
  }

  current(principal) {
    const grant = this.grants(principal.actor)
    return grant && grant.validUntil > this.clock() && grant.rev >= principal.grantsRev ? grant : undefined
  }

  admit(request) {
    try {
      const cached = this.requests.get(request)
      if (cached) return this.current(cached.principal) && !cached.signal.aborted ? {peer: cached} : {rejection: 401}
      const encoded = request.headers['x-aiops-principal']
      const signature = request.headers['x-aiops-principal-sig']
      const digest = request.headers['x-aiops-body-sha256']
      if (![encoded, signature, digest].every(v => typeof v === 'string') || encoded.length > 4096 ||
          !/^[a-f0-9]{64}$/.test(digest) || !/^[A-Za-z0-9_-]{43}$/.test(signature)) throw Error('headers')
      const expected = createHmac('sha256', this.key).update(signatureInput(request.method, request.url, encoded, digest)).digest()
      if (!timingSafeEqual(expected, Buffer.from(signature, 'base64url'))) throw Error('signature')
      const p = JSON.parse(Buffer.from(encoded, 'base64url').toString())
      const now = this.clock()
      if (typeof p.actor !== 'string' || !p.actor || typeof p.gsid !== 'string' || !p.gsid ||
          !Number.isSafeInteger(p.grantsRev) || !Number.isFinite(p.exp) || p.exp <= now || p.exp > now + 60 ||
          typeof p.nonce !== 'string' || !/^[A-Za-z0-9_-]{22,100}$/.test(p.nonce)) throw Error('principal')
      for (const [nonce, expiry] of this.nonces) if (expiry <= now) this.nonces.delete(nonce)
      if (this.nonces.has(p.nonce) || this.nonces.size >= 65536) throw Error('nonce')
      if ((request.method === 'GET' || request.headers.upgrade) &&
          digest !== createHash('sha256').update('').digest('hex')) throw Error('body')
      const principal = {kind: 'aiops-user', actor: p.actor, gsid: p.gsid, grantsRev: p.grantsRev}
      const grant = this.current(principal)
      if (!grant) throw Error('grant')
      this.nonces.set(p.nonce, p.exp)
      const socket = request.headers.upgrade?.toLowerCase() === 'websocket'
      let peer = socket ? undefined : this.unary.get(p.gsid)
      if (!peer || peer.signal.aborted) {
        peer = this.createPeer({principal, interactions: 'none'})
        this.peers.set(peer, {exp: p.exp, sessions: JSON.stringify(grant.sessions)})
        if (!socket) this.unary.set(p.gsid, peer)
        this.observe({kind: 'peer-created', principal: principal.kind, actor: p.actor})
        peer.signal.addEventListener('abort', () => {
          this.peers.delete(peer)
          if (this.unary.get(p.gsid) === peer) this.unary.delete(p.gsid)
          this.observe({kind: 'peer-disposed', actor: p.actor})
        }, {once: true})
      }
      this.requests.set(request, peer)
      return {peer}
    } catch {
      this.observe({kind: 'admission-rejected'})
      return {rejection: 401}
    }
  }

  bindings(principal) {
    const grant = this.current(principal)
    if (!grant) return []
    return [{resource: {kind: 'global'}, role: {name: 'aiops-read-global', resource: 'global',
      actions: ['session/list', 'session/control', 'remoteAccess/follow', 'session/modelCatalog']}},
    ...grant.sessions.map(s => ({resource: {kind: 'session', id: s.nativeId},
      role: {name: 'aiops-read-session', resource: 'session', actions: ['session/list', 'session/control',
        'session/page', 'session/follow', 'session/projections', 'event:api-session/status']}}))]
  }

  sweep() {
    for (const [peer, record] of this.peers) {
      const grant = this.current(peer.principal)
      if (!grant || record.exp <= this.clock() || record.sessions !== JSON.stringify(grant.sessions)) {
        this.invalidate(peer.principal)
        void peer.dispose()
      }
    }
  }

  async close() { await Promise.all([...this.peers.keys()].map(peer => peer.dispose())) }
}
