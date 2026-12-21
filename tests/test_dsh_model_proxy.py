"""Public relay/config controls with real local CONNECT, TLS and synthetic key."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import http.client
import json
import select
import socket
import socketserver
import ssl
import threading
import time
from urllib.parse import urlsplit

from cryptography import x509
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from cryptography.x509.oid import NameOID
import pytest

from aiops.contracts.dsh_model_provider import ProviderRevision
from apps.aiops_dsh_runtime.model_provider_targets import ApprovedModelTargets
from apps.aiops_dsh_runtime.model_proxy import HTTPConnectProxy
from apps.aiops_dsh_runtime.model_transport import ModelTransport
from test_dsh_model_transport import BODY, KEY, request, targets, upstream, revision as internal_revision

HOST = 'model.proxy.example'
ENDPOINT = f'https://{HOST}/v1'


def revision(*, endpoint=ENDPOINT, timeout=3):
    return ProviderRevision('proxy-revision', endpoint, 'external', 'approved-model', timeout, KEY)


def policy(value, proxy_port):
    return HTTPConnectProxy({'proxy_url': f'http://127.0.0.1:{proxy_port}',
                             'target_endpoint': value.endpoint}, targets(value))


@contextmanager
def relay(value, proxy, *, tls=None, resolver=None, on_result=None):
    def no_target_dns(*args):
        raise AssertionError('A CONNECT target must be resolved by the trusted proxy')
    transport = ModelTransport(value, targets(value), proxy=proxy, ssl_context=tls,
                               resolver=resolver or no_target_dns, on_result=on_result)
    transport.start()
    try:
        yield transport
    finally:
        transport.close()


@contextmanager
def connect_proxy(target_port=None, *, response=b'HTTP/1.1 200 Connection established\r\n\r\n',
                  delay=0, hold=False):
    """Only this trusted fixture maps the CONNECT name to an actual local peer."""
    calls, accepted, release = [], threading.Event(), threading.Event()

    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            peer = None
            try:
                self.request.settimeout(3)
                data = bytearray()
                while not data.endswith(b'\r\n\r\n') and len(data) <= 8192:
                    part = self.request.recv(1)
                    if not part:
                        return
                    data.extend(part)
                calls.append(bytes(data))
                accepted.set()
                if delay:
                    release.wait(delay)
                self.request.sendall(response)
                if hold:
                    release.wait(3)
                elif target_port is not None:
                    peer = socket.create_connection(('127.0.0.1', target_port), timeout=2)
                    while not release.is_set():
                        readable, _, _ = select.select([self.request, peer], [], [], 0.05)
                        for source in readable:
                            data = source.recv(65536)
                            if not data:
                                return
                            (peer if source is self.request else self.request).sendall(data)
            except (OSError, ValueError):
                pass
            finally:
                if peer is not None:
                    peer.close()

    class Server(socketserver.ThreadingTCPServer):
        daemon_threads, block_on_close = True, False
        address_family = socket.AF_INET

    server = Server(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
    thread.start()
    try:
        yield server.server_address[1], calls, accepted, release
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join(1)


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


def test_proxy_tunnels_original_hostname_tls_then_parent_key_and_exact_body(tls_contexts, monkeypatch):
    server, client = tls_contexts
    sni, outcomes = [], []
    server.set_servername_callback(lambda sock, name, context: sni.append(name))
    with upstream(tls=server) as (port, requests), connect_proxy(port) as (proxy_port, calls, _, _):
        value = revision()
        with relay(value, policy(value, proxy_port), tls=client, on_result=outcomes.append) as transport:
            for name in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'http_proxy', 'https_proxy', 'all_proxy'):
                monkeypatch.setenv(name, 'http://environment-secret@127.0.0.1:1')
            assert request(transport, headers={'Proxy-Authorization': 'child-secret'})[:1] == (200,)
            assert transport.wait_for_results(1) and outcomes == [None]
            assert calls == [f'CONNECT {HOST}:443 HTTP/1.1\r\nHost: {HOST}:443\r\n\r\n'.encode()]
            assert sni == [HOST]
            assert requests[0]['body'] == BODY and requests[0]['path'] == '/v1/chat/completions'
            assert requests[0]['headers']['Authorization'] == 'Bearer ' + KEY
            assert requests[0]['headers']['Host'] == HOST
            assert 'Proxy-Authorization' not in requests[0]['headers']
            assert KEY.encode() not in calls[0] and transport.marker.encode() not in calls[0]


@pytest.mark.parametrize('url', [
    'http://localhost:7892', 'https://127.0.0.1:7892', 'http://127.0.0.1',
    'http://127.0.0.1:0', 'http://127.0.0.1:65536', 'http://secret@127.0.0.1:7892',
    'http://user:credential@127.0.0.1:7892', 'http://127.0.0.1:7892/',
    'http://127.0.0.1:7892?', 'http://127.0.0.1:7892#', 'http://[::1]suffix:7892', 'http://0.0.0.0:7892',
    'http://[fe80::1%lo0]:7892', 'http://224.0.0.1:7892', 'http://127.0.0.1:7892\r\nX: secret'])
def test_proxy_address_is_strict_numeric_http_without_credentials(url):
    with pytest.raises(ValueError) as error:
        HTTPConnectProxy({'proxy_url': url, 'target_endpoint': ENDPOINT}, targets(revision()))
    assert str(error.value) == 'Invalid HTTP CONNECT proxy configuration'
    assert error.value.__suppress_context__


@pytest.mark.parametrize('endpoint', [
    'https://127.0.0.1/v1', 'https://[::1]/v1', 'https://169.254.169.254/v1',
    'https://localhost/v1', 'https://localhost./v1', 'https://foo.localhost/v1',
    'https://fixture.svc/v1', 'https://fixture.svc.cluster.local./v1',
    'https://fixture.localdomain/v1', 'https://fixture.internal/v1', 'https://127.1/v1'])
def test_approved_external_proxy_target_still_rejects_evident_internal_names_and_literals(endpoint):
    with pytest.raises(ValueError, match='Invalid HTTP CONNECT proxy configuration'):
        policy(revision(endpoint=endpoint), 1)


@pytest.mark.parametrize('change', [
    {'target_endpoint': ENDPOINT + '/other'}, {'target_endpoint': ENDPOINT.replace('https:', 'http:')},
    {'target_endpoint': ENDPOINT.replace('/v1', ':444/v1')},
    {'target_endpoint': 'http://fixture.svc/v1'}, {'extra': True}, {'proxy_url': None}])
def test_config_requires_exact_approved_external_target_and_only_declared_fields(change):
    with pytest.raises(ValueError):
        HTTPConnectProxy({'proxy_url': 'http://127.0.0.1:7892', 'target_endpoint': ENDPOINT, **change},
                         targets(revision()))


def test_json_config_rejects_duplicates_and_supports_literal_ipv6():
    approved = targets(revision())
    config = {'proxy_url': 'http://[::1]:7892', 'target_endpoint': ENDPOINT}
    proxy = HTTPConnectProxy.from_json(json.dumps(config), approved)
    assert proxy.applies_to(ENDPOINT, 'external')
    assert not proxy.applies_to(ENDPOINT + '/other', 'external')
    assert '::1' not in repr(proxy)
    for text in ('[]', 'null', '{', json.dumps(config)[:-1] + ',"proxy_url":"http://127.0.0.1:1"}'):
        with pytest.raises(ValueError, match='Invalid HTTP CONNECT proxy configuration'):
            HTTPConnectProxy.from_json(text, approved)


def test_internal_and_other_approved_targets_remain_direct_and_ignore_environment(monkeypatch):
    for name in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'http_proxy', 'https_proxy', 'all_proxy'):
        monkeypatch.setenv(name, 'http://environment-secret@127.0.0.1:1')
    with upstream() as (port, requests), connect_proxy() as (proxy_port, calls, _, _):
        with relay(internal_revision(port), policy(revision(), proxy_port),
                   resolver=lambda *args: ['127.0.0.1']) as transport:
            assert request(transport)[0] == 200 and len(requests) == 1 and calls == []
        # An unselected external target still undergoes the original local DNS/IP denial.
        other = revision(endpoint=f'https://{HOST}:{port}/different')
        with relay(other, policy(revision(), proxy_port), resolver=lambda *args: ['127.0.0.1']) as transport:
            assert request(transport)[0] == 502 and len(requests) == 1 and calls == []


def test_proxy_revalidates_exact_allowlist_before_each_tunnel(tls_contexts):
    server, client = tls_contexts
    value = revision()
    class RevocablePolicy:
        current = targets(value)
        def require_allowed(self, endpoint, scope):
            self.current.require_allowed(endpoint, scope)
    approved = RevocablePolicy()
    with upstream(tls=server) as (port, requests), connect_proxy(port) as (proxy_port, calls, _, _):
        transport = ModelTransport(value, approved, proxy=policy(value, proxy_port), ssl_context=client)
        transport.start()
        try:
            assert request(transport)[0] == 200 and len(calls) == len(requests) == 1
            approved.current = ApprovedModelTargets([])
            assert request(transport)[0] == 403 and len(calls) == len(requests) == 1
        finally:
            transport.close()


@pytest.mark.parametrize('response', [
    b'HTTP/1.1 407 Proxy auth\r\nX-Secret: proxy-credential\r\n\r\nprivate body',
    b'HTTP/1.1 302 Redirect\r\nLocation: http://secret/\r\n\r\n',
    b'HTTP/1.1 201 Other success\r\n\r\n', b'HTTP/1.1 100 Continue\r\n\r\n',
    b'HTTP/1.1 200 ' + b'x'*1024 + b'\r\n\r\n',
    b'HTTP/1.1 200 OK\r\nX: ' + b'x'*2048 + b'\r\n\r\n',
    b'HTTP/1.1 200 OK\r\n' + b'X: y\r\n'*33 + b'\r\n',
    b'HTTP/1.1 200 OK\r\n' + (b'X: ' + b'x'*2000 + b'\r\n')*5 + b'\r\n',
    b'HTTP/1.1 200 OK\r\n folded: secret\r\n\r\n',
    b'HTTP/1.1 200 OK\r\nX: value\x00secret\r\n\r\n',
    b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n',
    b'HTTP/1.1 200 OK\r\nContent-Length: 1\r\n\r\nx', b'HTTP/1.1 200 OK\r\nX: incomplete'])
def test_failed_or_unbounded_connect_never_sends_model_key_or_falls_back(response):
    outcomes, lookups = [], []
    def resolver(host, port):
        lookups.append((host, port))
        return ['127.0.0.1']
    with connect_proxy(response=response) as (port, calls, _, _):
        with relay(revision(), policy(revision(), port), resolver=resolver, on_result=outcomes.append) as transport:
            status, headers, body = request(transport)
            assert status == 502 and transport.wait_for_results(1)
            assert outcomes == ['provider_unavailable'] and len(calls) == 1
            assert lookups == []
            assert json.loads(body)['error']['code'] == 'provider_unavailable'
            assert KEY not in repr(headers) + body.decode() and b'proxy-credential' not in body
            assert b'Authorization' not in calls[0] and BODY not in calls[0]


@pytest.mark.parametrize('failure', ['untrusted-ca', 'hostname'])
def test_proxy_never_sends_model_request_before_ca_and_hostname_validation(tls_contexts, failure):
    server, client = tls_contexts
    value = revision(endpoint='https://wrong.proxy.example/v1') if failure == 'hostname' else revision()
    with upstream(tls=server) as (port, requests), connect_proxy(port) as (proxy_port, calls, _, _):
        with relay(value, policy(value, proxy_port), tls=client if failure == 'hostname' else None) as transport:
            assert request(transport)[0] == 502
            assert transport.wait_for_results(1) and len(calls) == 1 and requests == []


@pytest.mark.parametrize('phase', ['connect', 'tls'])
def test_deadline_and_close_abort_pending_tunnel_with_trusted_failure(phase):
    for action in ('deadline', 'close'):
        outcomes, finished = [], threading.Event()
        response = b'' if phase == 'connect' else b'HTTP/1.1 200 OK\r\n\r\n'
        with connect_proxy(response=response, hold=True) as (port, calls, accepted, _):
            value = revision(timeout=0.2 if action == 'deadline' else 3)
            with relay(value, policy(value, port), on_result=outcomes.append) as transport:
                def run():
                    try:
                        request(transport)
                    except (OSError, http.client.HTTPException):
                        pass
                    finally:
                        finished.set()
                thread = threading.Thread(target=run, daemon=True)
                thread.start()
                assert accepted.wait(1)
                assert not transport.wait_for_results(0.01)
                if action == 'close':
                    transport.close()
                assert finished.wait(1) and transport.wait_for_results(0.1)
                assert outcomes == ['timeout' if action == 'deadline' else 'provider_unavailable']
                assert len(calls) == 1
                thread.join(1)


def test_connect_and_sse_share_one_deadline_and_done_waits_for_full_http(tls_contexts):
    server, client = tls_contexts
    done_sent, release = threading.Event(), threading.Event()
    outcomes = []
    def stream(writer):
        writer.write(b'data: [DONE]\n\n')
        writer.flush()
        done_sent.set()
        release.wait(2)
    with upstream(tls=server, stream=stream, headers={'Content-Type': 'text/event-stream'}) as (port, _):
        with connect_proxy(port, delay=0.15) as (proxy_port, calls, _, _):
            value = revision(timeout=0.4)
            with relay(value, policy(value, proxy_port), tls=client, on_result=outcomes.append) as transport:
                parsed = urlsplit(transport.base_url)
                connection = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=2)
                started = time.monotonic()
                try:
                    connection.request('POST', '/v1/chat/completions', BODY,
                        {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + transport.marker})
                    response = connection.getresponse()
                    assert done_sent.wait(1) and response.read1(65536) == b'data: [DONE]\n\n'
                    assert not transport.wait_for_results(0.01) and outcomes == []
                    with pytest.raises((OSError, http.client.HTTPException)):
                        response.read()
                    assert transport.wait_for_results(0.1) and outcomes == ['timeout']
                    assert time.monotonic() - started < 0.53 and len(calls) == 1
                finally:
                    release.set()
                    connection.close()
