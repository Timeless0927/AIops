"""Exact native-to-platform link reads through the restricted Gateway Web entry."""
import json
from pathlib import Path
from urllib.parse import quote

import pytest

from aiops.contracts.dsh import DshContractError, validate
from apps.aiops_k8s_gateway.dsh_web_entry import DshWebEntry
from test_dsh_web_commands import scene, web_rows
from test_dsh_web_commands_http import boundary
from test_dsh_web_entry import Request
from test_gateway_dsh_chat import query_count


LINK = '/api/v1/dsh-web/sessions/{native_id}/chat-link'


def web_entry(state, commands):
    adapter = boundary(state, commands)
    return DshWebEntry(identity=adapter.identity, sessions=state.sessions, commands=adapter,
                       access=object(), runtime=object(), enabled=True)


def read(entry, path, session=None, *, headers=None, method='GET'):
    request = Request(path, method=method, headers={
        **({'Cookie': 'aiops_session=' + session.token} if session else {}), **(headers or {})})
    assert entry.dispatch(request, path.split('?', 1)[0])
    assert request.response_headers['Cache-Control'] == 'no-store'
    return request.status, request.value


def test_exact_encoded_link_requires_current_owner_and_readability_without_dispatch(tmp_path):
    state, _, runtime, commands, alice, chat, _ = scene(tmp_path, resource=True)
    state.identities.ensure_platform_administrator(alice.actor.actor_id)
    other_admin = state.session('admin')
    native_id = '会话 α?#+'
    with state.database.connect() as conn:
        conn.execute('UPDATE dsh_chat_links SET native_id=? WHERE chat_id=?', (native_id, chat))
    encoded = quote(native_id, safe='')
    path = LINK.format(native_id=encoded)
    entry = web_entry(state, commands)
    missing = (404, {'error': {'code': 'not_found'}})

    assert read(entry, path, alice) == (200, {'chat_session_id': chat})
    assert read(entry, path, other_admin) == missing
    assert read(entry, LINK.format(native_id=quote(encoded, safe='')), alice) == missing
    assert read(entry, LINK.format(native_id=chat), alice) == missing
    with state.database.connect() as conn:
        conn.execute("UPDATE dsh_chat_inputs SET image_delivery_state='failed' WHERE chat_id=?", (chat,))
    assert read(entry, path, alice) == (409, {'error': {'code': 'delivery_withheld'}})
    with state.database.connect() as conn:
        conn.execute('UPDATE role_bindings SET active=0 WHERE id=?', (state.role_id,))
    assert read(entry, path, alice) == missing
    assert len(runtime.calls) == query_count(state) == 1
    assert not runtime.cancel_calls and not web_rows(state, chat)


def test_chat_link_shares_cookie_rollout_and_same_origin_read_gate(tmp_path):
    state, _, runtime, commands, alice, chat, payload = scene(tmp_path)
    path = LINK.format(native_id=payload['sessionId'])
    entry = web_entry(state, commands)
    unauthorized = (401, {'error': {'code': 'unauthorized'}})
    denied = (403, {'error': {'code': 'remote-access/denied'}})
    assert read(entry, path) == unauthorized
    assert read(entry.commands, path) == unauthorized
    assert read(entry, path, headers={'Authorization': 'Bearer ' + alice.token}) == unauthorized
    assert read(entry, path, alice) == denied
    state.identities.ensure_platform_administrator(alice.actor.actor_id)
    assert read(entry, path, alice, headers={'Origin': 'https://other.test'}) == denied
    assert read(entry, path, alice, headers={'Sec-Fetch-Site': 'cross-site'}) == denied
    assert read(entry, path + '?title=x', alice) == denied
    assert read(entry, path, alice, method='POST') == denied
    for segment in ('%FF', '%20', 'x' * 201):
        assert read(entry, LINK.format(native_id=segment), alice) == (409, {'error': {'code': 'invalid_request'}})
    entry.enabled = False
    assert read(entry, path, alice) == denied
    assert len(runtime.calls) == 1 and not runtime.cancel_calls and not web_rows(state, chat)


def test_chat_link_openapi_only_declares_cookie_get_and_closed_response():
    spec = json.loads(Path('api/openapi/gateway-v1.json').read_text())
    route = spec['paths'][LINK]
    assert set(route) == {'get'}
    operation = route['get']
    assert operation['security'] == [{'DshWebCookie': []}]
    assert operation['parameters'] == spec['paths'][LINK.replace('/chat-link', '/inputs')]['get']['parameters']
    assert operation['responses']['200']['content']['application/json']['schema'] == {
        '$ref': '#/components/schemas/DshWebChatLink'}
    for invalid in ({}, {'chat_session_id': ''}, {'chat_session_id': 'chat', 'title': 'private'}):
        with pytest.raises(DshContractError):
            validate('DshWebChatLink', invalid)
