"""Real HTTP parsing/serialization over controlled sockets; no network/listen."""
from dataclasses import replace
import hashlib
from http.server import BaseHTTPRequestHandler
import io
import ssl
import threading
import time
from types import SimpleNamespace

import pytest

from apps import observability_network as network


CERTIFICATE = b'controlled-der-certificate'
PEER = network.TLSPeer('approved-service', hashlib.sha256(CERTIFICATE).hexdigest())


class ControlledSocket:
    def __init__(self, scene):
        self.scene, self.sent, self.timeouts = scene, bytearray(), []
        self.closed, self.handshaken, self.shutdowns = False, False, 0
        self.address = None
        sock = self

        class Input(io.BytesIO):
            def read(self, size=-1):
                sock.scene.hook('read', sock)
                return super().read(min(size, sock.scene.chunk))

            read1 = read

        self.input = Input(scene.raw)

    def settimeout(self, value):
        self.timeouts.append(value)

    def connect(self, address):
        self.address = address
        self.scene.hook('connect', self)

    def do_handshake(self):
        self.scene.hook('handshake', self)
        self.handshaken = True

    def getpeercert(self, binary_form=False):
        assert binary_form and self.handshaken
        return self.scene.certificate

    def makefile(self, mode, buffering=-1):
        assert mode == 'rb'
        return self.input

    def sendall(self, data):
        if self.closed:
            raise OSError('controlled closed transport')
        self.scene.hook('write', self)
        self.sent.extend(data)

    def shutdown(self, how):
        self.shutdowns += 1

    def close(self):
        self.closed = True


def response(body=b'{}', *, status=200, headers=None):
    headers = headers if headers is not None else [('Content-Type', 'application/json'),
        ('Content-Length', str(len(body))), ('Connection', 'close')]
    return (f'HTTP/1.1 {status} controlled\r\n' +
            ''.join(f'{k}: {v}\r\n' for k, v in headers) + '\r\n').encode() + body


@pytest.fixture
def scene(monkeypatch):
    f = SimpleNamespace(now=0., raw=response(), certificate=CERTIFICATE, sockets=[], wraps=[],
                        chunk=8192, hook=lambda *_: None)
    f.clock = lambda: f.now

    def socket_factory(*args):
        sock = ControlledSocket(f)
        f.sockets.append(sock)
        return sock

    def wrap(context, raw, **kwargs):
        f.wraps.append(kwargs)
        return raw

    monkeypatch.setattr(network.socket, 'socket', socket_factory)
    monkeypatch.setattr(ssl.SSLContext, 'wrap_socket', wrap)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    f.client = network.HTTPSClient(origin='https://service.test', address=('192.0.2.7', 443),
        tls_context=context, peer=PEER, clock=f.clock, capacity=1)
    f.request = lambda **kw: f.client.request(**dict(dict(method='POST', url='https://service.test/read?q=1',
        headers=(('authorization', 'Bearer controlled'), ('content-type', 'application/json')),
        body=b'{}', deadline=12., response_limit=65536), **kw))
    yield f
    f.client.close()
    assert all(sock.closed for sock in f.sockets)


@pytest.mark.parametrize('maximum', [16384, 65536, 524288])
def test_exchange_preserves_request_response_and_verified_peer(scene, maximum):
    scene.raw = response(b'result')
    result = scene.request(response_limit=maximum)
    sock = scene.sockets[0]
    assert result.raw == b'result' and result.status == 200 and result.peer == PEER.identity
    assert result.method == 'POST' and result.url == 'https://service.test/read?q=1'
    assert result.body == b'{}' and result.request_headers[0] == ('authorization', 'Bearer controlled')
    expected = ('POST /read?q=1 HTTP/1.1\r\n' +
                ''.join(f'{k}: {v}\r\n' for k, v in result.wire_headers) + '\r\n').encode() + result.body
    assert bytes(sock.sent) == expected
    assert result.wire_headers == (('Host', 'service.test'),) + result.request_headers + (
        ('Content-Length', '2'), ('Connection', 'close'))
    assert sock.address == ('192.0.2.7', 443) and sock.closed and sock.shutdowns
    assert scene.wraps == [dict(server_hostname='service.test', do_handshake_on_connect=False)]
    assert all(0 < timeout <= 12 for timeout in sock.timeouts)


