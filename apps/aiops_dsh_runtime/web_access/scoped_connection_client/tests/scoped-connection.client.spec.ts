import { readFileSync } from 'node:fs'
import { runInThisContext } from 'node:vm'
import { Context } from '@deepseek-ai/cordis'
import Loader from '@deepseek-ai/cordis-plugin-loader'
import * as Connection from '@deepseek-ai/dsh-client-connection/client'
import * as Gateway from '@deepseek-ai/dsh-api-gateway/client'
import * as Registry from '@deepseek-ai/dsh-typert-registry/client'
import TypertRegistry from '@deepseek-ai/dsh-typert-registry'
import { createClientModuleSystem } from '@deepseek-ai/dsh-client-modules/client'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { builtClients } from '../../session_factory/tests/built-clients.ts'
import { A, B, Carrier, mount } from './public-fixture.ts'

const id = '@aiops/dsh-scoped-connection'
const manifest = JSON.parse(readFileSync(new URL('../package.json', import.meta.url), 'utf8'))
const source = readFileSync(new URL('../client.js', import.meta.url), 'utf8')
const built = await builtClients('/tmp/aiops-dsh-web-m2a-prepare2')

// The physical seam only. Original mux, Remote and recovery process these frames.
class Socket extends EventTarget {
  readyState = 0
  closes = 0
  readonly tasks = new Map<string, AbortController>()
  constructor(readonly url: string, readonly carrier: Carrier) {
    super()
    queueMicrotask(() => { this.readyState = 1; this.dispatchEvent(new Event('open')) })
  }
  send(raw: string) {
    const frame = JSON.parse(raw)
    if (frame.type === 'cancel') { this.tasks.get(frame.streamId)?.abort(); return }
    if (frame.type !== 'open') return
    const abort = new AbortController()
    this.tasks.set(frame.streamId, abort)
    void (async () => {
      try {
        for await (const value of this.carrier.rpc.open('/api', frame.endpoint, frame.payload, abort.signal)) {
          if (this.readyState === 1 && !abort.signal.aborted) this.dispatchEvent(new MessageEvent('message',
            { data: JSON.stringify({ type: 'item', streamId: frame.streamId, value }) }))
        }
      } catch { /* The socket close or abort owns this fixture's termination. */ }
      finally { this.tasks.delete(frame.streamId) }
    })()
  }
  close() {
    if (this.readyState === 3) return
    this.closes++; this.readyState = 3
    for (const task of this.tasks.values()) task.abort()
    this.dispatchEvent(new Event('close'))
  }
}

afterEach(() => vi.unstubAllGlobals())

