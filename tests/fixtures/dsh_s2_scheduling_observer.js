// Observe public events only; never emit agent events or change decisions.
import {appendFileSync, writeFileSync} from 'node:fs'
import {join} from 'node:path'

export const name = 's2-scheduling-observer'
export const inject = ['agentLoop', 'compaction', 'loader', 'llm']
export function apply(ctx, config) {
  const record = value => appendFileSync(join(config.directory, 'scheduling.jsonl'), JSON.stringify(value) + '\n')
  ctx.on('llm/stream', async function* (options, next) {
    const info = await ctx.llm.resolveModelInfo(options.provider, options.model)
    appendFileSync(join(config.directory, 'model-info.jsonl'), JSON.stringify({
      provider: options.provider, model: options.model, maxTokens: options.maxTokens, context: info.context,
    }) + '\n')
    yield* next()
  })
  writeFileSync(join(config.directory, 'loaded.json'), JSON.stringify({
    maxParallelToolCalls: ctx.agentLoop.config.maxParallelToolCalls.get(),
    compaction: {name: ctx.compaction.constructor.name, config: ctx.compaction.config},
    entries: [...ctx.loader.entries()].map(entry => ({id: entry.options.id, name: entry.options.name})),
  }))
  const observe = (label, options) => ctx.on('agent/pre-step', async ({agent, turn, step}, next) => {
    record({kind: 'pre-step', label, agent: agent.id, turn, step, phase: 'enter'})
    const decision = await next()
    record({kind: 'pre-step', label, agent: agent.id, turn, step, phase: 'leave', decision: decision.kind})
    return decision
  }, options)
  observe('outer', {prepend: true})
  observe('tail')
  ctx.on('tools/pre-execute', async (exec, next) => {
    record({kind: 'tool-start', callId: exec.callId, name: exec.name})
    return next()
  }, {prepend: true})
  ctx.on('session/event', (_session, event) => {
    if (event.type.startsWith('compaction/') || ['step/start', 'step/end', 'turn/end', 'tool/call', 'tool/result'].includes(event.type))
      record({kind: 'session-event', type: event.type, seq: event.seq,
        turn: event.data.turn, step: event.data.step, reason: event.data.reason})
  })
}
