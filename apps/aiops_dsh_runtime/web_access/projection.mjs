// Pure browser projection. The fixed Host supplies its canonical stream codec/assembler.
export function createViewer(grant, {BlockAssembler, AssistantStreamAccumulator, expandAssistantStream}) {
  if (!grant) throw Error('Viewer grant unavailable')
  const sessions = new Map(grant.sessions.map(s => [s.nativeId, structuredClone(s)]))
  const hiddenTurns = new Map()
  const attempts = new Map()
  function session(id) {
    const value = sessions.get(id)
    if (!value) throw Error('Viewer Session unavailable')
    return value
  }
  function hidden(id, turn) {
    const s = session(id)
    return s.withheld.length > 0 && (turn === undefined || !hiddenTurns.has(id) || hiddenTurns.get(id).has(turn))
  }
  function user(message) {
    return {...message, ...(message.source?.kind === 'runtime-context' ? {source: {...message.source,
      sections: message.source.sections?.map(section => ({...section, text: ''}))}} : {}), content: message.content.map(block => {
      if (block.type !== 'text') return {type: 'text', text: '[附件]'}
      try {
        const value = JSON.parse(block.text)
        if (value.aiops_input_v1 === true) return {type: 'text', text:
          typeof value.content === 'string' ? [...value.content].slice(0, 4000).join('') : '[内部输入]'}
      } catch { /* Plain user text is allowed; malformed internal envelopes are not. */ }
      if (message.source?.kind !== 'user' || block.text.includes('aiops_input_v1')) {
        return {type: 'text', text: '[内部输入]'}
      }
      return block
    })}
  }
  function block(value, withheld) {
    return value.type === 'reasoning' || (withheld && value.type === 'text') ? {...value, text: ''} : value
  }
  function chunk(value, withheld) {
    if (value.type === 'reasoning-delta' || (withheld && value.type === 'text-delta')) return {...value, text: ''}
    if (value.type === 'block-end') return {...value, block: block(value.block, withheld)}
    return value
  }
  function stream(value, withheld) {
    const packed = new AssistantStreamAccumulator()
    const assembler = new BlockAssembler()
    for (const member of expandAssistantStream(value)) {
      const projected = chunk(member.chunk, withheld)
      packed.push({...member, chunk: projected})
      assembler.push(projected)
    }
    return {stream: packed.snapshot(), assembler}
  }
  function event(value, id) {
    const data = value.data
    switch (value.type) {
      case 'user/message': return {...value, data: user(data)}
      case 'agent/inbox/spliced': return {...value, data: {...data, inserted: data.inserted.map(user)}}
      case 'assistant/message':
      case 'assistant/attempt': {
        const withheld = hidden(id, data.turn)
        if (!data.stream) return {...value, data: {...data,
          message: {...data.message, content: data.message.content.map(b => block(b, withheld))}}}
        const normalized = stream(data.stream, withheld)
        return {...value, data: {...data, stream: normalized.stream,
          ...(data.message ? {message: {...data.message, content: data.interrupted
            ? normalized.assembler.interruptedBlocks() : normalized.assembler.blocks()}} : {})}}
      }
      case 'session/title': return {...value, data: {...data, title: session(id).title}}
      default: return value
    }
  }
  function records(value, id) {
    return value.map(record => record.type === 'event' ? {...record, event: event(record.event, id)} : record)
  }
  function values(value, id) {
    return Object.fromEntries(Object.entries(value).map(([key, v]) => {
      if (key === 'title') return [key, session(id).title]
      if (key === 'inbox') return [key, Object.fromEntries(Object.entries(v).map(([k, messages]) => [k, messages.map(user)]))]
      if (key === 'turnOutline') return [key, v.map(turn => ({...turn,
        prompt: turn.prompt?.includes('aiops_input_v1') ? '[内部输入]' : turn.prompt,
        response: hidden(id, turn.turn) ? '' : turn.response}))]
      return [key, v]
    }))
  }
  function projections(value, id) {
    return value == null ? value : {...value, values: values(value.values, id)}
  }
  return function project(kind, value, id) {
    switch (kind) {
      case 'context': {
        const ends = new Set(session(id).withheld)
        const matched = value.filter(e => e.type === 'turn/end' && ends.has(e.seq))
        // Unresolved boundaries must retain conservative withholding, including live prefixes.
        if (matched.length !== ends.size) hiddenTurns.delete(id)
        else hiddenTurns.set(id, new Set(matched.map(e => e.data.turn)))
        return
      }
      case 'page': return {...value, records: records(value.records, id)}
      case 'projections': return projections(value, id)
      case 'list': return {...value, items: value.items.map(item => ({...item,
        title: session(item.sessionId).title,
        ...(item.projections ? {projections: projections(item.projections, item.sessionId)} : {})}))}
      case 'control':
        if (value.type === 'baseline') return {...value, value: {...value.value,
          projections: Object.fromEntries(Object.entries(value.value.projections).map(([sid, v]) => [sid, projections(v, sid)]))}}
        return value.key === 'title' ? {...value, value: session(value.sessionId).title}
          : ['inbox', 'turnOutline'].includes(value.key)
            ? {...value, value: values({[value.key]: value.value}, value.sessionId)[value.key]} : value
      case 'follow': {
        if (value.type === 'event') return {...value, event: event(value.event, id)}
        if (value.type === 'snapshot') {
          const baseline = value.assistantStream
          const active = baseline?.activeAttempt
          if (active) attempts.set(active.attemptId, active.turn)
          return {...value, records: records(value.records, id), projections: projections(value.projections, id),
            ...(active ? {assistantStream: {...baseline, activeAttempt: {...active,
              stream: stream(active.stream, hidden(id, active.turn)).stream}}} : {})}
        }
        if (value.type === 'assistant-stream') {
          const frame = value.frame
          if (frame.type === 'start') { attempts.set(frame.attemptId, frame.turn); return value }
          // Turn is tracked from the opening baseline/start by this connection's projector.
          if (frame.type === 'chunk') return {...value, frame: {...frame,
            chunk: chunk(frame.chunk, hidden(id, attempts.get(frame.attemptId)))}}
        }
        return value
      }
      default: throw Error('Unknown viewer output')
    }
  }
}