@pytest.mark.parametrize('point', ['connect', 'handshake', 'write', 'read'])
def test_original_deadline_closes_every_io_phase_without_retry(scene, point):
    def expire(stage, sock):
        if stage == point:
            scene.now = 12.
    scene.hook = expire
    with pytest.raises(TimeoutError):
        scene.request()
    assert len(scene.sockets) == 1 and scene.sockets[0].closed
    if point in ('connect', 'handshake'):
        assert not scene.sockets[0].sent


@pytest.mark.parametrize('phase', ['headers', 'body'])
def test_slow_drip_headers_and_body_share_original_deadline(scene, phase):
    scene.raw = response(b'abcdefgh')
    scene.chunk = 1
    def drip(stage, sock):
        if stage == 'read' and (phase == 'headers' or sock.input.tell() >= scene.raw.index(b'\r\n\r\n') + 4):
            scene.now += .2 if phase == 'headers' else 6.
    scene.hook = drip
    with pytest.raises(TimeoutError):
        scene.request()
    assert len(scene.sockets) == 1


@pytest.mark.parametrize('change', ['peer', 'redirect', 'oversize', 'truncated', 'chunked',
                                  'compressed', 'duplicate', 'folded', 'missing_length', 'huge_headers'])
def test_exchange_rejects_peer_route_and_response_framing(scene, change):
    if change == 'peer':
        scene.certificate = b'another-certificate'
    elif change == 'redirect':
        scene.raw = response(status=302)
    elif change == 'oversize':
        scene.raw = response(headers=[('Content-Length', '65537')])
    elif change == 'truncated':
        scene.raw = response(b'x', headers=[('Content-Length', '2')])
    elif change == 'chunked':
        scene.raw = response(headers=[('Content-Length', '2'), ('Transfer-Encoding', 'chunked')])
    elif change == 'compressed':
        scene.raw = response(headers=[('Content-Length', '2'), ('Content-Encoding', 'gzip')])
    elif change == 'duplicate':
        scene.raw = response(headers=[('Content-Length', '2'), ('content-length', '2')])
    elif change == 'folded':
        scene.raw = response(headers=[('Content-Length', '2'), ('X-Folded', 'a\r\n b')])
    elif change == 'missing_length':
        scene.raw = response(headers=[])
    else:
        scene.raw = response(headers=[('X-Large', 'a' * 16384), ('Content-Length', '2')])
    with pytest.raises(network.NetworkError):
        scene.request()
    assert len(scene.sockets) == 1 and scene.sockets[0].closed
    if change == 'peer':
        assert not scene.sockets[0].sent


@pytest.mark.parametrize('headers,status,code', [
    ([('Transfer-Encoding', 'chunked'), ('Content-Encoding', 'gzip')], 200, 'transfer_encoding_present'),
    ([('Content-Encoding', 'gzip')], 503, 'non_identity_encoding'),
    ([], 401, 'content_length_missing'),
])
def test_diagnostic_framing_preserves_business_error_status_order_and_cleanup(scene, headers, status, code):
    scene.raw = response(status=status, headers=headers)
    with pytest.raises(network.NetworkError) as caught:
        scene.request()
    assert type(caught.value) is network.NetworkError and caught.value.args == ('invalid_framing',)
    assert caught.value.diagnostic_code == code and caught.value.diagnostic_http_status == status
    assert len(scene.sockets) == 1 and scene.sockets[0].closed
    scene.raw = response()
    assert scene.request().status == 200  # capacity/cleanup still permit the next independent request


def test_diagnostic_timeout_before_status_has_no_invented_http_status(scene):
    def fail(stage, sock):
        if stage == 'handshake':
            raise TimeoutError('SECRET_CONNECT_TIMEOUT')
    scene.hook = fail
    with pytest.raises(TimeoutError) as caught:
        scene.request()
    assert type(caught.value) is TimeoutError and not hasattr(caught.value, 'diagnostic_http_status')
    assert len(scene.sockets) == 1 and scene.sockets[0].closed and not scene.sockets[0].sent


