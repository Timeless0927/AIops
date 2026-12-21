/** Two built artifacts through the original public ClientModuleSystem. */
import { existsSync, readFileSync } from 'node:fs'
import { join } from 'node:path'
import { runInThisContext } from 'node:vm'
import * as cordis from '@deepseek-ai/cordis'
import * as gateway from '@deepseek-ai/dsh-api-gateway/client'
import * as store from '@deepseek-ai/dsh-client-store'
import * as slots from '@deepseek-ai/dsh-client-ui-slots'
import * as jsx from 'react/jsx-runtime'
import { createClientModuleSystem, type ClientModuleLoaderTarget } from '@deepseek-ai/dsh-client-modules/client'

export async function builtClients(root: string) {
  const ids = ['@deepseek-ai/dsh-api-session-controller', '@deepseek-ai/dsh-client-ui-session']
  const files = existsSync(join(root, 'session/package/package.json'))
    ? ['session/package/lib/client.js', 'ui/package/lib/client.js']
    : ['packages/api/session-controller/lib/client.js', 'packages/client/ui-session/lib/client.js']
  const requests = [
    ['@deepseek-ai/cordis', '@deepseek-ai/dsh-api-gateway/client', '@deepseek-ai/dsh-client-store'],
    ['@deepseek-ai/cordis', '@deepseek-ai/dsh-client-store', '@deepseek-ai/dsh-client-ui-slots', 'react/jsx-runtime'],
  ]
  const target: ClientModuleLoaderTarget = {
    mode: 'queue', pendingQueue: [],
    load(registration) { target.pendingQueue.push(registration) },
    create(options) { return createClientModuleSystem(target, { id: '@fixture/bootstrap', exports: {} }, options) },
  }
  const loader = target.create({
    boot: { rev: 'm2a', entries: ids.map((id, index) => ({ id, url: `plugins/${index}?rev=m2a`, rev: 'm2a', external: requests[index] })),
      batches: ids.map((id, index) => ({ phase: 'application', url: `plugins/${index}?rev=m2a`, rev: 'm2a', entries: [id] })) },
    staticModules: { '@deepseek-ai/cordis': cordis, '@deepseek-ai/dsh-api-gateway/client': gateway,
      '@deepseek-ai/dsh-client-store': store, '@deepseek-ai/dsh-client-ui-slots': slots, 'react/jsx-runtime': jsx },
    async loadBundle(url) {
      const index = ids.findIndex((_, i) => url === `plugins/${i}?rev=m2a`)
      if (index < 0) throw new Error(`unexpected artifact URL ${url}`)
      const previous = Object.getOwnPropertyDescriptor(globalThis, 'window')
      Object.defineProperty(globalThis, 'window', { configurable: true, value: { __ModuleLoader__: target } })
      try { runInThisContext(readFileSync(join(root, files[index]!), 'utf8'), { filename: files[index] }) }
      finally {
        if (previous) Object.defineProperty(globalThis, 'window', previous)
        else Reflect.deleteProperty(globalThis, 'window')
      }
    },
  })
  const [controller, ui] = await Promise.all(ids.map(id => loader.import(id)))
  return { controller: controller as typeof import('@deepseek-ai/dsh-api-session-controller/client'),
    ui: ui as typeof import('@deepseek-ai/dsh-client-ui-session/client') }
}
