/** Original public objects over decoded in-memory RPC; no browser/Host/model. */
import { Context } from '@deepseek-ai/cordis'
import { describe, expect, it, vi } from 'vitest'
import { z } from 'zod'
import TypertRegistry from '@deepseek-ai/dsh-typert-registry'
import { installConnection, type ConnectionHandle } from '@deepseek-ai/dsh-client-connection/client'
import { apply as gatewayApply, inject as gatewayInject, RemoteStreamCarrierError } from '@deepseek-ai/dsh-api-gateway/client'
import type { SessionConnectionLease } from '@deepseek-ai/dsh-api-session-controller/client'
import { SESSION_FORMAT_VERSION, type SessionId } from '@deepseek-ai/dsh-session/types'

const built = process.env.M2A_COMPILED_SOURCE
  ? await (await import('./built-clients.ts')).builtClients(process.env.M2A_COMPILED_SOURCE) : undefined
const { apply: controllerApply } = built?.controller ?? await import('@deepseek-ai/dsh-api-session-controller/client')
const { UiSession } = built?.ui ?? await import('@deepseek-ai/dsh-client-ui-session/client')

const A = 'factory-A' as SessionId
const B = 'factory-B' as SessionId
const codec = { mode: 'strict' as const, typeSymbol: '@fixture#Json', create: () => z.unknown() }
function mailbox(signal: AbortSignal) {
  const queue: unknown[] = []
  let wake = () => {}
  const abort = () => wake()
  signal.addEventListener('abort', abort, { once: true })
  return {
    push(value: unknown) { queue.push(value); wake() },
    async *read() {
      try {
        while (!signal.aborted) {
          if (queue.length) { yield queue.shift(); continue }
          await new Promise<void>(resolve => { wake = resolve; if (signal.aborted || queue.length) resolve() })
        }
      } finally { signal.removeEventListener('abort', abort) }
    },
  }
}
class Carrier {
  readonly feeds = new Map<string, Set<ReturnType<typeof mailbox>>>()
  readonly opened = new Map<string, number>()
  readonly closed = new Map<string, number>()
  readonly calls: string[] = []
  generation = 1
  constructor(readonly id: string) {}
  push(endpoint: string, value: unknown) { for (const feed of this.feeds.get(endpoint) ?? []) feed.push(value) }
  emit(event: string, ...args: unknown[]) { this.push('$events', { type: 'emit', event, args }) }
  readonly rpc = {
    call: async (_path: string, endpoint: string) => {
      this.calls.push(endpoint)
      return { ok: true, value: endpoint === 'session/list' ? { items: [A, B].map(sessionId => ({
        sessionId, updatedAt: 1, running: false, blank: false, agentAvailable: true,
      })) } : endpoint === 'session/projections' ? { kind: 'sequenced', asOfSeq: 1, values: {} }
        : { records: [], hasMore: false } }
    },
    open: (_path: string, endpoint: string, payload: any, signal: AbortSignal) => this.open(endpoint, payload, signal),
  }
  private async *open(endpoint: string, payload: any, signal: AbortSignal) {
    const feed = mailbox(signal)
    const feeds = this.feeds.get(endpoint) ?? new Set()
    feeds.add(feed); this.feeds.set(endpoint, feeds)
    this.opened.set(endpoint, (this.opened.get(endpoint) ?? 0) + 1)
    try {
      if (endpoint === '$events') {
        yield { type: 'ready', clientId: `fixture-${this.id}-${this.generation}`, host: { home: '' } }
      } else if (endpoint === 'session/control') {
        yield { type: 'baseline', value: { projections: {
          [A]: { asOfSeq: this.generation === 1 ? 100 : 1, values: { title: `${this.id}-g${this.generation}` } },
          [B]: { asOfSeq: 900, values: { title: 'foreign-control' } },
        } } }
      } else if (endpoint === 'session/follow') {
        const id = payload.args.request.address.sessionId
        yield { type: 'snapshot', header: { version: SESSION_FORMAT_VERSION, id, createdAt: 0, isSeeded: false },
          cursor: -1, records: [], hasMore: false, projections: { asOfSeq: -1, values: {} },
          assistantStream: { revision: 2, activeAttempt: { attemptId: `${id}:1`, startedAfterSeq: -1, turn: 1, step: 1, nextIndex: 1,
            stream: [{ type: 'chunk', time: 1, chunk: { type: 'text-delta', index: 0, text: this.generation === 1 ? 'prefix' : 'prefix-suffix' } }] } } }
      } else throw new Error(`unexpected stream ${endpoint}`)
      for await (const value of feed.read()) {
        if (value instanceof RemoteStreamCarrierError) throw value
        yield value
      }
      if (endpoint !== '$events') throw new RemoteStreamCarrierError('synthetic generation ended')
    } finally {
      feeds.delete(feed); this.closed.set(endpoint, (this.closed.get(endpoint) ?? 0) + 1)
      if (endpoint === '$events') {
        for (const [name, streams] of this.feeds) if (name !== '$events') {
          for (const stream of streams) stream.push(new RemoteStreamCarrierError('synthetic carrier disconnected'))
        }
      }
    }
  }
}
async function mount(ctx: Context, carrier: Carrier) {
  installConnection(ctx, { interactions: 'answer', transport: { rpc: carrier.rpc }, location: { hostname: 'platform.example' } })
  const gateway = ctx.plugin({ apply: gatewayApply, inject: gatewayInject })
  await gateway
  const remote = gateway.ctx.get('remote')!
  const ready = remote.$mount({ package: `@fixture/${carrier.id}`, descriptors: [
    ['list', 1, false], ['control', 0, true], ['follow', 1, true], ['page', 1, false], ['projections', 1, false],
  ].map(([method, count, stream]) => ({
    id: `@fixture/${carrier.id}#session/${method}`, service: 'session', namespace: 'session', method,
    invocation: { kind: 'direct' }, cancellation: { parameter: 'signal' },
    parameters: count ? [{ name: 'request', wire: 'request', source: 'json', codec }] : [],
    ...(stream ? { mode: 'stream' } : {}), result: codec,
  })) } as never).then(() => {})
  await ready
  let selected = remote
  await ctx.plugin({ inject: ['remote', 'remote.session'], apply: consumer => { selected = consumer.remote } })
  return { remote: selected, connection: ctx.get('connection') as ConnectionHandle, ready }
}
async function setup() {
  const root = new Context()
  await root.plugin(TypertRegistry)
  const history = new Carrier('root')
  const mounted = await mount(root, history)
  await mounted.ready
  root.provide('fileUpload', {} as never)
  root.provide('slots', { bindStoreScope() {} } as never)
  controllerApply(root)
  const sessions = root.sessions
  await sessions.refresh()
  return { root, history, sessions, ui: new UiSession(root, sessions), ...mounted }
}

