window.__ModuleLoader__.load({id: '@aiops/dsh-trajectory-view', factory: () => ({
  inject: ['slots'],
  apply({slots}) {
    if (window.__AIOPS_DSH_SCOPED_CONNECTION__ !== true) return
    const name = 'conversation.view'
    slots.inject(name, () => {
      const spec = slots.spec(name)
      if (spec?.kind !== 'list' || spec.scope !== 'session') return
      let source, disposeAlias
      const sync = () => {
        const next = slots.entriesOfSlot(name).find(entry => entry.options.id === 'trajectory')
        if (next === source) return
        source = next
        disposeAlias?.()
        disposeAlias = next && slots.register({
          name, ...next.options, id: 'aiops-trajectory',
          inject: next.inject, store: next.store, locale: next.locale,
        }, next.component)
      }
      sync()
      const unsubscribe = slots.subscribe(name, sync)
      return () => { unsubscribe(); disposeAlias?.() }
    })
  },
})})
