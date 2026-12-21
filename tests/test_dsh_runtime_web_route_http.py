"""Signed generation mounts reuse the byte carrier through local HTTP sockets."""
from contextlib import contextmanager
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
import threading

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import pytest

from aiops.security.request_signature import RequestVerifier
from apps.aiops_dsh_runtime.http import RuntimeHTTPServer
from apps.aiops_dsh_runtime.web_routing import RuntimeWebRouter
from test_dsh_runtime_http import signed
from test_dsh_runtime_web_routes import runtime_case
from test_dsh_native_execution import identity


@contextmanager
def mounted(tmp_path, *, enabled=True, principal=False):
    calls = []
    class Host(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'
        def log_message(self, *_): pass
        def do_GET(self):
            calls.append((self.path, dict(self.headers)))
            if self.headers.get('Upgrade') == 'websocket':
                self.connection.sendall(b'HTTP/1.1 101 Switching Protocols\r\n'
                    b'Connection: Upgrade\r\nUpgrade: websocket\r\n\r\nREADY')
                while self.rfile.read(1): pass
            else:
                self.send_response(200); self.send_header('Content-Length', '7')
                self.end_headers(); self.wfile.write(b'fixture')
            self.close_connection = True
    host = ThreadingHTTPServer(('0.0.0.0', 0), Host)
    key = Ed25519PrivateKey.generate()
    epoch = ['epoch']
    class Service:
        def health(self): return {'ready': True, 'runtime_epoch': epoch[0]}
        def web_epoch(self): return epoch[0]
    with runtime_case(tmp_path) as (runtime, sdks, _, _, _):
        from apps.aiops_dsh_runtime.web_routing import HostWebEndpoint
        sdks[0].endpoint = HostWebEndpoint(f'http://127.0.0.1:{host.server_port}', 42, 'history-lease')
        router = RuntimeWebRouter(runtime, runtime_epoch=lambda: epoch[0])
        server = RuntimeHTTPServer(('0.0.0.0', 0), Service(),
            RequestVerifier({'gateway': key.public_key(), 'consumer': key.public_key()},
                            permitted_roles={'gateway', 'consumer'}, roles={'gateway': 'gateway', 'consumer': 'consumer'}),
            tls_context=None, web_router=router if enabled else None)
        if principal:
            from apps.aiops_dsh_runtime.web_access.grants import WebGrants
            server.web_grants = WebGrants(clock=lambda: 100, publish=lambda _: None)
        threads = [threading.Thread(target=s.serve_forever) for s in (host, server)]
        for thread in threads: thread.start()
        def request(path, body=b'', *, method='GET', headers=None):
            connection = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=3)
            try:
                connection.request(method, path, body=body, headers=headers if headers is not None else
                    {**signed(key, method, path, body, epoch=epoch[0]), 'Content-Type': 'application/json'})
                response = connection.getresponse()
                return response.status, response.read()
            finally:
                connection.close()
        def resolve(sid):
            status, body = request(router.prefix + '/route', json.dumps({'native_id': sid}).encode(), method='POST')
            assert status == 200, body
            return json.loads(body)
        try:
            yield runtime, sdks, server, router, key, request, resolve, calls, epoch
        finally:
            server.shutdown(); server.server_close(); host.shutdown(); host.server_close()
            for thread in threads:
                thread.join(3); assert not thread.is_alive()


def test_signed_mount_binds_sid_generation_and_query_before_forwarding(tmp_path):
    with mounted(tmp_path) as (runtime, sdks, _, router, key, request, resolve, calls, epoch):
        cold = resolve('native')
        assert set(cold) == {'runtime_epoch', 'native_id', 'child_generation', 'owner_kind'}
        path = router.mount(cold) + 'plugins/?combo=one&rev=two'
        assert request(path) == (200, b'fixture')
        assert calls[-1][0] == '/plugins/?combo=one&rev=two'
        runtime.prepare_input(identity())
        live = resolve('native')
        sdks[1].endpoint = sdks[0].endpoint
        assert request(path)[0] == 409
        live_path = router.mount(live) + 'api/remote.mux'
        assert request(live_path) == (200, b'fixture')
        before = len(calls)
        assert request(live_path.replace('/native/', '/other/'))[0] == 409
        assert request(live_path, headers={})[0] == 401
        assert request(live_path+'changed', headers=signed(key, 'GET', live_path, epoch='epoch'))[0] == 401
        assert request(live_path, headers=signed(key, 'GET', live_path, epoch='old'))[0] == 409
        headers = signed(key, 'GET', live_path, epoch='epoch')
        headers['X-AIOps-Key-Id'] = 'consumer'
        assert request(live_path, headers=headers)[0] == 403
        assert len(calls) == before
        runtime.retire_input(identity())
        assert request(live_path)[0] == 409
        assert resolve('native')['owner_kind'] == 'history'


def test_resolution_rejects_endpoint_and_ambiguous_scope_input(tmp_path):
    with mounted(tmp_path) as (_, _, _, router, _, request, _, calls, _):
        for value in ({'native_id': None, 'upstream': 'http://127.0.0.1:1'},
                      {'native_id': None, 'pid': 42}, {'native_id': None, 'port': 80},
                      {'native_id': 'one/two'}):
            assert request(router.prefix+'/route', json.dumps(value).encode(), method='POST')[0] == 400
        duplicate = b'{' + b'"native_id":"one","native_id":"two"' + b'}'
        assert request(router.prefix+'/route', duplicate, method='POST')[0] == 400
        assert calls == []


