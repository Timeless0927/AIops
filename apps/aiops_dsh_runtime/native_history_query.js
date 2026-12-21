// Trusted Host code. Notifications are data, never authorization.
import { promises as fs } from 'node:fs'
import path from 'node:path'

export const name = 'aiops-runtime-native-history-query'
export const inject = ['sessionQuery', 'sessionPersistence']
const notification = 'aiops.dsh.native-history.result'

function failure(code) { return Object.assign(new Error(code), { code }) }
function bounded(value, maximum) {
  const text = String(value ?? '')
  if ([...text].length > maximum) throw failure('projection_too_large')
  return text
}
function textOf(blocks) {
  return (Array.isArray(blocks) ? blocks : []).filter(b => b.type === 'text').map(b => b.text ?? '').join('')
}
function safeText(value, maximum, roots) {
  const text = String(value ?? '')
  if (roots.some(root => text.includes(root)) || /data:image\/[^\s,;]+;base64,/i.test(text)
      || /[A-Za-z0-9+/]{80,}={0,2}/.test(text)
      || /image omitted (because this model accepts text only|to fit request image limits)/i.test(text)) {
    return 'Content omitted: internal attachment path or image encoding.'
  }
  return bounded(text, maximum)
}
function operation(event) {
  if (event.type !== 'user/message' || event.data?.source?.kind !== 'user') return null
  try {
    const input = JSON.parse(textOf(event.data.content))
    return input.aiops_input_v1 === true && typeof input.operation_id === 'string'
      ? bounded(input.operation_id, 200) : null
  } catch { return null }
}
// Fold only the official durable inbox journal. No guessed enqueue state or
// persisted mirror: claims remove without outcome; cancellation says canceled.
function spliceInbox(inbox, event) {
  const data = event.data ?? {}
  const list = inbox[data.target]
  const removedCount = data.removedCount ?? 0
  if (!list || !Array.isArray(data.inserted) || !Number.isSafeInteger(data.start)
      || data.start < 0 || data.start > list.length || !Number.isSafeInteger(removedCount)
      || removedCount < 0 || data.start + removedCount > list.length) throw failure('history_unavailable')
  const inserted = data.inserted.map(message => ({message, seq: event.seq}))
  const next = [...list.slice(0, data.start), ...inserted, ...list.slice(data.start + removedCount)]
  const ids = new Set()
  for (const entry of [...next, ...inbox[data.target === 'next-turn' ? 'next-step' : 'next-turn']]) {
    if (!entry.message || typeof entry.message.id !== 'string' || ids.has(entry.message.id)) throw failure('history_unavailable')
    ids.add(entry.message.id)
  }
  const removed = list.splice(data.start, removedCount, ...inserted)
  return data.outcome === 'canceled' ? [] : removed
}
function display(event, roots, images) {
  const data = event.data ?? {}
  const message = data.message ?? data
  const common = { seq: event.seq, time: new Date(event.time).toISOString() }
  const type = event.type
  if (type === 'user/message' && message.source?.kind === 'user') {
    try {
      const input = JSON.parse(textOf(message.content))
      if (input.aiops_input_v1 === true && input.purpose === 'chat'
          && typeof input.content === 'string' && input.content.length > 0
          && typeof input.operation_id === 'string' && input.operation_id.length > 0) {
        return {...common, type: 'input', display: {summary: 'User message',
          text: safeText(input.content, 4000, roots), input_id: bounded(input.operation_id, 200)}}
      }
    } catch { /* untrusted or malformed content is never echoed */ }
    // The composed prompt includes trusted facts; never echo its raw envelope.
    return { ...common, type: 'input', display: { summary: 'User input accepted' } }
  }
  if (type === 'assistant/message') {
    const text = textOf(message.content)
    if (!text) return null
    return { ...common, type: 'answer', display: { summary: 'Analysis answer', text: safeText(text, 8000, roots) } }
  }
  if (type === 'tool/call') return { ...common, type: 'tool_call', display: {
    summary: 'Native tool call', tool_name: safeText(data.name || 'unknown', 200, roots),
  } }
  if (type === 'tool/result') return { ...common, type: 'tool_result', display: {
    summary: message.isError ? 'Native tool failed' : 'Native tool completed',
  } }
  if (['turn/start', 'turn/end', 'step/start', 'step/end'].includes(type)) return {
    ...common, type: 'status', display: { summary: bounded(type === 'turn/end'
      ? images ? 'Native turn ended' : `turn/end: ${data.reason?.kind ?? 'unknown'}` : type, 512) },
  }
  if (type === 'image/offload') return {...common, type: 'status', display: {summary: 'Image context omitted; image delivery incomplete'}}
  return null
}
function factRefs(events) {
  // Structured input or a trusted platform tool result, never assistant text.
  const refs = new Set()
  const calls = new Map()
  const callIds = new Map()
  for (const event of events) if (event.type === 'tool/call') {
    calls.set(event.seq, event)
    const id = event.data?.callId
    callIds.set(id, [...(callIds.get(id) ?? []), event])
  }
  for (const event of events) {
    if (event.type === 'tool/result') {
      const message = event.data?.message
      const first = message?.content?.[0]
      const sources = event.sourceEventSeqs
      const candidates = callIds.get(message?.source?.callId) ?? []
      // Native provenance wins. Older events without it must be unambiguous
      // across the entire turn, including calls appended after this result.
      const call = Object.hasOwn(event, 'sourceEventSeqs')
        ? Array.isArray(sources) && sources.length === 1 ? calls.get(sources[0]) : null
        : candidates.length === 1 ? candidates[0] : null
      if (!call || typeof call.data?.name !== 'string' || call.seq >= event.seq
          || call.data.callId !== message?.source?.callId
          || message?.isError !== false || first?.type !== 'text' || typeof first.text !== 'string'
          || Buffer.byteLength(first.text, 'utf8') > 64 * 1024) continue
      try {
        const result = JSON.parse(first.text)
        if (result.aiops_tool_result_v1 === true && typeof result.fact_id === 'string'
            && result.fact_id.length > 0 && result.fact_id.length <= 200
            && result.fact?.fact_id === result.fact_id
            && typeof result.fact.tool_revision === 'string'
            && /^[a-z][a-z0-9_]{0,63}@[1-9][0-9]*$/.exec(result.fact.tool_revision)?.[0] === result.fact.tool_revision
            && result.fact.tool_revision.split('@')[0] === call.data.name) refs.add(result.fact_id)
      } catch { /* malformed and error packages cannot establish receipt */ }
    }
    if (event.type !== 'user/message' || event.data?.source?.kind !== 'user') continue
    try {
      const input = JSON.parse(textOf(event.data.content))
      if (input.aiops_input_v1 !== true || !Array.isArray(input.facts)) continue
      for (const fact of input.facts) if (typeof fact.fact_id === 'string') refs.add(bounded(fact.fact_id, 200))
    } catch { /* ordinary native user messages carry no fact references */ }
  }
  return [...refs].slice(-100)
}