@pytest.mark.parametrize('overrides', [dict(url='http://service.test/read'),
    dict(url='https://other.test/read'), dict(url='https://service.test/read#fragment'),
    dict(url='https://service.test/read#'), dict(url='https://service.test/中文'),
    dict(headers=(('Host', 'other.test'),)), dict(headers=(('Content-Length', '1'),)),
    dict(headers=(('Proxy-Authorization', 'secret'),)), dict(headers=(('X-Input', 'bad\r\nheader'),)),
    dict(headers=(('X-Input', '1'), ('x-input', '2'))), dict(deadline=13.),
    dict(body=b'a' * 524289)])
def test_invalid_input_never_dials(scene, overrides):
    with pytest.raises(network.NetworkError):
        scene.request(**overrides)
    assert not scene.sockets


def test_capacity_is_immediate_and_released_on_failure(scene):
    denied = []
    def nested(stage, sock):
        if stage == 'handshake':
            with pytest.raises(network.NetworkError, match='connection_capacity_full'):
                scene.request()
            denied.append(True)
    scene.hook = nested
    assert scene.request().raw == b'{}' and denied == [True]
    scene.hook = lambda *_: None
    scene.certificate = b'wrong'
    with pytest.raises(network.NetworkError):
        scene.request()
    scene.certificate = CERTIFICATE
    assert scene.request().raw == b'{}'
    assert len(scene.sockets) == 3


@pytest.mark.parametrize('point', ['write', 'read'])
def test_close_aborts_active_request_and_prevents_later_dial(scene, point):
    def close(stage, sock):
        if stage == point:
            scene.client.close()
    scene.hook = close
    with pytest.raises(network.NetworkError, match='client_closed'):
        scene.request()
    assert len(scene.sockets) == 1 and scene.sockets[0].closed
    with pytest.raises(network.NetworkError, match='client_closed'):
        scene.request()
    assert len(scene.sockets) == 1


def test_clock_cannot_move_backwards_or_renew_request_budget(scene):
    scene.hook = lambda stage, sock: setattr(scene, 'now', -1.) if stage == 'handshake' else None
    with pytest.raises(network.NetworkError, match='invalid_clock'):
        scene.request()
    assert not scene.sockets[0].sent


def test_get_uses_direct_approved_address_despite_proxy_environment(scene, monkeypatch):
    monkeypatch.setenv('HTTPS_PROXY', 'https://proxy.invalid:9999')
    monkeypatch.setenv('HTTP_PROXY', 'http://proxy.invalid:9999')
    result = scene.request(method='GET', body=b'', headers=(('accept', 'application/json'),))
    assert result.request_headers == (('accept', 'application/json'),)
    assert 'Content-Length' not in dict(result.wire_headers)
    assert scene.sockets[0].address == ('192.0.2.7', 443)


def test_unverified_tls_and_ambiguous_peer_are_closed(scene):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    with pytest.raises(network.NetworkError, match='verified_tls_required'):
        network.HTTPSClient(origin='https://service.test', address=('192.0.2.7', 443),
            tls_context=context, peer=PEER, clock=scene.clock)
    sock = ControlledSocket(scene)
    sock.handshaken = True
    with pytest.raises(network.NetworkError, match='peer_mismatch'):
        network.peer_identity(sock, (PEER, replace(PEER, identity='ambiguous')))
    context.check_hostname = True
    with pytest.raises(network.NetworkError, match='verified_tls_required'):
        network.TLSListener(BaseHTTPRequestHandler, address=('0.0.0.0', 8444),
            tls_context=context, peers=(PEER,), clock=scene.clock)
    sock.close()


class ControlledServer:
    def __init__(self, address, handler, **options):
        self.address, self.handler, self.options = address, handler, options
        self.serving, self.stopped, self.closed = threading.Event(), threading.Event(), False
        self.failure = None

    def serve_forever(self, poll_interval):
        self.serving.set()
        self.stopped.wait(5)
        if self.failure:
            raise self.failure

    def shutdown(self):
        self.stopped.set()

    def server_close(self):
        self.closed = True

    def wait_closed(self, timeout):
        assert self.closed and self.stopped.is_set()


def listener(*, factory, clock=lambda: 0., **kw):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.verify_mode = ssl.CERT_REQUIRED
    return network.TLSListener(BaseHTTPRequestHandler, address=('0.0.0.0', 8444),
        tls_context=context, peers=(PEER,), clock=clock, server_factory=factory, **kw)


