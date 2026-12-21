"""Real local HTTP/TLS positive and denial controls for the native byte relay."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
import ssl
import threading
import time
from urllib.parse import urlsplit

from cryptography import x509
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from cryptography.x509.oid import NameOID
import pytest

from aiops.contracts.dsh_model_provider import ModelProviderError, ProviderRevision
from apps.aiops_dsh_runtime.model_provider_targets import ApprovedModelTargets
from apps.aiops_dsh_runtime.model_transport import ModelTransport, ModelTransportError

HOST = 'fixture.model.svc.cluster.local'
KEY = 'synthetic-model-only-key'
BODY = b'{ "model": "approved-model", "messages": [], "stream": true }'


@contextmanager
def upstream(*, status=200, body=b'{"ok":true}', headers=None, stream=None, tls=None):
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            calls.append({'path': self.path, 'headers': dict(self.headers),
                          'body': self.rfile.read(int(self.headers['Content-Length']))})
            try:
                self.send_response(status)
                for key, value in (headers or {'Content-Type': 'application/json'}).items():
                    self.send_header(key, value)
                self.end_headers()
                if stream:
                    stream(self.wfile)
                else:
                    self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ssl.SSLError):
                pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    server.daemon_threads, server.block_on_close = True, False
    if tls is not None:
        server.socket = tls.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
    thread.start()
    try:
        yield server.server_port, calls
    finally:
        server.shutdown()
        server.server_close()
        thread.join(1)


def revision(port, *, host=HOST, scheme='http', timeout=3):
    return ProviderRevision('revision-1', f'{scheme}://{host}:{port}/v1',
                            'cluster_internal', 'approved-model', timeout, KEY)


def targets(value):
    return ApprovedModelTargets([{'endpoint': value.endpoint,
                                  'endpoint_scope': value.endpoint_scope,
                                  'protocol': 'openai-completions'}])


@contextmanager
def relay(value, *, policy=None, resolver=None, tls=None, on_result=None):
    transport = ModelTransport(value, policy or targets(value),
                               resolver=resolver or (lambda host, port: ['127.0.0.1']),
                               ssl_context=tls, on_result=on_result)
    transport.start()
    try:
        yield transport
    finally:
        transport.close()


def request(transport, *, body=BODY, path='/v1/chat/completions', method='POST', headers=None):
    parsed = urlsplit(transport.base_url)
    connection = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=4)
    actual = {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + transport.marker}
    actual.update(headers or {})
    try:
        connection.request(method, path, body, actual)
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        connection.close()


def raw_request(transport, text, *, read=True):
    sock = socket.create_connection(('127.0.0.1', urlsplit(transport.base_url).port), timeout=3)
    sock.sendall(text)
    if not read:
        return sock
    try:
        response = http.client.HTTPResponse(sock)
        response.begin()
        return response.status, response.read()
    finally:
        sock.close()


def test_exact_bytes_and_parent_key_without_child_headers():
    with upstream(headers={'Content-Type': 'application/json', 'Set-Cookie': 'private=secret',
                           'Location': 'http://ignored.invalid/'}) as (port, calls):
        with relay(revision(port)) as transport:
            status, headers, data = request(transport, headers={'Cookie': 'user-cookie',
                'Proxy-Authorization': 'platform-secret', 'X-Untrusted': 'ignore'})
            assert (status, data) == (200, b'{"ok":true}')
            assert 'Set-Cookie' not in headers and 'Location' not in headers
            assert calls[0]['body'] == BODY and calls[0]['path'] == '/v1/chat/completions'
            assert calls[0]['headers']['Authorization'] == 'Bearer ' + KEY
            assert calls[0]['headers']['Host'] == f'{HOST}:{port}'
            assert not {'Cookie', 'Proxy-Authorization', 'X-Untrusted'} & calls[0]['headers'].keys()
            assert transport.marker not in str(calls)
            assert KEY not in repr(transport) and KEY not in repr(revision(port))


def test_sse_first_chunk_arrives_before_upstream_completes():
    release = threading.Event()
    first, last = b'data: {"delta":"first"}\n\n', b'data: [DONE]\n\n'

    def stream(writer):
        writer.write(first)
        writer.flush()
        release.wait(3)
        writer.write(last)

    with upstream(headers={'Content-Type': 'text/event-stream'}, stream=stream) as (port, _):
        with relay(revision(port)) as transport:
            connection = http.client.HTTPConnection('127.0.0.1', urlsplit(transport.base_url).port, timeout=2)
            try:
                connection.request('POST', '/v1/chat/completions', BODY,
                    {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + transport.marker})
                response = connection.getresponse()
                assert response.read(len(first)) == first
                assert not release.is_set()
                release.set()
                assert response.read() == last
            finally:
                release.set()
                connection.close()


@pytest.mark.parametrize('mutation,expected', [
    ({'headers': {'Authorization': 'Bearer wrong'}}, 401),
    ({'headers': {'Host': 'arbitrary.invalid'}}, 403),
    ({'path': '/v1/chat/completions?forward=elsewhere'}, 404),
    ({'path': 'http://unapproved.invalid/v1/chat/completions'}, 404),
    ({'path': '/v1/embeddings'}, 404),
    ({'method': 'CONNECT'}, 501),
    ({'method': 'GET'}, 501),
    ({'headers': {'Transfer-Encoding': 'chunked'}}, 400),
    ({'headers': {'Content-Encoding': 'gzip'}}, 400),
    ({'headers': {'Content-Type': 'text/plain'}}, 400),
    ({'headers': {'Content-Length': '4194305'}}, 413),
    ({'body': b'{"model":"different"}'}, 409),
    ({'body': b'{"model":"approved-model","model":"approved-model"}'}, 400),
])
def test_rejection_has_ready_positive_control(mutation, expected):
    with upstream() as (port, calls):
        with relay(revision(port)) as transport:
            assert request(transport)[0] == 200
            assert request(transport, **mutation)[0] == expected
            assert len(calls) == 1


@pytest.mark.parametrize('extra', ['Content-Length: 2', 'Host: other',
                                  'Authorization: Bearer other', 'Content-Type: application/json'])
def test_duplicate_critical_headers_denied(extra):
    with upstream() as (port, calls):
        with relay(revision(port)) as transport:
            assert request(transport)[0] == 200
            data = (f'POST /v1/chat/completions HTTP/1.1\r\nHost: 127.0.0.1:{urlsplit(transport.base_url).port}'
                    f'\r\nAuthorization: Bearer {transport.marker}\r\nContent-Type: application/json'
                    f'\r\nContent-Length: {len(BODY)}\r\n{extra}\r\n\r\n').encode() + BODY
            assert raw_request(transport, data)[0] == 400
            assert len(calls) == 1


@pytest.mark.parametrize('status', [300, 301, 302, 303, 304, 305, 307, 308, 399])
def test_redirect_is_never_followed_or_exposed(status):
    with upstream(status=status, headers={'Content-Type': 'application/json',
                                         'Location': '/v1/chat/completions'}, body=KEY.encode()) as (port, calls):
        with relay(revision(port)) as transport:
            actual, headers, body = request(transport)
            assert actual == 502 and b'model_redirect_rejected' in body
            assert 'Location' not in headers and KEY.encode() not in body and len(calls) == 1


@pytest.mark.parametrize('upstream_status,expected,code', [
    (401, 401, 'authentication_failed'), (403, 403, 'authentication_failed'),
    (429, 429, 'rate_limited'), (408, 504, 'timeout'),
    (400, 502, 'provider_rejected'), (503, 502, 'provider_unavailable')])
def test_error_body_and_headers_do_not_escape(upstream_status, expected, code):
    with upstream(status=upstream_status, body=KEY.encode(), headers={
            'Content-Type': 'application/json', 'Set-Cookie': KEY}) as (port, calls):
        with relay(revision(port)) as transport:
            status, headers, body = request(transport)
            assert status == expected and code.encode() in body
            assert KEY.encode() not in body and 'Set-Cookie' not in headers and len(calls) == 1


def test_policy_is_required_and_rechecked_before_each_request():
    class RevocablePolicy:
        def __init__(self, approved):
            self.approved, self.revoked = approved, False

        def require_allowed(self, endpoint, scope):
            self.approved.require_allowed(endpoint, scope)
            if self.revoked:
                raise ModelProviderError('revoked', 'revoked')

    with upstream() as (port, calls):
        value = revision(port)
        with pytest.raises(ModelProviderError):
            ModelTransport(value, ApprovedModelTargets([]))
        policy = RevocablePolicy(targets(value))
        with relay(value, policy=policy) as transport:
            assert request(transport)[0] == 200
            policy.revoked = True
            assert request(transport)[0] == 403 and len(calls) == 1


@pytest.mark.parametrize('addresses', [[], ['127.0.0.1', '8.8.8.8'], ['0.0.0.0'],
                                        ['224.0.0.1'], ['invalid'], ['fe80::1%en0']])
def test_dns_revalidation_rejects_invalid_or_mixed_scope(addresses):
    answer = ['127.0.0.1']
    with upstream() as (port, calls):
        with relay(revision(port), resolver=lambda host, port: list(answer)) as transport:
            assert request(transport)[0] == 200
            answer[:] = addresses
            assert request(transport)[0] == 502 and len(calls) == 1


def test_external_rejects_private_dns_before_socket_connect():
    with upstream() as (port, calls):
        value = replace(revision(port, scheme='https'), endpoint_scope='external')
        with relay(value) as transport:
            assert request(transport)[0] == 502 and calls == []


def test_numeric_pinning_uses_only_one_dns_resolution(monkeypatch):
    lookups = []
    original = socket.getaddrinfo

    def numeric_only(host, *args, **kwargs):
        assert host == '127.0.0.1', 'unexpected second hostname lookup'
        return original(host, *args, **kwargs)

    def resolver(host, port):
        lookups.append((host, port))
        return ['127.0.0.1']

    with upstream() as (port, calls):
        with relay(revision(port), resolver=resolver) as transport:
            monkeypatch.setattr(socket, 'getaddrinfo', numeric_only)
            assert request(transport)[0] == 200 and lookups == [(HOST, port)] and len(calls) == 1


@pytest.fixture
def tls_contexts(tmp_path):
    key = Ed25519PrivateKey.generate()
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, HOST)])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=1)).not_valid_after(now + timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(HOST)]), critical=False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True).sign(key, None))
    cert_path, key_path = tmp_path / 'ca.pem', tmp_path / 'key.pem'
    cert_path.write_bytes(cert.public_bytes(Encoding.PEM))
    key_path.write_bytes(key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()))
    key_path.chmod(0o600)
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(cert_path, key_path)
    return server, ssl.create_default_context(cafile=str(cert_path))


def test_tls_checks_chain_and_original_hostname(tls_contexts):
    server, client = tls_contexts
    with upstream(tls=server) as (port, calls):
        with relay(revision(port, scheme='https'), tls=client) as transport:
            assert request(transport)[0] == 200
        with relay(revision(port, scheme='https')) as transport:
            assert request(transport)[0] == 502
        with relay(revision(port, scheme='https', host='wrong.model.svc'), tls=client) as transport:
            assert request(transport)[0] == 502
        assert len(calls) == 1
    client.check_hostname = False
    with pytest.raises(ValueError, match='verification'):
        ModelTransport(revision(1), targets(revision(1)), ssl_context=client)


@pytest.mark.parametrize('headers,body', [
    ({'Content-Type': 'application/json', 'Content-Length': '16777217'}, b''),
    ({'Content-Type': 'application/json', 'Content-Encoding': 'gzip'}, b'fake'),
    ({'Content-Type': 'text/html'}, b'private-error'),
])
def test_invalid_upstream_response_is_sanitized(headers, body):
    with upstream(headers=headers, body=body) as (port, calls):
        with relay(revision(port)) as transport:
            assert request(transport)[0] == 502 and len(calls) == 1


def test_truncated_upstream_does_not_become_successful_stream():
    with upstream(headers={'Content-Type': 'application/json', 'Content-Length': '99'},
                  body=b'{"partial":true}') as (port, calls):
        with relay(revision(port)) as transport:
            with pytest.raises(http.client.IncompleteRead):
                request(transport)
            assert len(calls) == 1


def test_close_and_deadline_bound_incomplete_local_body():
    with upstream() as (port, calls):
        with relay(revision(port, timeout=0.2)) as transport:
            sock = raw_request(transport, b'POST /v1/chat/completions HTTP/1.1\r\nHost:', read=False)
            try:
                start = time.monotonic()
                assert sock.recv(1024) == b''
                assert time.monotonic() - start < 1 and calls == []
            finally:
                sock.close()
        with relay(revision(port)) as transport:
            assert request(transport)[0] == 200
            sock = raw_request(transport, b'POST /v1/chat/completions HTTP/1.1\r\nHost:', read=False)
            try:
                start = time.monotonic()
                transport.close()
                transport.close()
                assert time.monotonic() - start < 0.8
                assert sock.recv(1024) == b''
                with pytest.raises(ModelTransportError):
                    transport.start()
            finally:
                sock.close()


def test_close_cancels_blocked_dns_without_waiting_for_resolver():
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()

    def resolver(host, port):
        entered.set()
        release.wait(4)
        finished.set()
        return ['127.0.0.1']

    with upstream() as (port, calls):
        with relay(revision(port), resolver=resolver) as transport:
            outcomes = []

            def query():
                try:
                    outcomes.append(request(transport))
                except OSError:
                    outcomes.append('closed')
                except http.client.HTTPException:
                    outcomes.append('closed')

            worker = threading.Thread(target=query, daemon=True)
            worker.start()
            try:
                assert entered.wait(1)
                start = time.monotonic()
                transport.close()
                assert time.monotonic() - start < 0.8 and not finished.is_set()
                worker.join(1)
                assert not worker.is_alive() and calls == []
            finally:
                release.set()
                assert finished.wait(1)


def test_close_cancels_blocked_upstream_and_accept_remains_bounded():
    entered, release = threading.Event(), threading.Event()

    def stream(writer):
        entered.set()
        release.wait(3)

    with upstream(stream=stream) as (port, calls):
        with relay(revision(port)) as transport:
            connection = http.client.HTTPConnection('127.0.0.1', urlsplit(transport.base_url).port, timeout=2)
            try:
                connection.request('POST', '/v1/chat/completions', BODY,
                    {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + transport.marker})
                response = connection.getresponse()
                assert entered.wait(1)
                start = time.monotonic()
                transport.close()
                assert time.monotonic() - start < 0.8
                with pytest.raises(http.client.IncompleteRead):
                    response.read()
                assert len(calls) == 1
            finally:
                release.set()
                connection.close()


def test_upstream_deadline_terminates_stream_without_retry():
    release = threading.Event()

    def stream(writer):
        writer.write(b'data: {"partial":true}\n\n')
        writer.flush()
        release.wait(2)

    with upstream(headers={'Content-Type': 'text/event-stream'}, stream=stream) as (port, calls):
        with relay(revision(port, timeout=0.2)) as transport:
            try:
                start = time.monotonic()
                with pytest.raises(http.client.IncompleteRead):
                    request(transport)
                assert time.monotonic() - start < 1 and len(calls) == 1
            finally:
                release.set()


def test_bounded_workers_reject_excess_raw_peers_then_recover():
    with upstream() as (port, calls):
        with relay(revision(port, timeout=0.3)) as transport:
            peers = []
            try:
                # Four incomplete requests consume the finite worker slots;
                # the fifth TCP peer is closed without queuing another worker.
                for _ in range(4):
                    peer = raw_request(transport,
                        b'POST /v1/chat/completions HTTP/1.1\r\n', read=False)
                    peers.append(peer)
                fifth = raw_request(transport, b'', read=False)
                try:
                    assert fifth.recv(1) == b''
                finally:
                    fifth.close()
                for peer in peers:
                    assert peer.recv(1) == b''
                assert calls == []
                deadline = time.monotonic() + 1
                while True:
                    try:
                        assert request(transport)[0] == 200
                        break
                    except (OSError, http.client.HTTPException):
                        if time.monotonic() >= deadline:
                            raise
                        time.sleep(0.01)
                assert len(calls) == 1
            finally:
                for peer in peers:
                    peer.close()


def test_dns_and_connection_failure_remain_transient():
    with upstream() as (port, calls):
        answer = ['127.0.0.1']
        with relay(revision(port), resolver=lambda host, port: list(answer)) as transport:
            assert request(transport)[0] == 200
            answer.clear()
            assert json.loads(request(transport)[2])['error']['code'] == 'provider_unavailable'
            assert len(calls) == 1
    # The same actual local endpoint is now stopped: refusal is not a rejected
    # model configuration and must not invalidate the owner's verification.
    with relay(revision(port)) as transport:
        status, _, body = request(transport)
        assert status == 502 and json.loads(body)['error']['code'] == 'provider_unavailable'


@pytest.mark.parametrize('status,expected', [(200, None), (401, 'authentication_failed'),
    (429, 'rate_limited'), (408, 'timeout'), (503, 'provider_unavailable')])
def test_trusted_result_callback_exactly_once_without_model_text(status, expected):
    outcomes, complete = [], threading.Event()

    def observe(reason):
        outcomes.append(reason)
        complete.set()

    with upstream(status=status, body=b'{"model_says":"authentication_failed"}') as (port, calls):
        with relay(revision(port), on_result=observe) as transport:
            request(transport)
            assert complete.is_set() and outcomes == [expected] and len(calls) == 1
            assert transport.wait_for_results(0)
            assert request(transport, headers={'Authorization': 'Bearer wrong'})[0] == 401
            transport.close()
            assert outcomes == [expected] and len(calls) == 1


@pytest.mark.parametrize('mode,expected', [('truncated', 'provider_unavailable'), ('deadline', 'timeout')])
def test_incomplete_stream_never_reports_trusted_success(mode, expected):
    outcomes, complete, release = [], threading.Event(), threading.Event()

    def observe(reason):
        outcomes.append(reason)
        complete.set()

    def stream(writer):
        writer.write(b'data: {"partial":true}\n\n')
        writer.flush()
        if mode == 'deadline':
            release.wait(2)

    headers = {'Content-Type': 'text/event-stream'}
    if mode == 'truncated':
        headers['Content-Length'] = '1024'
    with upstream(headers=headers, stream=stream) as (port, calls):
        with relay(revision(port, timeout=0.2), on_result=observe) as transport:
            try:
                with pytest.raises(http.client.IncompleteRead):
                    request(transport)
                assert complete.is_set() and outcomes == [expected] and len(calls) == 1
                assert transport.wait_for_results(0)
            finally:
                release.set()


@pytest.mark.parametrize('status', [200, 401])
def test_callback_precedes_child_http_termination(status):
    observed, release, child_done = threading.Event(), threading.Event(), threading.Event()
    outcomes = []

    def observe(reason):
        observed.set()
        assert release.wait(2)  # Test-only pause at the actual callback boundary.
        outcomes.append(reason)

    with upstream(status=status) as (port, calls):
        with relay(revision(port), on_result=observe) as transport:
            def child():
                try:
                    request(transport)
                finally:
                    child_done.set()

            worker = threading.Thread(target=child, daemon=True)
            worker.start()
            try:
                assert observed.wait(1)
                assert not child_done.wait(0.05)
                assert not transport.wait_for_results(0.01)
                release.set()
                assert child_done.wait(1) and transport.wait_for_results(0)
                assert outcomes == [None if status == 200 else 'authentication_failed']
                assert len(calls) == 1
            finally:
                release.set()
                worker.join(2)


def test_sse_done_is_not_http_completion_and_result_barrier_waits():
    release, observed = threading.Event(), threading.Event()
    outcomes = []

    def stream(writer):
        writer.write(b'data: [DONE]\n\n')
        writer.flush()
        release.wait(2)

    def observe(reason):
        outcomes.append(reason)
        observed.set()

    with upstream(headers={'Content-Type': 'text/event-stream'}, stream=stream) as (port, _):
        with relay(revision(port), on_result=observe) as transport:
            connection = http.client.HTTPConnection('127.0.0.1', urlsplit(transport.base_url).port, timeout=2)
            try:
                connection.request('POST', '/v1/chat/completions', BODY,
                    {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + transport.marker})
                response = connection.getresponse()
                assert response.read(len(b'data: [DONE]\n\n')) == b'data: [DONE]\n\n'
                assert not observed.is_set() and not transport.wait_for_results(0.01)
                release.set()
                assert transport.wait_for_results(1) and outcomes == [None]
                assert response.read() == b''
            finally:
                release.set()
                connection.close()
