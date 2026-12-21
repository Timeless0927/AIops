import assert from 'node:assert/strict'
import {createRequire} from 'node:module'
import {fileURLToPath} from 'node:url'
import {test} from 'node:test'

const tools = createRequire(new URL('../apps/aiops_console_web/package.json', import.meta.url))
const client = fileURLToPath(new URL('../apps/aiops_dsh_runtime/web_access/attachment_client/client.js', import.meta.url))
const source = process.env.AIOPS_TEST_DSH_SOURCE ?? '/tmp/aiops-dsh-web-m2d2-source1'
const bundle = await tools('esbuild').build({stdin:{resolveDir:source,contents:`
  import React from 'react'
  import {createRoot} from 'react-dom/client'
  import {flushSync} from 'react-dom'
  import {Button} from './packages/client/ui-primitives/src/Button.tsx'
  import {SlotCore} from './packages/client/ui-slots/src/index.ts'
  const slots = new SlotCore(), seat='conversation.input.attachments', panel='sidebar.right.pane.tab'
  slots.register({name:'root', children:{[seat]:{kind:'single',scope:'session-maybe'},[panel]:{kind:'keyed',scope:'session'}}}, () => null)
  slots.register({name:seat}, () => {throw Error('native attachment rail won the slot')})
  slots.inject = (_name, mount) => mount()
  const root=createRoot(document.querySelector('#root')), bindings = new Map()
  let foreground, opened, definition, take
  function draw() {
    const render = name => {
      const entry = slots.entriesOfSlot(name)[0]
      if (name === panel && entry.options.key !== definition.id) throw Error('incorrect tab registration')
      return React.createElement(entry.component,{sessionId:foreground})
    }
    flushSync(() => root.render(React.createElement(React.Fragment,null, React.createElement('div',{'data-composer-card':''},
      React.createElement('input',{type:'file','aria-label':'native',onChange:() => window.nativeIntake++}), render(seat)), opened && render(panel))))
  }
  window.__AIOPS_DSH_SCOPED_CONNECTION__ = true
  window.__ModuleLoader__ = {load(entry) {entry.factory(id => ({react:React,'@deepseek-ai/dsh-client-ui-primitives':{Button}})[id]).apply({
    slots, effect:mount => mount(), sessions:{binding:sid => bindings.get(sid)},
    aiopsScopedPrompt:{bind:owner => {take=owner}}, sidebarRightTabs:{register:type => {definition=type}},
    sidebarRight:{mounted:{getSnapshot:() => foreground},openTab:kind => {if(kind !== definition.kind) throw Error('incorrect tab kind'); opened=true; draw()}}})}}
  window.nativeIntake=0
  window.show = sid => {
    if (!bindings.has(sid)) {
      const pendingSubmissions=[], listeners=new Set()
      bindings.set(sid,{session:{getSnapshot:() => ({pendingSubmissions}),subscribe:fn => {listeners.add(fn);return () => listeners.delete(fn)}},
        begin(requestId) {pendingSubmissions.push({requestId}); for (const fn of listeners) fn()}})
    }
    foreground=sid; opened=false; draw()
  }
  window.begin = key => bindings.get(foreground).begin(key)
  window.consume = (sid,requestId,content = [{type:'text',text:'read'}]) => take(sid,{sessionId:sid,requestId,mode:'queue',content})
`}, bundle:true,jsx:'automatic',define:{'process.env.NODE_ENV':'"production"'},outfile:'fixture.js',write:false})

const platform = '/api/v1/chat/sessions/chat-A/attachments'
const file = {name:'check.txt',mimeType:'text/plain',buffer:Buffer.from('测试 TXT\n')}
const row = (id, fields = {}) => ({id,filename:id+'.txt',status:'ready',session_id:'chat-A',
  input_id:null,message_id:null,content_type:'text/plain',...fields})

