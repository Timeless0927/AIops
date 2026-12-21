// Test-only public rc2 driver. Only deterministic local Adapter chunks; no model service.
import {promises as fs} from 'node:fs'
import {join} from 'node:path'

export const name = 'g28-netdevice-probe'
export const inject = ['agents', 'tools', 'skills', 'loader', 'aiopsToolProxy', 'llm']
export async function apply(ctx, config) {
  const entry = [...ctx.loader.entries()].find(entry => entry.options.id === name)
  const {bindScopeParent} = await entry.parent.tree.import('@deepseek-ai/dsh-scope')
  const view = async id => {
    const agent = ctx.agents.get(id)
    const lookup = {scope: agent, cwd: config.directory}
    const skills = agent ? await ctx.skills.list(lookup) : []
    return {live: !!agent, tools: agent ? ctx.tools.schemas(agent) : [],
      globalTools: ctx.tools.schemas(), skills,
      globalSkills: await ctx.skills.list(),
      bodies: await Promise.all(skills.map(skill => ctx.skills.get(skill.name, lookup)))}
  }
  const {LlmAdapter, createUserMessage} = await entry.parent.tree.import('@deepseek-ai/dsh-llm')
  let scriptedRequests = 0
  const scripts = new Map()
  class ScriptedAdapter extends LlmAdapter {
    async resolveModel(provider, model) {return {provider, id: model, name: model}}
    async *stream(options) {
      scriptedRequests++
      if (options.provider !== 'g28-scripted') throw new Error('Unexpected provider')
      const script = scripts.get(options.model)
      const chunks = script?.shift()
      if (!chunks) throw new Error('G2-8 deterministic script exhausted')
      for (const chunk of chunks) yield chunk
    }
  }
  ctx.llm.registerAdapter(['g28-scripted'], new ScriptedAdapter())
  let externalRequests = 0
  ctx.on('llm/stream', async function* (options, next) {
    if (options.provider !== 'g28-scripted') {
      externalRequests++
      throw new Error('G2-8 forbids external model calls')
    }
    yield* next()
  }, {prepend: true})
  async function command(value) {
    if (value.action === 'evidence') {
      const agent = ctx.agents.get(value.agent_id)
      const snapshot = agent.session.snapshotEvents()
      return {externalRequests, scriptedRequests,
        events: snapshot.filter(event => ['tool/call', 'tool/result'].includes(event.type))}
    }
    if (value.action === 'turn') {
      const agent = ctx.agents.get(value.agent_id)
      const text = 'Synthetic interface inspection completed.'
      scripts.set(value.agent_id, [[
        {type: 'block-start', index: 0, blockType: 'tool-call'},
        {type: 'block-end', index: 0, block: {type: 'tool-call', id: 'g28-native-call',
          name: 'netdev_interfaces', arguments: JSON.stringify({interface: 'eth0'})}},
        {type: 'usage', usage: {inputTokens: 1, outputTokens: 1}},
        {type: 'finish', reason: {kind: 'tool-calls'}},
      ], [
        {type: 'block-start', index: 0, blockType: 'text'},
        {type: 'text-delta', index: 0, text},
        {type: 'block-end', index: 0, block: {type: 'text', text}},
        {type: 'usage', usage: {inputTokens: 1, outputTokens: 1}},
        {type: 'finish', reason: {kind: 'stop'}},
      ]])
      agent.followup(createUserMessage({content: [{type: 'text', text: 'Run synthetic interface inspection'}],
        source: {kind: 'user'}}))
      await agent.whenIdle()
      return {status: agent.status, remaining: scripts.get(value.agent_id).length}
    }
    if (value.action === 'create') {
      const parentAgent = ctx.agents.get(value.parent_id)
      try {await (parentAgent?.ctx ?? ctx).agents.create({sessionId: value.agent_id, parentAgent,
        agentOptions: {provider: 'g28-scripted', model: value.agent_id},
        meta: {cwd: config.directory}, setup: (_agentCtx, agent) => {
          if (parentAgent) bindScopeParent(agent, parentAgent)
        }})
      } catch (error) {return {...await view(value.agent_id), error: String(error)}}
      return view(value.agent_id)
    }
    if (value.action === 'inspect') return view(value.agent_id)
    const agent = ctx.agents.get(value.agent_id)
    if (value.action === 'load') return {skill: await ctx.skills.get(value.name, {scope: agent, cwd: config.directory}) ?? null}
    if (value.action === 'forged') {
      try {
        await ctx.aiopsToolProxy.call({agent: {id: value.agent_id}, name: value.name,
          callId: 'forged', signal: new AbortController().signal}, value.name, {})
        return {accepted: true}
      } catch (error) {return {error: error.message}}
    }
    if (value.action === 'execute') return ctx.tools.execute({agent, name: value.name,
      arguments: value.args ?? {}, callId: 'netdev-direct-call', signal: new AbortController().signal})
    throw new Error('Unknown fixture command')
  }
  let running = false
  ctx.effect(() => {
    const timer = setInterval(async () => {
      if (running) return
      running = true
      try {
        for (const file of await fs.readdir(config.directory)) {
          if (!/^command-[a-f0-9]{32}\.json$/.test(file)) continue
          const value = JSON.parse(await fs.readFile(join(config.directory, file), 'utf8'))
          await fs.unlink(join(config.directory, file))
          let result
          try {result = await command(value)} catch (error) {result = {error: String(error)}}
          const target = join(config.directory, file.replace('command-', 'result-'))
          await fs.writeFile(target + '.tmp', JSON.stringify(result))
          await fs.rename(target + '.tmp', target)
        }
      } finally {running = false}
    }, 10)
    return () => clearInterval(timer)
  })
}
