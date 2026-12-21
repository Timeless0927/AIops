"""Signed TLS -> runtime -> actual Node projection/IPC, controlled upstream seams."""
import http.client
import json
import secrets
import ssl
import threading
import time

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import pytest

from aiops.contracts.dsh import canonical_json
from aiops.contracts.dsh_change_planning import MAX_PLANNING_RESULT_BYTES, MAX_PLANNING_OUTPUT_BYTES
from aiops.security.request_signature import RequestVerifier
from aiops.contracts.dsh_model_provider import VerificationResult
from apps.aiops_dsh_runtime.http import RuntimeHTTPServer
from apps.aiops_dsh_runtime.input_delivery import ImageDeliveryReceipts
from apps.aiops_dsh_runtime.model_provider import ModelProviderConfiguration
from apps.aiops_dsh_runtime.model_provider_crypto import CredentialCipher
from apps.aiops_dsh_runtime.model_provider_repository import ModelProviderRepository
from apps.aiops_dsh_runtime.service import RuntimeService
from test_dsh_runtime_change_planning_service import PROFILE, planning_input
from test_dsh_runtime_change_planning_projection import HistoryHost, events_for
from test_dsh_runtime_http import signed
from test_dsh_runtime_https_native import certificates


@pytest.fixture
def endpoint(tmp_path):
    class PlanningHistoryHost(HistoryHost):
        tool_proxy_state = 'disabled'

        def stop_admission(self):
            pass

        def prepare_input(self, identity):
            self.identity = dict(identity)

        def bind_input(self, identity, grant):
            assert identity == self.identity and grant is None

        def stop_input(self, identity):
            assert identity == self.identity

        def parent_result(self, identity):
            if identity != self.identity or self.provider_result(identity['native_id'], identity['model_revision']) is None:
                return None
            return {'identity': dict(identity), 'admitted': 1, 'settled': 1, 'pending': 0,
                    'failed': 0, 'reason_code': None}

        def retire_input(self, identity):
            assert identity == self.identity
            return True

    native = PlanningHistoryHost(tmp_path / 'native')
    provider = ModelProviderConfiguration(ModelProviderRepository(tmp_path / 'provider.db'),
        CredentialCipher(b'k' * 32, nonce_source=secrets.token_bytes),
        clock=time.time, revision_id=lambda: 'revision-1', verification_nonce=lambda: 'controlled')
    provider.save({'endpoint': 'https://controlled.example.test/v1', 'endpoint_scope': 'external',
        'model': 'controlled', 'timeout_seconds': 15, 'api_key': 'synthetic-only'}, actor_id='admin')
    provider.start_verification(expected_revision='revision-1', actor_id='admin', operation_id='verify')
    provider.run_verification_once(lambda *_: VerificationResult.succeeded(latency_ms=1,
        provider_summary='controlled readiness'), operation_id='verify', reclaim=False)
    deliveries = ImageDeliveryReceipts(provider.db_path)
    service = RuntimeService(native, verify_profile=lambda: PROFILE, model_provider=provider, image_receipts=deliveries)
    certificate, private = certificates(tmp_path)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(certificate, private)
    gateway, legacy = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    verifier = RequestVerifier({'gateway': gateway.public_key()}, permitted_roles={'gateway'})
    server = RuntimeHTTPServer(('0.0.0.0', 0), service, verifier, tls_context=tls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    client_tls = ssl.create_default_context(cafile=str(certificate))

    def request(method, path, value=None, *, role='gateway', auth=True, epoch=None, raw_body=None):
        body = raw_body if raw_body is not None else canonical_json(value) if value is not None else b''
        headers = signed(gateway if role == 'gateway' else legacy, method, path, body,
                         epoch=epoch or service.runtime_epoch) if auth else {}
        if role != 'gateway' and auth:
            headers['X-AIOps-Key-Id'] = 'legacy'
        connection = http.client.HTTPSConnection('127.0.0.1', server.server_port, context=client_tls, timeout=5)
        try:
            connection.request(method, path, body=body, headers={**headers, 'Content-Type': 'application/json'})
            response = connection.getresponse()
            raw = response.read()
            assert response.getheader('Cache-Control') == 'no-store'
            return response.status, json.loads(raw), len(raw)
        finally:
            connection.close()
    try:
        yield service, native, deliveries, request
    finally:
        service.close()
        server.shutdown()
        server.server_close()
        thread.join(2)


@pytest.mark.parametrize('size', [20001, MAX_PLANNING_OUTPUT_BYTES + 1])
def test_signed_submit_complete_exact_read_then_second_request_admission(endpoint, size):
    service, native, deliveries, request = endpoint
    native.answer = canonical_json({'status': 'validating', 'plan': {'summary': 'Create ConfigMap',
        'changes': [{'target': {'api_version': 'v1', 'kind': 'ConfigMap', 'namespace': 'default', 'name': 'settings'},
            'operation': 'create', 'payload': {'apiVersion': 'v1', 'kind': 'ConfigMap',
                'metadata': {'namespace': 'default', 'name': 'settings'}, 'data': {'value': 'A' * size}},
            'post_checks': [{'type': 'exists'}], 'rollback': {'status': 'available'}}]}}).decode()
    path = '/internal/v1/sessions/native-1'
    value = planning_input(service)
    status, receipt, _ = request('POST', path + '/inputs', value)
    assert status == 202 and receipt['operation_id'] == value['operation_id']
    native.release.set()
    assert service.drain(2)
    status, result, wire = request('GET', path + '/change-plan-result')
    assert status == 200 and result['execution'] == 'completed' and wire <= MAX_PLANNING_RESULT_BYTES
    if size < MAX_PLANNING_OUTPUT_BYTES:
        assert result['output']['text'] == native.answer
    else:
        assert result['output'] is None and result['error_code'] == 'planning_result_too_large'
    assert request('POST', path + '/inputs', value)[0] == 200
    for _ in range(2):
        assert request('GET', path + '/change-plan-result')[1] == result
    first = deliveries.lookup_operation(value['operation_id'])
    assert len(native.prompts) == 1
    assert first['model_revision'] == 'revision-1' and first['provider_reason_code'] is None
    assert first['provider_applied'] == first['quiesced'] == first['provider_admission_seq'] == 1
    assert request('POST', '/internal/v1/sessions/native-2/inputs', planning_input(service, 'operation-2'))[0] == 202
    assert service.drain(2) and len(native.prompts) == 2
    second = deliveries.lookup_operation('operation-2')
    assert second['provider_applied'] == second['quiesced'] == 1 and second['provider_admission_seq'] == 2


def test_exact_endpoint_requires_gateway_role_signature_no_query_or_body_and_cannot_export_chat(endpoint):
    service, native, deliveries, request = endpoint
    path = '/internal/v1/sessions/chat-1/change-plan-result'
    value = planning_input(service)
    value['purpose'] = 'chat'
    native.set_events('chat-1', events_for(canonical_json({'aiops_input_v1': True, **value}).decode(),
                                          'PRIVATE_CHAT_RAW_VALUE'))
    assert request('GET', path, auth=False)[0] == 401
    assert request('GET', path, role='legacy')[0] == 401
    assert request('GET', path, epoch='wrong-epoch')[0] == 409
    assert request('GET', path + '?limit=1')[0] == 400
    assert request('GET', path, {'unexpected': 'body'})[0] == 400
    assert request('POST', path)[0] == 400
    status, result, _ = request('GET', path)
    assert status == 200 and result['output'] is None and result['input_operation_id'] is None
    assert 'PRIVATE_CHAT_RAW_VALUE' not in json.dumps(result)
    assert not native.prompts and deliveries.lookup_operation(value['operation_id']) is None


def test_exact_result_wire_allows_worst_case_json_escaping_without_global_limit_change(endpoint):
    service, native, _, request = endpoint
    # The raw text is exact; Gateway remains responsible for parsing a valid plan.
    text = '\x00' * MAX_PLANNING_OUTPUT_BYTES
    native.set_events('native-1', events_for(answer=text))
    status, result, wire = request('GET', '/internal/v1/sessions/native-1/change-plan-result')
    assert status == 200 and result['output']['text'] == text
    assert 1024 * 1024 < wire <= MAX_PLANNING_RESULT_BYTES


def test_actual_dto_wire_budget_rejects_before_native_io_and_preserves_safe_error(endpoint):
    service, native, deliveries, request = endpoint
    value = planning_input(service)
    body = canonical_json(value) + b' ' * (160 * 1024)
    status, result, _ = request('POST', '/internal/v1/sessions/native-1/inputs', raw_body=body)
    assert status == 413 and result['error']['code'] == 'planning_input_too_large'
    assert not native.prompts and deliveries.lookup_operation(value['operation_id']) is None
    native.snapshots = {'error': 'planning_result_too_large'}
    native._write()
    status, result, _ = request('GET', '/internal/v1/sessions/native-1/change-plan-result')
    assert status == 503 and result['error']['code'] == 'planning_result_too_large'
