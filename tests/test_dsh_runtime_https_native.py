"""Real HTTPS, canonical signed delivery, native SDK and exact history together."""
from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
from pathlib import Path
import secrets
import ssl
import sys
import threading
import time
from urllib.parse import urlencode

import pytest

from cryptography import x509
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from cryptography.x509.oid import NameOID
from aiops.contracts.dsh import canonical_json, signature_payload
from aiops.security.request_signature import RequestVerifier
from apps.aiops_dsh_runtime.http import RuntimeHTTPServer
from apps.aiops_dsh_runtime.profile import prepare, verifier
from apps.aiops_dsh_runtime.service import RuntimeService
from aiops.contracts.dsh_model_provider import VerificationResult
from apps.aiops_dsh_runtime.input_delivery import ImageDeliveryReceipts
from apps.aiops_dsh_runtime.model_provider import ModelProviderConfiguration
from apps.aiops_dsh_runtime.model_provider_crypto import CredentialCipher
from apps.aiops_dsh_runtime.model_provider_repository import ModelProviderRepository
from apps.aiops_dsh_runtime.model_provider_targets import ApprovedModelTargets
from apps.aiops_dsh_runtime.model_runtime import NativeModelRuntime
from apps.aiops_dsh_runtime.model_transport import ModelTransport
from apps.aiops_dsh_runtime.native_lifetime import NativeRoot
from apps.aiops_dsh_runtime.sdk_adapter import DshRuntimeConfig
from test_dsh_runtime_service import fact


def certificates(root):
    key = Ed25519PrivateKey.generate()
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'localhost')])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(days=2))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName('localhost'),
                x509.IPAddress(ipaddress.ip_address('127.0.0.1'))]), critical=False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True).sign(key, None))
    certificate, private = root / 'certificate.pem', root / 'server-key.pem'
    certificate.write_bytes(cert.public_bytes(Encoding.PEM))
    private.write_bytes(key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()))
    private.chmod(0o600)
    return certificate, private



