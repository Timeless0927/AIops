// @vitest-environment node
import { readFileSync } from 'node:fs'
import { runInThisContext } from 'node:vm'
import { Context } from '@deepseek-ai/cordis'
import * as Connection from '@deepseek-ai/dsh-client-connection/client'
import * as Gateway from '@deepseek-ai/dsh-api-gateway/client'
import * as Registry from '@deepseek-ai/dsh-typert-registry/client'
import { apply as controllerApply, inject as controllerInject } from '@deepseek-ai/dsh-api-session-controller/client'
import { apply as uploadApply, inject as uploadInject } from '@deepseek-ai/dsh-client-file-upload/client'
import { apply as modulesApply, createClientModuleSystem } from '@deepseek-ai/dsh-client-modules/client'
import { z } from 'zod'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { bootClient } from '../src/boot-client.ts'
import { A, Carrier } from './m2d1-public-fixture.ts'

const folder = process.env.AIOPS_WEB_ACCESS
if (!folder) throw new Error('Set AIOPS_WEB_ACCESS to the absolute path of apps/aiops_dsh_runtime/web_access')
const factoryId = '@aiops/dsh-scoped-connection'
const ids = {
  modules: '@deepseek-ai/dsh-client-modules', registry: '@deepseek-ai/dsh-typert-registry',
  connection: '@deepseek-ai/dsh-client-connection', gateway: '@deepseek-ai/dsh-api-gateway',
  remotes: '@deepseek-ai/dsh-api-remotes', upload: '@deepseek-ai/dsh-client-file-upload',
  controller: '@deepseek-ai/dsh-api-session-controller',
}
const published = JSON.parse(readFileSync(folder+'/boot_barrier/tests/phase-graph.json','utf8'))
const code = readFileSync(folder+'/scoped_connection_client/client.js','utf8')
const contexts: Context[] = []
afterEach(async () => {
  for (const root of contexts.splice(0)) await root.fiber.dispose()
  vi.unstubAllGlobals(); vi.restoreAllMocks()
})

async function bench(mode: 'normal' | 'throw' | 'parked' | 'mount-delay' | 'factory-throw' = 'normal') {
  vi.stubGlobal('location',{origin:'https://platform.example',hostname:'platform.example'})
  const root = new Context(); contexts.push(root)
  const history = new Carrier('history')
  const delay = Promise.withResolvers<void>()
  const entered = Promise.withResolvers<void>()
  const mountDelay=Promise.withResolvers<void>()
  const mountEntered=Promise.withResolvers<void>()
  const retain = vi.fn()
  const firstScoped = vi.fn()
  let setter: ReturnType<typeof vi.spyOn>
  let readyOwners = false
  const codec = { mode: 'strict' as const, typeSymbol: '@fixture#Json', create: () => z.unknown() }
  const descriptors = [
    ['session','list',false,true], ['session','control',true,false],
    ['session','follow',true,true], ['session','page',false,true], ['session','projections',false,true],
    ['commands','execute',false,true], ['subagents','prompt',false,true],
  ].map(([namespace,method,stream,parameter]) => ({
    id:'@fixture/boot#'+namespace+'/'+method,service:namespace,namespace,method,
    invocation:{kind:'direct'},cancellation:{parameter:'signal'},
    parameters:parameter?[{name:'request',wire:'request',source:'json',codec}]:[],
    ...(stream?{mode:'stream'}:{}),result:codec,
  }))
  const exports: Record<string, unknown> = {
    [ids.modules]: {apply:modulesApply,inject:['loader']},
    [ids.registry]: Registry,
    [ids.connection]: {apply:ctx => Connection.installConnection(ctx,{
      interactions:'answer',transport:{rpc:history.rpc},location:{hostname:'platform.example'},
    })},
    [ids.gateway]: Gateway,
    [ids.remotes]: {inject:['remote'],apply:async ctx => {
      entered.resolve()
      await delay.promise
      if(mode==='throw') throw new Error('descriptor owner failed')
      await ctx.remote.$mount({package:'@fixture/boot',descriptors})
      readyOwners=true
    }},
    [ids.upload]: {apply:uploadApply,inject:uploadInject},
    [ids.controller]: {inject:controllerInject,apply:ctx => {
      controllerApply(ctx)
      setter=vi.spyOn(ctx.sessions,'setConnectionFactory')
      if(mode==='factory-throw') setter.mockImplementation(()=>{throw new Error('factory install failed')})
    }},
    '@fixture/navigation': {inject:['sessions'],apply:async ctx => {
      expect(readyOwners).toBe(true)
      await ctx.sessions.refresh()
      retain()
      const ref=ctx.sessions.retain(A,{source:'controllerOperation'})
      try {
        const binding=await ref.ready
        firstScoped(binding.ctx.get('connection')!==root.get('connection'))
      } finally {ref.release()}
    }},
    '@fixture/agent-consumer': {inject:['sessions'],apply:ctx => {
      expect(readyOwners).toBe(true)
      expect(setter).toHaveBeenCalledOnce()
    }},
  }
  if(mode==='parked') exports[ids.remotes]={inject:['missing-descriptor-owner'],apply(){}}
  const entries=[...published.entries,{id:'@fixture/navigation',url:'navigation.js',rev:'r1'},
    {id:'@fixture/agent-consumer',url:'agent.js',rev:'r1'}]
  const graph={rev:'m2d1',entries,batches:[{phase:'application',url:'all.js',rev:'r1',entries:entries.map(r=>r.id)}]}
  const target:any={mode:'queue',pendingQueue:[],load(r){target.pendingQueue.push(r)}}
  // Only replace the physical seam; original installConnection/Remote/factory remain.
  const scopedInstall=vi.fn((ctx,options)=>{
    expect(options.transport.fetch).toBeTypeOf('function')
    Connection.installConnection(ctx,{...options,transport:{rpc:new Carrier('scoped').rpc}})
  })
  for(const [id,value] of Object.entries(exports)) target.load({id,factory:()=>value})
  const modules=createClientModuleSystem(target,{id:'@fixture/bootstrap',exports:{}},{
    boot:graph,staticModules:{
      ...exports,
      '@deepseek-ai/dsh-client-connection/client':{...Connection,installConnection:scopedInstall},
      '@deepseek-ai/dsh-api-gateway/client':Gateway,
      '@deepseek-ai/dsh-typert-registry/client':Registry,
    },
    loadBundle:async()=>{
      mountEntered.resolve()
      if(mode==='mount-delay') await mountDelay.promise
      const before=Object.getOwnPropertyDescriptor(globalThis,'window')
      Object.defineProperty(globalThis,'window',{configurable:true,value:{__ModuleLoader__:target}})
      try {runInThisContext(code)}
      finally {if(before) Object.defineProperty(globalThis,'window',before);else Reflect.deleteProperty(globalThis,'window')}
    },
  })
  return {root,delay,entered,mountDelay,mountEntered,retain,firstScoped,modules,scopedInstall,get setter(){return setter!},graph}
}

