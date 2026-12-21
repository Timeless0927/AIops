// Trusted aiops-web composition only. This grants no HTTP or RPC access.
export const name = 'aiops-web-boot'
export const inject = ['webServer']
export function apply(ctx) {
  ctx.on('webserver/index-inject', rows => {
    rows.unshift({kind: 'global', name: '__AIOPS_DSH_SCOPED_CONNECTION__', value: true})
  })
}
