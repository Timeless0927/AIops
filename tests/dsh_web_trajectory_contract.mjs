import assert from 'node:assert/strict'
import {readFileSync} from 'node:fs'
import {resolve} from 'node:path'
import {test} from 'node:test'
import {pathToFileURL} from 'node:url'
import {runInNewContext} from 'node:vm'
import {ExternalAdmission} from '../apps/aiops_dsh_runtime/web_access/admission.mjs'

const {SlotCore} = await import(process.env.AIOPS_TEST_DSH_SOURCE
  ? pathToFileURL(resolve(process.env.AIOPS_TEST_DSH_SOURCE, 'packages/client/ui-slots/src/index.ts'))
  : '@deepseek-ai/dsh-client-ui-slots')
const script = readFileSync(new URL('../apps/aiops_dsh_runtime/web_access/trajectory_client/client.js', import.meta.url), 'utf8')
const view = 'conversation.view'

function fixture(scoped, scope = 'session') {
  const slots = new SlotCore()
  slots.register({name: 'root', children: {[view]: {kind: 'list', scope}}}, () => {})
  let dispose, plugin
  slots.inject = (name, mount) => { assert.equal(name, view); dispose = mount() }
  runInNewContext(script, {window: {__AIOPS_DSH_SCOPED_CONNECTION__: scoped,
    __ModuleLoader__: {load: entry => { plugin = entry.factory() }}}})
  assert.deepEqual(Array.from(plugin.inject), ['slots'])
  return {slots, mount: () => plugin.apply({slots}), unmount: () => dispose?.(),
    alias: () => slots.entriesOfSlot(view).find(entry => entry.options.id === 'aiops-trajectory')}
}

for (const early of [true, false]) {
  test(`reuse the session-scoped original registered ${early ? 'before' : 'after'} mount`, async () => {
    const page = fixture(true)
    const label = () => 'Trajectory'
    const component = () => {}
    const store = {}
    const inject = session => ({session})
    const install = renderer => page.slots.register({name: view, id: 'trajectory', order: 10, label,
      store, inject, locale: 'ui-trajectory', children: {'conversation.trajectory.images': {kind: 'single', scope: 'session'}}}, renderer)
    if (!early) { page.mount(); assert.equal(page.alias(), undefined) }
    const remove = install(component)
    if (early) page.mount()
    await Promise.resolve()
    const alias = page.alias()
    assert.equal(alias.component, component)
    assert.equal(alias.options.label, label)
    assert.equal(alias.options.order, 10)
    assert.equal(alias.locale, 'ui-trajectory')
    assert.equal(alias.store, store)
    assert.equal(alias.inject, inject)
    assert.deepEqual(alias.inject('session-b'), {session: 'session-b'})
    assert.equal(alias.children, undefined)
    remove()
    await Promise.resolve()
    assert.equal(page.alias(), undefined)
    const replacement = () => {}
    install(replacement)
    await Promise.resolve()
    assert.equal(page.alias().component, replacement)
    page.unmount()
    await Promise.resolve()
    assert.deepEqual(page.slots.entriesOfSlot(view).map(entry => entry.component), [replacement])
  })
}

test('no alias outside the scoped web session view', () => {
  for (const [scoped, scope] of [[undefined, 'session'], [false, 'session'], [true, 'root']]) {
    const page = fixture(scoped, scope)
    page.slots.register({name: view, id: 'trajectory'}, () => {})
    page.mount()
    assert.equal(page.alias(), undefined)
  }
})

test('trajectory uses existing granted session reads, without Host settings or workspace actions', () => {
  const admission = new ExternalAdmission({clock: () => 10, grants: () => ({rev: 1, validUntil: 20, sessions: [{nativeId: 'own'}]})})
  const bindings = admission.bindings({actor: 'viewer', grantsRev: 1})
  assert.deepEqual(bindings.map(binding => binding.resource), [{kind: 'global'}, {kind: 'session', id: 'own'}])
  assert.ok(bindings[1].role.actions.includes('session/page'))
  assert.ok(!bindings.flatMap(binding => binding.role.actions).some(action => /^(settings\/|workspace\/|session\/prompt$|session\/cancel$)/.test(action)))
})
