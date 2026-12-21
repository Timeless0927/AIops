"""Final-hop origin through actual accepted Host admission, without any input."""
import base64
import hashlib
import hmac
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import socket
import threading
import time
import uuid

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import pytest

from aiops.security.request_signature import RequestVerifier
from apps.aiops_dsh_runtime.http import RuntimeHTTPServer
from apps.aiops_dsh_runtime.model_provider_targets import ApprovedModelTargets
from apps.aiops_dsh_runtime.model_runtime import NativeModelRuntime
from apps.aiops_dsh_runtime.native_lifetime import NativeRoot
from apps.aiops_dsh_runtime.sdk_adapter import DshRuntimeConfig
from apps.aiops_dsh_runtime.web_assembly import RuntimeWebConfig, assemble_runtime_web
from apps.aiops_dsh_runtime.web_routing import RuntimeWebRouter
from test_dsh_runtime_http import signed


def test_actual_host_origin_home_static_ws_and_binding_rejections(tmp_path):
    source = os.environ.get('AIOPS_TEST_DSH_WEB_HOME')
    if not source:
        pytest.skip('Supply the accepted ten-package Web profile')
    home = tmp_path/'home'
    shutil.copytree(Path(source)/'profiles/aiops-web', home/'profiles/aiops-web')
    key_file = tmp_path/'hmac.key'
    key_file.write_bytes(os.urandom(32)); key_file.chmod(0o600)
    web = assemble_runtime_web(RuntimeWebConfig(True, key_file), runtime_dir=tmp_path/'runtime')
    native = NativeRoot.acquire(home)
    runtime = NativeModelRuntime(DshRuntimeConfig(dsh_home=home, workspace=tmp_path/'work',
        runtime_dir=tmp_path/'runtime', profile='aiops-web', shutdown_timeout_seconds=10,
        extra_patches=(Path('apps/aiops_dsh_runtime/readonly.patch.yml').resolve(),)),
        ApprovedModelTargets([]), native_root=native, web_access=web.host_access)
    epoch, key = 'origin-regression', Ed25519PrivateKey.generate()
    class Service:
        def health(self): return {'ready': True, 'runtime_epoch': epoch}
        def web_epoch(self): return epoch
    router = RuntimeWebRouter(runtime, runtime_epoch=lambda: epoch)
    server = RuntimeHTTPServer(('0.0.0.0', 0), Service(),
        RequestVerifier({'gateway': key.public_key()}, permitted_roles={'gateway'}),
        tls_context=None, web_router=router, web_grants=web.grants)
    worker = threading.Thread(target=server.serve_forever)
    observations, endpoint, started = [], None, False

    def principal(method, path, body=b'', *, actor='alice'):
        value = {'actor': actor, 'gsid': 'origin-regression-login', 'grantsRev': 1,
                 'exp': time.time()+30, 'nonce': uuid.uuid4().hex}
        encoded = base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip('=')
        digest = hashlib.sha256(body).hexdigest()
        signature = base64.urlsafe_b64encode(hmac.digest(key_file.read_bytes(),
            '\n'.join([method, path, encoded, digest]).encode(), 'sha256')).decode().rstrip('=')
        return {'X-AIOps-Principal': encoded, 'X-AIOps-Principal-Sig': signature,
                'X-AIOps-Body-Sha256': digest}

    def request(path, *, method='GET', body=b'', headers=None, direct=False):
        authority = endpoint.origin.removeprefix('http://') if direct else f'127.0.0.1:{server.server_port}'
        connection = http.client.HTTPConnection(authority, timeout=5)
        try:
            connection.request(method, path, body=body or None, headers=headers or {})
            response = connection.getresponse()
            result = response.status, b'' if response.status == 101 else response.read()
            response.close()
            observations.append({'path': path, 'method': method, 'direct': direct, 'status': result[0]})
            return result
        finally:
            connection.close()

    def forward(raw='/', *, method='GET', body=b'', proof=None, extra=None):
        path = mount + raw[1:]
        headers = {**signed(key, method, path, body, epoch=epoch),
                   **(principal(method, raw, body) if proof is None else proof),
                   'Origin': f'http://127.0.0.1:{server.server_port}', **(extra or {})}
        return request(path, method=method, body=body, headers=headers)

    try:
        runtime.start()  # History only: no Provider activation, session or prompt.
        route = runtime.web_route(runtime_epoch=epoch)
        endpoint, mount = route.endpoint, router.mount(route.descriptor())
        worker.start(); started = True
        web.grants.update({'actor': 'alice', 'rev': 1, 'validUntil': time.time()+15, 'sessions': []})
        # The real upstream fence stays strict, independently of the routing fix.
        assert request('/', direct=True, headers={**principal('GET', '/'),
            'Origin': f'http://127.0.0.1:{server.server_port}'}) == (403, b'unauthorized')
        status, html = forward()
        assert status == 200, html
        assert b'<html' in html.lower()
        asset = re.search(rb'(?:src|href)="(?:\./)?(assets/[^"\s]+)"', html)
        assert asset, html[:1000]
        static = '/' + asset[1].decode() + '?rev=a%2Fb&v=1&v=2'
        assert forward(static)[0] == 200
        # Case and duplicate Origin values must not survive the trusted hop.
        assert forward(extra={'origin': 'https://untrusted.invalid'})[0] == 200
        upgrade = {'Connection': 'Upgrade', 'Upgrade': 'websocket',
                   'Sec-WebSocket-Key': base64.b64encode(os.urandom(16)).decode(),
                   'Sec-WebSocket-Version': '13'}
        assert forward('/api/remote.mux', extra=upgrade)[0] == 101
        assert request(mount)[0] == 401
        assert forward(proof={})[0] == 401
        assert forward(proof=principal('GET', '/', actor='other'))[0] == 401
        wrong_sig = principal('GET', '/')
        wrong_sig['X-AIOps-Principal-Sig'] = 'invalid'
        assert forward(proof=wrong_sig)[0] == 401
        assert forward(extra=signed(key, 'GET', mount, epoch='obsolete'))[0] == 409
        stale = {**route.descriptor(), 'child_generation': 'obsolete'}
        stale_path = router.mount(stale)
        assert request(stale_path, headers={**signed(key, 'GET', stale_path, epoch=epoch),
            **principal('GET', '/')})[0] == 409
        proof = principal('GET', '/')
        assert forward(proof=proof)[0] == 200
        assert forward(proof=proof)[0] == 401  # Host principal nonce is still single-use.
        assert forward('/?q=a%2Fb&q=two', proof=principal('GET', '/?q=a/b&q=two'))[0] == 401
        body = b'{"method":"test"}'
        raw = '/api/session/page?raw=a%2Fb'
        assert forward(raw, method='POST', body=body,
                       proof=principal('POST', raw, b'changed'))[0] == 401
        assert forward(static, extra=signed(key, 'GET', mount+static[1:]+'changed', epoch=epoch))[0] == 401
    finally:
        if started:
            server.shutdown()
        server.server_close()
        if started:
            worker.join(5)
        runtime.close()
        closed = native.close()
        cleanup = {'worker_stopped': not worker.is_alive(), 'native_closed': closed}
        if endpoint:
            with pytest.raises(ProcessLookupError):
                os.kill(endpoint.pid, 0)
            cleanup['host_pid_stopped'] = True
            for name, port in [('runtime', server.server_port),
                               ('host', int(endpoint.origin.rsplit(':', 1)[1]))]:
                with socket.socket() as client:
                    client.settimeout(1)
                    cleanup[name+'_port_closed'] = client.connect_ex(('127.0.0.1', port)) != 0
        (tmp_path/'origin-evidence.json').write_text(json.dumps({'requests': observations,
            'cleanup': cleanup, 'input_submissions': 0, 'provider_activations': 0,
            'endpoint': endpoint.origin if endpoint else None,
            'host_pid': endpoint.pid if endpoint else None}, indent=2)+'\n')
        assert all(cleanup.values())
