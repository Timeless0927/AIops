// Test-only rc2 observer: uses real agent factories/scopes/tools, never sends model input.
import {readFileSync, appendFileSync} from 'node:fs'
import {promises as fs} from 'node:fs'
import {join} from 'node:path'

export const name = 's1-test-scope-probe'
export const inject = ['agents', 'tools', 'loader']
export async function apply(ctx, config) {
  // Use the profile Loader's host resolution, as this fixture lives outside node_modules.
  const entry = [...ctx.loader.entries()].find(entry => entry.options.id === 's1-test-scope-probe')
  const {bindScopeParent} = await entry.parent.tree.import('@deepseek-ai/dsh-scope')
  const settings = () => JSON.parse(readFileSync(join(config.directory, 'settings.json'), 'utf8'))
  const original = process.stdout.write
  process.stdout.write = function (chunk, ...args) {
    let frame
    try { frame = JSON.parse(String(chunk)) } catch { /* other SDK output */ }
    if (frame?.method === 'aiops.dsh.tool-proxy.registration') {
      appendFileSync(join(config.directory, 'registrations.jsonl'), JSON.stringify(frame.params) + '\n')
      const mode = settings().ack
      if (mode === 'drop') return true
      if (mode === 'mismatch') chunk = JSON.stringify({...frame, params: {...frame.params, generation: frame.params.generation + 1}}) + '\n'
    }
    return original.call(this, chunk, ...args)
  }
  function definition(name, execute) {
    return {name, description: 'test fixture', parameters: {type: 'object', properties: {}},
      output: {schema: {type: 'object'}, render: (_args, value) => [{type: 'text', text: JSON.stringify(value)}]}, execute}
  }
  function inspect(id) {
    const agent = ctx.agents.get(id)
    return {live: !!agent, visible: agent ? ctx.tools.schemas(agent).map(tool => tool.name) : [],
      global: ctx.tools.schemas().map(tool => tool.name)}
  }
  async function command(value) {
    if (value.action === 'inspect') return inspect(value.agent_id)
    const owner = value.parent_id ? ctx.agents.get(value.parent_id) : undefined
    if (value.action === 'create') {
      try {
        await (owner?.ctx ?? ctx).agents.create({sessionId: value.agent_id, parentAgent: owner,
          meta: {cwd: config.directory},
          setup: (agentCtx, agent) => {
            // Runtime ownership (parentAgent) and scope inheritance are distinct rc2 APIs.
            if (owner) bindScopeParent(agent, owner)
          }})
        return inspect(value.agent_id)
      } catch (error) { return {...inspect(value.agent_id), error: String(error)} }
    }
    const agent = ctx.agents.get(value.agent_id)
    const execution = {agent, name: 'k8s_deployment_status', arguments: {}, callId: 'scope-call', signal: new AbortController().signal}
    if (value.action === 'execute') return ctx.tools.execute(execution)
    if (value.action === 'execute-with-parent') {
      const remove = agent.ctx.tools.register(definition('s1_parent_token', (_args, exec) =>
        ctx.tools.execute({...execution, callId: 'scope-parent-call', parent: exec.token})))
      try { return await ctx.tools.execute({...execution, name: 's1_parent_token'}) } finally { remove() }
    }
    throw new Error('unknown test action')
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
          try { result = await command(value) } catch (error) { result = {error: String(error)} }
          const target = join(config.directory, file.replace('command-', 'result-'))
          await fs.writeFile(target + '.tmp', JSON.stringify(result))
          await fs.rename(target + '.tmp', target)
        }
      } finally { running = false }
    }, 10)
    return () => { clearInterval(timer); process.stdout.write = original }
  })
}
