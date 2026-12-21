import path from 'node:path'
const deps = process.env.AIOPS_TEST_DSH_FRONTEND_DEPS
const testDeps = process.env.AIOPS_TEST_DSH_VITEST_DEPS
if (!deps || !testDeps) throw new Error('Supply task frontend and accepted Vitest dependency roots')
export default {
  resolve: { alias: {
    '@deepseek-ai/dsh-client-web': path.join(deps, 'node_modules/@deepseek-ai/dsh-client-web/lib/index.js'),
    'vitest': path.join(testDeps, 'node_modules/vitest/dist/index.js'),
  } },
  define: { 'process.versions.node': '"0.0.0"', 'process.execArgv': '[]',
    'process.env.CORDIS_SHARED': 'undefined' },
  cacheDir: '/tmp/aiops-dsh-web-m2d2-artifact-cache',
  test: { include: ['apps/aiops_dsh_runtime/web_access/boot_artifacts/artifact.client.spec.ts'],
    server: { deps: { inline: [/@deepseek-ai/] } }, maxWorkers: 1 },
}
