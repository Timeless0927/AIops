// @vitest-environment node
import { afterEach, describe, expect, it, vi } from 'vitest'
import { createClientModuleSystem } from '@deepseek-ai/dsh-client-modules/client'
import { bootClient } from '../src/boot-client.ts'
import { AppWebEntry } from '../src/boot.ts'

// Page rendering is outside this source phase. Only boot's option handoff is observed.
vi.mock('../src/boot-page.ts',()=>({BootPage:class{
  setTotal(){} setState(){} fail(){} dispose(){}
}}))
vi.mock('../src/seed.ts',()=>({getStaticModules:()=>({})}))
vi.mock('../src/mount.ts',()=>({mountClient:async()=>{}}))
vi.mock('../src/window-drag/recall.ts',()=>({installWindowDragRecall:()=>()=>{}}))
vi.mock('../src/boot-client.ts',()=>({bootClient:vi.fn()}))

afterEach(()=>{vi.unstubAllGlobals();vi.clearAllMocks()})

describe('AppWebEntry AIOps option handoff',()=>{
  it.each([undefined,false,true])('forwards opt-in=%s without changing default module/Loader ownership',async opt=>{
    if(opt!==undefined) vi.stubGlobal('__AIOPS_DSH_SCOPED_CONNECTION__',opt)
    const graph={rev:'empty',entries:[],batches:[]}
    const target:any={mode:'queue',pendingQueue:[],load(){}}
    target.create=options=>createClientModuleSystem(target,{id:'bootstrap',exports:{}},options)
    vi.stubGlobal('__ModuleLoader__',target)
    vi.stubGlobal('__DSH_BOOT__',graph)
    const entry=new AppWebEntry({ownerDocument:{}} as HTMLElement)
    try {
      await entry.run()
      expect(bootClient).toHaveBeenCalledOnce()
      const call=vi.mocked(bootClient).mock.calls[0]![0]
      expect(call.aiopsScopedConnection).toBe(opt===true)
      expect(call.modules.manifest).toBe(call.manifest)
      expect(call.ctx).toBeDefined()
    } finally {await entry.dispose()}
  })
})
