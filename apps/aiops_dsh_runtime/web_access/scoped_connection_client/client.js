// Session reference ownership stays in the original Controller.
window.__ModuleLoader__.load({id:'@aiops/dsh-scoped-connection',factory:require=>{
  const {installConnection}=require('@deepseek-ai/dsh-client-connection/client')
  const Gateway=require('@deepseek-ai/dsh-api-gateway/client')
  const Registry=require('@deepseek-ai/dsh-typert-registry/client')
  return {inject:['sessions','typert','loader'],apply(ctx) {
    let takeAttachments
    ctx.provide('aiopsScopedPrompt', {bind(take) {
      if(takeAttachments) throw new Error('Scoped prompt attachment owner already bound')
      takeAttachments=take
      return ()=>{takeAttachments=()=>{throw new Error('附件模块已停用，请刷新页面')}}
    }})
    // Register synchronously before the application's first UI retain.
    ctx.sessions.setConnectionFactory(async ({sessionId,ctx:scope})=>{
      if(!sessionId||sessionId==='.'||sessionId==='..') throw new Error('Invalid Session scope')
      const base='/dsh/session/'+encodeURIComponent(sessionId)+'/'
      const local=scope.isolate('typert')
      let registry,gateway,consumer,cleanup
      const dispose=()=>cleanup??=(async()=>{
        try { await consumer?.dispose() }
        finally { try { await gateway?.dispose() } finally { await registry?.dispose() } }
      })()
      try {
        registry=local.plugin(Registry)
        await registry
        const agent=ctx.typert.contexts.getClient('agent')
        if(agent) local.get('typert').contexts.registerClient('agent',agent)
        installConnection(local,{
          interactions:'answer',location:{hostname:location.hostname},
          transport:{
            streamBaseUrl:new URL(base,location.origin).href,
            fetch:(input,init)=>{
              const path=String(input)
              if(path==='api/session/prompt' && takeAttachments) {
                const envelope=JSON.parse(init.body)
                const request=envelope.payload.args.request
                try {
                  if(sessionId!==request.sessionId || Object.hasOwn(request,'attachment_ids')) throw new Error('会话或附件请求不匹配')
                  request.attachment_ids=takeAttachments(sessionId,request)
                } catch(error) {
                  return Promise.resolve(Response.json({type:'server-response',rpcId:envelope.rpcId,result:{ok:false,
                    error:{code:'aiops/attachment-not-ready',message:error.message,details:{}}}}))
                }
                init={...init,body:JSON.stringify(envelope)}
              }
              const scoped=path==='api/session/page'||path==='api/session/projections'
              return globalThis.fetch((scoped?base:'/dsh/')+path,
                {...init,credentials:'same-origin',cache:'no-store'})
            },
          },
        })
        gateway=local.plugin({apply:Gateway.apply,inject:Gateway.inject})
        await gateway
        // Copy public descriptors, not Remote or Controller implementations.
        const groups=new Map()
        for(const descriptor of ctx.typert.remotes.list()) {
          if(!['session','commands','subagents'].includes(descriptor.namespace)) continue
          const pkg=descriptor.id.split('#')[0]
          const descriptors=groups.get(pkg)??[]
          descriptors.push(descriptor);groups.set(pkg,descriptors)
        }
        const methods=new Set([...groups.values()].flat().map(d=>d.namespace+'/'+d.method))
        for(const method of ['control','follow','page','projections']) {
          if(!methods.has('session/'+method)) throw new Error('Missing Session descriptor: '+method)
        }
        for(const [pkg,descriptors] of groups) await gateway.ctx.get('remote').$mount({package:pkg,descriptors})
        let remote
        const namespaces=[...new Set([...groups.values()].flat().map(d=>'remote.'+d.namespace))]
        consumer=local.plugin({inject:['remote',...namespaces],apply:child=>{remote=child.remote}})
        await consumer
        return {remote,connection:local.get('connection'),ready:Promise.resolve(),dispose}
      } catch(error) {
        await dispose()
        throw error
      }
    })
  }}
}})
