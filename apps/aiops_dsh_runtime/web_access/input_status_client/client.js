window.__ModuleLoader__.load({id: '@aiops/dsh-input-status', factory: require => {
  const React = require('react')
  const {Button} = require('@deepseek-ai/dsh-client-ui-primitives')

  class PendingInputs extends React.Component {
    state = {items: [], unavailable: false}

    componentDidMount() { this.refresh() }

    componentDidUpdate(previous) {
      const error = this.props.promptError
      if (error?.op === 'send' && error !== previous.promptError) this.refresh()
    }

    componentWillUnmount() {
      this.request?.abort()
      this.request = null
    }

    refresh = async () => {
      this.request?.abort()
      const request = this.request = new AbortController()
      try {
        const response = await fetch('/api/v1/dsh-web/sessions/' + encodeURIComponent(this.props.sessionId) + '/inputs',
          {credentials: 'same-origin', cache: 'no-store', signal: request.signal})
        const items = response.ok && (await response.json()).items
        if (this.request === request) this.setState(Array.isArray(items)
          ? {items, unavailable: false} : {items: [], unavailable: true})
      } catch {
        if (this.request === request) this.setState({items: [], unavailable: true})
      }
    }

    render() {
      const {items, unavailable} = this.state
      return React.createElement('section', {'aria-label': '输入确认状态', style: {overflowWrap: 'anywhere'}},
        React.createElement(Button, {variant: 'ghost', size: 'sm', onClick: this.refresh}, '核对状态'),
        React.createElement('div', {'aria-live': 'polite'},
          unavailable && React.createElement('p', null, '暂时无法确认输入状态，不会自动重发。'),
          ...items.map(item => React.createElement('div', {key: item.request_id},
            React.createElement('p', null, item.content ?? '原问题未记录'),
            React.createElement('time', {dateTime: new Date(item.created_at * 1000).toISOString()},
              new Date(item.created_at * 1000).toLocaleString()),
            React.createElement('p', null, '结果未确认 · 不会自动重发')))))
    }
  }

  return {inject: ['slots'], apply({slots}) {
    if (window.__AIOPS_DSH_SCOPED_CONNECTION__ !== true) return
    const name = 'conversation.input.dock'
    slots.inject(name, () => slots.register({name, id: 'aiops-input-status', order: 30}, ({session}) =>
      React.createElement(PendingInputs, {key: session.sessionId, sessionId: session.sessionId, promptError: session.promptError})))
  }}
}})
