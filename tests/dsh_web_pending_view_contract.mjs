import assert from 'node:assert/strict'
import {createRequire} from 'node:module'
import {resolve} from 'node:path'
import {test} from 'node:test'
import {fileURLToPath} from 'node:url'

const tools = createRequire(new URL('../apps/aiops_console_web/package.json', import.meta.url))
const client = fileURLToPath(new URL('../apps/aiops_dsh_runtime/web_access/input_status_client/client.js', import.meta.url))

test('original composer dock checks only on intent and isolates pending receipt reads', async () => {
  assert.ok(process.env.AIOPS_TEST_DSH_SOURCE, 'Supply the fixed rc2 source with its React dependencies')
  const bundle = await tools('esbuild').build({
    stdin: {resolveDir: resolve(process.env.AIOPS_TEST_DSH_SOURCE), contents: `
      import React from 'react'
      import {createRoot} from 'react-dom/client'
      import {flushSync} from 'react-dom'
      import {SlotCore} from './packages/client/ui-slots/src/index.ts'
      import {Button} from './packages/client/ui-primitives/src/Button.tsx'
      const name = 'conversation.input.dock', slots = new SlotCore()
      slots.register({name:'root', children:{[name]:{kind:'list', scope:'session'}}}, () => null)
      slots.inject = (slot, mount) => { if (slot !== name) throw Error(slot); return mount() }
      const platform = {'react': React, '@deepseek-ai/dsh-client-ui-primitives': {Button}}
      window.__ModuleLoader__ = {load(entry) {
        const plugin = entry.factory(id => platform[id]); plugin.apply({slots})
        if (slots.entriesOfSlot(name).length) throw Error('registered outside scoped Web')
        window.__AIOPS_DSH_SCOPED_CONNECTION__ = true; plugin.apply({slots})
      }}
      const root = createRoot(document.getElementById('root')), errors = new Map()
      window.draw = (sid, errorId) => {
        const [entry] = slots.entriesOfSlot(name)
        if (entry.options.id !== 'aiops-input-status' || entry.options.order !== 30) throw Error('wrong dock entry')
        if (!errors.has(errorId)) errors.set(errorId, {op:errorId === 'stop' ? 'stop' : 'send',error:{code:'aiops/submit-uncertain'}})
        const session = {sessionId:sid, promptError:errorId ? errors.get(errorId) : null}
        flushSync(() => root.render(sid ? React.createElement(entry.component, {session,input:{}}) : null))
        return document.body.innerText
      }`},
    bundle: true, jsx: 'automatic', define: {'process.env.NODE_ENV': '"production"'},
    outfile: 'dock.js', write: false,
  })
  const browser = await tools('playwright').chromium.launch()
  try {
    const context = await browser.newContext({offline: true})
    const page = await context.newPage(), issues = []
    page.on('request', request => issues.push(request.url()))
    page.on('pageerror', error => issues.push(error.message))
    await page.setContent('<main id="root"></main>')
    await page.clock.install()
    await page.evaluate(() => {
      window.reads = []
      window.fetch = (url, options) => new Promise(resolve => window.reads.push({url, options, resolve}))
    })
    for (const file of bundle.outputFiles) {
      if (file.path.endsWith('.css')) await page.addStyleTag({content: file.text})
      else await page.addScriptTag({content: file.text})
    }
    await page.addScriptTag({path: client})
    const draw = (sid, error) => page.evaluate(args => window.draw(...args), [sid, error])
    const reads = () => page.evaluate(() => window.reads.length)
    const afterPaint = async () => {
      await page.clock.runFor(40)
      return page.locator('#root').innerText()
    }
    const answer = (index, status, content) => page.evaluate(([index, status, content]) => {
      const items = content ? [{request_id:'controlled', content, created_at:123, state:'uncertain'}] : []
      window.reads[index].resolve(Response.json({items}, {status}))
    }, [index, status, content])
    const button = page.getByRole('button', {name:'核对状态', exact:true})
    const first = 'Session A?', second = 'Session B'
    await draw(first, 'first'); await draw(first, 'first')
    assert.equal(await reads(), 1)
    await answer(0, 200); await button.click()
    await answer(1, 200, 'A 的原问题'); await page.getByText('A 的原问题', {exact:true}).waitFor()
    assert.equal(await page.locator('time').getAttribute('datetime'), '1970-01-01T00:02:03.000Z')
    await draw(first, null); await draw(first, 'stop'); await page.clock.fastForward(2500)
    assert.equal(await reads(), 2)
    await draw(first, 'second'); await draw(first, 'second'); await draw(first, 'third')
    assert.equal(await reads(), 4)
    await answer(3, 409); await page.getByText('暂时无法确认输入状态', {exact:false}).waitFor()
    await answer(2, 200, '拒绝后的旧成功')
    assert.match(await afterPaint(), /暂时无法确认输入状态/)
    assert.equal(await page.locator('time').count(), 0)
    await button.click(); await answer(4, 200, 'A 的已授权内容'); await page.getByText('A 的已授权内容').waitFor()
    await button.click()
    assert.doesNotMatch(await draw(second, 'third'), /A 的已授权内容/)
    assert.equal(await reads(), 7)
    await answer(5, 200, '错 SID 的旧成功')
    assert.equal(await afterPaint(), '核对状态')
    await answer(6, 200, 'B 的原问题')
    await page.getByText('B 的原问题').waitFor()
    await button.click(); await answer(7, 200); await page.locator('time').waitFor({state:'detached'})
    assert.ok(await button.isVisible())
    await button.click(); await draw(null, null); await answer(8, 200, '卸载后的旧成功')
    assert.equal(await afterPaint(), '')
    assert.deepEqual(await page.evaluate(() => window.reads.map(({url, options}) =>
      [url, options.method ?? 'GET', options.credentials, options.cache])),
    [first, first, first, first, first, first, second, second, second].map(sid =>
      ['/api/v1/dsh-web/sessions/' + encodeURIComponent(sid) + '/inputs', 'GET', 'same-origin', 'no-store']))
    assert.deepEqual(issues, [])
  } finally { await browser.close() }
})
