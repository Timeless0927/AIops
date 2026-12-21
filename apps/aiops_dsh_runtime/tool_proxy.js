// Trusted bridge: the Host supplies session identity, never the model.
import {randomBytes} from 'node:crypto'
import {lstat, readFile, unlink} from 'node:fs/promises'
import {join} from 'node:path'

export const name = 'aiops-tool-proxy'
export const inject = ['tools', 'agents', 'skills']
export function apply(ctx, config) {
  ctx.on('agent/pre-step', async ({agent, step}, next) => {
    if (step > 40) { await stop('step_budget_exhausted', agent); return {kind: 'reject'} }
    if (current?.stopRequested || current?.stop_reason) return {kind: 'reject'}
    return next()
  })
  const budgetCodes = ['session_budget_exhausted', 'grant_expired', 'budget_exhausted']
  const budgetInstructions = {
    budget_exhausted: 'Evidence budget for this submission is exhausted. Ask the user to explicitly continue the investigation.',
    grant_expired: 'The tool grant for this submission has expired. Ask the user to explicitly continue to obtain a new grant.',
    session_budget_exhausted: 'The tool budget for this Chat session is closed. Ask the user to start a new Chat to continue the investigation.',
  }
  const incomplete = code => ({error: code, investigation: 'incomplete', instruction: budgetInstructions[code] +
    ' Do not call more tools. Report only what the returned facts verify, list what remains unverified, and state that the investigation is incomplete.'})
  const executions = new WeakSet()
  const admitted = new WeakMap()
  const ownedNames = new Set()
  let current, serial = Promise.resolve(), polling = false, closed = false
  const stop = async (reason, agent) => {
    const registration = current
    if (!registration || registration.agent !== agent || registration.failed) return
    if (!registration.stopRequested) {
      registration.stopRequested = reason
      process.stdout.write(JSON.stringify({jsonrpc: '2.0', method: 'aiops.dsh.tool-proxy.stop', params: {
        generation: registration.generation, native_id: registration.native_id,
        input_operation_id: registration.input_operation_id, child_generation: registration.child_generation, reason,
      }}) + '\n')
    }
    const deadline = Date.now() + 2000
    while (!closed && current === registration && !registration.stop_reason && Date.now() < deadline)
      await new Promise(resolve => setTimeout(resolve, 10))
    // Without the parent's classification/control response the step stays rejected.
  }
  const dispose = () => {
    for (const remove of current?.disposers.splice(0).reverse() ?? []) remove()
  }
  const report = status => {
    current.status = status
    process.stdout.write(JSON.stringify({jsonrpc: '2.0', method: 'aiops.dsh.tool-proxy.registration', params: {
      generation: current.generation, native_id: current.native_id, status,
    }}) + '\n')
  }
  const synchronize = created => {
    const pending = serial.then(async () => {
      try {
        const info = await lstat(config.bindingPath)
        if (!info.isFile() || info.isSymbolicLink() || (info.mode & 0o777) !== 0o600 || info.size > 8 * 1024 * 1024) throw new Error('invalid_request')
        const binding = JSON.parse(await readFile(config.bindingPath, 'utf8'))
        if (!Number.isSafeInteger(binding?.generation) || binding.generation < 1 ||
            !(binding.native_id === null || typeof binding.native_id === 'string' && binding.native_id.length > 0)) throw new Error('invalid_request')
        if (closed) return
        if (current && binding.generation < current.generation) throw new Error('capability_denied')
        // Capture the received identity before catalog validation, so failure
        // revokes the old registration and acknowledges this exact generation.
        if (!current || binding.generation !== current.generation) {
          dispose()
          current = {...binding, agent: null, disposers: [], failed: false}
        }
        if (!Array.isArray(binding.tools) || binding.tools.length > 16 ||
            binding.tools.some(tool => !/^[a-z][a-z0-9_]{0,63}$/.test(tool.name) || !Number.isSafeInteger(tool.version) || tool.version < 1 ||
              typeof tool.description !== 'string' || !tool.input_schema || typeof tool.input_schema !== 'object' || Array.isArray(tool.input_schema)) ||
            new Set(binding.tools.map(tool => tool.name)).size !== binding.tools.length ||
            !Array.isArray(binding.skills) || binding.skills.length > 8 ||
            binding.skills.some(skill => !/^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$/.test(skill.name) ||
              typeof skill.description !== 'string' || typeof skill.content !== 'string' ||
              (skill.when_to_use !== undefined && typeof skill.when_to_use !== 'string')) ||
            new Set(binding.skills.map(skill => skill.name)).size !== binding.skills.length) throw new Error('invalid_request')
        if (current.failed) throw new Error('capability_denied')
        const agent = binding.native_id === null ? null : ctx.agents.get(binding.native_id)
        if (!agent) {
          const status = binding.native_id === null ? 'cleared' : 'armed'
          if (current.status !== status) report(status)
          return
        }
        current.input_operation_id = binding.input_operation_id
        current.child_generation = binding.child_generation
        if (binding.stop_reason !== undefined) {
          if (![...budgetCodes, 'step_budget_exhausted', 'turn_budget_exhausted'].includes(binding.stop_reason) ||
              typeof binding.input_operation_id !== 'string' || typeof binding.child_generation !== 'string') throw new Error('invalid_request')
          if (!current.stop_reason) {
            current.stop_reason = binding.stop_reason
            agent.cancel({kind: 'hook', reason: `aiops:${binding.stop_reason}`})
          }
          return
        }
        if (current.agent === agent) return
        dispose()
        current.agent = agent
        const registration = current
        for (const tool of registration.tools) ownedNames.add(tool.name)
        const rejection = exec => {
          if (current !== registration || registration.failed || registration.stopRequested || registration.stop_reason || exec.agent !== agent || exec.signal?.aborted) return 'capability_denied'
          if (!registration.tools.some(tool => tool.name === exec.name)) return 'tool_not_allowed'
        }
        current.disposers.push(agent.ctx.on('tools/pre-execute', async (exec, next) => {
          if (!ownedNames.has(exec.name)) return next()
          const before = rejection(exec)
          if (before) return {kind: 'deny', reason: before}
          const decision = await next()
          const after = rejection(exec)
          if (after) return {kind: 'deny', reason: after}
          if (decision.kind === 'allow') admitted.set(exec, registration)
          return decision
        }))
        for (const tool of binding.tools) current.disposers.push(agent.ctx.tools.register({
          name: tool.name,
          description: tool.description,
          parameters: tool.input_schema,
          output: {schema: {type: 'object'}, render: (_args, value) => [{type: 'text', text: JSON.stringify(value)}]},
          isConcurrencySafe: () => true,
          execute: (args, exec) => service.call(exec, tool.name, args),
        }))
        // rc2 passes borrowed view options through to list/get. Exact object
        // identity excludes unrelated and inherited child scopes alike.
        current.disposers.push(ctx.skills.registerProvider(() => {
          const provider = 'aiops-tool-grant'
          const visible = options => current === registration && !registration.failed && options.scope === agent
          const definition = skill => ({name: skill.name, description: skill.description,
            ...(skill.when_to_use === undefined ? {} : {whenToUse: skill.when_to_use}),
            invocation: {modelInvocable: true, userInvocable: true}, source: 'custom', provider})
          return {name: provider,
            list: async options => visible(options) ? registration.skills.map(skill => ({
              ...definition(skill), rank: 250, locator: skill.name,
            })) : [],
            get: async (candidate, options) => {
              if (!visible(options)) return
              const skill = registration.skills.find(skill => skill.name === candidate.locator)
              if (skill) return {...definition(skill), content: skill.content}
            },
          }
        }))
        report('registered')
      } catch (error) {
        dispose()
        if (current && !current.failed) { current.failed = true; report('failed') }
        // Serial agent creation must roll back on registration failure.
        if (created) throw error
      }
    })
    serial = pending.catch(() => {})
    return pending
  }
  const service = {
    async call(exec, name, args) {
      const registration = exec && admitted.get(exec)
      if (!registration || current !== registration || registration.failed || registration.agent !== exec.agent
          || exec.signal?.aborted || executions.has(exec) || exec.name !== name) throw new Error('capability_denied')
      admitted.delete(exec)
      executions.add(exec)
      const tool = registration.tools.find(tool => tool.name === name)
      if (!tool) throw new Error('tool_not_allowed')
      if (registration.budgetError) { await stop(registration.budgetError, exec.agent); return incomplete(registration.budgetError) }
      const requestId = randomBytes(16).toString('hex')
      const path = join(config.responseDir, `response-${requestId}.json`)
      process.stdout.write(JSON.stringify({jsonrpc: '2.0', method: 'aiops.dsh.tool-proxy.request', params: {
        requestId, sessionId: exec.agent.id, callId: exec.callId, hasParent: exec.parent != null,
        name, version: tool.version, args,
      }}) + '\n')
      const deadline = Date.now() + 30000
      try {
        while (Date.now() < deadline) {
          if (exec.signal?.aborted || current !== registration || registration.failed) throw new Error('capability_denied')
          try {
            const info = await lstat(path)
            if (!info.isFile() || info.isSymbolicLink() || (info.mode & 0o777) !== 0o600 || info.size > 65536) throw new Error('invalid_request')
            const result = JSON.parse(await readFile(path, 'utf8'))
            await unlink(path)
            if (current !== registration || registration.failed || exec.signal?.aborted) throw new Error('capability_denied')
            if (result.error) {
              if (budgetCodes.includes(result.error)) {
                if (!registration.budgetError || budgetCodes.indexOf(result.error) < budgetCodes.indexOf(registration.budgetError)) registration.budgetError = result.error
                await stop(registration.budgetError, exec.agent)
                return incomplete(registration.budgetError)
              }
              const gaps = ['selector_unsupported', 'service_unresolved', 'service_selector_mismatch',
                'pod_not_in_scope', 'deployment_absent', 'too_many_objects', 'subread_failed',
                'output_truncated', 'invalid_response']
              if (result.error === 'connector_read_failed' && gaps.includes(result.gap)) return {
                error: 'connector_read_failed', gap: result.gap,
                message: 'Kubernetes read could not be verified. No fact was delivered.',
              }
              throw new Error(result.error)
            }
            if (result.aiops_tool_result_v1 === true && result.fact_id === result.fact?.fact_id) return result
            if (result.status === 'pending' && typeof result.command_ref === 'string') return result
            throw new Error('invalid_request')
          } catch (error) {
            if (error.code !== 'ENOENT') throw error
          }
          await new Promise(resolve => setTimeout(resolve, 10))
        }
        throw new Error('connector_read_failed')
      } finally {
        await unlink(path).catch(() => {})
      }
    },
  }
  ctx.provide('aiopsToolProxy', service)
  ctx.on('agent/created', ({agent}) => synchronize(agent))
  ctx.on('agent/disposed', ({agent}) => {
    if (current?.agent === agent) { dispose(); current.failed = true }
  })
  ctx.effect(() => {
    const timer = setInterval(async () => {
      if (polling) return
      polling = true
      try { await synchronize() } finally { polling = false }
    }, 10)
    return () => { closed = true; clearInterval(timer); dispose() }
  })
}