def test_first_cold_generation_is_bound_to_exact_sid_or_shell_scope(tmp_path):
    with mounted(tmp_path) as (_, sdks, _, router, _, request, resolve, calls, _):
        native, other, shell = (resolve(sid) for sid in ('native', 'other', None))
        assert resolve('native') == native
        for descriptor in (native, other, shell):
            assert request(router.mount(descriptor)) == (200, b'fixture')
        before = len(calls)
        for source in (native, other, shell):
            for destination in (native, other, shell):
                if source['native_id'] != destination['native_id']:
                    altered = {**source, 'native_id': destination['native_id']}
                    assert request(router.mount(altered))[0] == 409
        assert len(calls) == before and len(sdks) == 1


def test_generation_change_closes_existing_mux_without_retaining_child(tmp_path):
    with mounted(tmp_path) as (runtime, sdks, server, router, key, _, resolve, calls, epoch):
        cold = resolve('native')
        path = router.mount(cold) + 'api/remote.mux'
        client = socket.create_connection(('127.0.0.1', server.server_port), timeout=3)
        try:
            headers = {**signed(key, 'GET', path, epoch='epoch'), 'Connection': 'Upgrade', 'Upgrade': 'websocket'}
            client.sendall(('GET '+path+' HTTP/1.1\r\n'+''.join(
                f'{k}: {v}\r\n' for k, v in headers.items())+'\r\n').encode())
            data = b''
            while b'READY' not in data:
                data += client.recv(4096)
            runtime.prepare_input(identity())
            assert resolve('native')['owner_kind'] == 'input'
            assert client.recv(4096) == b''
            runtime.retire_input(identity())
            assert sdks[1].quiesced and resolve('native')['owner_kind'] == 'history'
        finally:
            client.close()


def test_new_router_is_unmounted_by_default(tmp_path):
    with mounted(tmp_path, enabled=False) as (_, _, _, router, _, request, _, calls, _):
        assert request(router.prefix+'/route', json.dumps({'native_id': None}).encode(), method='POST')[0] == 404
        assert calls == []


def test_fast_live_retire_never_revalidates_old_cold_mount_and_epoch_is_fenced(tmp_path):
    with mounted(tmp_path) as (runtime, sdks, _, router, key, request, resolve, calls, epoch):
        cold = resolve('native')
        path = router.mount(cold) + 'api/session/page'
        runtime.prepare_input(identity())
        runtime.retire_input(identity())
        assert request(path)[0] == 409
        new_cold = resolve('native')
        assert new_cold['child_generation'] != cold['child_generation']
        assert request(router.mount(new_cold) + 'api/session/page')[0] == 200
        old_headers = signed(key, 'GET', path, epoch='epoch')
        epoch[0] = 'next-epoch'
        assert request(path, headers=old_headers)[0] == 409


def test_route_scope_never_reaches_host_headers(tmp_path):
    with mounted(tmp_path) as (_, _, _, router, key, request, resolve, calls, _):
        path = router.mount(resolve('native')) + 'plugins/?rev=1'
        headers = {**signed(key, 'GET', path, epoch='epoch'), 'X-AIOps-Upstream': 'http://127.0.0.1:1',
                   'X-AIOps-Port': '1', 'X-AIOps-Pid': '42', 'Cookie': 'browser=untrusted'}
        assert request(path, headers=headers)[0] == 200
        assert calls[0][0] == '/plugins/?rev=1'
        assert not any(k.lower().startswith('x-aiops-') or k.lower() == 'cookie' for k in calls[0][1])


@pytest.mark.parametrize('raw', ['/', '/assets/app.js?rev=a%2Fb&rev=two', '/api/remote.mux?raw=%2F'])
def test_final_hop_headers_preserve_proof_and_raw_target(tmp_path, raw):
    with mounted(tmp_path, principal=True) as (_, sdks, server, router, key, request, resolve, calls, _):
        path = router.mount(resolve('native')) + raw[1:]
        proof = {'X-AIOps-Principal': 'public-principal-with-nonce',
                 'X-AIOps-Principal-Sig': 'unchanged-hmac', 'X-AIOps-Body-Sha256': 'a'*64}
        headers = {**signed(key, 'GET', path, epoch='epoch'), **proof,
                   'Origin': 'http://runtime.internal:9000', 'origin': 'https://browser.invalid',
                   'Host': 'browser.invalid', 'Cookie': 'browser=untrusted'}
        if raw.startswith('/api/'):
            headers.update({'Connection': 'Upgrade', 'Upgrade': 'websocket',
                            'Sec-WebSocket-Key': 'unchanged-websocket-key', 'Sec-WebSocket-Version': '13'})
            with socket.create_connection(('127.0.0.1', server.server_port), timeout=3) as client:
                client.sendall(('GET '+path+' HTTP/1.1\r\n'+''.join(
                    f'{k}: {v}\r\n' for k, v in headers.items())+'\r\n').encode())
                data = b''
                while b'READY' not in data:
                    data += client.recv(4096)
                assert data.startswith(b'HTTP/1.1 101')
        else:
            assert request(path, headers=headers) == (200, b'fixture')
        target, wire = calls[-1]
        origin = sdks[0].endpoint.origin
        assert target == raw
        assert wire['Origin'] == origin and wire['Host'] == origin.removeprefix('http://')
        assert sum(name.lower() == 'origin' for name in wire) == 1
        assert all(wire[name] == value for name, value in proof.items())
        assert not any(name.lower() in {'cookie', 'authorization', 'x-aiops-signature',
            'x-aiops-runtime-epoch', 'x-aiops-pid'} for name in wire)
        if raw.startswith('/api/'):
            assert wire['Sec-WebSocket-Key'] == 'unchanged-websocket-key'
            assert wire['Connection'] == 'Upgrade' and wire['Upgrade'] == 'websocket'
