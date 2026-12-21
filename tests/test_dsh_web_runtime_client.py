"""Gateway consumes the signed public wire contract, not runtime internals."""
import io
import json
from email.message import Message
from urllib.error import HTTPError

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from aiops.security.request_signature import RequestVerifier
from apps.aiops_k8s_gateway.dsh_web_runtime import DshWebRuntime, WebRuntimeUnavailable


class Response(io.BytesIO):
    status = 200


class SignedRuntime:
    def __init__(self, key):
        self.verifier = RequestVerifier({'gateway': key.public_key()}, permitted_roles={'gateway'}, clock=lambda: 100)
        self.calls = []
        self.override = None

    def open(self, request, timeout):
        path = request.full_url.removeprefix('https://runtime.test')
        headers = Message()
        for key, value in request.header_items():
            headers[key] = value
        assert self.verifier.verify(request.method, path, headers, request.data, runtime_epoch='epoch') == 'gateway'
        assert not any(headers.get(name) for name in ['Cookie', 'Authorization', 'X-AIOps-Principal', 'X-AIOps-Principal-Sig'])
        payload = json.loads(request.data)
        self.calls.append((path, payload))
        if path.endswith('/route'):
            assert set(payload) == {'native_id'}
            value = {'native_id': payload['native_id'], 'runtime_epoch': 'epoch',
                'child_generation': 'g1', 'owner_kind': 'history'}
        else:
            assert path == '/internal/v1/dsh-web/grants'
            value = {'accepted': True}
        return Response(json.dumps(self.override if self.override is not None else value).encode())


def client():
    import itertools
    key = Ed25519PrivateKey.generate()
    runtime = SignedRuntime(key)
    count = itertools.count()
    bridge = DshWebRuntime('https://runtime.test', 'gateway', key, runtime_epoch=lambda: 'epoch',
        clock=lambda: 100, nonce=lambda: ('nonce-%020d' % next(count)), opener=runtime)
    return bridge, runtime


def test_signed_route_contains_only_native_scope_and_public_descriptor():
    bridge, runtime = client()
    for sid, mount in [(None, 'shell'), ('native', 'session/native')]:
        descriptor = bridge.resolve(sid)
        assert bridge.mount(descriptor) == '/internal/v1/dsh-web/routes/' + mount + '/g1/dsh/'
    assert runtime.calls == [('/internal/v1/dsh-web/route', {'native_id': None}),
        ('/internal/v1/dsh-web/route', {'native_id': 'native'})]


@pytest.mark.parametrize('change', [
    {'runtime_epoch': 'old'}, {'native_id': 'other'}, {'child_generation': '../g'},
    {'owner_kind': 'owner'}, {'upstream': 'https://attacker.test'},
])
def test_wrong_or_endpoint_bearing_descriptor_is_not_accepted(change):
    bridge, runtime = client()
    runtime.override = {'native_id': 'native', 'runtime_epoch': 'epoch',
        'child_generation': 'g1', 'owner_kind': 'history', **change}
    with pytest.raises(WebRuntimeUnavailable):
        bridge.resolve('native')


def test_grant_uses_existing_signed_endpoint_and_requires_publication_acceptance():
    bridge, runtime = client()
    grant = {'actor': 'alice', 'rev': 1, 'validUntil': 115, 'sessions': []}
    bridge.publish_grant(grant, runtime_epoch='epoch')
    assert runtime.calls == [('/internal/v1/dsh-web/grants', grant)]
    runtime.override = {'accepted': False}
    with pytest.raises(WebRuntimeUnavailable):
        bridge.publish_grant(grant, runtime_epoch='epoch')


@pytest.mark.parametrize(('status', 'expected'), [(409, 'web_route_stale'), (503, 'web_route_unavailable')])
def test_grant_publish_rejects_changed_epoch_or_lost_host_without_retry(status, expected):
    bridge, runtime = client()
    attempts = []
    def reject(request, timeout):
        headers = Message()
        for name, value in request.header_items():
            headers[name] = value
        path = '/internal/v1/dsh-web/grants'
        assert runtime.verifier.verify('POST', path, headers, request.data, runtime_epoch='observed') == 'gateway'
        attempts.append(path)
        raise HTTPError(request.full_url, status, expected, {}, io.BytesIO())
    runtime.open = reject
    with pytest.raises(WebRuntimeUnavailable) as failure:
        bridge.publish_grant({'actor': 'alice', 'rev': 1, 'validUntil': 115, 'sessions': []}, runtime_epoch='observed')
    assert failure.value.code == expected and attempts == ['/internal/v1/dsh-web/grants']


def test_two_signatures_bind_distinct_paths_and_strip_browser_credentials(monkeypatch):
    import hashlib
    import hmac
    import base64
    from test_dsh_web_entry import Request
    bridge, runtime = client()
    calls = []
    class UpstreamResponse:
        status, reason = 200, 'OK'
        def getheaders(self): return [('Content-Length', '7'), ('Set-Cookie', 'owner=forbidden')]
        def read1(self, size):
            if calls[-1].get('read'): return b''
            calls[-1]['read'] = True
            return b'fixture'
        def close(self): pass
    class Connection:
        sock = None
        def __init__(self, host, port, **kwargs):
            assert host == 'runtime.test'
        def request(self, method, path, body, headers):
            wire = Message()
            for key, value in headers.items(): wire[key] = value
            assert runtime.verifier.verify(method, path, wire, body or b'', runtime_epoch='epoch') == 'gateway'
            assert wire.get('Cookie') is None and wire.get('Authorization') is None
            assert wire.get('X-AIOps-Pid') is None
            assert wire.get('Origin') == 'https://runtime.test'
            calls.append({'path': path, 'headers': wire})
        def getresponse(self): return UpstreamResponse()
        def close(self): pass
    monkeypatch.setattr('http.client.HTTPSConnection', Connection)
    request = Request('/dsh/session/native/api/remote.mux', headers={
        'Cookie': 'platform=secret', 'Authorization': 'Bearer forged',
        'X-AIOps-Principal': 'forged', 'X-AIOps-Pid': '999', 'Origin': 'https://platform.test'})
    request.send_response_only = lambda status, reason: request.send_response(status)
    host_path = '/plugins/??pkg/client.js&rev=a%2Fb'
    principal = 'signed-user'
    digest = hashlib.sha256(b'').hexdigest()
    proof = base64.urlsafe_b64encode(hmac.digest(b'k' * 32,
        '\n'.join(('GET', host_path, principal, digest)).encode(), 'sha256')).rstrip(b'=').decode()
    bridge.forward(request, b'', descriptor=bridge.resolve('native'), path='/dsh' + host_path,
        principal_headers={'X-AIOps-Principal': principal, 'X-AIOps-Principal-Sig': proof,
            'X-AIOps-Body-Sha256': digest}, is_current=lambda: True)
    assert calls[0]['path'] == '/internal/v1/dsh-web/routes/session/native/g1/dsh' + host_path
    assert calls[0]['headers']['X-AIOps-Principal-Sig'] == proof
    assert request.wfile.getvalue() == b'fixture'
    assert 'Set-Cookie' not in request.response_headers
