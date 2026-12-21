"""Published 0.2.1rc2 SDK/Host with a synthetic loopback model and fresh storage."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import sys
import threading
import time

import pytest

from aiops.contracts.dsh import canonical_json
from aiops.contracts.dsh_model_provider import VerificationResult
from aiops.contracts.dsh_change_planning import MAX_PLANNING_OUTPUT_BYTES
from apps.aiops_dsh_runtime.native_lifetime import NativeRoot
from apps.aiops_dsh_runtime.input_delivery import ImageDeliveryReceipts
from apps.aiops_dsh_runtime.model_runtime import NativeModelRuntime
from apps.aiops_dsh_runtime.model_provider import ModelProviderConfiguration
from apps.aiops_dsh_runtime.model_provider_crypto import CredentialCipher
from apps.aiops_dsh_runtime.model_provider_repository import ModelProviderRepository
from apps.aiops_dsh_runtime.model_provider_targets import ApprovedModelTargets
from apps.aiops_dsh_runtime.model_transport import ModelTransport
from apps.aiops_dsh_runtime.sdk_adapter import DshRuntimeConfig
from apps.aiops_dsh_runtime.service import RuntimeService
from test_dsh_runtime_change_planning_service import PROFILE, planning_input


def provider_owner(tmp_path, endpoint, model):
    owner = ModelProviderConfiguration(ModelProviderRepository(tmp_path / 'provider.db'),
        CredentialCipher(b'k' * 32, nonce_source=secrets.token_bytes),
        clock=time.time, revision_id=lambda: 'revision-1', verification_nonce=lambda: 'controlled')
    owner.save({'endpoint': endpoint, 'endpoint_scope': 'cluster_internal', 'model': model,
                'timeout_seconds': 15, 'api_key': 'parent-only-synthetic-key'}, actor_id='admin')
    owner.start_verification(expected_revision='revision-1', actor_id='admin', operation_id='verify')
    # Readiness is controlled; business transport, receipts and availability writes are real.
    owner.run_verification_once(lambda *_: VerificationResult.succeeded(latency_ms=1,
        provider_summary='controlled readiness'), operation_id='verify', reclaim=False)
    return owner, ImageDeliveryReceipts(owner.db_path)


def applied_results(deliveries, *operations):
    rows = [deliveries.lookup_operation(operation) for operation in operations]
    return [(row['model_revision'], row['provider_reason_code']) for row in rows
            if row is not None and row['provider_applied'] == 1]


@pytest.mark.parametrize('size', [20001, MAX_PLANNING_OUTPUT_BYTES + 1])
def test_published_native_exact_large_result_frees_slot_and_cold_history_never_replays(tmp_path, size):
    pytest.importorskip('deepseek_harness')
    requests = []
    answer = canonical_json({'status': 'validating', 'plan': {'summary': 'Create ConfigMap',
        'changes': [{'target': {'api_version': 'v1', 'kind': 'ConfigMap', 'namespace': 'default', 'name': 'settings'},
            'operation': 'create', 'payload': {'apiVersion': 'v1', 'kind': 'ConfigMap',
                'metadata': {'namespace': 'default', 'name': 'settings'}, 'data': {'blob': 'A' * size}},
            'post_checks': [{'type': 'exists'}], 'rollback': {'status': 'available'}}]}}).decode()
    class Model(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            requests.append(body)
            chunks = [{'id': 'controlled-planning', 'object': 'chat.completion.chunk', 'created': 1,
                'model': body['model'], 'choices': [{'index': 0, 'delta': delta, 'finish_reason': reason}]}
                for delta, reason in [({'role': 'assistant', 'content': answer}, None), ({}, 'stop')]]
            chunks[-1]['usage'] = {'prompt_tokens': 5, 'completion_tokens': 8, 'total_tokens': 13}
            raw = (''.join('data: ' + json.dumps(chunk) + '\n\n' for chunk in chunks) + 'data: [DONE]\n\n').encode()
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
    server = ThreadingHTTPServer(('0.0.0.0', 0), Model)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    endpoint = f'http://changeplan-controlled.svc.cluster.local:{server.server_port}/v1'
    targets = ApprovedModelTargets([{'endpoint': endpoint, 'endpoint_scope': 'cluster_internal',
                                     'protocol': 'openai-completions'}])
    def transport(revision, targets, **kwargs):
        return ModelTransport(revision, targets, resolver=lambda host, port: ['127.0.0.1'], **kwargs)
    runtime = NativeModelRuntime(DshRuntimeConfig(dsh_home=tmp_path / 'dsh', workspace=tmp_path / 'work',
        runtime_dir=tmp_path / 'runtime', extra_patches=(Path('apps/aiops_dsh_runtime/readonly.patch.yml').resolve(),)),
        targets, transport_factory=transport, native_root=NativeRoot.acquire(tmp_path / 'dsh'))
    owner, deliveries = provider_owner(tmp_path, endpoint, 'controlled-planning-model')
    service = RuntimeService(runtime, verify_profile=lambda: PROFILE, model_provider=owner, image_receipts=deliveries)
    try:
        service.start()
        service.activate(owner.provider_for_new_job())
        value = planning_input(service)
        assert service.submit('planning-first', value)[0] == 202
        assert service.drain(20), service.change_plan_result('planning-first')['error_code']
        result = service.change_plan_result('planning-first')
        assert result['execution'] == 'completed' and result['tool_activity'] == 'none'
        assert result['input_digest'] == value['input_digest']
        if size < MAX_PLANNING_OUTPUT_BYTES:
            assert result['output']['text'] == answer
        else:
            assert result['output'] is None and result['error_code'] == 'planning_result_too_large'
        assert applied_results(deliveries, value['operation_id']) == [('revision-1', None)] and len(requests) == 1
        first = deliveries.lookup_operation(value['operation_id'])
        assert first['quiesced'] == first['provider_admission_seq'] == 1
        assert service.submit('planning-second', planning_input(service, 'operation-2'))[0] == 202
        assert service.drain(20)
        assert applied_results(deliveries, value['operation_id'], 'operation-2') == [('revision-1', None), ('revision-1', None)] and len(requests) == 2
        assert deliveries.lookup_operation('operation-2')['provider_admission_seq'] == 2
        service.deactivate()  # Official cold history host, no active model/credential.
        assert service.health()['ready'] is False
        cold = service.change_plan_result('planning-first')
        assert cold['input_runtime_epoch'] == value['runtime_epoch'] != cold['runtime_epoch']
        assert cold['input_profile_digest'] == PROFILE and cold['output'] == result['output']
        assert cold['error_code'] == result['error_code']
        assert len(requests) == 2
        assert deliveries.lookup_operation(value['operation_id']) == first
    finally:
        service.close()
        server.shutdown()
        server.server_close()
        thread.join(2)


@pytest.mark.parametrize('lost_ack', [False, True])
def test_published_provider_error_terminal_recovers_signed_result_and_auth_state(tmp_path, lost_ack):
    """Real SDK/error turn, parent 401, durable provider owner, signed public recovery."""
    pytest.importorskip('deepseek_harness')
    import http.client
    import ssl
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from aiops.security.request_signature import RequestVerifier
    from apps.aiops_dsh_runtime.http import RuntimeHTTPServer
    from test_dsh_runtime_http import signed
    from test_dsh_runtime_https_native import certificates

    requests = []
    class Model(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass
        def do_POST(self):
            requests.append(self.rfile.read(int(self.headers['Content-Length'])))
            raw = b'{"error":{"message":"PRIVATE_SYNTHETIC_AUTH_ERROR"}}'
            self.send_response(401)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
    upstream = ThreadingHTTPServer(('0.0.0.0', 0), Model)
    model_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
    model_thread.start()
    endpoint = f'http://changeplan-error.svc.cluster.local:{upstream.server_port}/v1'
    targets = ApprovedModelTargets([{'endpoint': endpoint, 'endpoint_scope': 'cluster_internal',
                                    'protocol': 'openai-completions'}])
    native = NativeModelRuntime(DshRuntimeConfig(dsh_home=tmp_path / 'dsh', workspace=tmp_path / 'work',
        runtime_dir=tmp_path / 'runtime', extra_patches=(Path('apps/aiops_dsh_runtime/readonly.patch.yml').resolve(),)),
        targets, transport_factory=lambda revision, targets, **kwargs: ModelTransport(
            revision, targets, resolver=lambda *_: ['127.0.0.1'], **kwargs), native_root=NativeRoot.acquire(tmp_path / 'dsh'))
    owner, deliveries = provider_owner(tmp_path, endpoint, 'controlled-error')
    observed, allow_settlement = threading.Event(), threading.Event()
    wait_reasons = []
    class LostAck:
        def __getattr__(self, name):
            return getattr(native, name)
        def dispatch(self, *args, **kwargs):
            native.dispatch(*args, **kwargs)
            if lost_ack:
                raise TimeoutError('controlled lost acknowledgement')
        def wait(self, native_id):
            reason = native.wait(native_id)
            if lost_ack:
                wait_reasons.append(reason)
                observed.set()
                assert allow_settlement.wait(20)
            return reason
    service = RuntimeService(LostAck(), verify_profile=lambda: PROFILE, model_provider=owner, image_receipts=deliveries)
    certificate, private = certificates(tmp_path)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(certificate, private)
    client_tls = ssl.create_default_context(cafile=str(certificate))
    key = Ed25519PrivateKey.generate()
    server = RuntimeHTTPServer(('0.0.0.0', 0), service, RequestVerifier({'gateway': key.public_key()}, permitted_roles={'gateway'}), tls_context=tls)
    http_thread = threading.Thread(target=server.serve_forever, daemon=True)
    http_thread.start()
    def request(method, path, value=None):
        body = canonical_json(value) if value is not None else b''
        client = http.client.HTTPSConnection('127.0.0.1', server.server_port, context=client_tls, timeout=10)
        try:
            client.request(method, path, body=body, headers={**signed(key, method, path, body,
                epoch=service.runtime_epoch), 'Content-Type': 'application/json'})
            response = client.getresponse()
            return response.status, json.load(response)
        finally:
            client.close()
    try:
        service.start()
        service.activate(owner.provider_for_new_job())
        path = '/internal/v1/sessions/planning-error'
        value = planning_input(service)
        status, receipt = request('POST', path + '/inputs', value)
        assert status == (504 if lost_ack else 202), receipt
        if lost_ack:
            assert receipt['error']['code'] == 'dispatch_uncertain'
            assert observed.wait(20)
            assert wait_reasons == ['authentication_failed']
            assert not service.drain(.01)
        else:
            assert service.drain(20), 'Official error terminal must settle the slot'
        frozen = deliveries.lookup_operation(value['operation_id'])
        identity = {key: frozen[key] for key in ('operation_id', 'native_id', 'runtime_epoch', 'capacity_class',
                    'child_generation', 'model_revision', 'profile_digest', 'request_digest')}
        assert native.parent_result({**identity, 'native_id': 'foreign-native'}) is None
        assert native.parent_result({**identity, 'model_revision': 'foreign-revision'}) is None
        if lost_ack:
            # The original worker owns settlement; GET only reads its durable result.
            allow_settlement.set()
            assert service.drain(20), 'Lost ACK must retain the original settlement worker'
        status, result = request('GET', path + '/change-plan-result')
        assert status == 200 and result['execution'] == 'failed', result
        assert result['output'] is None and result['tool_activity'] == 'none'
        assert result['input_digest'] == value['input_digest']
        assert 'PRIVATE_SYNTHETIC_AUTH_ERROR' not in json.dumps(result)
        assert service.drain(.1), 'The settled input must have released its own slot'
        assert applied_results(deliveries, value['operation_id']) == [('revision-1', 'authentication_failed')]
        applied = deliveries.lookup_operation(value['operation_id'])
        assert applied['quiesced'] == applied['provider_applied'] == 1
        detail = owner.detail()
        assert detail['availability']['reason_code'] == 'authentication_failed'
        assert detail['verification']['state'] != 'verified'
        for _ in range(2):
            assert request('GET', path + '/change-plan-result') == (200, result)
        assert applied_results(deliveries, value['operation_id']) == [('revision-1', 'authentication_failed')] and len(requests) == 1
        assert deliveries.lookup_operation(value['operation_id']) == applied and owner.detail() == detail
        denied, _ = request('POST', '/internal/v1/sessions/after-auth/inputs', planning_input(service, 'operation-2'))
        assert denied == 503 and service.drain(.1) and len(requests) == 1
    finally:
        test_failed = sys.exc_info()[0] is not None
        allow_settlement.set()
        server.shutdown()
        server.server_close()
        close_error = None
        try:
            closed = service.close()
        except Exception as error:  # noqa: BLE001 - retain cleanup evidence without replacing the first failure
            closed, close_error = False, repr(error)
        upstream.shutdown()
        upstream.server_close()
        http_thread.join(2)
        model_thread.join(2)
        (tmp_path / 'cleanup.json').write_text(json.dumps({'service_close': closed, 'error': close_error,
            'http_alive': http_thread.is_alive(), 'model_alive': model_thread.is_alive()}))
        if not test_failed:
            assert closed is True and close_error is None
            assert not http_thread.is_alive() and not model_thread.is_alive()