async function bench(actions, handle) {
  const browser = await tools('playwright').chromium.launch()
  try {
    const context = await browser.newContext({offline:true}), page = await context.newPage(), requests = [], issues = []
    const origin = 'https://gateway.test'
    await context.addCookies([{name:'session',value:'fixture',url:origin}])
    page.on('pageerror',error => issues.push(error.message))
    await context.route('**/*', async route => {
      const req = route.request(), url = new URL(req.url()), path = url.pathname
      if (url.origin === origin && path === '/') return route.fulfill({contentType:'text/html',body:'<!doctype html><main id="root"></main>'})
      const http = {path, method:req.method(),headers:await req.allHeaders(),bytes:req.postDataBuffer()}
      requests.push(http)
      if (url.origin !== origin || !http.headers.cookie?.includes('session=fixture')) return route.fulfill({status:401,json:{}})
      if (http.method !== 'GET' && http.headers['x-csrf-token'] !== 'fixture-token') return route.fulfill({status:403,json:{}})
      if (path === '/auth/csrf') return route.fulfill({json:{csrf_token:'fixture-token'}})
      if (path.startsWith('/api/v1/dsh-web/sessions/') && path.endsWith('/chat-link')) return route.fulfill({
        json:{chat_session_id:path.includes('native-A/') ? 'chat-A' : 'chat-B'}})
      const result = await handle(http)
      if (!result) issues.push(http.method+' '+path)
      return route.fulfill(result ?? {status:404,json:{}})
    })
    const load = async () => {
      await page.goto(origin)
      for (const item of bundle.outputFiles) {
        if (item.path.endsWith('.css')) await page.addStyleTag({content:item.text})
        else await page.addScriptTag({content:item.text})
      }
      await page.addScriptTag({path:client})
      await page.evaluate(() => window.show('native-A'))
    }
    await load(); await actions(page,requests,load); assert.deepEqual(issues,[])
  } finally {await browser.close()}
}
const begin = (page,key) => page.evaluate(key => window.begin(key),key)
const take = (page,key,sid='native-A') => page.evaluate(([sid,key]) => window.consume(sid,key),[sid,key])
const upload = async (page, candidate = file) => {
  const chooser = page.waitForEvent('filechooser'); await page.getByRole('button',{name:'添加附件'}).click(); await (await chooser).setFiles(candidate)
}

test('authorized binary upload, one frozen selection, draft removal, grouped download and read-only reload', async () => {
  const rows = [row('draft'),row('first',{input_id:'input-1'}),row('second',{input_id:'input-1'}),row('legacy',{message_id:'old'})]
  let finish, entered
  const uploading = new Promise(resolve => {entered = resolve})
  await bench(async (page,requests,load) => {
    await upload(page); await uploading
    await begin(page,'early'); finish(); await page.getByText('check.txt · ready',{exact:true}).first().waitFor({state:'attached'})
    await assert.rejects(take(page,'early'))
    await begin(page,'once'); assert.deepEqual(await take(page,'once'),['new'])
    await assert.rejects(take(page,'once')); await begin(page,'uncertain'); await assert.rejects(take(page,'uncertain'))
    rows.find(item => item.id === 'new').input_id = 'input-2'
    await page.getByRole('button',{name:'刷新附件',exact:true}).click()
    const selector = page.getByRole('combobox')
    await selector.selectOption('draft'); await begin(page,'changed'); await page.getByRole('button',{name:'移除选择'}).click()
    await assert.rejects(take(page,'changed'))
    await selector.selectOption('draft'); await page.getByRole('button',{name:'删除草稿'}).click()
    await page.getByRole('option',{name:'draft.txt · ready'}).waitFor({state:'detached'})
    assert.deepEqual(await selector.locator('option').allTextContents(),['选择草稿'])
    await page.getByRole('button',{name:'会话附件'}).click()
    await page.getByRole('heading',{name:'input-1',exact:true}).waitFor()
    const group = page.locator('section').filter({has:page.getByRole('heading',{name:'input-1',exact:true})}).last()
    assert.equal(await group.getByRole('button',{name:/下载/}).count(),2)
    await page.getByRole('button',{name:'下载 first.txt'}).click(); await page.getByText('first.txt：not_found').waitFor()
    const saved = page.waitForEvent('download'); await page.getByRole('button',{name:'下载 check.txt'}).click()
    assert.equal((await saved).suggestedFilename(),'check.txt')
    const writes = requests.filter(http => http.method !== 'GET')
    assert.deepEqual(writes.map(http => [http.method,http.path]),[['POST',platform],['PUT',platform+'/new/content'],['DELETE',platform+'/draft']])
    const reserve = JSON.parse(writes[0].bytes), removal = JSON.parse(writes[2].bytes)
    assert.deepEqual(reserve,{idempotency_key:reserve.idempotency_key,filename:file.name,size:file.buffer.length,content_type:'text/plain'})
    assert.deepEqual(writes[1].bytes,file.buffer)
    assert.equal(writes[1].bytes.length,reserve.size)
    const keys = [reserve.idempotency_key,writes[1].headers['x-idempotency-key'],removal.idempotency_key]
    assert.ok(keys.every(Boolean)); assert.equal(new Set(keys).size,3)
    const prior = requests.length; await load(); await page.getByRole('button',{name:'添加附件',disabled:false}).waitFor()
    assert.deepEqual(requests.slice(prior).map(http => http.path),['/api/v1/dsh-web/sessions/native-A/chat-link',platform])
    assert.ok(requests.slice(prior).every(http => http.method === 'GET'))
  }, async ({path,method}) => {
    if (path === platform && method === 'GET') return {json:{attachments:rows}}
    if (path === platform && method === 'POST') { const item = row('new',{status:'pending',filename:file.name}); rows.push(item); return {json:{attachment:item}} }
    if (path === platform+'/new/content') {
      entered(); await new Promise(resolve => {finish=resolve}); const item = rows.at(-1); item.status='ready'; return {json:{attachment:item}}
    }
    if (path === platform+'/draft' && method === 'DELETE') {rows.shift(); return {json:{deleted:true,attachment_id:'draft'}}}
    if (path === platform+'/first/download') return {status:404,json:{error:{code:'not_found'}}}
    if (path === platform+'/new/download') return {contentType:'text/plain',body:file.buffer}
  })
})

