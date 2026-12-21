"""Owned TLS Adapter integration; temporary test identities, no external service."""
from __future__ import annotations

import ipaddress
import json
import ssl
import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from apps.aiops_k8s_gateway.platform_status_observability import read_status


@pytest.fixture(name='tls_backend')
def tls_backend(tmp_path):
    """Shared real-I/O fixture; each Module selector can run independently."""
    root = tmp_path / 'test-identities'
    root.mkdir(mode=0o700)

    def certificate(name, *, issuer=None, issuer_key=None, ca=False, server=False):
        # Public deterministic test identities; never deployment credentials.
        key_id = ['owned-test-ca', 'untrusted-test-ca', 'owned-test-server', 'owned-test-client'].index(name) + 1
        key = ec.derive_private_key(key_id, ec.SECP256R1())
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
        builder = (x509.CertificateBuilder().subject_name(subject)
                   .issuer_name(issuer.subject if issuer else subject).public_key(key.public_key())
                   .serial_number(key_id)
                   .not_valid_before(datetime(2020, 1, 1, tzinfo=UTC))
                   .not_valid_after(datetime(2100, 1, 1, tzinfo=UTC))
                   .add_extension(x509.BasicConstraints(ca=ca, path_length=0 if ca else None), True))
        if not ca:
            builder = builder.add_extension(x509.ExtendedKeyUsage([
                ExtendedKeyUsageOID.SERVER_AUTH if server else ExtendedKeyUsageOID.CLIENT_AUTH]), False)
        if server:
            builder = builder.add_extension(x509.SubjectAlternativeName([
                x509.IPAddress(ipaddress.ip_address('127.0.0.1'))]), False)
        return builder.sign(issuer_key or key, hashes.SHA256()), key

    ca, ca_key = certificate('owned-test-ca', ca=True)
    other_ca, _ = certificate('untrusted-test-ca', ca=True)
    server, server_key = certificate('owned-test-server', issuer=ca, issuer_key=ca_key, server=True)
    client, client_key = certificate('owned-test-client', issuer=ca, issuer_key=ca_key)
    for name, cert in [('ca.crt', ca), ('wrong-ca.crt', other_ca), ('server.crt', server), ('client.crt', client)]:
        (root / name).write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    for name, key in [('server.key', server_key), ('client.key', client_key)]:
        (root / name).write_bytes(key.private_bytes(serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    for path in root.iterdir():
        path.chmod(0o600)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.verify_mode = ssl.CERT_REQUIRED
    context.load_verify_locations(cafile=str(root / 'ca.crt'))
    context.load_cert_chain(str(root / 'server.crt'), str(root / 'server.key'))
    state = SimpleNamespace(root=root, tls_paths=[], http_paths=[], clients=[])

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            secure = isinstance(self.connection, ssl.SSLSocket)
            (state.tls_paths if secure else state.http_paths).append(self.path)
            if secure:
                state.clients.append(self.connection.getpeercert()['subject'])
            if self.path.startswith('/redirect'):
                self.send_response(302)
                self.send_header('Location', state.http_origin + '/downgraded')
                self.send_header('Content-Length', '0')
                self.end_headers()
                return
            raw = b'ready' if self.path == '/ready' else json.dumps({
                'status': 'success', 'data': {'resultType': 'matrix', 'result': []}}).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *_args):
            pass

    class TLSServer(ThreadingHTTPServer):
        def get_request(self):
            raw, address = super().get_request()
            raw.settimeout(2)
            try:
                return context.wrap_socket(raw, server_side=True), address
            except BaseException:
                raw.close()
                raise

    servers = [TLSServer(('0.0.0.0', 0), Handler), ThreadingHTTPServer(('0.0.0.0', 0), Handler)]
    state.origin = 'https://127.0.0.1:' + str(servers[0].server_port)
    state.http_origin = 'http://127.0.0.1:' + str(servers[1].server_port)
    threads = [threading.Thread(target=s.serve_forever, kwargs={'poll_interval': .05}) for s in servers]
    for thread in threads:
        thread.start()
    try:
        yield state
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()
        for thread in threads:
            thread.join(3)
            assert not thread.is_alive()
        for path in root.iterdir():
            path.unlink()
        root.rmdir()


def configure_consumer(monkeypatch, tmp_path, backend, kind, change='valid'):
    """Use the existing trusted JSON fields; never a new environment schema."""
    origin = backend.origin.replace('127.0.0.1', 'localhost') if change == 'hostname' else backend.origin
    tls = {'ca_file': str(backend.root / 'ca.crt'),
           'cert_file': str(backend.root / 'client.crt'), 'key_file': str(backend.root / 'client.key')}
    if change == 'wrong_ca':
        tls['ca_file'] = str(backend.root / 'wrong-ca.crt')
    elif change == 'no_identity':
        tls.update(cert_file=None, key_file=None)
    elif change == 'half_identity':
        tls['key_file'] = None
    elif change == 'bad_key_pair':
        tls['key_file'] = str(backend.root / 'server.key')
    elif change == 'missing_ca':
        tls['ca_file'] = str(backend.root / 'absent.crt')
    config = {'version': 1, 'kind': kind}
    if kind == 'gateway':
        config.update(record_profiles=[{'origin': origin}], listener={'tls': tls})
    else:
        config['backends'] = [{'connection': {'origin': origin, 'tls': tls}}]
    if change == 'unapproved':
        if kind == 'gateway':
            config['record_profiles'] = []
        else:
            config['backends'] = []
    elif change == 'missing_field':
        del config['version']
    elif change == 'invalid_shape':
        config['backends'] = None
    path = tmp_path / 'approved-observability.json'
    path.write_text(json.dumps(config))
    monkeypatch.setenv('AIOPS_OBSERVABILITY_CONFIG', str(path))
    if change == 'no_config':
        monkeypatch.delenv('AIOPS_OBSERVABILITY_CONFIG')
    return origin


@pytest.mark.parametrize('change', ['valid', 'wrong_ca', 'hostname', 'no_identity', 'half_identity',
                                    'bad_key_pair', 'missing_ca', 'unapproved', 'no_config', 'redirect'])
def test_status_https_validates_trust_hostname_and_identity(monkeypatch, tmp_path, tls_backend, change):
    origin = configure_consumer(monkeypatch, tmp_path, tls_backend, 'gateway', change)
    base = origin + '/redirect' if change == 'redirect' else origin
    monkeypatch.setenv('PROMETHEUS_URL', base)
    monkeypatch.setenv('LOKI_URL', base)
    # HTTPS adapters must not inherit a process-wide proxy.
    monkeypatch.setenv('HTTPS_PROXY', 'http://127.0.0.1:1')
    monkeypatch.setenv('NO_PROXY', '')
    result = read_status('owned-status', clock=lambda: 123., timeout_seconds=2)
    expected = 'available' if change == 'valid' else 'unavailable'
    assert result == {'configuration': 'present', **{
        name: {'state': expected, 'observed_at': 123.} for name in ['prometheus', 'loki']}}
    assert tls_backend.http_paths == []
    if change == 'valid':
        assert len(tls_backend.clients) == 2
        assert any(p.startswith('/api/v1/query?') for p in tls_backend.tls_paths)
        assert '/ready' in tls_backend.tls_paths
    elif change != 'redirect':
        assert tls_backend.tls_paths == []


def test_status_http_keeps_existing_consumer_without_tls_config(monkeypatch, tls_backend):
    monkeypatch.setenv('PROMETHEUS_URL', tls_backend.http_origin)
    monkeypatch.setenv('LOKI_URL', tls_backend.http_origin)
    monkeypatch.setenv('AIOPS_OBSERVABILITY_CONFIG', '/must-not-be-read')
    monkeypatch.setenv('NO_PROXY', '127.0.0.1')
    result = read_status('owned-http', timeout_seconds=2)
    assert all(result[n]['state'] == 'available' for n in ['prometheus', 'loki'])
    assert len(tls_backend.http_paths) == 2 and tls_backend.tls_paths == []
