// Test-only observer using the published rc2 agent/tool/skill interfaces; no prompt.
import {promises as fs} from 'node:fs'
import {join} from 'node:path'

export const name = 'g27-manifest-probe'
export const inject = ['agents', 'tools', 'skills', 'loader', 'aiopsToolProxy']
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
  async function command(value) {
    if (value.action === 'create') {
      const parentAgent = ctx.agents.get(value.parent_id)
      try {await (parentAgent?.ctx ?? ctx).agents.create({sessionId: value.agent_id, parentAgent,
        meta: {cwd: config.directory}, setup: (agentCtx, agent) => {
          if (value.conflict) agentCtx.tools.register({name: value.conflict, description: 'Collision fixture',
            parameters: {type: 'object', properties: {}},
            output: {schema: {type: 'object'}, render: () => []},
            execute: () => {throw new Error('must not run')}})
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
      arguments: value.args ?? {}, callId: 'manifest-call', signal: new AbortController().signal,
      ...(value.parent ? {parent: {}} : {})})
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