function turnFacts(events, seq) {
  const start = events.findLast(e => e.seq <= seq && e.type === 'turn/start')
  if (!start) return []
  const next = events.find(e => e.seq > start.seq && e.type === 'turn/start')
  return factRefs(events.filter(e => e.seq >= start.seq && (!next || e.seq < next.seq)))
}

function imageTurn(events, seq, contexts, nativeId) {
  const start = events.findLast(e => e.seq <= seq && e.type === 'turn/start')
  if (!start) return null
  const end = events.find(e => e.seq > start.seq && e.type === 'turn/end')
  if (!end || events.some(e => e.seq > start.seq && e.seq < end.seq && e.type === 'turn/start')) return null
  const messages = events.filter(e => e.seq > start.seq && e.seq < end.seq && e.type === 'user/message')
  const inputs = messages.filter(e => e.data?.source?.kind === 'user')
  const contextMessages = messages.filter(e => e.data?.source?.kind !== 'user')
  // The official runtime snapshot is context, not a second business input.
  // Unknown sources and ambiguous context must still fail closed.
  if (inputs.length !== 1 || contextMessages.length > 1 || contextMessages.some(e => {
    const source = e.data?.source
    const sections = source?.sections
    return source?.kind !== 'runtime-context' || source.form !== 'snapshot'
      || !Array.isArray(sections) || sections.length !== 2
      || new Set(sections.map(s => s.name)).size !== 2
      || sections.some(s => !['working-directory:current', 'sandbox:policy'].includes(s.name))
  })) return null
  const input = inputs[0]
  let envelope = {}
  try { envelope = JSON.parse(textOf(input?.data?.content)) } catch { /* untrusted native input */ }
  const context = contexts.get(end?.seq ?? seq) ?? {}
  const kind = end?.data?.reason?.kind
  return {native_id: nativeId, input_operation_id: input ? operation(input) : null,
    model_revision: envelope.aiops_input_v1 === true ? envelope.model_revision ?? null : null,
    input_runtime_epoch: envelope.aiops_input_v1 === true ? envelope.runtime_epoch ?? null : null,
    input_profile_digest: envelope.aiops_input_v1 === true ? envelope.profile_digest ?? null : null,
    capacity_class: envelope.aiops_input_v1 === true ? envelope.capacity_class ?? null : null,
    input_seq: input?.seq ?? -1, turn_start_seq: start.seq, turn_end_seq: end?.seq ?? -1,
    execution: !end ? 'running' : kind === 'completed' ? 'completed' : kind === 'interrupted' ? 'interrupted' : 'failed',
    ...context}
}