def test_listener_start_close_owns_only_explicit_server():
    servers = []
    def factory(*args, **kwargs):
        server = ControlledServer(*args, **kwargs)
        servers.append(server)
        return server
    runtime = listener(factory=factory)
    assert not servers
    runtime.start()
    assert servers[0].serving.wait(2)
    with pytest.raises(network.NetworkError):
        runtime.start()
    runtime.close()
    runtime.close()
    assert servers[0].closed and not runtime.thread.is_alive()
    assert servers[0].address == ('0.0.0.0', 8444)


def test_listener_start_failure_and_close_before_start_are_closed():
    def fail(*args, **kwargs):
        raise OSError('controlled bind failure')
    runtime = listener(factory=fail)
    with pytest.raises(OSError):
        runtime.start()
    runtime.close()
    with pytest.raises(network.NetworkError):
        runtime.start()
    never_started = listener(factory=fail)
    never_started.close()
    with pytest.raises(network.NetworkError):
        never_started.start()


def test_listener_thread_start_failure_closes_bound_server(monkeypatch):
    server = ControlledServer(None, None)
    runtime = listener(factory=lambda *args, **kwargs: server)
    def fail(thread):
        raise RuntimeError('controlled thread start failure')
    monkeypatch.setattr(network.threading.Thread, 'start', fail)
    with pytest.raises(RuntimeError, match='controlled thread start failure'):
        runtime.start()
    runtime.close()
    assert server.closed
    runtime.close()
    with pytest.raises(network.NetworkError):
        runtime.start()


def test_listener_background_failure_is_reported_and_closed():
    server = ControlledServer(None, None)
    server.failure = OSError('controlled accept failure')
    runtime = listener(factory=lambda *args, **kwargs: server)
    runtime.start()
    assert server.serving.wait(2)
    server.stopped.set()
    runtime.thread.join(2)
    with pytest.raises(network.NetworkError, match='listener_failed'):
        runtime.close()
    assert server.closed and not runtime.thread.is_alive()


@pytest.mark.parametrize('failure', [None, 'identity', 'handshake', 'capacity', 'deadline', 'shutdown'])
def test_real_listener_dispatch_tls_peer_capacity_and_cleanup(scene, failure, monkeypatch):
    # Exercise the production server/handler without its OS bind/accept loop.
    servers = []
    calls = []
    entered, release = threading.Event(), threading.Event()
    scene.raw = b'POST /read HTTP/1.1\r\nHost: service.test\r\nContent-Length: 2\r\n\r\n{}'

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            calls.append((self.network_peer, self.network_deadline, self.rfile.read(2)))
            if failure == 'shutdown':
                entered.set()
                assert release.wait(2)
            self.send_response(200)
            self.send_header('Content-Length', '2')
            self.end_headers()
            self.wfile.write(b'{}')

    class Server(network._TLSServer):
        def __init__(self, address, handler, **options):
            super().__init__(address, Handler, **options)
            self.stopped = threading.Event()
            servers.append(self)

        def server_bind(self):
            pass

        def server_activate(self):
            pass

        def serve_forever(self, poll_interval):
            self.stopped.wait(5)

        def shutdown(self):
            self.stopped.set()

        def shutdown_request(self, request):
            network._abort(request)

    # Run the production worker synchronously so no implicit OS service exists.
    if failure != 'shutdown':
        monkeypatch.setattr(network.ThreadingHTTPServer, 'process_request',
                            lambda server, sock, address: server.process_request_thread(sock, address))
    runtime = listener(factory=Server, clock=scene.clock, capacity=1)
    runtime.start()
    sock = ControlledSocket(scene)
    server = servers[0]
    if failure == 'identity':
        scene.certificate = b'wrong'
    elif failure == 'handshake':
        def fail(stage, transport):
            if stage == 'handshake':
                raise ssl.SSLError('controlled TLS failure')
        scene.hook = fail
    elif failure == 'deadline':
        scene.hook = lambda stage, transport: setattr(scene, 'now', 12.) if stage == 'handshake' else None
    elif failure == 'capacity':
        def nested(stage, transport):
            if stage == 'handshake':
                extra = ControlledSocket(scene)
                server.process_request(extra, ('192.0.2.9', 1))
                assert extra.closed
        scene.hook = nested
    try:
        server.process_request(sock, ('192.0.2.9', 1))
        if failure == 'shutdown':
            assert entered.wait(2)
            with pytest.raises(network.NetworkError, match='listener_shutdown_incomplete'):
                runtime.close(timeout=.01)
            release.set()
        assert sock.closed
        assert calls == ([] if failure in ('identity', 'handshake', 'deadline') else [(PEER.identity, 12., b'{}')])
        if calls and failure != 'shutdown':
            assert bytes(sock.sent).endswith(b'{}')
    finally:
        release.set()
        # A controlled clock at the original deadline still permits shutdown's
        # own, explicitly bounded management budget.
        runtime.close()
    assert not runtime.thread.is_alive()


