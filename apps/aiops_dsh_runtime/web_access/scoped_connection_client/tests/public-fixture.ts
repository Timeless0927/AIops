/** Original public objects over decoded in-memory RPC; no browser/Host/model. */
import { Context } from '@deepseek-ai/cordis'
import { z } from 'zod'
import TypertRegistry from '@deepseek-ai/dsh-typert-registry'
import { installConnection, type ConnectionHandle } from '@deepseek-ai/dsh-client-connection/client'
import { apply as gatewayApply, inject as gatewayInject, RemoteStreamCarrierError } from '@deepseek-ai/dsh-api-gateway/client'
import { SESSION_FORMAT_VERSION, type SessionId } from '@deepseek-ai/dsh-session/types'

export const A = 'factory-A' as SessionId
export const B = 'factory-B' as SessionId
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
export class Carrier {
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
export async function mount(ctx: Context, carrier: Carrier, omit?: string) {
  installConnection(ctx, { interactions: 'answer', transport: { rpc: carrier.rpc }, location: { hostname: 'platform.example' } })
  const gateway = ctx.plugin({ apply: gatewayApply, inject: gatewayInject })
  await gateway
  const remote = gateway.ctx.get('remote')!
  const ready = remote.$mount({ package: `@fixture/${carrier.id}`, descriptors: [
    ['list', 1, false], ['control', 0, true], ['follow', 1, true], ['page', 1, false], ['projections', 1, false], ['prompt', 1, false],
  ].filter(([method]) => method !== omit).map(([method, count, stream]) => ({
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
