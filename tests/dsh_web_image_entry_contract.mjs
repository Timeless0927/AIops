import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {runInNewContext} from 'node:vm';
import test from 'node:test';

const script = readFileSync(new URL('../apps/aiops_k8s_gateway/dsh_web_login/image-delivery.js', import.meta.url), 'utf8');
class Element {
  value = ''; textContent = ''; disabled = false; hidden = false; options = []; events = {};
  addEventListener(name, callback) { this.events[name] = callback; }
  replaceChildren(...items) { this.options = items; this.value = items[0]?.value || ''; }
  add(option) { this.options.push(option); }
  async emit(name) { await this.events[name]?.({preventDefault() {}}); }
}
function scene() {
  const elements = Object.fromEntries(['load-chats', 'image-check', 'image-chat', 'image-input', 'check-image', 'status', 'image-result'].map((name) => [name, new Element()]));
  const requests = [], timers = new Map(), events = {};
  let serial = 0;
  const state = {actor: 'alice', deny: null, pending: null, snapshot: 'unknown', bad: false};
  const chats = [{id: 'chat/A', title: '<img onerror=bad>', engine: 'dsh'}, {id: 'chat-B', engine: 'dsh'}, {id: 'legacy', engine: 'diagnosis'}];
  const rows = (chat) => [
    {session_id: chat, content_type: 'image/png', input_id: 'old/A'},
    {session_id: chat, content_type: 'image/jpeg', input_id: 'new-B'},
    {session_id: chat, content_type: 'image/png', input_id: null},
    {session_id: chat, content_type: 'text/plain', input_id: 'text'},
    {session_id: 'other', content_type: 'image/png', input_id: 'foreign'},
  ];
  const document = {hidden: false, getElementById: (name) => elements[name], addEventListener: (name, fn) => { events[name] = fn; }};
  const fetch = async (path, options) => {
    requests.push({path, options});
    assert.equal(options.method, 'GET'); assert.equal(options.cache, 'no-store');
    assert.equal(options.credentials, 'same-origin'); assert.equal(options.redirect, 'error');
    assert.ok(!options.body);
    if (state.pending?.path === path) return state.pending.promise;
    if (state.deny && (state.deny.path === path || state.deny.path === '*')) return {ok: false, status: state.deny.status};
    let value;
    if (path === '/dsh/image-delivery/access') value = {actor_id: state.actor};
    else if (path === '/api/v1/chat/sessions') value = {chat_sessions: chats};
    else if (path.endsWith('/attachments')) value = {attachments: rows(decodeURIComponent(path.split('/')[5]))};
    else if (path.endsWith('/image-delivery')) {
      const input = decodeURIComponent(path.split('/')[8]);
      value = {input_id: input, image_delivery: {state: input === 'new-B' ? 'complete' : state.snapshot, error_code: null}};
      if (state.bad) value.answer = 'must not display';
    } else throw new Error(`unexpected read: ${path}`);
    return {ok: true, json: async () => value};
  };
  runInNewContext(script, {document, window: {addEventListener: (name, fn) => { events[name] = fn; }}, fetch,
    Option: class { constructor(text, value) { this.text = text; this.value = value; } },
    AbortController, setTimeout: (fn) => { timers.set(++serial, fn); return serial; }, clearTimeout: (key) => timers.delete(key)});
  const fire = async (name, event, value) => { if (value !== undefined) elements[name].value = value; await elements[name].emit(event); };
  const choose = async (input = 'old/A') => {
    await fire('load-chats', 'click');
    await fire('image-chat', 'change', 'chat/A');
    await fire('image-input', 'change', input);
    await fire('image-check', 'submit');
  };
  const tick = async () => { const [key, fn] = timers.entries().next().value; timers.delete(key); await fn(); };
  return {elements, state, requests, timers, events, document, fire, choose, tick};
}
const pathFor = (input) => `/api/v1/chat/sessions/chat%2FA/analysis/inputs/${encodeURIComponent(input)}/image-delivery`;
const receipts = (s) => s.requests.filter((r) => r.path.endsWith('/image-delivery'));