def controlled_listener(scene, monkeypatch, handler, *, request_limit=4, response_limit=4):
    """Run the real worker/parser with only bind/accept replaced."""
    class Server(network._TLSServer):
        def server_bind(self):
            pass

        def server_activate(self):
            pass

        def serve_forever(self, poll_interval):
            self.stopped.wait(2)

        def shutdown(self):
            self.stopped.set()

    def factory(*args, **options):
        server = Server(*args, **options)
        server.stopped = threading.Event()
        return server

    monkeypatch.setattr(network.ThreadingHTTPServer, 'process_request',
                        lambda server, sock, addr: server.process_request_thread(sock, addr))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.verify_mode = ssl.CERT_REQUIRED
    return network.TLSListener(handler, address=('0.0.0.0', 8444), tls_context=context,
        peers=(PEER,), clock=scene.clock, server_factory=factory,
        request_limit=request_limit, response_limit=response_limit).start()


@pytest.mark.parametrize('declared,size', [(True, 4), (True, 5), (False, 4), (False, 5)])
def test_listener_request_body_limit_is_separate_from_headers(scene, monkeypatch, declared, size):
    accepted = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            accepted.append(self.rfile.read(size))
            self.send_response(200)
            self.send_header('Content-Length', '2')
            self.end_headers()
            self.wfile.write(b'OK')

    length = f'Content-Length: {size}\r\n' if declared else ''
    scene.raw = ('POST /read HTTP/1.1\r\nHost: service.test\r\n' + length + '\r\n').encode() + b'x' * size
    runtime = controlled_listener(scene, monkeypatch, Handler)
    sock = ControlledSocket(scene)
    try:
        runtime.server.process_request(sock, ('192.0.2.9', 1))
    finally:
        runtime.close()
    assert accepted == ([b'xxxx'] if size == 4 else [])
    assert sock.closed and not runtime.thread.is_alive()
    assert runtime.server.gate.acquire(blocking=False)
    runtime.server.gate.release()


@pytest.mark.parametrize('fragments', [(b'1234',), (b'12345',), (b'12', b'34', b'5')])
@pytest.mark.parametrize('header_mode', ['normal', 'fragmented', 'combined'])
def test_listener_response_body_limit_survives_write_boundaries(scene, monkeypatch, fragments, header_mode):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            assert self.rfile.read(2) == b'{}'
            header = b'HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\n'
            if header_mode == 'combined':
                self.wfile.write(header + b''.join(fragments))
                return
            if header_mode == 'fragmented':
                # Split the terminating CRLF across two calls as well.
                for part in (header[:8], header[8:-1], header[-1:]):
                    self.wfile.write(part)
            else:
                self.send_response(200)
                self.send_header('Content-Length', '4')
                self.end_headers()
            for part in fragments:
                self.wfile.write(part)

    scene.raw = b'POST /read HTTP/1.1\r\nContent-Length: 2\r\n\r\n{}'
    runtime = controlled_listener(scene, monkeypatch, Handler)
    sock = ControlledSocket(scene)
    try:
        runtime.server.process_request(sock, ('192.0.2.9', 1))
    finally:
        runtime.close()
    body = bytes(sock.sent).partition(b'\r\n\r\n')[2]
    assert body == (b'1234' if fragments == (b'1234',) or (
        header_mode != 'combined' and len(fragments) > 1) else b'')
    assert sock.closed


