/** Place beside each approved package's unchanged tsdown.config.ts. */
import upstream from './tsdown.config.ts'
import { existsSync } from 'node:fs'
export default () => upstream({ env: {} })
  .filter(config => config.name?.endsWith('/client'))
  .map(config => ({ ...config, tsconfig: existsSync('tsconfig.client.json') ? 'tsconfig.client.json' : 'tsconfig.json' }))