async function setup(extra?: string, origin = 'https://platform.example', omit?: string) {
  const root = new Context()
  await root.plugin(TypertRegistry)
  const history = new Carrier('root')
  const initial = await mount(root, history, omit)
  root.provide('fileUpload', {} as never)
  root.provide('slots', { bindStoreScope() {} } as never)
  built.controller.apply(root)
  await root.sessions.refresh()
  const ui = new built.ui.UiSession(root, root.sessions)
  const carriers = new Map([[A, new Carrier(A)], [B, new Carrier(B)]])
  if (extra) carriers.set(extra as typeof A, new Carrier(extra))
  const sockets: Socket[] = []
  const requests: { url: string; init: RequestInit; method: string }[] = []
  vi.stubGlobal('location', { origin, hostname: new URL(origin).hostname })
  vi.stubGlobal('WebSocket', class {
    constructor(url: string) {
      const sid = decodeURIComponent(new URL(url).pathname.split('/')[3]!)
      const socket = new Socket(url, carriers.get(sid as typeof A)!)
      sockets.push(socket); return socket
    }
  })
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    const message = JSON.parse(init.body as string)
    requests.push({ url, init, method: message.method })
    const sid = decodeURIComponent(url.split('/')[3]!)
    const carrier = carriers.get(sid as typeof A) ?? history
    const result = message.method === 'session/prompt'
      ? {ok:false,error:{code:'aiops/submit-uncertain',message:'uncertain',details:{}}}
      : await carrier.rpc.call('/api', message.method)
    return Response.json({ type: 'server-response', rpcId: message.rpcId, result })
  })
  const target: any = { mode: 'queue', pendingQueue: [], load(r: unknown) { target.pendingQueue.push(r) } }
  const modules = createClientModuleSystem(target, { id: '@fixture/bootstrap', exports: {} }, {
    boot: { rev: 'm2d', entries: [{ id, url: 'scoped.js', rev: 'm2d', ...manifest.dsh.client }],
      batches: [{ phase: 'application', url: 'scoped.js', rev: 'm2d', entries: [id] }] },
    staticModules: {
      '@deepseek-ai/dsh-client-connection/client': Connection,
      '@deepseek-ai/dsh-api-gateway/client': Gateway,
      '@deepseek-ai/dsh-typert-registry/client': Registry,
    },
    loadBundle: async () => {
      vi.stubGlobal('window', { __ModuleLoader__: target })
      runInThisContext(source, { filename: 'scoped_connection_client/client.js' })
    },
  })
  await root.plugin(Loader)
  root.loader.internal = modules as never
  const leases: { dispose: ReturnType<typeof vi.fn> }[] = []
  const setFactory = root.sessions.setConnectionFactory.bind(root.sessions)
  const setter = vi.spyOn(root.sessions, 'setConnectionFactory').mockImplementation(factory => {
    setFactory(async options => {
      const lease = await factory(options)
      vi.spyOn(lease, 'dispose'); leases.push(lease as never)
      return lease
    })
  })
  await root.loader.create({ name: id })
  await root.loader.await()
  const entry = [...root.loader.entries()].find(e => e.options.name === id)!
  await entry.fiber!.await()
  return { root, history, initial, ui, carriers, sockets, requests, setter, modules, entry, leases }
}

