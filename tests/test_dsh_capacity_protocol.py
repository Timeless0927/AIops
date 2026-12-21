"""Input protocol through real Admission, signed HTTP adapter and controlled I/O."""
import copy
from email.message import Message
import io
import json
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from aiops.contracts.dsh import DshContractError, canonical_json, validate
from aiops.security.request_signature import RequestVerifier
from apps.aiops_dsh_runtime.http import RuntimeHandler
from apps.aiops_dsh_runtime.service import RuntimeService, RuntimeErrorResponse
from apps.aiops_k8s_gateway.dsh_runtime_client import DshRuntimeClient, DshRuntimeError
from test_dsh_runtime_service import Adapter, DIGEST, input_for
from test_dsh_runtime_change_planning_service import planning_input


def value_for(service, purpose=None):
    value = {**input_for(service), 'capacity_class': 'interactive'}
    if purpose == 'chat':
        value.update(purpose=purpose, facts=[], attachments=[])
    elif purpose == 'investigation':
        value['purpose'] = purpose
    elif purpose == 'change_plan':
        value = {**planning_input(service), 'capacity_class': 'interactive'}
    return value


class SignedAdapter:
    """No socket: run real signature verification and handler serialization."""
    def __init__(self, service, key):
        self.service, self.calls, self.tamper = service, [], None
        self.verifier = RequestVerifier({'key': key.public_key()}, permitted_roles={'gateway'}, clock=lambda: 123)

    def open(self, request, *, timeout):
        self.calls.append(request)
        handler = object.__new__(RuntimeHandler)
        handler.command, handler.path = request.method, request.selector
        handler.headers = Message()
        for name, value in request.header_items():
            handler.headers[name] = value
        body = request.data or b''
        if self.tamper:
            body = canonical_json(self.tamper(json.loads(body)))
        handler.headers['Content-Length'] = str(len(body))
        handler.rfile = io.BytesIO(body)
        handler.server = SimpleNamespace(service=self.service, verifier=self.verifier, model_provider=None)
        response = []
        handler._respond = lambda status, payload: response.append((status, payload))
        handler._handle()
        status, payload = response.pop()
        if status >= 400:
            raise HTTPError(request.full_url, status, 'controlled', {}, io.BytesIO(canonical_json(payload)))
        result = io.BytesIO(canonical_json(payload))
        result.status = status
        return result


@pytest.mark.parametrize('purpose', [None, 'chat', 'investigation', 'change_plan'])
@pytest.mark.parametrize('bad', [None, '', 'other', True])
def test_all_input_kinds_require_class_without_default(purpose, bad):
    service = RuntimeService(Adapter(), verify_profile=lambda: DIGEST)
    value = value_for(service, purpose)
    if bad is None:
        value.pop('capacity_class')
    else:
        value['capacity_class'] = bad
    with pytest.raises(DshContractError):
        validate('DshRuntimeInput', value)
    with pytest.raises(RuntimeErrorResponse) as rejected:
        service.submit('native-1', value)
    assert rejected.value.status == 400 and service.adapter.dispatched == []


@pytest.mark.parametrize('purpose', [None, 'chat', 'change_plan'])
def test_alert_cannot_enter_noninvestigation_protocol(purpose):
    service = RuntimeService(Adapter(), verify_profile=lambda: DIGEST)
    with pytest.raises(DshContractError):
        validate('DshRuntimeInput', {**value_for(service, purpose), 'capacity_class': 'alert'})


def test_signed_alert_enters_reserved_capacity_and_freezes_class(tmp_path):
    from test_dsh_input_delivery import admission_case
    service, adapter, _, _ = admission_case(tmp_path, adapter=Adapter())
    key = Ed25519PrivateKey.generate()
    transport = SignedAdapter(service, key)
    client = DshRuntimeClient('https://runtime.test', 'key', key, opener=transport, clock=lambda: 123,
                              nonce=lambda: 'a' * 32)
    value = {**value_for(service, 'investigation'), 'capacity_class': 'alert'}
    try:
        assert client.submit('native-1', value)['capacity_class'] == 'alert'
        assert len(adapter.dispatched) == 1 and not service.drain(0)
        with pytest.raises(RuntimeErrorResponse) as changed:
            service.submit('native-1', {**value, 'capacity_class': 'interactive'})
        assert changed.value.code == 'idempotency_conflict'
        assert 'admission' not in changed.value.payload()
        adapter.released.set()
        assert service.drain(1)
    finally:
        service.close()


def test_signed_class_tampering_rejected_before_admission():
    service = RuntimeService(Adapter(), verify_profile=lambda: DIGEST)
    key = Ed25519PrivateKey.generate()
    transport = SignedAdapter(service, key)
    transport.tamper = lambda value: {**value, 'capacity_class': 'alert'}
    client = DshRuntimeClient('https://runtime.test', 'key', key, opener=transport, clock=lambda: 123,
                              nonce=lambda: 'a' * 32)
    with pytest.raises(DshRuntimeError) as rejected:
        client.submit('native-1', value_for(service, 'investigation'))
    assert rejected.value.code == 'invalid_runtime_response' and service.adapter.dispatched == []


@pytest.mark.parametrize('field,bad', [('native_id', 'other'), ('operation_id', 'other'),
    ('runtime_epoch', 'other'), ('capacity_class', 'alert'), ('model_revision', 'other'),
    ('profile_digest', 'b' * 64), ('dispatch_state', 'started'), ('missing', None), ('valid', None)])
