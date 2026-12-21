// @vitest-environment node
import { readFileSync } from 'node:fs'
import { runInThisContext } from 'node:vm'
import { afterEach, expect, it, vi } from 'vitest'
import { AppWebEntry, applyIndexInjections, getStaticModules } from '@deepseek-ai/dsh-client-web'
import * as TrustedEntry from './profile-entry/index.mjs'

const deps = process.env.AIOPS_TEST_DSH_FRONTEND_DEPS!
const entries: AppWebEntry[] = []
afterEach(async () => {
  for (const entry of entries.splice(0)) await entry.dispose()
  vi.unstubAllGlobals(); vi.restoreAllMocks()
})

it('mounts the trusted Host injection through public Cordis and forwards its table', async () => {
  const Cordis = getStaticModules()['@deepseek-ai/cordis'] as any
  const root = new Cordis.Context()
  try {
    root.provide('webServer', {})
    await root.plugin(TrustedEntry)
    const rows = [{ kind: 'script-src', placement: 'head', src: '/plugins/bootstrap.js' }]
    root.emit('webserver/index-inject', rows)
    expect(rows[0]).toEqual({ kind: 'global', name: '__AIOPS_DSH_SCOPED_CONNECTION__', value: true })
    const script = vi.fn(async () => expect(globalThis.__AIOPS_DSH_SCOPED_CONNECTION__).toBe(true))
    await applyIndexInjections(rows as any, script)
    expect(script).toHaveBeenCalledWith('/plugins/bootstrap.js')
  } finally { await root.fiber.dispose(); Reflect.deleteProperty(globalThis, '__AIOPS_DSH_SCOPED_CONNECTION__') }
})

// DOM I/O stub for the framework-free boot progress panel only. No page/render test.
function element() {
  return { dataset: {}, style: { setProperty() {} }, append() {}, remove() {},
    replaceChildren() {}, ownerDocument: {} } as unknown as HTMLElement
}

it.each([undefined, true])('published Web exports consume original ModuleLoader and opt-in=%s', async opt => {
  vi.spyOn(console, 'error').mockImplementation(() => {})
  vi.stubGlobal('document', { createElement: element, querySelectorAll: () => [] })
  const target: any = { mode: 'queue', pendingQueue: [], load(row) { target.pendingQueue.push(row) } }
  vi.stubGlobal('window', { __ModuleLoader__: target })
  runInThisContext(readFileSync(deps + '/node_modules/@deepseek-ai/dsh-client-modules/lib/client.js', 'utf8'))
  const registration = target.pendingQueue.shift()
  const bootstrap = registration.factory(() => { throw new Error('unexpected bootstrap external') })
  target.create = options => bootstrap.createClientModuleSystem(target,
    { id: registration.id, exports: bootstrap }, options)
  const consumer = vi.fn(() => { throw new Error('default consumer reached') })
  target.load({ id: '@fixture/consumer', factory: () => ({ apply: consumer }) })
  vi.stubGlobal('__ModuleLoader__', target)
  vi.stubGlobal('__DSH_BOOT__', { rev: 'artifact', entries: [
    { id: '@fixture/consumer', url: 'consumer.js', rev: '1' },
  ], batches: [{ phase: 'application', url: 'all.js', rev: '1', entries: ['@fixture/consumer'] }] })
  if (opt === true) {
    await applyIndexInjections([{ kind: 'global', name: '__AIOPS_DSH_SCOPED_CONNECTION__', value: true }],
      async () => { throw new Error('no scripts needed') })
  }
  const failure = vi.fn()
  const entry = new AppWebEntry(element(), { loadBundle: async () => { throw new Error('fixture is pre-registered') } })
  entries.push(entry)
  await entry.run(failure)
  expect(getStaticModules()['@deepseek-ai/cordis']).toBeDefined()
  expect(failure).toHaveBeenCalledOnce()
  if (opt) {
    expect(String(failure.mock.calls[0][0])).toContain('AIOps boot: missing prerequisite')
    expect(consumer).not.toHaveBeenCalled()
  } else {
    expect(String(failure.mock.calls[0][0])).toContain('did not activate')
    expect(consumer.mock.calls.length, String(failure.mock.calls[0][0])).toBe(1)
  }
})