const imageRow = (id, fields = {}) => row(id,{filename:id+'.png',content_type:'image/png',...fields})
const group = (page,input) => page.getByRole('heading',{name:input,exact:true}).locator('..')
const deliveryPath = input => '/api/v1/chat/sessions/chat-A/analysis/inputs/'+encodeURIComponent(input)+'/image-delivery'

for (const [extension,mimeType] of [['png','image/png'],['jpeg','image/jpeg'],['webp','image/webp']])
test('platform image upload freezes one ready selection for the original prompt: '+extension, async () => {
  const candidate = {name:'picture.'+extension,mimeType,buffer:Buffer.from('fixture image bytes')}
  let finish,entered
  const uploading = new Promise(resolve => {entered=resolve})
  await bench(async (page,requests) => {
    await upload(page,candidate); await uploading
    await begin(page,'before-ready'); await assert.rejects(take(page,'before-ready'))
    finish(); await page.getByText(candidate.name+' · ready',{exact:true}).first().waitFor({state:'attached'})
    for (const type of ['image','file']) {
      await begin(page,'native-'+type)
      await assert.rejects(page.evaluate(type => window.consume('native-A','native-'+type,[{type}]),type))
    }
    await begin(page,'image-once'); assert.deepEqual(await take(page,'image-once'),['picture'])
    await assert.rejects(take(page,'image-once')); await begin(page,'no-repeat'); await assert.rejects(take(page,'no-repeat'))
    const writes = requests.filter(http => http.method !== 'GET')
    assert.deepEqual(writes.map(http => [http.method,http.path]),[['POST',platform],['PUT',platform+'/picture/content']])
    const reserved = JSON.parse(writes[0].bytes)
    assert.deepEqual(reserved,{filename:candidate.name,content_type:mimeType,size:candidate.buffer.length,idempotency_key:reserved.idempotency_key})
    assert.deepEqual(writes[1].bytes,candidate.buffer)
    assert.equal(writes[1].headers['content-type'],'application/octet-stream')
    assert.ok(reserved.idempotency_key && writes[1].headers['x-idempotency-key'])
    assert.notEqual(reserved.idempotency_key,writes[1].headers['x-idempotency-key'])
    assert.equal(requests.filter(http => http.path.endsWith('/image-delivery')).length,0)
  }, async ({path,method}) => {
    if (path === platform && method === 'GET') return {json:{attachments:[]}}
    if (path === platform && method === 'POST') return {json:{attachment:imageRow('picture',{status:'pending',filename:candidate.name,content_type:mimeType})}}
    if (path === platform+'/picture/content') {
      entered(); await new Promise(resolve => {finish=resolve})
      return {json:{attachment:imageRow('picture',{filename:candidate.name,content_type:mimeType})}}
    }
  })
})

