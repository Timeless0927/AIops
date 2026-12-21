from __future__ import annotations

import base64
import http.client
import json
import secrets
import socket
import ssl
import threading
import time

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from aiops.contracts.dsh import canonical_json, signature_payload
from aiops.security.request_signature import RequestVerifier, SignatureError
from apps.aiops_dsh_runtime.http import RuntimeHTTPServer


def signed(key, method, path, body=b'', *, epoch='epoch-1', nonce=None, timestamp=None):
    timestamp = timestamp or str(int(time.time()))
    nonce = nonce or secrets.token_urlsafe(24)
    signature = key.sign(signature_payload(method, path, timestamp, nonce, epoch, body))
    return {'X-AIOps-Key-Id': 'gateway', 'X-AIOps-Timestamp': timestamp, 'X-AIOps-Nonce': nonce,
            'X-AIOps-Runtime-Epoch': epoch, 'X-AIOps-Signature': base64.urlsafe_b64encode(signature).rstrip(b'=').decode()}


def test_signature_binds_body_raw_query_epoch_and_nonce():
    key = Ed25519PrivateKey.generate()
    verifier = RequestVerifier({'gateway': key.public_key()}, permitted_roles={'gateway'})
    path = '/internal/v1/sessions/native-1/history?limit=10'
    headers = signed(key, 'GET', path)
    with pytest.raises(SignatureError) as tampered:
        verifier.verify('GET', path + '0', headers, b'', runtime_epoch='epoch-1')
    assert (tampered.value.status, tampered.value.code, tampered.value.message) == (
        401, 'unauthorized', 'Invalid runtime request signature')
    verifier.verify('GET', path, headers, b'', runtime_epoch='epoch-1')
    with pytest.raises(SignatureError) as replayed:
        verifier.verify('GET', path, headers, b'', runtime_epoch='epoch-1')
    assert (replayed.value.status, replayed.value.code, replayed.value.message) == (
        409, 'nonce_replayed', 'Runtime nonce has already been used')
    old = signed(key, 'GET', path, epoch='old-epoch')
    with pytest.raises(SignatureError) as epoch:
        verifier.verify('GET', path, old, b'', runtime_epoch='epoch-1')
    assert (epoch.value.status, epoch.value.code, epoch.value.message) == (
        409, 'stale_cursor', 'Runtime epoch changed')
    expired = signed(key, 'GET', path, timestamp=str(int(time.time()) - 31))
    with pytest.raises(SignatureError) as timeout:
        verifier.verify('GET', path, expired, b'', runtime_epoch='epoch-1')
    assert timeout.value.status == 401


def test_signature_error_direct_interface_and_http_mapping():
    key = Ed25519PrivateKey.generate()
    calls = []
    class Service:
        ready = True
        def health(self):
            return {'tool_proxy': 'disabled', 'ready': self.ready, 'runtime_epoch': 'epoch-1', 'profile_digest': 'a' * 64}
        def history(self, native_id, **kwargs):
            calls.append((native_id, kwargs))
            return {'native_id': native_id, 'events': [], 'has_more': False, 'next_cursor': None}
    server = RuntimeHTTPServer(('127.0.0.1', 0), Service(), RequestVerifier({'gateway': key.public_key()}, permitted_roles={'gateway'}), tls_context=None)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    def get(path, headers=None):
        connection = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=2)
        try:
            connection.request('GET', path, headers=headers or {})
            response = connection.getresponse()
            return response.status, json.load(response)
        finally:
            connection.close()
    try:
        status, probe = get('/internal/v1/health')
        assert status == 200 and set(probe) == {'ready', 'runtime_epoch', 'profile_digest', 'tool_proxy'}
        server.service.ready = False
        assert get('/internal/v1/health')[0] == 503
        server.service.ready = True
        path = '/internal/v1/sessions/native-1/history?limit=5'
        assert get(path)[0] == 401
        assert calls == []
        old = signed(key, 'GET', path, epoch='old-epoch')
        assert get(path, old) == (409, {'error': {'code': 'stale_cursor', 'message': 'Runtime epoch changed'}})
        invalid = signed(key, 'GET', path + 'tampered')
        assert get(path, invalid) == (401, {'error': {'code': 'unauthorized',
                                                    'message': 'Invalid runtime request signature'}})
        headers = signed(key, 'GET', path)
        assert get(path, headers)[0] == 200
        assert calls == [('native-1', {'after': None, 'limit': 5})]
        assert get(path, headers) == (409, {'error': {'code': 'nonce_replayed',
                                                   'message': 'Runtime nonce has already been used'}})
        malformed = path + '&other=1'
        assert get(malformed, signed(key, 'GET', malformed))[0] == 400
    finally:
        server.shutdown()
        server.server_close()
        thread.join(2)