describe('Gateway scoped Connection plugin', () => {
  it('keeps the SDK identity and original unary, rejects foreign or unavailable attachments without a POST', async () => {
    const bench = await setup()
    try {
      const ref = bench.root.sessions.retain(A, {source:'controllerOperation'})
      await ref.ready
      const session = ref.binding.session, content = [{type:'text' as const,text:'read the TXT'}]
      const {requestId} = session.beginSubmission({mode:'queue',text:content[0].text,attachments:[]})
      const take = vi.fn((sid, request) => {
        if (sid !== A || request.requestId !== requestId || take.mock.calls.length !== 1) throw Error('selection unavailable')
        return ['attachment-A']
      })
      const close = bench.root.get('aiopsScopedPrompt').bind(take)
      const first = await session.prompt(content, 'queue', undefined, requestId)
      expect(first).toMatchObject({ok:false,error:{code:'aiops/submit-uncertain'}})
      expect(session.getSnapshot().promptError?.error.code).toBe('aiops/submit-uncertain')
      const request = {sessionId:A,requestId,mode:'queue' as const,content}
      const invalid = await ref.binding.ctx.remote.session.prompt({...request,sessionId:B})
      expect(invalid).toMatchObject({ok:false,error:{code:'aiops/attachment-not-ready'}})
      expect(take).toHaveBeenCalledTimes(1)
      expect(await ref.binding.ctx.remote.session.prompt(request)).toMatchObject({ok:false})
      close()
      expect(await ref.binding.ctx.remote.session.prompt(request)).toMatchObject({ok:false})
      const wire = bench.requests.filter(row => row.method === 'session/prompt')
      expect(wire).toHaveLength(1)
      expect(wire[0]).toMatchObject({url:'/dsh/api/session/prompt',init:{method:'POST',credentials:'same-origin',cache:'no-store'}})
      expect(JSON.parse(wire[0]!.init.body as string)).toMatchObject({type:'client-request',rpcId:expect.any(String),
        payload:{args:{request:{...request,attachment_ids:['attachment-A']}}}})
      ref.release()
    } finally {await bench.root.fiber.dispose()}
  })
  it('assembles through Loader, shares A×2/B×1 and reconnects A independently at the same URL', async () => {
    const b = await setup()
    try {
      expect(b.setter).toHaveBeenCalledOnce()
      expect(b.modules.loadCache.get(id)!.edges).toEqual(new Set(manifest.dsh.client.external))
      const a1 = b.root.sessions.retain(A, { source: 'controllerOperation' })
      const a2 = b.root.sessions.retain(A, { source: 'gateway' })
      const br = b.root.sessions.retain(B, { source: 'controllerOperation' })
      const view = b.ui.bindingSource(a1)
      await Promise.all([a1.ready, a2.ready, br.ready])
      expect(a1.binding).toBe(a2.binding)
      expect(a1.binding.ctx.get('sessions')).toBe(b.root.sessions)
      const ac = a1.binding.ctx.get('connection') as Connection.ConnectionHandle
      const bc = br.binding.ctx.get('connection') as Connection.ConnectionHandle
      expect(ac).not.toBe(bc); expect(ac).not.toBe(b.initial.connection)
      await vi.waitFor(() => expect(b.sockets.length).toBe(2))
      await vi.waitFor(() => expect(view.getSnapshot().key).toBe(A))
      const aSocket = b.sockets.find(s => s.url.includes('/'+A+'/'))!
      const bSocket = b.sockets.find(s => s.url.includes('/'+B+'/'))!
      expect(aSocket.url).toBe('wss://platform.example/dsh/session/'+A+'/api/remote.mux')
      await a1.binding.ctx.remote.session.page({ address: { sessionId: A }, limit: 10 })
      await a1.binding.ctx.remote.session.projections({ sessionId: A })
      expect(b.requests.map(r => r.url)).toContain('/dsh/session/'+A+'/api/session/page')
      expect(b.requests.map(r => r.url)).toContain('/dsh/session/'+A+'/api/session/projections')
      expect(b.requests.every(r => r.init.credentials === 'same-origin' && r.init.cache === 'no-store')).toBe(true)
      b.carriers.get(A)!.emit('api-session/status', A, true)
      await vi.waitFor(() => expect(a1.binding.session.getSnapshot().running).toBe(true))
      b.history.emit('api-session/status', A, false)
      b.root.sessions.handleSessionRemoved(A)
      await b.root.sessions.refresh()
      expect(a1.binding.session.getSnapshot().running).toBe(true)
      const bg = bc.generation.getSnapshot()
      const bFollow = b.carriers.get(B)!.opened.get('session/follow')
      b.carriers.get(A)!.generation = 2
      aSocket.close()
      await vi.waitFor(() => expect(b.sockets.filter(s => s.url === aSocket.url).length).toBe(2), { timeout: 5000 })
      await vi.waitFor(() => expect(JSON.stringify(a1.binding.eventSource.getSnapshot().entries)).toContain('prefix-suffix'))
      expect(bc.generation.getSnapshot()).toBe(bg)
      expect(b.carriers.get(B)!.opened.get('session/follow')).toBe(bFollow)
      expect(bSocket.closes).toBe(0)
      expect(b.leases).toHaveLength(2)
      expect(b.leases.every(lease => lease.dispose.mock.calls.length === 0)).toBe(true)
      expect(a1.binding.ctx.get('connection')).toBe(ac)
      a1.release()
      expect(b.sockets.filter(s => s.url === aSocket.url).at(-1)!.closes).toBe(0)
      a2.release()
      await vi.waitFor(() => expect(b.sockets.filter(s => s.url === aSocket.url).at(-1)!.closes).toBe(1))
      await vi.waitFor(() => expect(b.leases.filter(lease => lease.dispose.mock.calls.length === 1)).toHaveLength(1))
      await b.root.fiber.dispose()
      expect(b.leases.every(lease => lease.dispose.mock.calls.length === 1)).toBe(true)
      expect(bSocket.closes).toBe(1)
      expect(b.sockets.every(s => s.closes === 1)).toBe(true)
      expect(b.requests.some(r => /prompt|cancel|execute/.test(r.method))).toBe(false)
      expect(b.history.opened.get('session/follow') ?? 0).toBe(0)
      expect(b.carriers.get(A)!.opened.get('$events')).toBe(2)
      expect(b.carriers.get(A)!.opened.get('session/follow')).toBe(2)
      expect(b.carriers.get(B)!.calls).not.toContain('session/list')
      expect(b.carriers.get(A)!.calls).not.toContain('session/list')
    } finally { await b.root.fiber.dispose() }
  })
  it('encodes SID as one URL segment, preserves same-origin cookies and never accepts an upstream', async () => {
    const sid = 'a b/?#%é'
    const b = await setup(sid, 'http://platform.example:8080')
    try {
      b.root.sessions.handleSessionAdded({ sessionId: sid as typeof A, updatedAt: 1, running: false, blank: false, agentAvailable: true })
      const ref = b.root.sessions.retain(sid as typeof A, { source: 'controllerOperation' })
      await ref.ready
      const base = '/dsh/session/'+encodeURIComponent(sid)+'/'
      expect(b.sockets[0]!.url).toBe('ws://platform.example:8080'+base+'api/remote.mux')
      await ref.binding.ctx.remote.session.page({ address: { sessionId: sid }, limit: 10 })
      await ref.binding.ctx.remote.session.projections({ sessionId: sid })
      expect(b.requests.map(r => r.url)).toEqual([base+'api/session/page', base+'api/session/projections'])
      expect(b.requests.every(r => r.init.credentials === 'same-origin')).toBe(true)
      expect(b.sockets[0]!.url).not.toMatch(/epoch=|generation=|upstream=|pid=|port=/)
      ref.release()
      await vi.waitFor(() => expect(b.leases[0]!.dispose).toHaveBeenCalledOnce())
    } finally { await b.root.fiber.dispose() }
  })

  it('rejects path-normalizing scopes without allocation while B remains live', async () => {
    const b = await setup()
    try {
      const good = b.root.sessions.retain(B, { source: 'controllerOperation' })
      await good.ready
      for (const sid of ['.', '..', String.fromCharCode(0xd800)]) {
        b.root.sessions.handleSessionAdded({ sessionId: sid as typeof A, updatedAt: 1, running: false, blank: false, agentAvailable: true })
        const bad = b.root.sessions.retain(sid as typeof A, { source: 'controllerOperation' })
        await expect(bad.ready).rejects.toThrow()
        expect(b.root.sessions.binding(sid as typeof A)).toBeUndefined()
      }
      expect(b.sockets).toHaveLength(1)
      expect(good.binding.sessionId).toBe(B)
      expect(b.leases[0]!.dispose).not.toHaveBeenCalled()
    } finally { await b.root.fiber.dispose() }
    expect(b.leases[0]!.dispose).toHaveBeenCalledOnce()
  })


  it('rejects incomplete descriptor assembly and closes its allocated socket without publishing', async () => {
    const b = await setup(undefined, 'https://platform.example', 'follow')
    try {
      const ref = b.root.sessions.retain(A, { source: 'controllerOperation' })
      await expect(ref.ready).rejects.toThrow('Missing Session descriptor: follow')
      expect(b.root.sessions.binding(A)).toBeUndefined()
      await vi.waitFor(() => expect(b.sockets).toHaveLength(1))
      await vi.waitFor(() => expect(b.sockets[0]!.closes).toBe(1))
      expect(b.leases).toHaveLength(0)
      expect(b.requests).toHaveLength(0)
    } finally { await b.root.fiber.dispose() }
  })

})