test('invalid image choices and server non-ready outcomes never produce attachment IDs', async () => {
  let status='pending'
  await bench(async (page,requests) => {
    for (const candidate of [
      {name:'picture.gif',mimeType:'image/gif',buffer:Buffer.from('gif')},
      {name:'picture.png',mimeType:'image/jpeg',buffer:Buffer.from('mismatch')},
      {name:'png',mimeType:'image/png',buffer:Buffer.from('no extension')},
      {name:'empty.webp',mimeType:'image/webp',buffer:Buffer.alloc(0)},
    ]) {
      await upload(page,candidate); await page.getByRole('status').getByText(/仅支持一份非空/).waitFor()
      await begin(page,candidate.name); await assert.rejects(take(page,candidate.name))
      await page.getByRole('button',{name:'移除选择'}).click()
    }
    assert.ok(requests.every(http => http.method === 'GET'))
    for (status of ['pending','failed','rejected']) {
      await upload(page,{name:'picture.png',mimeType:'image/png',buffer:Buffer.from('png')})
      await page.getByRole('status').getByText('fixture_'+status,{exact:true}).waitFor()
      await begin(page,status); await assert.rejects(take(page,status))
      await page.getByRole('button',{name:'移除选择'}).click()
    }
    assert.equal(requests.filter(http => http.method === 'POST').length,3)
    assert.equal(requests.filter(http => http.method === 'PUT').length,3)
    assert.equal(requests.filter(http => http.path.endsWith('/image-delivery')).length,0)
  }, async ({path,method}) => {
    if (path === platform && method === 'GET') return {json:{attachments:[]}}
    if (path === platform && method === 'POST') return {json:{attachment:imageRow('picture',{filename:'picture.png',status:'pending'})}}
    if (path === platform+'/picture/content') return {json:{attachment:imageRow('picture',{filename:'picture.png',status,rejection_code:'fixture_'+status})}}
  })
})

test('bound image groups read only their exact input and display all four server states', async () => {
  const receipts = new Map([
    ['old/旧?input',{state:'unknown',error_code:'image_delivery_incomplete'}],
    ['new-complete',{state:'complete',error_code:null}],
    ['unsettled',{state:'pending',error_code:null}],
    ['failed-input',{state:'failed',error_code:'model_request_too_large'}],
  ])
  const rows = [...receipts.keys()].map((input_id,i) => imageRow('image-'+i,{input_id}))
  rows.push(imageRow('same-input',{input_id:'old/旧?input'}),row('text',{input_id:'text-input'}),imageRow('draft'),imageRow('legacy',{message_id:'legacy'}))
  await bench(async (page,requests) => {
    await page.getByRole('button',{name:'会话附件'}).click()
    await group(page,'text-input').waitFor()
    assert.equal(await page.getByRole('button',{name:'核对图片投递'}).count(),4)
    assert.equal(await group(page,'text-input').getByRole('button',{name:'核对图片投递'}).count(),0)
    assert.equal(requests.filter(http => http.path.endsWith('/image-delivery')).length,0)
    for (const [input,delivery] of receipts) {
      await group(page,input).getByRole('button',{name:'核对图片投递'}).click()
      const shown = group(page,input).getByRole('status')
      await shown.getByText(new RegExp('（'+delivery.state+'）')).waitFor()
      if (delivery.error_code) assert.ok((await shown.innerText()).includes(delivery.error_code))
      assert.equal(await page.getByText(/图片投递：/).count(),1)
    }
    assert.deepEqual(requests.filter(http => http.path.endsWith('/image-delivery')).map(http => http.path),[...receipts.keys()].map(deliveryPath))
    assert.ok(requests.every(http => http.method === 'GET'))
    await page.getByRole('button',{name:'刷新已发送附件'}).click()
    await group(page,'text-input').waitFor()
    assert.equal(await page.getByText(/图片投递：/).count(),0)
    assert.equal(requests.filter(http => http.path.endsWith('/image-delivery')).length,4)
  }, async ({path}) => {
    if (path === platform) return {json:{attachments:rows}}
    const entry = [...receipts].find(([input]) => path === deliveryPath(input))
    if (entry) return {json:{input_id:entry[0],image_delivery:entry[1]}}
  })
})