describe('AIOps boot factory barrier',()=>{
  it('delays consumers until real M2d activation; first retain scoped; sync keeps one setter',async()=>{
    const b=await bench('mount-delay')
    const running=bootClient({ctx:b.root,modules:b.modules,manifest:b.modules.manifest,aiopsScopedConnection:true})
    await b.entered.promise
    expect(b.retain).not.toHaveBeenCalled()
    b.delay.resolve()
    await b.mountEntered.promise
    await vi.waitFor(()=>expect(b.root.get('sessions')).toBeDefined())
    expect(b.retain).not.toHaveBeenCalled()
    for(const name of Object.values(ids)) {
      expect([...b.root.loader.entries()].find(e=>e.options.name===name)?.fiber?.state).toBe(2)
    }
    b.mountDelay.resolve()
    await running
    expect(b.retain).toHaveBeenCalledOnce()
    expect(b.firstScoped).toHaveBeenCalledWith(true)
    expect(b.setter).toHaveBeenCalledOnce()
    expect(b.scopedInstall).toHaveBeenCalledOnce()
    expect([...b.root.loader.entries()].filter(e=>e.options.name===factoryId)).toHaveLength(1)
    await b.modules.entries.sync(b.graph)
    expect(b.setter).toHaveBeenCalledOnce()
  })
  it.each(['throw','parked','factory-throw'] as const)('fails closed for %s prerequisite without starting consumers',async mode=>{
    const b=await bench(mode)
    const error=vi.spyOn(b.root.logger,'error').mockImplementation(()=>{})
    b.delay.resolve()
    await expect(bootClient({ctx:b.root,modules:b.modules,manifest:b.modules.manifest,aiopsScopedConnection:true})).rejects.toThrow(/did not activate/)
    expect(b.retain).not.toHaveBeenCalled()
    expect([...b.root.loader.entries()].some(e=>e.options.name==='@fixture/navigation')).toBe(false)
    expect(b.scopedInstall).not.toHaveBeenCalled()
    error.mockRestore()
  })
  it('rejects missing or consumer-contaminated prerequisites before creating any entry',async()=>{
    for(const kind of ['missing','consumer'] as const) {
      const b=await bench()
      if(kind==='missing') {
        b.modules.manifest.modules=b.modules.manifest.modules.filter(row=>row.id!==ids.upload)
      } else {
        b.modules.manifest.modules.find(row=>row.id===ids.controller)!.inject.push('@fixture/navigation')
      }
      await expect(bootClient({ctx:b.root,modules:b.modules,manifest:b.modules.manifest,aiopsScopedConnection:true})).rejects.toThrow(/AIOps boot: (missing|unexpected) prerequisite/)
      expect([...b.root.loader.entries()]).toHaveLength(0)
      expect(b.retain).not.toHaveBeenCalled()
    }
  })

})
