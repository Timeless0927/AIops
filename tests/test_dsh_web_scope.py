"""Raw scoped paths through Gateway dispatch, auth and the signed resolver."""
import json

import pytest

from test_dsh_web_entry import Request, configured
from test_dsh_web_runtime_client import client
from test_gateway_session_status import identity


@pytest.fixture
def boundary(identity, monkeypatch, tmp_path):
    monkeypatch.setenv('AIOPS_DATA_DIR', str(tmp_path / 'scope-import-only'))
    from apps.aiops_k8s_gateway import main
    case = configured(identity)
    bridge, signed_runtime = client()
    case.entry.runtime = bridge
    forwarded = []
    monkeypatch.setattr(bridge, 'forward', lambda handler, body, **kwargs: forwarded.append(kwargs))
    monkeypatch.setattr(main, '_dsh_web_entry', lambda: case.entry)
    monkeypatch.setattr(main, '_request_http_adapters', lambda: pytest.fail('Scope must terminate at Web entry'))

    def send(raw_path, *, native='native', body_native=None, method='POST', cookie=True):
        case.access.readable_native = lambda session, chat_id, *, runtime_epoch: {'native_id': native}
        envelope = {'method': 'session/page', 'payload': {'args': {'request': {
            'address': {'kind': 'session', 'sessionId': body_native if body_native is not None else native}}}}}
        body = json.dumps(envelope).encode() if method == 'POST' else b''
        request = Request(raw_path, method=method, body=body, headers={
            **({'Cookie': 'aiops_session=' + case.session.token} if cookie else {}),
            'Origin': 'https://platform.test', 'Content-Type': 'application/json',
            'Content-Length': str(len(body)), **({'Upgrade': 'websocket'} if method == 'GET' else {})})
        assert main.GatewayHandler._dispatch(request, raw_path.split('?', 1)[0])
        return request
    return send, signed_runtime, forwarded


@pytest.mark.parametrize('native,encoded', [
    ('native-A_1', 'native-A_1'),
    ('会话 α', '%E4%BC%9A%E8%AF%9D%20%CE%B1'),
    (' spaced SID ', '%20spaced%20SID%20'),
    ('🙂é', '%F0%9F%99%82%C3%A9'),
    ("a!~*'()-_.b", "a!~*'()-_.b"),
    ('sid?#:@&=+', 'sid%3F%23%3A%40%26%3D%2B'),
])
def test_encode_uri_component_domain_reaches_signed_resolver_exactly(boundary, native, encoded):
    send, signed, forwarded = boundary
    send('/dsh/session/' + encoded + '/api/session/page', native=native)
    assert signed.calls == [('/internal/v1/dsh-web/route', {'native_id': native})]
    assert forwarded[0]['descriptor']['native_id'] == native
    assert forwarded[0]['path'] == '/dsh/api/session/page'
    assert forwarded[0]['is_current']()


def test_unicode_scoped_mux_uses_same_exact_sid_and_existing_auth(boundary):
    send, signed, forwarded = boundary
    path = '/dsh/session/%E4%BC%9A%20A/api/remote.mux'
    anonymous = send(path, native='会 A', method='GET', cookie=False)
    assert anonymous.status == 302 and not signed.calls
    send(path, native='会 A', method='GET')
    assert signed.calls == [('/internal/v1/dsh-web/route', {'native_id': '会 A'})]
    assert forwarded[0]['descriptor']['native_id'] == '会 A'


@pytest.mark.parametrize('segments', [
    ['bad%', 'bad%2', 'bad%GG', '%FF', '%C3%28', '%E4%BC', '%ED%A0%80'],
    ['a%2Fb', 'a%5Cb', 'a/b', 'a\\b', '.', '..', '%2E', '%2E%2E'],
    ['%252F', '%255C', '%252e%252e', '%25', '%2541', '%252525'],
    ['%00', '%09', '%0A', '%7F', '%20', '', 'a' * 201],
    ['会话', 'a b', '%e4%bc%9a', '%41', '%7e', 'a\tb'],
])
def test_invalid_noncanonical_or_ambiguous_segments_never_resolve(boundary, segments):
    send, signed, forwarded = boundary
    for segment in segments:
        request = send('/dsh/session/' + segment + '/api/session/page')
        assert request.status == 403, segment
    assert not signed.calls and not forwarded


@pytest.mark.parametrize('path', [
    '/dsh/session/native', '/dsh/session/native/', '/dsh/session/native/api/session',
    '/dsh/session/native/api/session/page/extra', '/dsh/session/native/api/session/%70age',
    '/dsh/session/native/../api/session/page', '/dsh/session/native/api/session/page?',
    '/dsh/session/native/api/session/page?upstream=https://evil.test',
    '/dsh/session/native/api/session/page?pid=1&port=80',
    '/dsh/session/native/api/session/page#fragment',
])
def test_truncated_extra_routes_and_route_parameters_never_resolve(boundary, path):
    send, signed, forwarded = boundary
    assert send(path).status == 403
    assert not signed.calls and not forwarded


@pytest.mark.parametrize('native,body_native', [('other', None), ('会 A', '会 B')])
def test_decoded_scope_must_match_readable_native_and_unary_body(boundary, native, body_native):
    send, signed, forwarded = boundary
    request = send('/dsh/session/%E4%BC%9A%20A/api/session/page', native=native, body_native=body_native)
    assert request.status == 403 and not signed.calls and not forwarded


def test_signed_descriptor_must_match_decoded_unicode_sid(boundary):
    send, signed, forwarded = boundary
    signed.override = {'runtime_epoch': 'epoch', 'native_id': '会 B',
        'child_generation': 'g1', 'owner_kind': 'history'}
    request = send('/dsh/session/%E4%BC%9A%20A/api/session/page', native='会 A')
    assert request.status == 503 and request.value['error']['code'] == 'invalid_web_route'
    assert signed.calls == [('/internal/v1/dsh-web/route', {'native_id': '会 A'})]
    assert not forwarded