test('a late receipt cannot overwrite another input or a switched SID', async () => {
  let finish,entered,delayed='A'
  let pending = new Promise(resolve => {entered=resolve})
  const rows = [imageRow('a',{input_id:'A'}),imageRow('b',{input_id:'B'})]
  await bench(async (page,requests) => {
    await page.getByRole('button',{name:'会话附件'}).click()
    await group(page,'A').getByRole('button',{name:'核对图片投递'}).click(); await pending
    await group(page,'B').getByRole('button',{name:'核对图片投递'}).click()
    await group(page,'B').getByText(/（complete）/).waitFor()
    finish(); await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))
    assert.equal(await group(page,'A').getByRole('status').count(),0)
    delayed='B'; pending=new Promise(resolve => {entered=resolve})
    await group(page,'B').getByRole('button',{name:'核对图片投递'}).click(); await pending
    await page.evaluate(() => window.show('native-B')); finish()
    await page.getByRole('option',{name:'only-B.png · ready'}).waitFor({state:'attached'})
    await page.getByRole('button',{name:'会话附件'}).click()
    await page.getByRole('button',{name:'刷新已发送附件'}).waitFor()
    assert.equal(await page.getByRole('heading').count(),0)
    assert.equal(await page.getByText(/图片投递：/).count(),0)
    assert.ok(!(await page.locator('body').innerText()).includes('a.png'))
    assert.ok(requests.every(http => http.method === 'GET'))
  }, async ({path}) => {
    if (path === platform) return {json:{attachments:rows}}
    if (path === platform.replace('chat-A','chat-B')) return {json:{attachments:[imageRow('only-B',{session_id:'chat-B'})]}}
    const input = ['A','B'].find(input => path === deliveryPath(input))
    if (input) {
      if (input === delayed) {entered(); await new Promise(resolve => {finish=resolve})}
      return {json:{input_id:input,image_delivery:{state:'complete',error_code:null}}}
    }
  })
})

test('denied or mismatched receipts clear previous content without inventing failed', async () => {
  let response
  const rows = [imageRow('visible-image',{input_id:'exact'})]
  await bench(async (page,requests) => {
    await page.getByRole('button',{name:'会话附件'}).click()
    for (const rejected of [
      {status:403,json:{error:{code:'forbidden'}}},
      {json:{input_id:'another-input',image_delivery:{state:'failed',error_code:null}}},
      {json:{input_id:'exact',image_delivery:{state:'completed',error_code:null}}},
      {json:{input_id:'exact',image_delivery:{state:'failed',error_code:{private:'invalid'}}}},
    ]) {
      response={json:{input_id:'exact',image_delivery:{state:'complete',error_code:null}}}
      await group(page,'exact').getByRole('button',{name:'核对图片投递'}).click()
      await group(page,'exact').getByText(/（complete）/).waitFor()
      response=rejected
      await group(page,'exact').getByRole('button',{name:'核对图片投递'}).click()
      await page.getByRole('status').getByText(/forbidden|回执不匹配/).waitFor()
      assert.equal(await page.getByRole('heading').count(),0)
      assert.equal(await page.getByText(/图片投递：/).count(),0)
      assert.ok(!(await page.locator('body').innerText()).includes('visible-image.png'))
      await page.getByRole('button',{name:'刷新已发送附件'}).click()
      await group(page,'exact').waitFor()
    }
    assert.ok(requests.every(http => http.method === 'GET'))
  }, async ({path}) => {
    if (path === platform) return {json:{attachments:rows}}
    if (path === deliveryPath('exact')) return response
  })
})

test('image delivery rejects coerced states and non-closed DTOs and stops reading', async () => {
  let response
  const valid = {input_id:'exact',image_delivery:{state:'complete',error_code:null}}
  await bench(async (page,requests) => {
    await page.getByRole('button',{name:'会话附件'}).click()
    for (const invalid of [
      {...valid,image_delivery:{state:['complete'],error_code:null}},
      {...valid,extra:'reject'},
      {...valid,image_delivery:{state:'complete',error_code:null,extra:'reject'}},
      {...valid,image_delivery:[]},
      null,
      [],
    ]) {
      response=valid
      await group(page,'exact').getByRole('button',{name:'核对图片投递'}).click()
      await group(page,'exact').getByText(/（complete）/).waitFor()
      response=invalid
      await group(page,'exact').getByRole('button',{name:'核对图片投递'}).click()
      await page.waitForFunction(() => /图片投递回执不匹配|图片投递：/.test(document.body.innerText))
      assert.equal(await page.getByText(/图片投递：/).count(),0,'invalid DTO must not display complete or a fabricated failed')
      await page.getByText('图片投递回执不匹配',{exact:true}).waitFor()
      assert.equal(await page.getByRole('heading').count(),0)
      assert.equal(await page.getByRole('button',{name:'核对图片投递'}).count(),0)
      assert.ok(!(await page.locator('body').innerText()).includes('visible-image.png'))
      const count=requests.length
      await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))
      assert.equal(requests.length,count,'rejected DTO must not trigger further reads')
      await page.getByRole('button',{name:'刷新已发送附件'}).click()
      await group(page,'exact').waitFor()
    }
    assert.ok(requests.every(http => http.method === 'GET'))
  }, async ({path}) => {
    if (path === platform) return {json:{attachments:[imageRow('visible-image',{input_id:'exact'})]}}
    if (path === deliveryPath('exact')) return {contentType:'application/json',body:JSON.stringify(response)}
  })
})

