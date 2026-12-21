/* A transient exact-receipt viewer. No native content, writes or browser storage. */
(() => {
  const get = (id) => document.getElementById(id);
  const load = get('load-chats'), form = get('image-check');
  const chats = get('image-chat'), inputs = get('image-input'), check = get('check-image');
  const status = get('status'), result = get('image-result');
  const accessPath = '/dsh/image-delivery/access';
  const states = {
    pending: '待确认：持久回执尚未确认图片投递。',
    complete: '投递完整：此 input 的持久图片投递记录为 complete。',
    failed: '投递失败：此 input 的持久图片投递记录为 failed。',
    unknown: '投递未知：缺少可信投递结论，不能据此认定图片成功或失败。',
  };
  let controller, timer, revision = 0, actor = null, selected = null;
  let chatRows = [], inputIds = [];
  const id = (value) => typeof value === 'string' && value.length > 0 && value.length <= 200;
  function clearOptions(element, label) {
    element.replaceChildren(new Option(label, ''));
  }
  function cancel() {
    revision += 1;
    controller?.abort();
    clearTimeout(timer);
    result.textContent = '';
  }
  function stop(message) {
    cancel();
    actor = selected = null;
    chatRows = []; inputIds = [];
    clearOptions(chats, '请选择 Chat'); clearOptions(inputs, '请选择 input');
    form.hidden = true; inputs.disabled = check.disabled = true;
    load.disabled = false;
    status.textContent = message;
  }
  function begin() {
    cancel();
    controller = new AbortController();
    return {revision, signal: controller.signal};
  }
  function current(operation) {
    if (operation.revision !== revision || operation.signal.aborted) throw new Error('stale');
  }
  async function read(path, operation) {
    const response = await fetch(path, {
      method: 'GET', credentials: 'same-origin', cache: 'no-store',
      redirect: 'error', signal: operation.signal,
    });
    current(operation);
    if (!response.ok) {
      const error = new Error('read');
      error.status = response.status;
      throw error;
    }
    const value = await response.json();
    current(operation);
    return value;
  }
  async function admitted(operation) {
    const value = await read(accessPath, operation);
    if (!id(value.actor_id) || (actor !== null && actor !== value.actor_id)) throw new Error('identity');
    actor = value.actor_id;
  }
  function failed(error, operation) {
    if (operation.revision !== revision) return;
    const denied = [401, 403, 404].includes(error.status) || error.message === 'identity';
    stop(denied ? '当前登录、准入或所选内容的读取权限已失效。已清空，请重新登录或载入。'
      : '读取未完成，已清空并停止读取。请手动重新载入；这不代表图片投递失败。');
  }
  function schedule() {
    clearTimeout(timer);
    timer = setTimeout(async () => {
      const operation = begin();
      try {
        await admitted(operation);
        if (selected) await receipt(operation);
        current(operation);
        schedule();
      } catch (error) { failed(error, operation); }
    }, 5000);
  }
  async function receipt(operation) {
    const {chat, input} = selected;
    const value = await read(`/api/v1/chat/sessions/${encodeURIComponent(chat)}/analysis/inputs/${encodeURIComponent(input)}/image-delivery`, operation);
    await admitted(operation);
    const delivery = value.image_delivery;
    if (Object.keys(value).sort().join() !== 'image_delivery,input_id' || value.input_id !== input
        || !delivery || Object.keys(delivery).sort().join() !== 'error_code,state'
        || !Object.hasOwn(states, delivery.state)
        || !(delivery.error_code === null || (typeof delivery.error_code === 'string' && delivery.error_code.length <= 200))) {
      throw new Error('invalid snapshot');
    }
    result.textContent = `input_id: ${input}\n${states[delivery.state]}${delivery.error_code === null ? '' : `\n错误码：${delivery.error_code}`}`;
    status.textContent = '持久快照每 5 秒复验；不对账、不重投，不代表模型执行或答案读取授权。';
  }
  load.addEventListener('click', async () => {
    stop('正在载入…');
    load.disabled = true;
    const operation = begin();
    try {
      await admitted(operation);
      const value = await read('/api/v1/chat/sessions', operation);
      await admitted(operation);
      if (!Array.isArray(value.chat_sessions)) throw new Error('invalid chats');
      chatRows = value.chat_sessions.filter((row) => row.engine === 'dsh' && id(row.id));
      for (const row of chatRows) chats.add(new Option(String(row.title || row.id), row.id));
      form.hidden = false; load.disabled = false;
      status.textContent = chatRows.length ? '请明确选择自己的 Chat。' : '没有可核对的 dsh Chat。';
      schedule();
    } catch (error) { failed(error, operation); }
  });
  chats.addEventListener('change', async () => {
    const operation = begin();
    selected = null; inputIds = [];
    clearOptions(inputs, '请选择 input'); inputs.disabled = check.disabled = true;
    const chat = chats.value;
    if (!chatRows.some((row) => row.id === chat)) { schedule(); return; }
    status.textContent = '正在读取所选 Chat 的附件绑定…';
    try {
      await admitted(operation);
      const value = await read(`/api/v1/chat/sessions/${encodeURIComponent(chat)}/attachments`, operation);
      await admitted(operation);
      if (!Array.isArray(value.attachments)) throw new Error('invalid attachments');
      for (const row of value.attachments) {
        if (row.session_id === chat && ['image/png', 'image/jpeg', 'image/webp'].includes(row.content_type)
            && id(row.input_id) && !inputIds.includes(row.input_id)) {
          inputIds.push(row.input_id);
          inputs.add(new Option(row.input_id, row.input_id));
        }
      }
      inputs.disabled = inputIds.length === 0;
      status.textContent = inputIds.length ? '请选择已绑定图片的 input，再手动核对。' : '此 Chat 没有已绑定图片的 input；未发送草稿不查询。';
      schedule();
    } catch (error) { failed(error, operation); }
  });
  inputs.addEventListener('change', () => {
    cancel(); selected = null;
    check.disabled = !inputIds.includes(inputs.value);
    status.textContent = '请手动核对所选 input。';
    schedule();
  });
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (!chatRows.some((row) => row.id === chats.value) || !inputIds.includes(inputs.value)) return;
    const operation = begin();
    selected = {chat: chats.value, input: inputs.value};
    check.disabled = true;
    status.textContent = '正在核对…';
    try {
      await admitted(operation);
      await receipt(operation);
      check.disabled = false;
      schedule();
    } catch (error) { failed(error, operation); }
  });
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) stop('页面已离开，已清空并停止读取。请重新载入。');
  });
  window.addEventListener('pagehide', () => stop('已停止读取。'));
  stop('请先载入并选择 Chat。');
})();
