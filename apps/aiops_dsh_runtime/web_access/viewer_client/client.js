// Minimal navigation in the original shell's extension slot. Conversation rendering stays upstream.
window.__ModuleLoader__.load({id:'@aiops/dsh-viewer-navigation',factory:require=>{
  const React=require('react')
  return {inject:['slots','uiWorkspace','sessions','remoteAccess'],apply(ctx) {
    function Navigation() {
      const state=React.useSyncExternalStore(ctx.sessions.list.subscribe,ctx.sessions.list.getSnapshot)
      const items=Object.values(state.byId)
      return React.createElement('nav',{'aria-label':'授权会话',style:{display:'flex',flexDirection:'column',gap:6,padding:8}},
        React.createElement('small',null,'授权会话 · 安全展示'),
        ...items.map(item=>React.createElement('button',{key:item.id,type:'button',
          onClick:()=>{sessionStorage.setItem('aiops-viewer-session',item.id);ctx.uiWorkspace.openSession(item.id)},
          style:{font:'inherit',color:'inherit',background:'transparent',border:'1px solid currentColor',borderRadius:6,padding:6}},item.displayTitle)))
    }
    ctx.slots.inject('sidebar.footer.action',()=>ctx.slots.register({name:'sidebar.footer.action',id:'aiops-viewer',order:10},Navigation))
    let restored=false
    const restore=()=>{
      const id=sessionStorage.getItem('aiops-viewer-session')
      if(!restored&&id&&ctx.sessions.list.getSnapshot().byId[id]) {restored=true;ctx.uiWorkspace.openSession(id)}
    }
    ctx.effect(()=>ctx.sessions.list.subscribe(restore))
    restore()
    void ctx.sessions.refresh()
  }}
}})