// Only this purpose may cross the internal IPC with exact text. The Python
// bridge validates the actual envelope and canonical digest before returning it.
async function changePlanEvidence(ctx, nativeId, snapshot) {
  const events = snapshot.events
  const result = {native_id: nativeId, last_seq: -1, execution: 'unknown',
    input_seq: -1, turn_start_seq: -1, turn_end_seq: -1,
    tool_activity: 'unknown', error_code: 'invalid_planning_history'}
  if (!Array.isArray(events) || snapshot.session?.isSeeded !== false
      || snapshot.session?.parentSession != null || snapshot.inheritedEventCount !== 0) return result
  if (events.length === 0) return {...result, execution: 'not_started', error_code: null}
  let previous = -1
  for (const event of events) {
    if (!Number.isSafeInteger(event.seq) || event.seq !== previous + 1
        || (event.sessionId !== undefined && event.sessionId !== nativeId)) return result
    previous = event.seq
  }
  result.last_seq = previous
  const starts = events.filter(e => e.type === 'turn/start')
  const ends = events.filter(e => e.type === 'turn/end')
  const inputs = events.filter(e => e.type === 'user/message' && e.data?.source?.kind === 'user')
  const contexts = events.filter(e => e.type === 'user/message' && e.data?.source?.kind !== 'user')
  if (contexts.length > 1 || contexts.some(e => {
    const source = e.data?.source
    const sections = source?.sections
    return source?.kind !== 'runtime-context' || source.form !== 'snapshot'
      || !Array.isArray(sections) || sections.length !== 2
      || new Set(sections.map(s => s.name)).size !== 2
      || sections.some(s => !['working-directory:current', 'sandbox:policy'].includes(s.name))
  })) return result
  if (starts.length !== 1 || ends.length > 1 || inputs.length !== 1) return result
  const [start] = starts
  const [end] = ends
  const [input] = inputs
  if (input.data?.source?.kind !== 'user' || start.seq >= input.seq
      || end && (input.seq >= end.seq || end.seq !== previous)) return result
  const content = input.data?.content
  if (!Array.isArray(content) || content.length === 0
      || content.some(b => b.type !== 'text' || typeof b.text !== 'string')) return result
  const rawInput = content.map(b => b.text).join('')
  if (Buffer.byteLength(rawInput, 'utf8') > 160 * 1024) return result
  let envelope
  try { envelope = JSON.parse(rawInput) } catch { return result }
  if (envelope?.aiops_input_v1 !== true || envelope.purpose !== 'change_plan') {
    return {...result, error_code: 'invalid_planning_input'}
  }
  const inTurn = events.filter(e => start.seq <= e.seq && (!end || e.seq <= end.seq))
  // The fresh SDK can prepare its next-turn inbox before turn/start. This
  // bookkeeping event is not a business input; inherited context is refused.
  const prefix = events.filter(e => e.seq < start.seq)
  if (prefix.length > 1 || prefix.some(e => e.type !== 'agent/inbox/spliced'
      || e.data?.target !== 'next-turn')) return result
  const turn = start.data?.turn
  if (!Number.isSafeInteger(turn) || turn < 1 || end && end.data?.turn !== turn
      || inTurn.some(e => e.data?.turn !== undefined && e.data.turn !== turn)) return result
  // sessionQuery owns same-session references; a returned foreign or missing
  // target cannot establish this dedicated turn's provenance.
  try {
    for (const event of events) {
      const trace = await ctx.sessionQuery.traceEvent({sessionId: nativeId, seq: event.seq})
      if (trace.target?.sessionId !== nativeId || trace.target?.seq !== event.seq
          || trace.target?.type !== event.type
          || ['user/message', 'assistant/message'].includes(event.type)
            && (trace.replacedBy != null || trace.replacementChain?.length)) return result
    }
  } catch { return result }
  const tools = inTurn.some(e => e.type === 'tool/call' || e.type === 'tool/result')
  const reason = end?.data?.reason?.kind
  const execution = !end ? 'running' : reason === 'error' ? 'failed'
    : ['completed', 'failed', 'interrupted'].includes(reason) ? reason : 'unknown'
  Object.assign(result, {input_seq: input.seq, turn_start_seq: start.seq, turn_end_seq: end?.seq ?? -1,
    execution, input_envelope: rawInput, tool_activity: tools ? 'present' : end && execution !== 'unknown' ? 'none' : 'unknown',
    error_code: tools ? 'planning_tool_activity' : execution === 'unknown' ? 'invalid_planning_history'
      : reason === 'error' ? 'native_failed' : null})
  if (!end || execution !== 'completed' || tools) return result
  const answers = inTurn.filter(e => e.type === 'assistant/message')
  if (answers.length !== 1 || answers[0].seq <= input.seq || answers[0].seq >= end.seq) {
    return {...result, error_code: 'invalid_planning_result'}
  }
  const blocks = answers[0].data?.message?.content
  // Reasoning is never included in the exact output. Any other final content
  // (image/tool/unknown block) is rejected instead of silently dropping it.
  if (!Array.isArray(blocks) || !blocks.some(b => b.type === 'text')
      || blocks.some(b => !['text', 'reasoning'].includes(b.type)
        || b.type === 'text' && typeof b.text !== 'string')) {
    return {...result, error_code: 'invalid_planning_result'}
  }
  const text = blocks.filter(b => b.type === 'text').map(b => b.text).join('')
  if (!text || !text.isWellFormed()) return {...result, error_code: 'invalid_planning_result'}
  if (Buffer.byteLength(text, 'utf8') > 256 * 1024) {
    return {...result, error_code: 'planning_result_too_large'}
  }
  return {...result, output_text: text}
}