@pytest.mark.parametrize('blocking_phase', ['shutdown', 'server_close'])
def test_close_budget_covers_management_and_reuses_pending_stop(blocking_phase):
    entered, release = threading.Event(), threading.Event()
    calls = []

    class Server(ControlledServer):
        def shutdown(self):
            calls.append('shutdown')
            if blocking_phase == 'shutdown':
                entered.set()
                assert release.wait(2)
            super().shutdown()

        def server_close(self):
            calls.append('server_close')
            if blocking_phase == 'server_close':
                entered.set()
                assert release.wait(2)
            super().server_close()

    server = Server(None, None)
    runtime = listener(factory=lambda *a, **kw: server, clock=time.monotonic).start()
    assert server.serving.wait(1)
    errors = []
    def close():
        try:
            runtime.close(timeout=.01)
        except Exception as exc:
            errors.append(exc)
    worker = threading.Thread(target=close)
    worker.start()
    try:
        assert entered.wait(1)
        worker.join(.25)
        assert not worker.is_alive() and len(errors) == 1
        assert isinstance(errors[0], network.NetworkError)
        assert str(errors[0]) == 'listener_shutdown_incomplete'
        with pytest.raises(network.NetworkError, match='listener_shutdown_incomplete'):
            runtime.close(timeout=.01)
    finally:
        release.set()
        worker.join(1)
        runtime.close()
    assert calls == ['shutdown', 'server_close']
    assert server.closed and not runtime.thread.is_alive()
    assert not any(t.name == 'observability-https-close' for t in threading.enumerate())


def test_shutdown_failure_still_closes_server_and_is_reported():
    class Server(ControlledServer):
        def shutdown(self):
            super().shutdown()
            raise OSError('controlled shutdown failure')
    server = Server(None, None)
    runtime = listener(factory=lambda *a, **kw: server).start()
    assert server.serving.wait(1)
    with pytest.raises(network.NetworkError, match='listener_shutdown_failed'):
        runtime.close()
    runtime.thread.join(1)
    assert server.closed and not runtime.thread.is_alive()
    assert not any(t.name == 'observability-https-close' for t in threading.enumerate())


def chunked(body):
    return f'{len(body):x}\r\n'.encode() + body + b'\r\n0\r\n\r\n' if body else b'0\r\n\r\n'


@pytest.mark.parametrize('coding,fragment', [('chunked', 8192), ('ChUnKeD', 1), (' \tChUnKeD \t', 1)])
def test_datasource_chunked_decodes_without_changing_observed_exchange(scene, coding, fragment):
    scene.raw = response(b'{ }', headers=[('Content-Length', '3')])
    assert scene.request(allow_chunked_response=True).raw == b'{ }'
    scene.raw = response(chunked(b'{ }'), headers=[('Transfer-Encoding', coding)])
    scene.chunk = fragment
    out = scene.request(allow_chunked_response=True)
    assert out.raw == b'{ }' and out.status == 200 and out.peer == PEER.identity
    assert dict(out.headers)['Transfer-Encoding'] == coding.lstrip(' \t')
    assert 'Content-Length' not in dict(out.headers) and out.body == b'{}'
    assert out.url == 'https://service.test/read?q=1' and out.request_headers[0][0] == 'authorization'
    with pytest.raises(network.NetworkError):
        scene.request()  # identical legal chunked bytes remain forbidden for internal callers


@pytest.mark.parametrize('value', [0, 1, None, 'true'])
def test_chunked_option_requires_actual_bool_before_dial(scene, value):
    with pytest.raises(network.NetworkError):
        scene.request(allow_chunked_response=value)
    assert not scene.sockets


@pytest.mark.parametrize('headers', [
    [('Transfer-Encoding', 'chunked'), ('Content-Length', '2')],
    [('Transfer-Encoding', 'chunked'), ('transfer-encoding', 'chunked')],
    [('Transfer-Encoding', 'gzip, chunked')], [('Transfer-Encoding', 'identity')],
    [('Content-Length', '2'), ('content-length', '2')], [('Content-Length', '2, 2')],
    [('Content-Length', '02')], [('Transfer-Encoding', 'chunked'), ('Content-Encoding', 'gzip')], []])
