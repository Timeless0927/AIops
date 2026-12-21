// Deployment-trusted probe-only tool: no filesystem, network or business data.

export const name = 'aiops-model-readiness-probe'
export const inject = ['tools']
export function apply(ctx, config) {
  ctx.tools.register({
    name: 'readiness_probe',
    description: 'Return the supplied readiness nonce locally, then answer with only that JSON object.',
    parameters: {type: 'object', additionalProperties: false, properties: {nonce: {type: 'string'}}, required: ['nonce']},
    output: {
      schema: {type: 'object', additionalProperties: false,
        properties: {nonce: {type: 'string'}}, required: ['nonce']},
      render: (_args, value) => [{type: 'text', text: JSON.stringify(value)}],
    },
    async execute(args) {
      if (typeof args.nonce !== 'string' || args.nonce !== config.nonce || args.nonce.length > 200) throw new Error('invalid probe nonce')
      return {nonce: args.nonce}
    },
  })
}