describe('Session factory public Interface', () => {
  it('shares leases, isolates A/B generations and root state, and cleans once', async () => {
    const b = await setup()
    const children = new Map<SessionId, Awaited<ReturnType<typeof mount>> & { carrier: Carrier; dispose: ReturnType<typeof vi.fn> }>()
    try {
      b.sessions.setConnectionFactory(async ({ sessionId, ctx }) => {
        const carrier = new Carrier(sessionId)
        const local = ctx.isolate('typert')
        await local.plugin(TypertRegistry)
        local.get('typert').contexts.registerClient('agent', b.root.get('typert').contexts.getClient('agent')!)
        const child = { ...await mount(local, carrier), carrier, dispose: vi.fn() }
        children.set(sessionId, child)
        return child as unknown as SessionConnectionLease
      })
      const a1 = b.sessions.retain(A, { source: 'controllerOperation' })
      const a2 = b.sessions.retain(A, { source: 'gateway' })
      const br = b.sessions.retain(B, { source: 'controllerOperation' })
      expect(() => a1.binding).toThrow('not ready')
      expect(b.sessions.binding(A)).toBeUndefined()
      const pendingUi = b.ui.bindingSource(a1)
      expect(pendingUi.getSnapshot().key).toBeUndefined()
      expect(b.ui.bindingSource(a1)).toBe(pendingUi)
      await Promise.all([a1.ready, a2.ready, br.ready])
      const a = children.get(A)!; const c = children.get(B)!
      expect(children.size).toBe(2)
      expect(b.sessions.retainInfo(A).getSnapshot().referenceCount).toBe(2)
      expect(a1.binding).toBe(a2.binding)
      await vi.waitFor(() => expect(pendingUi.getSnapshot().key).toBe(A))
      expect(b.ui.bindingSource(a1).getSnapshot().ctx).toBe(a1.binding.ctx)
      expect(a1.binding.ctx.get('sessions')).toBe(b.sessions)
      expect(a1.binding.ctx.get('remote')).not.toBe(b.root.get('remote'))
      expect((await a1.binding.ctx.remote.session.projections({ sessionId: A })).ok).toBe(true)
      const bg = c.connection.generation.getSnapshot()
      const bFollow = c.carrier.opened.get('session/follow')
      a.carrier.emit('api-session/status', A, true)
      await vi.waitFor(() => expect(a1.binding.session.getSnapshot().running).toBe(true))
      b.history.emit('api-session/status', A, false)
      b.sessions.handleSessionError(A, 'root error')
      b.sessions.handleSessionRemoved(A)
      b.sessions.handleControlFrame({ type: 'projection', sessionId: A, key: 'title', value: 'root-title', seq: 9999 })
      b.connection.reconnect()
      await b.sessions.refresh()
      await vi.waitFor(() => expect(b.ui.sessionStatus.getSnapshot().get(A)).toMatchObject({ running: true, completionUnread: false }))
      expect(a1.binding.session.getSnapshot().lastAgentError).toBeNull()
      expect(JSON.stringify(a1.binding.eventSource.getSnapshot().entries)).toContain('prefix')
      a.carrier.push('session/follow', { type: 'assistant-stream', frame: { type: 'chunk', attemptId: `${A}:1`, revision: 3, index: 1, time: 2, chunk: { type: 'text-delta', index: 0, text: '-suffix' } } })
      await vi.waitFor(() => expect(JSON.stringify(a1.binding.eventSource.getSnapshot().entries)).toContain('-suffix'))
      a.carrier.generation = 2; a.connection.reconnect()
      await vi.waitFor(() => expect(a.carrier.opened.get('$events')).toBe(2))
      await vi.waitFor(() => expect(a.carrier.opened.get('session/follow')).toBe(2))
      expect(c.connection.generation.getSnapshot()).toBe(bg)
      expect(c.carrier.opened.get('session/follow')).toBe(bFollow)
      expect(JSON.stringify(a1.binding.eventSource.getSnapshot().entries)).toContain('prefix-suffix')
      a1.release(); expect(a.dispose).not.toHaveBeenCalled()
      a2.release(); await vi.waitFor(() => expect(a.dispose).toHaveBeenCalledOnce())
      expect(pendingUi.getSnapshot().key).toBeUndefined()
      expect(b.sessions.binding(A)).toBeUndefined()
      await b.root.fiber.dispose()
      expect(a.dispose).toHaveBeenCalledOnce(); expect(c.dispose).toHaveBeenCalledOnce()
      expect(a.carrier.calls.concat(c.carrier.calls).some(x => /prompt|cancel/.test(x))).toBe(false)
    } finally { await b.root.fiber.dispose() }
  })

  it('cancels one waiter only and keeps a shared pending lease', async () => {
    const b = await setup()
    const gate = Promise.withResolvers<void>()
    const ready = Promise.withResolvers<void>()
    const dispose = vi.fn()
    const factory = vi.fn(async () => {
      await gate.promise
      return { remote: b.remote, connection: b.connection, ready: ready.promise, dispose } as SessionConnectionLease
    })
    try {
      b.sessions.setConnectionFactory(factory)
      const signal = new AbortController()
      const first = b.sessions.retain(A, { source: 'controllerOperation', signal: signal.signal })
      const second = b.sessions.retain(A, { source: 'gateway' })
      const view = b.ui.bindingSource(first)
      signal.abort(new Error('one waiter cancelled'))
      await expect(first.ready).rejects.toThrow('one waiter cancelled')
      expect(b.sessions.retainInfo(A).getSnapshot().referenceCount).toBe(1)
      expect(dispose).not.toHaveBeenCalled()
      gate.resolve(); ready.resolve()
      await second.ready
      expect(factory).toHaveBeenCalledOnce()
      expect(view.getSnapshot().key).toBeUndefined()
      second.release()
      await vi.waitFor(() => expect(dispose).toHaveBeenCalledOnce())
    } finally { gate.resolve(); ready.resolve(); await b.root.fiber.dispose() }
  })

  it('disposes a late lease without publishing, and root cleanup awaits it', async () => {
    const b = await setup()
    const lease = Promise.withResolvers<SessionConnectionLease>()
    const entered = Promise.withResolvers<void>()
    const dispose = vi.fn()
    b.sessions.setConnectionFactory(() => { entered.resolve(); return lease.promise })
    const ref = b.sessions.retain(A, { source: 'controllerOperation' })
    const view = b.ui.bindingSource(ref)
    await entered.promise
    ref.release()
    await expect(ref.ready).rejects.toThrow('released')
    let finished = false
    const cleanup = b.root.fiber.dispose().then(() => { finished = true })
    await Promise.resolve(); expect(finished).toBe(false)
    lease.resolve({ remote: b.remote, connection: b.connection, ready: Promise.resolve(), dispose } as SessionConnectionLease)
    await cleanup
    expect(dispose).toHaveBeenCalledOnce()
    expect(b.sessions.binding(A)).toBeUndefined()
    expect(view.getSnapshot().key).toBeUndefined()
    expect(b.history.opened.get('session/follow') ?? 0).toBe(0)
  })

  it.each(['factory', 'ready'] as const)('preserves %s failure and exact cleanup', async failure => {
    const b = await setup()
    const dispose = vi.fn()
    try {
      b.sessions.setConnectionFactory(() => {
        if (failure === 'factory') throw new Error('factory failed')
        return { remote: b.remote, connection: b.connection, ready: Promise.reject(new Error('ready failed')), dispose } as SessionConnectionLease
      })
      const ref = b.sessions.retain(A, { source: 'controllerOperation' })
      await expect(ref.ready).rejects.toThrow(`${failure} failed`)
      expect(b.sessions.binding(A)).toBeUndefined()
      expect(b.sessions.retainInfo(A).getSnapshot().referenceCount).toBe(0)
    } finally { await b.root.fiber.dispose() }
    expect(dispose).toHaveBeenCalledTimes(failure === 'factory' ? 0 : 1)
  })

  it('resolves Agent scopes after assembly without waiting on history readiness', async () => {
    const b = await setup()
    const assembled = Promise.withResolvers<void>()
    const gate = Promise.withResolvers<void>()
    const dispose = vi.fn()
    try {
      b.sessions.setConnectionFactory(async () => {
        await assembled.promise
        return { remote: b.remote, connection: b.connection, ready: gate.promise, dispose } as SessionConnectionLease
      })
      const adapter = b.root.get('typert').contexts.getClient('agent')!
      const result = adapter.resolve(A)
      expect(b.sessions.binding(A)).toBeUndefined()
      assembled.resolve()
      const owned = await result
      expect(owned).toBeDefined()
      expect(b.sessions.binding(A)).toBeDefined()
      expect(b.history.opened.get('session/follow') ?? 0).toBe(0)
    } finally { assembled.resolve(); gate.resolve(); await b.root.fiber.dispose() }
    expect(dispose).toHaveBeenCalledOnce()
  })

  it('awaits each new Agent reference when a routed binding is already published', async () => {
    const b = await setup()
    try {
      b.sessions.setConnectionFactory(() => ({ remote: b.remote, connection: b.connection, ready: Promise.resolve(), dispose() {} } as SessionConnectionLease))
      const first = b.sessions.retain(A, { source: 'controllerOperation' })
      await first.ready
      const adapter = b.root.get('typert').contexts.getClient('agent')!
      const owned = await adapter.resolve(A)
      expect(owned).toBeDefined()
      expect(b.sessions.retainInfo(A).getSnapshot().referenceCount).toBe(2)
      ;(owned as Disposable)[Symbol.dispose]()
      expect(b.sessions.retainInfo(A).getSnapshot().referenceCount).toBe(1)
      first.release()
    } finally { await b.root.fiber.dispose() }
  })

  it('retires an Agent-only binding when lease readiness rejects after assembly', async () => {
    const b = await setup()
    const ready = Promise.withResolvers<void>()
    const dispose = vi.fn()
    try {
      b.sessions.setConnectionFactory(() => ({ remote: b.remote, connection: b.connection, ready: ready.promise, dispose } as SessionConnectionLease))
      const ref = b.sessions.retainAgentScope(A)
      await ref.ready
      const view = b.ui.bindingSource(ref)
      expect(view.getSnapshot().key).toBe(A)
      ready.reject(new Error('descriptor failed after assembly'))
      await vi.waitFor(() => expect(b.sessions.binding(A) === undefined).toBe(true))
      await vi.waitFor(() => expect(dispose).toHaveBeenCalledOnce())
      expect(b.sessions.retainInfo(A).getSnapshot().referenceCount).toBe(0)
      expect(() => ref.binding).toThrow('released')
      expect(view.getSnapshot().key).toBeUndefined()
      expect(b.history.opened.get('session/follow') ?? 0).toBe(0)
    } finally { await b.root.fiber.dispose() }
    expect(dispose).toHaveBeenCalledOnce()
  })

  it('preserves immediate default bindings and Agent acquisition without history', async () => {
    const b = await setup()
    try {
      const agent = b.sessions.retainAgentScope(A)
      expect(agent.binding).toBe(b.sessions.binding(A))
      await agent.ready
      expect(b.history.opened.get('session/follow') ?? 0).toBe(0)
      const ref = b.sessions.retain(A, { source: 'controllerOperation' })
      expect(ref.binding).toBe(agent.binding)
      await ref.ready
      expect(b.history.opened.get('session/follow')).toBe(1)
      ref.release(); agent.release()
    } finally { await b.root.fiber.dispose() }
  })
})
