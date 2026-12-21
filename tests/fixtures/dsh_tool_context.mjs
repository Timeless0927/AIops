// Minimal Cordis seam for deterministic bridge tests; real scopes are tested on rc2.
export function context(id) {
  const tools = new Map(), services = new Map(), listeners = new Map(), effects = []
  const providers = new Map()
  const agent = {id, ctx: {
    skills: {registerProvider: create => {
      const provider = create({signal: new AbortController().signal, invalidate() {}})
      providers.set(provider.name, provider)
      return () => providers.delete(provider.name)
    }},
    tools: {register: definition => {
      if (tools.has(definition.name)) throw new Error('duplicate registration')
      tools.set(definition.name, definition)
      return () => tools.delete(definition.name)
    }},
    on: (event, callback) => on(event, callback),
  }}
  function on(event, callback) {
    if (!listeners.has(event)) listeners.set(event, new Set())
    listeners.get(event).add(callback)
    return () => listeners.get(event).delete(callback)
  }
  return {agent, tools, services, listeners,
    ctx: {
      agents: {get: value => value === agent.id ? agent : undefined},
      skills: agent.ctx.skills,
      tools: {register: () => { throw new Error('global registration forbidden') }},
      provide: (name, value) => services.set(name, value), on,
      effect: effect => effects.push(effect()),
    },
    async emit(event, value) {
      for (const callback of listeners.get(event) ?? []) await callback(value)
    },
    async before(exec) {
      let next = () => Promise.resolve({kind: 'allow'})
      for (const callback of [...listeners.get('tools/pre-execute') ?? []].reverse()) {
        const tail = next
        next = () => callback(exec, tail)
      }
      return next()
    },
    dispose() { for (const dispose of effects.reverse()) dispose() },
  }
}