@pytest.fixture
def https_native_runtime(tmp_path):
    pytest.importorskip('deepseek_harness')
    calls = []
    class Model(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            calls.append(body)
            chunks = [{'id': 'https-native', 'object': 'chat.completion.chunk', 'created': 1,
                'model': body['model'], 'choices': [{'index': 0, 'delta': delta, 'finish_reason': reason}]}
                for delta, reason in [({'role': 'assistant', 'content': 'NATIVE_FIXTURE: deployment available.'}, None),
                                      ({}, 'stop')]]
            chunks[-1]['usage'] = {'prompt_tokens': 10, 'completion_tokens': 10, 'total_tokens': 20}
            raw = (''.join('data: ' + json.dumps(chunk) + '\n\n' for chunk in chunks) + 'data: [DONE]\n\n').encode()
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
    upstream = ThreadingHTTPServer(('0.0.0.0', 0), Model)
    thread = threading.Thread(target=upstream.serve_forever, daemon=True)
    thread.start()
    endpoint = f'http://https-native.svc.cluster.local:{upstream.server_port}/v1'
    targets = ApprovedModelTargets([{'endpoint': endpoint, 'endpoint_scope': 'cluster_internal',
                                     'protocol': 'openai-completions'}])
    owner = ModelProviderConfiguration(ModelProviderRepository(tmp_path / 'provider.db'),
        CredentialCipher(b'k' * 32, nonce_source=secrets.token_bytes), clock=time.time,
        revision_id=lambda: 'https-revision', verification_nonce=lambda: 'controlled')
    owner.save({'endpoint': endpoint, 'endpoint_scope': 'cluster_internal', 'model': 'https-native',
                'timeout_seconds': 20, 'api_key': 'synthetic-fixture-key'}, actor_id='admin')
    owner.start_verification(expected_revision='https-revision', actor_id='admin', operation_id='verify')
    owner.run_verification_once(lambda *_: VerificationResult.succeeded(latency_ms=1,
        provider_summary='controlled readiness'), operation_id='verify', reclaim=False)
    deliveries = ImageDeliveryReceipts(owner.db_path)
    config = DshRuntimeConfig(dsh_home=tmp_path / 'dsh', workspace=tmp_path / 'work',
        runtime_dir=tmp_path / 'bridge',
        extra_patches=(Path('apps/aiops_dsh_runtime/readonly.patch.yml').resolve(),))
    def make_runtime():
        return NativeModelRuntime(config, targets, native_root=NativeRoot.acquire(config.dsh_home),
            transport_factory=lambda revision, approved, **kwargs: ModelTransport(
                revision, approved, resolver=lambda *_: ['127.0.0.1'], **kwargs))
    runtime = make_runtime()
    try:
        yield runtime, config, calls, owner, deliveries, make_runtime
    finally:
        runtime.close()
        upstream.shutdown()
        upstream.server_close()
        thread.join(2)


def test_signed_https_to_actual_native_runtime(https_native_runtime, tmp_path):
    adapter, config, calls, owner, deliveries, make_runtime = https_native_runtime
    snapshot = {'plugins': [], 'snapshot_digest': hashlib.sha256(canonical_json({'plugins': []})).hexdigest()}
    evidence, manifest = tmp_path / 'profile-evidence.json', tmp_path / 'gateway-profile.json'
    prepare(config.dsh_home, snapshot, evidence, manifest)
    service = RuntimeService(adapter, verify_profile=verifier(config.dsh_home, evidence, manifest),
                             model_provider=owner, image_receipts=deliveries)
    service.start()
    service.activate(owner.provider_for_new_job())
    signing_key = Ed25519PrivateKey.generate()
    certificate, private = certificates(tmp_path)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(certificate, private)
    client_tls = ssl.create_default_context(cafile=str(certificate))
    server = RuntimeHTTPServer(('0.0.0.0', 0), service,
                               RequestVerifier({'gateway': signing_key.public_key()}, permitted_roles={'gateway'}), tls_context=tls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def request(method, path, value=None, *, epoch=None, headers=None):
        body = canonical_json(value) if value is not None else b''
        if headers is None:
            timestamp, nonce = str(int(time.time())), secrets.token_urlsafe(24)
            epoch = epoch or service.runtime_epoch
            signature = signing_key.sign(signature_payload(method, path, timestamp, nonce, epoch, body))
            headers = {'X-AIOps-Key-Id': 'gateway', 'X-AIOps-Timestamp': timestamp,
                       'X-AIOps-Nonce': nonce, 'X-AIOps-Runtime-Epoch': epoch,
                       'X-AIOps-Signature': base64.urlsafe_b64encode(signature).rstrip(b'=').decode()}
        connection = http.client.HTTPSConnection('127.0.0.1', server.server_port, context=client_tls, timeout=10)
        try:
            connection.request(method, path, body=body, headers={**headers, 'Content-Type': 'application/json'})
            response = connection.getresponse()
            return response.status, json.load(response)
        finally:
            connection.close()
    root = '/internal/v1/sessions/https-native'
    try:
        assert request('GET', root)[1]['execution'] == 'not_started'
        assert calls == []
        value = {'capacity_class': 'interactive', 'operation_id': 'https-start', 'model_revision': 'https-revision', 'action': 'start', 'content': 'Analyze the Deployment',
                 'facts': [fact()], 'expected_cursor': None,
                 'runtime_epoch': service.runtime_epoch, 'profile_digest': service.profile_digest}
        assert request('POST', root + '/inputs', value)[0] == 202
        assert request('POST', root + '/inputs', value)[0] == 200
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            status, view = request('GET', root)
            if view.get('execution') == 'completed':
                break
        assert view['execution'] == 'completed'
        assert view['result']['fact_refs'] == ['fact-1']
        assert len(calls) == 1
        # ADR-0064 enables the official instruction loader, with no business grant.
        tools = calls[0].get('tools', [])
        assert len(tools) == 1 and tools[0]['type'] == 'function'
        skill = tools[0]['function']
        assert skill['name'] == 'skill'
        parameters = skill['parameters']
        assert parameters['type'] == 'object' and set(parameters['properties']) == {'name'}
        assert parameters['properties']['name']['type'] == 'string'
        assert parameters['required'] == ['name']
        history = request('GET', root + '/history?limit=2')[1]
        assert len(history['events']) == 2 and history['has_more'] is True
        events, cursors = list(history['events']), set()
        while history['has_more']:
            cursor = history['next_cursor']
            assert cursor and cursor not in cursors and len(cursors) < 20
            cursors.add(cursor)
            status, history = request('GET', root + '/history?' + urlencode({'limit': 2, 'after': cursor}))
            assert status == 200
            events.extend(history['events'])
        assert not any(event['type'] in {'tool_call', 'tool_result'} for event in events)
        assert request('GET', root + '/trace')[0] == 200
        assert len(calls) == 1
        old_epoch = service.runtime_epoch
        assert service.drain(20)
        before = {p: p.read_bytes() for p in config.dsh_home.rglob('*.jsonl')}
        assert before, 'Cold history must compare an actual persisted native session'
        assert service.close() is True
        # No automatic prompt/resume at restart. Fresh epoch invalidates old delivery.
        restarted = RuntimeService(make_runtime(), verify_profile=verifier(config.dsh_home, evidence, manifest),
                                   model_provider=owner, image_receipts=deliveries)
        restarted.start()
        server.service = restarted
        service = restarted
        assert request('GET', root, epoch=old_epoch)[0] == 409
        assert request('GET', root)[1]['execution'] == 'completed'
        assert {p: p.read_bytes() for p in config.dsh_home.rglob('*.jsonl')} == before
        assert len(calls) == 1
    finally:
        test_failed = sys.exc_info()[0] is not None
        server.shutdown()
        server.server_close()
        close_error = None
        try:
            closed = service.close()
        except Exception as error:  # noqa: BLE001 - retain cleanup evidence without replacing the first failure
            closed, close_error = False, repr(error)
        thread.join(2)
        (tmp_path / 'cleanup.json').write_text(json.dumps({'service_close': closed,
            'error': close_error, 'http_alive': thread.is_alive()}))
        if not test_failed:
            assert closed is True and close_error is None and not thread.is_alive()