def test_datasource_rejects_ambiguous_or_unsupported_headers(scene, headers):
    scene.raw = response(chunked(b'{}'), headers=headers)
    with pytest.raises(network.NetworkError):
        scene.request(allow_chunked_response=True)
    assert len(scene.sockets) == 1 and scene.sockets[0].closed
    scene.raw = response()
    assert scene.request().raw == b'{}'  # failure released capacity, no automatic retry


@pytest.mark.parametrize('body', [
    b'+2\r\n{}\r\n0\r\n\r\n', b'0x2\r\n{}\r\n0\r\n\r\n', b'-1\r\n', b'1_0\r\n',
    b'00000000\r\n', b'2\n{}\r\n0\r\n\r\n', b'2\r\n{}XX0\r\n\r\n',
    b'3\r\n{}', b'2\r\n{}\r', b'2\r\n{}\r\n', b'2\r\n{}\r\n0\r\n',
    b'2;foo=bar\r\n{}\r\n0\r\n\r\n', b'0\r\nX-Trailer: value\r\n\r\n'])
def test_datasource_rejects_bad_or_incomplete_chunk_framing(scene, body):
    scene.raw = response(body, headers=[('Transfer-Encoding', 'chunked')])
    scene.chunk = 1
    with pytest.raises(network.NetworkError):
        scene.request(allow_chunked_response=True)
    assert len(scene.sockets) == 1 and scene.sockets[0].closed
    scene.raw = response()
    assert scene.request().raw == b'{}'


@pytest.mark.parametrize('size,ending,pieces', [
    (0, True, 1), (65536, True, 1), (65537, True, 1), (65536, False, 1),
    (65536, True, 2), (65537, True, 2)])
def test_datasource_decoded_limit_requires_complete_terminal_chunk(scene, size, ending, pieces):
    body = b'x' * size
    encoded = chunked(body)
    if pieces == 2:
        encoded = chunked(body[:32768])[:-5] + chunked(body[32768:])
    scene.raw = response(encoded if ending else encoded[:-2], headers=[('Transfer-Encoding', 'chunked')])
    if size <= 65536 and ending:
        assert scene.request(allow_chunked_response=True).raw == body
    else:
        with pytest.raises(network.NetworkError):
            scene.request(allow_chunked_response=True)
    assert len(scene.sockets) == 1 and scene.sockets[0].closed


@pytest.mark.parametrize('size,header_bytes,error', [
    (2, 16376, None), (2, 16377, 'headers_too_large'),
    (65536, 16371, None), (65536, 16372, 'input_too_large')])
def test_datasource_preserves_actual_metadata_and_wire_limits(scene, size, header_bytes, error):
    headers = [('Transfer-Encoding', 'chunked'), ('X-Pad', '')]
    head = response(headers=headers)
    headers[1] = ('X-Pad', 'x' * (header_bytes - head.index(b'\r\n\r\n') - 4))
    scene.raw = response(chunked(b'x' * size), headers=headers)
    assert scene.raw.index(b'\r\n\r\n') + 4 == header_bytes
    if error:
        with pytest.raises(network.NetworkError, match=error):
            scene.request(allow_chunked_response=True)
    else:
        assert scene.request(allow_chunked_response=True).raw == b'x' * size
    assert len(scene.sockets) == 1 and scene.sockets[0].closed


@pytest.mark.parametrize('point', ['size', 'data', 'terminal', 'close'])
def test_datasource_deadline_and_close_cover_chunk_framing(scene, point):
    scene.raw = response(chunked(b'{}'), headers=[('Transfer-Encoding', 'chunked')])
    start = scene.raw.index(b'\r\n\r\n') + 4
    offset = start + {'size': 0, 'data': 3, 'terminal': 7, 'close': 7}[point]
    scene.chunk = 1
    def interrupt(stage, sock):
        if stage == 'read' and sock.input.tell() >= offset:
            if point == 'close':
                scene.client.close()
            else:
                scene.now += 6.
    scene.hook = interrupt
    with pytest.raises((network.NetworkError, TimeoutError)):
        scene.request(allow_chunked_response=True)
    assert len(scene.sockets) == 1 and scene.sockets[0].closed
    if point != 'close':
        scene.hook, scene.now, scene.raw = lambda *_: None, 0., response()
        assert scene.request().raw == b'{}'
