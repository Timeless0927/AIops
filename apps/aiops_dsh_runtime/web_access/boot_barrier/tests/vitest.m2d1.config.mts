import { defineConfig } from 'vitest/config'
import tsconfigPaths from 'vite-tsconfig-paths'
import { standardDecoratorPlugin } from './vitest.shared.ts'
export default defineConfig({
  plugins: [tsconfigPaths({ projects: ['./tsconfig.base.json'] }), standardDecoratorPlugin()],
  cacheDir: '/tmp/aiops-dsh-web-m2d1-vite-cache',
  test: { maxWorkers: 1, testTimeout: 10000, hookTimeout: 10000 },
})
