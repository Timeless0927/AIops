window.__ModuleLoader__.load({id: '@aiops/dsh-attachments', factory: require => {
  const React = require('react')
  const {Button} = require('@deepseek-ai/dsh-client-ui-primitives')
  const el = React.createElement
  const kind = 'aiops.session-attachments', tabId = '@aiops/dsh-attachments/list'
  const unbound = row => row.input_id === null && row.message_id === null
  const txt = row => /\.txt$/i.test(row.filename) && row.content_type === 'text/plain'
  const imageType = name => ({png:'image/png',jpg:'image/jpeg',jpeg:'image/jpeg',webp:'image/webp'})[/\.(png|jpe?g|webp)$/i.exec(name)?.[1]?.toLowerCase()]
  const image = row => !!imageType(row.filename) && imageType(row.filename) === row.content_type
  const supported = row => txt(row) || image(row)
  const ready = row => row && unbound(row) && supported(row) && row.status === 'ready'
  const deliveryLabels = {pending:'待确认',complete:'投递完成',failed:'投递失败',unknown:'投递结果未知'}
  const button = (label, action, disabled = false) => el(Button, {variant:'ghost', size:'sm', onClick:action, disabled}, label)
  function segment(value) {
    if (typeof value !== 'string' || !value.trim() || value === '.' || value === '..') throw Error('附件标识无效')
    return encodeURIComponent(value)
  }
  async function read(url, signal, init = {}) {
    signal.throwIfAborted()
    const response = await fetch(url, {...init, credentials:'same-origin', mode:'same-origin', redirect:'error', cache:'no-store', signal})
    if (!response.ok) throw Object.assign(Error((await response.json().catch(() => null))?.error?.code ?? `HTTP ${response.status}`), {status:response.status})
    return response
  }
  async function listing(sid, signal) {
    const link = await (await read('/api/v1/dsh-web/sessions/'+segment(sid)+'/chat-link', signal)).json()
    const chat = link.chat_session_id, path = '/api/v1/chat/sessions/'+segment(chat)+'/attachments'
    const {attachments:rows} = await (await read(path, signal)).json()
    if (!Array.isArray(rows) || rows.some(row => row.session_id !== chat || !segment(row.id))) throw Error('附件列表不匹配')
    return {chat,path,rows}
  }
  async function write(url, signal, method, payload) {
    const {csrf_token:token} = await (await read('/auth/csrf', signal)).json()
    if (!token) throw Error('缺少 CSRF 凭据')
    const key = Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2,'0')).join('')
    const binary = method === 'PUT'
    const headers = {'X-CSRF-Token':token, 'Content-Type':binary ? 'application/octet-stream' : 'application/json'}
    if (binary) headers['X-Idempotency-Key'] = key
    return (await read(url, signal, {method, headers, body:binary ? payload : JSON.stringify({...payload, idempotency_key:key})})).json()
  }

  return {inject:['slots','sessions','sidebarRight','sidebarRightTabs','aiopsScopedPrompt'], apply(ctx) {
    if (window.__AIOPS_DSH_SCOPED_CONNECTION__ !== true) return
    const composers = new Map()

    class Draft extends React.Component {
      rows = []
      frames = new Map()
      life = new AbortController()
      input = React.createRef()
      seat = React.createRef()

      componentDidMount() {
        const sid = this.props.sessionId
        this.session = ctx.sessions.binding(sid)?.session
        composers.set(sid, this)
        if (this.session) {
          for (const echo of this.session.getSnapshot().pendingSubmissions) this.frames.set(echo.requestId, null)
          this.unsubscribe = this.session.subscribe(this.capture)
        }
        this.refresh()
      }
      componentWillUnmount() {
        this.life.abort(); this.unsubscribe?.()
        if (composers.get(this.props.sessionId) === this) composers.delete(this.props.sessionId)
      }
      capture = () => {
        const pending = this.session.getSnapshot().pendingSubmissions
        for (const echo of pending) {
          if (this.frames.has(echo.requestId)) continue
          const selection = this.selection
          const allowed = !selection || (!this.busy && !selection.used && ready(this.rows.find(row => row.id === selection.id)))
          this.frames.set(echo.requestId, allowed ? {selection} : null)
        }
        for (const key of this.frames.keys()) if (!pending.some(echo => echo.requestId === key)) this.frames.delete(key)
      }
      take(request) {
        if (ctx.sessions.binding(this.props.sessionId)?.session !== this.session || !this.session) throw Error('会话已切换')
        this.capture()
        const frame = this.frames.get(request.requestId)
        this.frames.set(request.requestId, null)
        if (!frame || frame.selection !== this.selection || request.mode !== 'queue' ||
            !Array.isArray(request.content) || request.content.some(part => part.type !== 'text')) throw Error('附件或输入已变化，请重新核对')
        if (!frame.selection) return []
        const {id, used} = frame.selection
        if (used || this.busy || !ready(this.rows.find(row => row.id === id))) throw Error('附件尚未就绪或已提交')
        this.selection = {...frame.selection, used:true}
        this.forceUpdate()
        return [id]
      }
      async operate(action) {
        if (this.busy) return
        this.busy = true; this.error = ''; this.forceUpdate()
        try { await action(this.life.signal) }
        catch (error) { if (!this.life.signal.aborted) {
          this.error = error.message
          if ([401,403].includes(error.status)) { this.rows = []; this.path = null; this.selection = {name:'附件访问已拒绝'} }
        } }
        finally { if (!this.life.signal.aborted) { this.busy = false; this.forceUpdate() } }
      }
      refresh = () => this.operate(async signal => {
        this.rows = []; this.path = null
        const result = await listing(this.props.sessionId, signal)
        signal.throwIfAborted()
        if (this.chat && result.chat !== this.chat) { this.selection = {name:'会话关联已变化'}; throw Error('会话关联已变化') }
        Object.assign(this, result)
        if (this.selection?.used && this.rows.some(row => row.id === this.selection.id && !unbound(row))) this.selection = null
      })
      choose(row) {
        if (this.busy) return
        this.captureIfBound()
        this.selection = row ? {id:row.id, name:row.filename} : null
        this.error = ''; this.forceUpdate()
      }
      captureIfBound() { if (this.session) this.capture() }
      block = () => {
        this.captureIfBound()
        this.error = '原生文件、图片、文件粘贴和拖放已禁用，请通过添加附件选择 TXT 或图片'
        if (!this.selection) this.selection = {name:'未添加的文件'}
        this.forceUpdate()
      }
      upload = file => this.operate(async signal => {
        this.captureIfBound()
        this.selection = {name:file.name}; this.forceUpdate()
        const contentType = /\.txt$/i.test(file.name) ? 'text/plain' : imageType(file.name)
        if (!this.path || !contentType || (file.type && file.type !== contentType) ||
            !file.size || file.size > 20*1024*1024) throw Error('仅支持一份非空 TXT 或 PNG/JPEG/WebP，最大 20 MiB')
        const {attachment:draft} = await write(this.path, signal, 'POST', {filename:file.name,content_type:contentType,size:file.size})
        signal.throwIfAborted()
        if (draft.session_id !== this.chat || !unbound(draft) || draft.status !== 'pending' ||
            draft.filename !== file.name || draft.content_type !== contentType) throw Error('预留结果不匹配')
        const path = this.path+'/'+segment(draft.id)
        this.selection = {id:draft.id, name:draft.filename}; this.rows = [...this.rows, draft]; this.forceUpdate()
        const {attachment:row} = await write(path+'/content', signal, 'PUT', file)
        signal.throwIfAborted()
        if (row.session_id !== this.chat || row.id !== draft.id || row.filename !== draft.filename || row.content_type !== draft.content_type) throw Error('上传结果不匹配')
        this.rows = this.rows.map(item => item.id === row.id ? row : item)
        if (!ready(row)) throw Error(row.rejection_code ?? '附件尚未就绪')
      })
      remove = row => this.operate(async signal => {
        if (!this.path || !unbound(row) || this.selection?.used || !this.rows.includes(row)) throw Error('不可删除此附件')
        const result = await write(this.path+'/'+segment(row.id), signal, 'DELETE', {})
        signal.throwIfAborted()
        if (!result.deleted || result.attachment_id !== row.id) throw Error('删除结果不匹配')
        this.rows = this.rows.filter(item => item.id !== row.id)
        if (this.selection?.id === row.id) this.selection = null
      })
      render() {
        const selected = this.selection, row = this.rows.find(item => item.id === selected?.id)
        return el('section', {ref:this.seat,'aria-label':'平台附件',style:{overflowWrap:'anywhere'}},
          el('input', {ref:this.input,type:'file',hidden:true,accept:'.txt,text/plain,.png,image/png,.jpg,.jpeg,image/jpeg,.webp,image/webp',onChange:event => {
            const file = event.target.files[0]; event.target.value = ''; if (file) this.upload(file)
          }}),
          button('添加附件', () => this.input.current.click(), this.busy || !this.path || !!selected),
          el('select', {'aria-label':'选择附件草稿', disabled:this.busy || !this.path || !!selected,
            value:selected?.id ?? '', onChange:event => this.choose(this.rows.find(item => item.id === event.target.value))},
            el('option',{value:''},'选择草稿'), ...this.rows.filter(item => supported(item) && unbound(item)).map(item =>
              el('option',{key:item.id,value:item.id},item.filename+' · '+item.status))),
          button('刷新附件', this.refresh, this.busy), button('会话附件', () => ctx.sidebarRight.openTab(kind)),
          selected && el('div',null, selected.name+' · '+(selected.used ? '已尝试提交，待核对' : row?.status ?? '未就绪'),
            button('移除选择', () => this.choose(null), this.busy),
            row && unbound(row) && !selected.used && button('删除草稿', () => this.remove(row), this.busy)),
          el('div',{'role':'status'},this.error || (this.busy ? '正在处理附件…' : '')))
      }
    }

    class Panel extends React.Component {
      state = {rows:[],error:'',delivery:null}
      componentDidMount() { this.refresh() }
      componentWillUnmount() { this.request?.abort() }
      refresh = async () => {
        this.request?.abort()
        const {signal} = this.request = new AbortController()
        this.setState({rows:[],error:'',delivery:null})
        try {
          const result = await listing(this.props.sessionId, signal)
          if (!signal.aborted) this.setState(result)
        } catch (error) { if (!signal.aborted) this.setState({error:error.message}) }
      }
      checkDelivery = async input => {
        this.request?.abort()
        const {signal} = this.request = new AbortController()
        this.setState({delivery:null,error:''})
        try {
          if (!this.state.rows.some(row => row.input_id === input && image(row))) throw Error('图片分组已变化')
          const result = await (await read('/api/v1/chat/sessions/'+segment(this.state.chat)+'/analysis/inputs/'+segment(input)+'/image-delivery', signal)).json()
          signal.throwIfAborted()
          if (!result || typeof result !== 'object' || Array.isArray(result) || Object.keys(result).length !== 2 ||
              !Object.hasOwn(result,'input_id') || !Object.hasOwn(result,'image_delivery') ||
              !result.image_delivery || typeof result.image_delivery !== 'object' || Array.isArray(result.image_delivery) ||
              Object.keys(result.image_delivery).length !== 2 || !Object.hasOwn(result.image_delivery,'state') ||
              !Object.hasOwn(result.image_delivery,'error_code')) throw Error('图片投递回执不匹配')
          const {state,error_code} = result.image_delivery
          if (typeof result.input_id !== 'string' || result.input_id !== input || typeof state !== 'string' || !Object.hasOwn(deliveryLabels,state) ||
              !(error_code === null || (typeof error_code === 'string' && error_code.length > 0 && error_code.length <= 200))) throw Error('图片投递回执不匹配')
          this.setState({delivery:{input_id:input,state,error_code}})
        } catch (error) { if (!signal.aborted) {
          this.request.abort()
          this.setState({rows:[],delivery:null,error:error.message})
        } }
      }
      download = async row => {
        const {signal} = this.request
        try {
          const blob = await (await read(this.state.path+'/'+segment(row.id)+'/download', signal)).blob()
          signal.throwIfAborted()
          const link = document.createElement('a'); link.href = URL.createObjectURL(blob); link.download = row.filename
          try { link.click() } finally { setTimeout(() => URL.revokeObjectURL(link.href), 0) }
        } catch (error) { if (!signal.aborted) this.setState([401,403].includes(error.status)
          ? {rows:[],delivery:null,error:error.message} : {error:row.filename+'：'+error.message}) }
      }
      render() {
        const groups = new Map()
        for (const row of this.state.rows) if (row.input_id && supported(row)) {
          if (!groups.has(row.input_id)) groups.set(row.input_id, [])
          groups.get(row.input_id).push(row)
        }
        return el('section',{'aria-label':'已发送附件',style:{overflowWrap:'anywhere'}}, button('刷新已发送附件', this.refresh),
          el('div',{role:'status'},this.state.error), ...Array.from(groups, ([input,rows]) => el('section',{key:input},
            el('h3',null,input), rows.some(image) && button('核对图片投递', () => this.checkDelivery(input)),
            this.state.delivery?.input_id === input && el('div',{role:'status'},
              '图片投递：'+deliveryLabels[this.state.delivery.state]+'（'+this.state.delivery.state+'）'+
              (this.state.delivery.error_code ? ' · '+this.state.delivery.error_code : '')),
            ...rows.map(row => el('div',{key:row.id},row.filename+' · '+row.status,
              button('下载 '+row.filename, () => this.download(row), row.status !== 'ready'))))))
      }
    }
    ctx.effect(() => ctx.aiopsScopedPrompt.bind((sid, request) => {
      const draft = composers.get(sid)
      if (!draft) throw Error('原输入区未就绪')
      return draft.take(request)
    }))
    ctx.effect(() => ctx.sidebarRightTabs.register({kind, id:tabId, title:() => '会话附件'}))
    const seat = 'conversation.input.attachments', panel = 'sidebar.right.pane.tab'
    ctx.slots.inject(seat, () => ctx.slots.register({name:seat,priority:-10}, ({sessionId}) => sessionId
      ? el(Draft, {key:sessionId,sessionId}) : null))
    ctx.slots.inject(panel, () => ctx.slots.register({name:panel,key:tabId}, ({sessionId}) => el(Panel,{key:sessionId,sessionId})))
    ctx.effect(() => {
      const guard = event => {
        const card = event.target.closest?.('[data-composer-card]')
        const draft = card && [...composers.values()].find(view => card.contains(view.seat.current))
        if (event.type === 'click' || event.type === 'change') {
          if (!card || !event.target.matches('input[type=file]') || event.target === draft?.input.current) return
        } else {
          const data = event.clipboardData ?? event.dataTransfer
          if ((event.type === 'paste' && !card) || !(data?.types.includes('Files') || [...data?.items ?? []].some(item => item.kind === 'file'))) return
        }
        event.preventDefault(); event.stopImmediatePropagation()
        if (event.type === 'drop' && !card) composers.get(ctx.sidebarRight.mounted.getSnapshot())?.block()
        else if (event.type !== 'dragover') draft?.block()
      }
      const types = ['click','change','paste','dragover','drop']
      for (const type of types) document.addEventListener(type,guard,true)
      return () => { for (const type of types) document.removeEventListener(type,guard,true) }
    })
  }}
}})
