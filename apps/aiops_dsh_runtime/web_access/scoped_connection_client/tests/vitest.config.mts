import { defineConfig } from '/tmp/aiops-dsh-web-m2a-deps1/node_modules/vitest/dist/config.js'
import ts from '/tmp/aiops-dsh-web-m2a-deps1/node_modules/typescript/lib/typescript.js'
import { standardDecoratorPlugin } from '/tmp/aiops-dsh-web-m2a-source1/vitest.shared.ts'
const source = '/tmp/aiops-dsh-web-m2a-source1'
const deps = '/tmp/aiops-dsh-web-m2a-deps1/node_modules'
const paths = ts.readConfigFile(source+'/tsconfig.base.json', ts.sys.readFile).config.compilerOptions.paths
const alias = Object.entries(paths).filter(([key]) => !key.includes('*')).sort(([a], [b]) => b.length-a.length)
  .map(([find, paths]) => ({ find: new RegExp('^'+find+'(?=/|$)'), replacement: source+'/'+paths[0] }))
export default defineConfig({
  root: import.meta.dirname,
  cacheDir: '/tmp/aiops-dsh-web-m2d-vite-cache',
  plugins: [standardDecoratorPlugin()],
  resolve: { alias: [...alias, ...['vitest','react','zod'].map(find => ({ find, replacement: deps+'/'+find }))] },
  test: { include: ['scoped-connection.client.spec.ts'], environment: 'node', maxWorkers: 1, testTimeout: 10000 },
})