def test_signature_roles_and_nonce_uniqueness_survive_key_rotation():
    first, second = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    keys = {'gateway': first.public_key(), 'gateway-rotated': second.public_key()}
    roles = {'gateway': 'gateway', 'gateway-rotated': 'gateway'}
    with pytest.raises(ValueError, match='permitted service role'):
        RequestVerifier(keys, permitted_roles={'gateway'},
                        roles={'gateway': 'gateway', 'gateway-rotated': 'legacy_diagnosis'})
    with pytest.raises(ValueError, match='permitted service role'):
        RequestVerifier(keys, permitted_roles={'dsh_tool_callback'}, roles=roles)
    now = [100.0]
    verifier = RequestVerifier(keys, permitted_roles={'gateway'}, roles=roles,
                               clock=lambda: now[0])
    path, nonce = '/internal/v1/sessions/native/history', 'A' * 32
    headers = signed(first, 'GET', path, nonce=nonce, timestamp='100')
    assert verifier.verify('GET', path, headers, b'', runtime_epoch='epoch-1') == 'gateway'
    rotated = signed(second, 'GET', path, nonce=nonce, timestamp='100')
    rotated['X-AIOps-Key-Id'] = 'gateway-rotated'
    with pytest.raises(SignatureError) as replay:
        verifier.verify('GET', path, rotated, b'', runtime_epoch='epoch-1')
    assert replay.value.code == 'nonce_replayed'
    now[0] = 161.0
    fresh = signed(second, 'GET', path, nonce=nonce, timestamp='161')
    fresh['X-AIOps-Key-Id'] = 'gateway-rotated'
    assert verifier.verify('GET', path, fresh, b'', runtime_epoch='epoch-1') == 'gateway'


@pytest.mark.parametrize('partial_hello', [b'', b'\x16\x03\x01\x00\x80\x01'])
def test_incomplete_tls_handshake_is_bounded_and_does_not_block_health(tmp_path, partial_hello):
    from test_dsh_runtime_https_native import certificates
    certificate, private = certificates(tmp_path)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(certificate, private)
    expected = {'tool_proxy': 'disabled', 'ready': True, 'runtime_epoch': 'tls-test', 'profile_digest': 'a' * 64}
    class Service:
        def health(self):
            return expected
    server = RuntimeHTTPServer(('127.0.0.1', 0), Service(), None, tls_context=tls)
    # Queue the non-TLS peer first, before the accept loop can accept anything.
    idle = socket.create_connection(server.server_address, timeout=2)
    if partial_hello:
        idle.sendall(partial_hello)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    client_tls = ssl.create_default_context(cafile=str(certificate))
    def health():
        client = http.client.HTTPSConnection(*server.server_address, context=client_tls, timeout=2)
        try:
            client.request('GET', '/internal/v1/health')
            response = client.getresponse()
            assert response.status == 200 and json.load(response) == expected
        finally:
            client.close()
    try:
        health()  # Must complete while the first peer still sends no full hello.
        idle.settimeout(5)
        assert idle.recv(1) == b''  # Server closes an incomplete handshake within its bound.
        health()
        # A disconnected peer also cannot break subsequent valid handshakes.
        with socket.create_connection(server.server_address, timeout=2):
            pass
        health()
    finally:
        idle.close()
        server.shutdown()
        server.server_close()
        thread.join(2)