test('outside-card file drop blocks the foreground draft until explicit removal and preserves plain-text paste', async () => {
  await bench(async (page,requests) => {
    await page.getByRole('button',{name:'添加附件',disabled:false}).waitFor()
    const before = requests.length
    assert.equal(await page.getByRole('button',{name:'移除选择'}).count(),0)
    assert.equal(await page.evaluate(() => {
      const transfer = new DataTransfer(); transfer.items.add(new File(['note'],'notes.txt',{type:'text/plain'}))
      return document.body.dispatchEvent(new DragEvent('drop',{dataTransfer:transfer,bubbles:true,cancelable:true}))
    }),false)
    await begin(page,'outside-drop'); await assert.rejects(take(page,'outside-drop'),/附件/)
    assert.match(await page.getByRole('status').innerText(),/拖放已禁用/)
    assert.equal(await page.evaluate(() => window.nativeIntake),0)
    await page.getByRole('button',{name:'移除选择'}).click()
    const pasted = await page.getByLabel('native').evaluate(input => {
      const data = new DataTransfer(); data.setData('text/plain','ordinary text')
      let received
      input.addEventListener('paste',event => {received = event.clipboardData.getData('text/plain')},{once:true})
      const allowed = input.dispatchEvent(new ClipboardEvent('paste',{clipboardData:data,bubbles:true,cancelable:true}))
      return {allowed,received}
    })
    assert.deepEqual(pasted,{allowed:true,received:'ordinary text'})
    await begin(page,'text-only'); assert.deepEqual(await take(page,'text-only'),[])
    assert.equal(requests.length,before)
  }, async ({path,method}) => path === platform && method === 'GET' ? {json:{attachments:[]}} : undefined)
})

for (const candidate of [file,{name:'late.png',mimeType:'image/png',buffer:Buffer.from('png')}])
test('native intake cannot bypass the platform; late reserve stays in its SID: '+candidate.name, async () => {
  let finish,entered
  const reserving = new Promise(resolve => {entered=resolve})
  await bench(async (page,requests) => {
    await page.getByRole('button',{name:'添加附件'}).waitFor()
    const native = page.getByLabel('native')
    await native.setInputFiles({name:'pic.png',mimeType:'image/png',buffer:Buffer.from('png')})
    for (const type of ['paste','drop']) {
      assert.equal(await native.evaluate((input,type) => {
        const data = new DataTransfer(); data.items.add(new File(['abc'],'pic.png',{type:'image/png'}))
        const event = type === 'paste' ? new ClipboardEvent(type,{clipboardData:data,bubbles:true,cancelable:true}) :
          new DragEvent(type,{dataTransfer:data,bubbles:true,cancelable:true})
        return input.dispatchEvent(event)
      },type),false)
    }
    assert.equal(await page.evaluate(() => window.nativeIntake),0)
    await begin(page,'blocked'); await assert.rejects(take(page,'blocked'))
    assert.ok(requests.every(http => http.method === 'GET'))
    await page.getByRole('button',{name:'移除选择'}).click(); await upload(page,candidate); await reserving
    await begin(page,'old'); await page.evaluate(() => window.show('native-B')); finish()
    await page.getByRole('option',{name:'B-only.txt · ready'}).waitFor({state:'attached'})
    await assert.rejects(take(page,'old')); await assert.rejects(take(page,'old','native-B'))
    assert.ok(!(await page.locator('body').innerText()).includes(candidate.name))
    assert.equal(requests.filter(http => http.method === 'PUT').length,0)
    await page.getByRole('combobox').selectOption('B-only'); await begin(page,'new')
    assert.deepEqual(await take(page,'new','native-B'),['B-only'])
  }, async ({path,method}) => {
    if (path === platform && method === 'GET') return {json:{attachments:[]}}
    if (path === platform && method === 'POST') {entered(); await new Promise(resolve => {finish=resolve}); return {json:{attachment:row('late',{status:'pending',filename:candidate.name,content_type:candidate.mimeType})}}}
    if (path === platform.replace('chat-A','chat-B')) return {json:{attachments:[row('B-only',{session_id:'chat-B'})]}}
  })
})
