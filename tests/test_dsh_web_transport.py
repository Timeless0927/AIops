"""DSH HTTP adapter and opaque upgrade bytes through real local stdlib sockets."""
from contextlib import contextmanager
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import socket
import threading

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from aiops.security.request_signature import RequestVerifier
from apps.aiops_dsh_runtime.http import RuntimeHTTPServer
from apps.dsh_web_transport import DshWebTransport
from test_dsh_runtime_http import signed


@contextmanager
def mounted():
    calls, events = [], []
    class Host(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'
        def log_message(self, *_): pass
        def do_GET(self):
            calls.append((self.path, dict(self.headers)))
            if self.path.startswith('/redirect?'):
                self.send_response(302)
                self.send_header('Location', '/next?value=one%2Ftwo&keep=2')
                self.send_header('Content-Length', '0')
                self.end_headers()
            elif self.headers.get('Upgrade') == 'websocket':
                # Coalesce the response headers with the first protocol bytes.
                self.connection.sendall(b'HTTP/1.1 101 Switching Protocols\r\n'
                    b'Connection: Upgrade\r\nUpgrade: websocket\r\n\r\nREADY')
                if self.path == '/api/hold':
                    while self.rfile.read(1):
                        pass
                else:
                    data = self.rfile.read(4)
                    self.connection.sendall(data)
            else:
                self.send_response(200)
                self.send_header('Content-Length', '7')
                self.send_header('Set-Cookie', 'owner=must-not-leak')
                self.end_headers(); self.wfile.write(b'fixture')
            self.close_connection = True
    host = ThreadingHTTPServer(('127.0.0.1', 0), Host)
    key = Ed25519PrivateKey.generate()
    class Service:
        def health(self): return {'ready': True, 'runtime_epoch': 'epoch-1'}
        def web_epoch(self): return 'epoch-1'
    transport = DshWebTransport(f'http://127.0.0.1:{host.server_port}',
        request_headers=lambda *_: {'Cookie': 'owner=isolated', 'Host': 'dsh-host.internal'},
        observe=events.append)
    runtime = RuntimeHTTPServer(('127.0.0.1', 0), Service(),
        RequestVerifier({'gateway': key.public_key()}, permitted_roles={'gateway'}),
        tls_context=None, web_transport=transport)
    threads = [threading.Thread(target=s.serve_forever) for s in (host, runtime)]
    for thread in threads: thread.start()
    try:
        yield runtime, key, calls, events
    finally:
        runtime.shutdown(); runtime.server_close()
        host.shutdown(); host.server_close()
        for thread in threads:
            thread.join(3)
            assert not thread.is_alive()


def test_signed_http_mount_preserves_query_and_separates_credentials():
    with mounted() as (runtime, key, calls, events):
        path = '/dsh/plugins/?combo=one&rev=two'
        connection = http.client.HTTPConnection('127.0.0.1', runtime.server_port, timeout=3)
        headers = {**signed(key, 'GET', path), 'Cookie': 'browser=untrusted',
                   'Authorization': 'browser-secret', 'X-AIOps-Principal': 'untrusted'}
        connection.request('GET', path, headers=headers)
        response = connection.getresponse()
        assert response.status == 200 and response.read() == b'fixture'
        assert response.getheader('Set-Cookie') is None
        connection.close()
        assert calls[0][0] == '/plugins/?combo=one&rev=two'
        upstream_headers = {k.lower(): v for k, v in calls[0][1].items()}
        assert upstream_headers['cookie'] == 'owner=isolated'
        assert upstream_headers['host'] == 'dsh-host.internal'
        assert 'authorization' not in upstream_headers
        assert not any(k.startswith('x-aiops-') for k in upstream_headers)


def test_two_hop_redirect_maps_upstream_mount_and_preserves_query():
    with mounted() as (runtime, key, calls, _):
        transport = DshWebTransport(f'http://127.0.0.1:{runtime.server_port}',
            upstream_prefix='/dsh/', request_headers=lambda method, path, body: signed(key, method, path, body))
        class Gateway(BaseHTTPRequestHandler):
            def log_message(self, *_): pass
            def do_GET(self):
                transport.forward(self, b'')
        gateway = ThreadingHTTPServer(('0.0.0.0', 0), Gateway)
        thread = threading.Thread(target=gateway.serve_forever)
        thread.start()
        connection = http.client.HTTPConnection('127.0.0.1', gateway.server_port, timeout=3)
        try:
            connection.request('GET', '/dsh/redirect?source=browser%2Ftest')
            response = connection.getresponse()
            assert response.status == 302
            assert response.getheader('Location') == '/dsh/next?value=one%2Ftwo&keep=2'
            assert response.read() == b''
            assert calls[0][0] == '/redirect?source=browser%2Ftest'
        finally:
            connection.close()
            gateway.shutdown(); gateway.server_close(); thread.join(3)
            assert not thread.is_alive()


def test_http_and_upgrade_reject_unsigned_tampered_and_replayed_before_host():
    with mounted() as (runtime, key, calls, _):
        path = '/dsh/api/remote.mux'
        def get(headers):
            c = http.client.HTTPConnection('127.0.0.1', runtime.server_port, timeout=3)
            c.request('GET', path, headers=headers)
            r = c.getresponse(); r.read(); status = r.status; c.close(); return status
        for upgrade in ({}, {'Upgrade': 'websocket', 'Connection': 'Upgrade'}):
            assert get(upgrade) == 401
            assert get({**signed(key, 'GET', path+'changed'), **upgrade}) == 401
        assert calls == []
        headers = signed(key, 'GET', path)
        assert get(headers) == 200
        assert get(headers) == 409
        assert len(calls) == 1


def test_upgrade_preserves_coalesced_bytes_both_directions_and_closes():
    with mounted() as (runtime, key, calls, events):
        path = '/dsh/api/remote.mux'
        headers = {**signed(key, 'GET', path), 'Host': 'localhost',
                   'Connection': 'keep-alive,Upgrade', 'Upgrade': 'websocket'}
        with socket.create_connection(('127.0.0.1', runtime.server_port), timeout=3) as client:
            # The HTTP parser may prefetch these initial application bytes.
            client.sendall(('GET '+path+' HTTP/1.1\r\n'+''.join(
                f'{k}: {v}\r\n' for k, v in headers.items())+'\r\n').encode()+b'PING')
            data = b''
            while b'READYPING' not in data:
                part = client.recv(65536)
                assert part
                data += part
            assert data.startswith(b'HTTP/1.1 101')
        assert calls[0][0] == '/api/remote.mux'
        # Server shutdown below joins the transport too; buffered bytes must
        # not hang a worker after either peer has ended the upgraded socket.


def test_runtime_close_ends_an_active_upgrade_without_waiting_for_browser():
    with mounted() as (runtime, key, _, _):
        path = '/dsh/api/hold'
        client = socket.create_connection(('127.0.0.1', runtime.server_port), timeout=3)
        closer = None
        errors = []
        try:
            headers = {**signed(key, 'GET', path), 'Connection': 'Upgrade', 'Upgrade': 'websocket'}
            client.sendall(('GET '+path+' HTTP/1.1\r\n'+''.join(
                f'{k}: {v}\r\n' for k, v in headers.items())+'\r\n').encode())
            data = b''
            while b'READY' not in data:
                data += client.recv(65536)
            runtime.shutdown()
            def close():
                try:
                    runtime.server_close()
                except Exception as error:
                    errors.append(error)
            closer = threading.Thread(target=close)
            closer.start(); closer.join(3)
            closed_while_browser_connected = not closer.is_alive()
        finally:
            client.close()
            if closer is not None:
                closer.join(25)
        assert closed_while_browser_connected
        assert not errors
