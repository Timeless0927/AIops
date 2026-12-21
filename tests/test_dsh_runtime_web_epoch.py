"""Web signature epoch observation preserves lifecycle fencing without hashing."""
from contextlib import contextmanager
import http.client
import json
import threading
import time

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from aiops.security.request_signature import RequestVerifier
from apps.aiops_dsh_runtime.http import RuntimeHTTPServer
from apps.aiops_dsh_runtime.service import RuntimeService
from apps.aiops_dsh_runtime.web_access.grants import WebGrants
from test_dsh_runtime_http import signed
from test_dsh_runtime_service import Adapter, DIGEST


@contextmanager
def serving():
    checks, entered, revoked = [], [], []
    profile = [DIGEST]
    adapter = Adapter()
    adapter.stop_admission = lambda: revoked.append(True)

    def verify():
        checks.append(True)
        return profile[0]

    service = RuntimeService(adapter, verify_profile=verify)
    service.start()
    key = Ed25519PrivateKey.generate()

    class Router:
        def handle(self, handler, body, **kwargs):
            entered.append(handler.path)
            handler._respond(200, {'forwarded': True})

    server = RuntimeHTTPServer(('0.0.0.0', 0), service,
        RequestVerifier({'gateway': key.public_key()}, permitted_roles={'gateway'}),
        tls_context=None, web_router=Router(),
        web_grants=WebGrants(clock=time.time, publish=lambda grant: entered.append('grant')))
    thread = threading.Thread(target=server.serve_forever)
    thread.start()

    def request(path, *, epoch=None, payload=None):
        body = json.dumps(payload).encode() if payload is not None else b''
        method = 'POST' if payload is not None else 'GET'
        headers = signed(key, method, path, body, epoch=epoch or service.runtime_epoch)
        headers['Content-Type'] = 'application/json'
        if '/routes/' in path:
            headers.update({'X-AIOps-Principal': 'public-proof',
                'X-AIOps-Principal-Sig': 'public-hmac', 'X-AIOps-Body-Sha256': 'a'*64})
        conn = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=3)
        try:
            conn.request(method, path, body, headers)
            response = conn.getresponse()
            return response.status, json.load(response)
        finally:
            conn.close()

    try:
        yield service, adapter, checks, profile, entered, revoked, request
    finally:
        server.shutdown(); server.server_close(); thread.join(3)
        assert not thread.is_alive()
        assert service.close()


def test_signed_web_requests_do_not_repeat_full_profile_verification():
    with serving() as (service, _, checks, _, entered, _, request):
        before = len(checks)
        assert request('/internal/v1/dsh-web/route', payload={'native_id': None})[0] == 200
        assert request('/internal/v1/dsh-web/routes/shell/generation/dsh/assets/app.js')[0] == 200
        assert request('/internal/v1/dsh-web/grants', payload={
            'actor': 'alice', 'rev': 1, 'validUntil': time.time()+10, 'sessions': []})[0] == 200
        assert len(entered) == 3
        assert len(checks) == before
        assert request('/internal/v1/health')[0] == 200
        assert len(checks) == before+1


@pytest.mark.parametrize('lost', [False, True])
def test_old_epoch_or_lost_host_is_rejected_before_web_handler(lost):
    with serving() as (service, adapter, checks, _, entered, revoked, request):
        epoch = service.runtime_epoch
        if lost:
            adapter.alive = False
        status, body = request('/internal/v1/dsh-web/route', epoch=epoch if lost else 'old-epoch',
            payload={'native_id': None})
        assert status == (503 if lost else 409)
        assert body['error']['code'] == ('runtime_unavailable' if lost else 'stale_cursor')
        assert entered == []
        if lost:
            assert service.runtime_epoch != epoch and revoked == [True]
            changed = service.runtime_epoch
            adapter.alive = True
            assert request('/internal/v1/dsh-web/route', payload={'native_id': None})[0] == 503
            assert service.runtime_epoch == changed and revoked == [True]


def test_explicit_health_and_nonweb_signature_keep_profile_verification():
    with serving() as (_, _, checks, profile, _, _, request):
        before = len(checks)
        assert request('/internal/v1/unknown')[0] == 404
        assert len(checks) == before+1
        profile[0] = 'b'*64
        assert request('/internal/v1/health')[0] == 503
        assert len(checks) == before+2