def test_client_5xx_only_exact_rejection_is_deterministic(field, bad):
    service = RuntimeService(Adapter(), verify_profile=lambda: DIGEST)
    value = value_for(service)
    proof = {'native_id': 'native-1', 'operation_id': value['operation_id'], 'runtime_epoch': value['runtime_epoch'],
             'model_revision': value['model_revision'], 'profile_digest': value['profile_digest'],
             'capacity_class': 'interactive', 'dispatch_state': 'not_dispatched'}
    if field not in {'missing', 'valid'}:
        proof[field] = bad
    payload = {'error': {'code': 'runtime_unavailable', 'message': 'controlled'},
               **({'admission': proof} if field != 'missing' else {})}
    class Failure:
        def open(self, request, **_kwargs):
            raise HTTPError(request.full_url, 503, 'controlled', {}, io.BytesIO(canonical_json(payload)))
    client = DshRuntimeClient('https://runtime.test', 'key', Ed25519PrivateKey.generate(), opener=Failure())
    with pytest.raises(DshRuntimeError) as rejected:
        client.submit('native-1', value)
    assert rejected.value.uncertain is (field != 'valid')


def test_pre_prompt_failure_proves_rejection_but_attempted_dispatch_never_does():
    adapter = Adapter()
    service = RuntimeService(adapter, verify_profile=lambda: DIGEST)
    adapter.execution = 'running'
    with pytest.raises(RuntimeErrorResponse) as rejected:
        service.submit('native-1', value_for(service))
    proof = rejected.value.payload()['admission']
    assert proof['dispatch_state'] == 'not_dispatched' and adapter.dispatched == []
    adapter.execution, adapter.fail_dispatch = 'not_started', True
    value = {**value_for(service), 'operation_id': 'another'}
    with pytest.raises(RuntimeErrorResponse) as uncertain:
        service.submit('native-1', value)
    assert uncertain.value.code == 'dispatch_uncertain' and 'admission' not in uncertain.value.payload()
    assert not service.drain(0) and len(adapter.dispatched) == 1
    service.close()


@pytest.mark.parametrize('purpose', [None, 'chat', 'investigation', 'change_plan'])
def test_all_native_inputs_and_receipts_freeze_original_identity(purpose):
    adapter = Adapter()
    service = RuntimeService(adapter, verify_profile=lambda: DIGEST)
    value = value_for(service, purpose)
    try:
        _, receipt = service.submit('native-1', value)
        envelope = json.loads(adapter.dispatched[0][1])
        assert {k: envelope[k] for k in ('operation_id', 'model_revision', 'runtime_epoch', 'profile_digest', 'capacity_class')} == {
            k: value[k] for k in ('operation_id', 'model_revision', 'runtime_epoch', 'profile_digest', 'capacity_class')}
        assert receipt['capacity_class'] == 'interactive' and receipt['runtime_epoch'] == value['runtime_epoch']
    finally:
        service.close()


@pytest.mark.parametrize('field,bad', [('capacity_class', None), ('input_runtime_epoch', None), ('input_profile_digest', None)])
def test_missing_native_identity_hides_answer(field, bad):
    adapter = Adapter()
    adapter.execution, adapter.seq = 'completed', 10
    adapter.projection = {'input_operation_id': 'op', 'model_revision': 'rev', 'capacity_class': 'interactive',
        'input_runtime_epoch': 'original', 'input_profile_digest': DIGEST, 'input_seq': 1,
        'turn_start_seq': 2, 'turn_end_seq': 10, 'result': {'text': 'unproved', 'fact_refs': []}, field: bad}
    view = RuntimeService(adapter, verify_profile=lambda: DIGEST).view('native-1')
    assert view['execution'] == 'unknown' and 'result' not in view


def test_cold_view_keeps_original_epoch_separate_from_current_epoch():
    adapter = Adapter()
    adapter.execution, adapter.seq = 'completed', 10
    adapter.projection = {'input_operation_id': 'op', 'model_revision': 'rev', 'capacity_class': 'interactive',
        'input_runtime_epoch': 'original', 'input_profile_digest': DIGEST, 'input_seq': 2,
        'turn_start_seq': 1, 'turn_end_seq': 10, 'result': {'text': 'answer', 'fact_refs': []}}
    service = RuntimeService(adapter, verify_profile=lambda: DIGEST)
    service.runtime_epoch = 'current'
    view = service.view('native-1')
    assert view['runtime_epoch'] == 'current' and view['input_runtime_epoch'] == 'original'


def test_validated_input_is_frozen_before_controlled_preflight_mutates_caller():
    adapter = Adapter()
    service = RuntimeService(adapter, verify_profile=lambda: DIGEST)
    value = value_for(service, 'investigation')
    query = adapter.query
    def preflight(native_id, **kwargs):
        if kwargs.get('kind') == 'preflight':
            value.update(capacity_class='alert', operation_id='forged-after-validation')
        return query(native_id, **kwargs)
    adapter.query = preflight
    try:
        _, receipt = service.submit('native-1', value)
        envelope = json.loads(adapter.dispatched[0][1])
        assert envelope['capacity_class'] == receipt['capacity_class'] == 'interactive'
        assert envelope['operation_id'] == receipt['operation_id'] == 'operation-1'
        with pytest.raises(RuntimeErrorResponse) as changed:
            service.submit('native-1', {**value, 'operation_id': 'operation-1'})
        assert changed.value.code == 'idempotency_conflict' and len(adapter.dispatched) == 1
    finally:
        service.close()