export function apply(ctx, config) {
  if (!path.isAbsolute(config.requestDir)) throw failure('invalid_request')
  const requestDir = config.requestDir
  const processed = new Set()
  let running = false
  let disposed = false
  const emit = params => process.stdout.write(`${JSON.stringify({jsonrpc: '2.0', method: notification, params})}\n`)

  async function preflight(sessionId, input) {
    if (!config.sessionsRoot) return
    const root = path.resolve(config.sessionsRoot)
    if (await fs.realpath(root) !== root) throw failure('history_unavailable')
    // Official metadata-only seam supplies the exact file; do not parse JSONL.
    const metadata = await ctx.sessionPersistence.stat(sessionId)
    if (metadata?.location) {
      const file = metadata.location.path
      if (metadata.location.kind !== 'jsonl' || typeof file !== 'string'
          || !file.startsWith(root + path.sep) || await fs.realpath(file) !== path.resolve(file)) {
        throw failure('history_unavailable')
      }
      const stat = await fs.lstat(file)
      if (!stat.isFile() || stat.isSymbolicLink()) throw failure('history_unavailable')
      if (stat.size > config.maxSessionBytes) throw failure('history_capacity_exceeded')
    } else if (metadata?.sizeBytes > config.maxSessionBytes) {
      throw failure('history_capacity_exceeded')
    }
    if (input) {
      const disk = await fs.statfs(root)
      if (disk.bavail * disk.bsize < config.minFreeBytes) throw failure('storage_capacity_exceeded')
    }
  }

  async function query(request) {
    const {sessionId, kind, afterSeq, limit, eventSeq} = request
    // Parent-only IPC; read the existing listener, never allocate or resume.
    if (kind === 'host_endpoint' && sessionId === 'aiops-host-endpoint') {
      // A bound listener can still lack routes. Join the same public Loader
      // settlement as SDK initialize before publishing a usable endpoint.
      await ctx.get('loader')?.await()
      const web = ctx.get('webServer')
      if (!web) throw failure('history_unavailable')
      return {native_id: sessionId, origin: web.getOrigin(), pid: process.pid}
    }
    if (typeof sessionId !== 'string' || !sessionId || sessionId.length > 200
        || !['view', 'history', 'trace', 'preflight', 'change_plan'].includes(kind) || !Number.isInteger(limit) || limit < 1 || limit > 100) {
      throw failure('invalid_request')
    }
    await preflight(sessionId, kind === 'preflight')
    if (kind === 'preflight') return {native_id: sessionId}
    // 0.2.1rc2 exact reads are full snapshots; pagination happens here in memory.
    // No native log parsing, secondary index, persisted event copy or cross-session listing.
    const snapshot = await ctx.sessionQuery.readSession(sessionId)
    if (snapshot.session?.id !== sessionId) throw failure('not_found')
    const events = snapshot.events
    if (kind === 'change_plan') return changePlanEvidence(ctx, sessionId, snapshot)
    let imageCount = 0
    let offloaded = false
    const operations = new Map()
    const imageContexts = new Map()
    let inputOperation = null
    for (const event of events) {
      if (event.type === 'user/message' && event.data?.source?.kind === 'user') {
        inputOperation = operation(event) ?? inputOperation
        for (const block of event.data.content ?? []) if (block.type === 'image') {
          if (!block.attachment || typeof block.attachment.attachmentId !== 'string') throw failure('history_unavailable')
          imageCount++
          offloaded ||= block.offloaded === true
        }
      }
      offloaded ||= event.type === 'image/offload'
      operations.set(event.seq, inputOperation)
      imageContexts.set(event.seq, {image_count: imageCount, image_offloaded: offloaded})
    }
    const store = ctx.get?.('attachments')
    const roots = [config.requestDir, config.sessionsRoot, config.sessionsRoot && path.dirname(config.sessionsRoot), store?.root]
      .filter(value => typeof value === 'string' && path.isAbsolute(value))
    for (const root of [...roots]) {
      try { roots.push(await fs.realpath(root)) } catch { /* known configured roots remain filtered */ }
    }
    const project = event => {
      const item = display(event, roots, imageCount > 0)
      if (item?.type === 'answer') item.display.fact_refs = turnFacts(events, event.seq)
      const id = operations.get(event.seq)
      if (imageCount && item?.type === 'answer' && !id) return {...item, type: 'status',
        display: {summary: 'Image delivery is unknown; no analysis answer available'}}
      return item && id ? {...item, display: {...item.display, input_id: id}} : item
    }
    const last = events.at(-1)?.seq ?? -1
    if (afterSeq < -1 || afterSeq > last) throw failure('invalid_request')
    const base = {native_id: sessionId, last_seq: last}
    if (kind === 'history') {
      const page = []
      let more = false
      for (const event of events) {
        if (event.seq <= afterSeq) continue
        // Avoid failing a page because of an unrelated later large answer.
        const item = project(event)
        if (!item) continue
        if (page.length === limit) { more = true; break }
        page.push(item)
      }
      const turns = new Map()
      for (const item of page) if (['input', 'answer'].includes(item.type) && item.display.text) {
        const turn = imageTurn(events, item.seq, imageContexts, sessionId)
        if (turn) turns.set(turn.turn_start_seq, turn)
      }
      return {...base, image_count: imageCount, turn_proofs: [...turns.values()],
        events: page, has_more: more, next_seq: more ? page.at(-1).seq : null}
    }
    if (kind === 'trace') {
      const chosen = []
      let more = false
      if (eventSeq !== null) {
        const queue = [eventSeq]
        const seen = new Set()
        while (queue.length && chosen.length < limit && seen.size < 100) {
          const seq = queue.shift()
          if (seen.has(seq)) continue
          seen.add(seq)
          // The native trace supplies same-session causal edges. Never walk Session lineage.
          const trace = await ctx.sessionQuery.traceEvent({sessionId, seq})
          if (trace.target?.sessionId !== sessionId) continue
          const event = events.find(e => e.seq === seq)
          if (!event) throw failure('invalid_request')
          const item = project(event)
          const sources = trace.sourceEventSeqs ?? []
          if (item) chosen.push({...item, parent_seq: sources[0] ?? null})
          queue.push(...sources.filter(s => Number.isInteger(s) && s >= 0))
        }
        more = queue.length > 0
      } else {
        for (let index = events.length - 1; index >= 0; index--) {
          const item = project(events[index])
          if (!item) continue
          if (chosen.length === limit) { more = true; break }
          const trace = await ctx.sessionQuery.traceEvent({sessionId, seq: item.seq})
          chosen.push({...item, parent_seq: trace.sourceEventSeqs?.[0] ?? null})
        }
        chosen.reverse()
      }
      return {...base, has_more: more, nodes: chosen.map(e => ({seq: e.seq,
        parent_seq: e.parent_seq, kind: e.type, summary: e.display.summary,
        ...(e.display.tool_name ? {tool_name: e.display.tool_name} : {})}))}
    }
    let open = false
    let turnStart = -1
    let turnEnd = -1
    let execution = events.length ? 'unknown' : 'not_started'
    let stopReason = null
    let turnId
    let input
    const inbox = {'next-turn': [], 'next-step': []}
    for (const event of events) {
      if (event.type === 'turn/start') {
        open = true; execution = 'running'; turnStart = event.seq; turnEnd = -1
        turnId = event.data?.turn
        stopReason = null
        input = undefined
      }
      if (event.type === 'agent/inbox/spliced') {
        const claimed = spliceInbox(inbox, event)
        if (open) for (const entry of claimed) {
          if (entry.message.role === 'user' && entry.message.source?.kind === 'user') input = entry
        }
      }
      if (event.type === 'user/message' && event.data?.source?.kind === 'user') {
        input = {message: event.data, seq: event.seq}
      }
      if (event.type === 'turn/end') {
        const reason = event.data?.reason
        stopReason = open && Number.isSafeInteger(turnId) && event.seq > turnStart && event.data?.turn === turnId
          ? reason?.kind === 'blocked' ? 'blocked'
            : reason?.kind === 'max-tokens' ? 'max_tokens'
              : reason?.kind === 'aborted' && reason.reason?.kind === 'hook' &&
                  ['turn_budget_exhausted', 'step_budget_exhausted', 'budget_exhausted',
                    'session_budget_exhausted', 'grant_expired'].some(code => reason.reason.reason === `aiops:${code}`)
                ? reason.reason.reason.slice(6)
                : reason?.kind === 'error' && reason.error?.code === 'TIMEOUT' ? 'native_timeout'
                  : reason?.kind === 'error' && reason.error?.code === 'CONTEXT_WINDOW_EXCEEDED'
                    ? 'context_window_exceeded' : null
          : null
        open = false
        turnEnd = event.seq
        const kind = reason?.kind
        execution = kind === 'completed' ? 'completed' : kind === 'interrupted' && !stopReason ? 'interrupted' : 'failed'
      }
    }
    // Cold sessionQuery synthesizes interrupted closers in memory without resume/write.
    if (open) execution = 'running'
    // A pending explicit user input has not entered any turn. Keep its exact
    // envelope identity, but do not attach the prior turn's result or reason.
    const pending = [...inbox['next-turn'], ...inbox['next-step']]
      .filter(entry => entry.message.role === 'user' && entry.message.source?.kind === 'user')
      .sort((a, b) => a.seq - b.seq).at(-1)
    if (pending) {
      input = pending
      execution = 'unknown'
      stopReason = null
      turnStart = turnEnd = -1
    }
    const current = events.filter(e => e.seq >= turnStart)
    let operationId = null
    let modelRevision = null
    let inputEpoch = null
    let inputProfile = null
    let capacityClass = null
    try {
      const envelope = JSON.parse(textOf(input?.message?.content))
      if (envelope.aiops_input_v1 === true) {
        if (typeof envelope.operation_id === 'string') operationId = envelope.operation_id
        if (typeof envelope.model_revision === 'string') modelRevision = envelope.model_revision
        if (typeof envelope.runtime_epoch === 'string') inputEpoch = envelope.runtime_epoch
        if (typeof envelope.profile_digest === 'string') inputProfile = envelope.profile_digest
        if (['interactive', 'alert'].includes(envelope.capacity_class)) capacityClass = envelope.capacity_class
      }
    } catch { /* non-platform input */ }
    const inputSeq = input?.seq ?? -1
    // A queued new input or a failed new turn must never expose an older turn's answer.
    if (inputSeq > turnEnd && !open) execution = 'unknown'
    const answer = [...current].reverse().find(e => e.seq > inputSeq && e.type === 'assistant/message' && textOf(e.data?.message?.content))
    const text = answer ? textOf(answer.data.message.content) : ''
    return {...base, execution, stop_reason: execution === 'failed' ? stopReason : null,
      model_revision: modelRevision, input_seq: inputSeq, input_operation_id: operationId,
      client_request_id: input?.message?.source?.rpcId ?? null, message_id: input?.message?.id ?? null,
      input_runtime_epoch: inputEpoch, input_profile_digest: inputProfile,
      capacity_class: capacityClass,
      image_count: imageCount, image_offloaded: offloaded,
      turn_start_seq: turnStart, turn_end_seq: turnEnd, ...(text && !['running', 'unknown'].includes(execution)
      ? {result: {text: safeText(text, 16000, roots), fact_refs: turnFacts(events, answer.seq)}} : {})}
  }

  const poll = async () => {
    if (running || disposed) return
    running = true
    try {
      const files = (await fs.readdir(requestDir)).filter(file => /^request-[a-f0-9]{32}\.json$/.test(file))
      for (const file of files) {
        if (processed.has(file)) continue
        processed.add(file)
        let request
        try {
          const raw = await fs.readFile(path.join(requestDir, file), 'utf8')
          if (raw.length > 4096) throw failure('invalid_request')
          request = JSON.parse(raw)
          emit({requestId: request.requestId, ok: true, result: await query(request)})
        } catch (error) {
          const code = error.code === 'SESSION_QUERY_SESSION_NOT_FOUND' ? 'not_found' : error.code
          emit({requestId: request?.requestId, ok: false, code: code || error.name || 'history_unavailable'})
        }
      }
      for (const file of processed) if (!files.includes(file)) processed.delete(file)
    } finally { running = false }
  }
  ctx.effect(() => {
    const timer = setInterval(() => { void poll().catch(() => {}) }, 20)
    return () => { disposed = true; clearInterval(timer) }
  })
}