test('explicit own Chat and bound image input select exact old/new snapshots without native reads or writes', async () => {
  const s = scene();
  assert.equal(s.requests.length, 0);
  await s.fire('load-chats', 'click');
  assert.deepEqual(s.elements['image-chat'].options.map((x) => x.value), ['', 'chat/A', 'chat-B']);
  assert.equal(receipts(s).length, 0);
  await s.fire('image-chat', 'change', 'chat/A');
  assert.deepEqual(s.elements['image-input'].options.map((x) => x.value), ['', 'old/A', 'new-B']);
  assert.equal(receipts(s).length, 0);
  await s.fire('image-input', 'change', 'old/A');
  await s.fire('image-check', 'submit');
  assert.match(s.elements['image-result'].textContent, /old\/A\n投递未知/);
  await s.fire('image-input', 'change', 'new-B');
  assert.equal(s.elements['image-result'].textContent, '');
  await s.fire('image-check', 'submit');
  assert.match(s.elements['image-result'].textContent, /new-B\n投递完整/);
  assert.deepEqual(receipts(s).map((r) => r.path), [pathFor('old/A'), pathFor('new-B')]);
  assert.ok(s.requests.every((r) => !/native|chat-link|history|trace|follow|page|latest/.test(r.path)));
  // A fresh page starts empty and never automatically rereads or reposts.
  const reload = scene(); assert.equal(reload.requests.length, 0);
});

for (const snapshot of ['pending', 'complete', 'failed', 'unknown']) {
  test(`only successful exact snapshot can display ${snapshot}`, async () => {
    const s = scene(); s.state.snapshot = snapshot; await s.choose();
    const expected = {pending: '待确认', complete: '投递完整', failed: '投递失败', unknown: '投递未知'};
    assert.ok(s.elements['image-result'].textContent.includes(expected[snapshot]));
  });
}
for (const code of [401, 403, 404, 503]) {
  test(`observed ${code} clears content and stops reads without inventing image failure`, async () => {
    const s = scene(); await s.choose();
    s.state.deny = {path: pathFor('old/A'), status: code};
    await s.tick();
    assert.equal(s.elements['image-result'].textContent, '');
    assert.equal(s.elements['image-check'].hidden, true);
    assert.equal(s.elements['image-chat'].options.length, 1);
    assert.equal(s.timers.size, 0);
    assert.match(s.elements.status.textContent, code === 503 ? /读取未完成.*不代表图片投递失败/ : /读取权限已失效/);
  });
}

test('revoked admission, changed identity, malformed snapshot and hidden page clear all content', async () => {
  for (const kind of ['admission', 'identity', 'malformed', 'hidden']) {
    const s = scene(); await s.choose();
    if (kind === 'admission') s.state.deny = {path: '/dsh/image-delivery/access', status: 403};
    if (kind === 'identity') s.state.actor = 'bob';
    if (kind === 'malformed') s.state.bad = true;
    if (kind === 'hidden') { s.document.hidden = true; s.events.visibilitychange(); }
    else await s.tick();
    assert.equal(s.elements['image-result'].textContent, '');
    assert.equal(s.elements['image-check'].hidden, true);
    assert.equal(s.timers.size, 0);
  }
});

test('late exact response after Chat switch cannot restore old input or status', async () => {
  const s = scene(); await s.choose();
  let resolve;
  s.state.pending = {path: pathFor('old/A'), promise: new Promise((done) => { resolve = done; })};
  const old = s.fire('image-check', 'submit');
  // Allow the admission response to finish and the exact read to become pending.
  for (let n = 0; n < 10; n++) await Promise.resolve();
  await s.fire('image-chat', 'change', 'chat-B');
  const lastExact = receipts(s).at(-1);
  assert.equal(lastExact.options.signal.aborted, true);
  resolve({ok: true, json: async () => ({input_id: 'old/A', image_delivery: {state: 'complete', error_code: null}})});
  await old;
  assert.equal(s.elements['image-result'].textContent, '');
  assert.equal(s.elements['image-chat'].value, 'chat-B');
});

test('draft/text or forged unlisted input cannot produce any status request', async () => {
  const s = scene(); await s.fire('load-chats', 'click');
  await s.fire('image-chat', 'change', 'chat/A');
  for (const value of ['', 'text', 'foreign']) {
    await s.fire('image-input', 'change', value);
    await s.fire('image-check', 'submit');
  }
  assert.equal(receipts(s).length, 0);
});
