"""Admission ownership and lifecycle through public APIs with controlled execution I/O."""
import copy
import json
import threading

import pytest

from apps.aiops_dsh_runtime.admission import Admission, RuntimeErrorResponse
from test_dsh_input_delivery import admission_case
from test_dsh_runtime_service import Adapter, DIGEST, input_for


def failure(call):
    with pytest.raises(RuntimeErrorResponse) as caught:
        call()
    return caught.value


class ExecutionIO(Adapter):
    """Events control wait and parent observations; no receipt writes or private owner calls."""
    def __init__(self):
        super().__init__()
        self.states, self.identities, self.events, self.entered = {}, {}, {}, {}
        self.ack_lost, self.retired = False, []

    def query(self, native_id, **query):
        return copy.deepcopy(self.states.get(native_id, {'native_id': native_id,
            'execution': 'not_started', 'last_seq': -1, 'image_count': 0}))
    def prepare_input(self, identity):
        self.identities[identity['native_id']] = dict(identity)
    def dispatch(self, native_id, content, *, action):
        value = json.loads(content)
        self.dispatched.append((native_id, value['operation_id']))
        self.events[native_id], self.entered[native_id] = threading.Event(), threading.Event()
        self.states[native_id] = {'native_id': native_id, 'execution': 'running', 'last_seq': 2,
            'input_operation_id': value['operation_id'], 'model_revision': value['model_revision'],
            'input_runtime_epoch': value['runtime_epoch'], 'input_profile_digest': value['profile_digest'],
            'capacity_class': value['capacity_class'], 'input_seq': 1, 'turn_start_seq': 2, 'image_count': 0}
        if self.ack_lost: raise TimeoutError('synthetic lost ACK')
    def terminal(self, native_id):
        self.states[native_id].update(execution='completed', last_seq=10, turn_end_seq=10,
            result={'text': 'synthetic answer', 'fact_refs': []})
    def wait(self, native_id):
        self.entered[native_id].set()
        assert self.events[native_id].wait(5), 'test must explicitly release the original worker'
        self.terminal(native_id)
    def parent_result(self, identity):
        assert identity == self.identities[identity['native_id']]
        return {'identity': dict(identity), 'admitted': 1, 'settled': 1,
                'pending': 0, 'failed': 0, 'reason_code': None}
    def retire_input(self, identity):
        assert identity == self.identities[identity['native_id']]
        self.retired.append(dict(identity))
        return True
    def close(self):
        for event in self.events.values(): event.set()


def test_rejected_operation_stays_rejected_without_occupying_the_slot(tmp_path):
    missing = Admission(Adapter(), verify_profile=lambda: DIGEST)
    error = failure(lambda: missing.submit('native-1', input_for(missing)))
    assert (error.status, error.code, error.message) == (503, 'runtime_unavailable', 'Durable input ownership is unavailable')
    assert missing.adapter.dispatched == [] and missing.close() is True
    adapter = ExecutionIO()
    service, _, store, _ = admission_case(tmp_path, adapter=adapter)
    value = input_for(service)
    adapter.states['native-1'] = {'native_id': 'native-1', 'execution': 'running', 'last_seq': 1, 'image_count': 0}
    rejected = failure(lambda: service.submit('native-1', value))
    assert rejected.code == 'input_in_progress' and service.drain(0)
    adapter.states.clear()
    assert failure(lambda: service.submit('native-1', value)) is rejected
    assert adapter.dispatched == []
    try:
        assert service.submit('native-1', input_for(service, operation_id='new-operation'))[0] == 202
        assert adapter.entered['native-1'].wait(1)
    finally:
        for event in adapter.events.values():
            event.set()
        closed = service.close()
    assert closed is True and store.lookup_operation('new-operation')['quiesced'] == 1


def test_uncertain_proof_releases_once_and_cannot_release_the_next_input(tmp_path):
    adapter = ExecutionIO()
    adapter.ack_lost = True
    service, _, store, _ = admission_case(tmp_path, adapter=adapter)
    value = input_for(service)
    try:
        uncertain = failure(lambda: service.submit('native-1', value))
        assert uncertain.code == 'dispatch_uncertain' and adapter.entered['native-1'].wait(1)
        before = store.lookup_operation(value['operation_id'])
        adapter.terminal('native-1')  # Native observation only; worker and parent owner remain gated.
        for _ in range(2):
            assert service.view('native-1')['execution'] == 'unknown'
            assert not service.drain(0) and store.lookup_operation(value['operation_id']) == before
        adapter.events['native-1'].set()
        assert service.drain(1)
        first = store.lookup_operation(value['operation_id'])
        assert (first['dispatch_state'], first['outcome'], first['provider_applied'], first['quiesced']) == ('attempting', 'complete', 1, 1)
        adapter.ack_lost = False
        assert service.submit('native-2', input_for(service, operation_id='next-operation'))[0] == 202
        assert adapter.entered['native-2'].wait(1)
        next_before = store.lookup_operation('next-operation')
        for _ in range(2):
            assert service.view('native-1')['execution'] == 'completed'
            assert not service.drain(0)
            assert store.lookup_operation('next-operation') == next_before
        with pytest.raises(RuntimeErrorResponse) as busy, service.management_guard():
            pytest.fail('next input still owns its class')
        assert busy.value.status == 409
        assert failure(lambda: service.submit('native-1', value)) is uncertain
        assert len(adapter.dispatched) == 2 and len(adapter.retired) == 1
    finally:
        for event in adapter.events.values():
            event.set()
        closed = service.close()
    assert closed is True and store.lookup_operation('next-operation')['quiesced'] == 1
    assert len(adapter.retired) == 2
    assert store.lookup_operation(value['operation_id']) == first


def test_management_task_start_failure_returns_token_to_its_guard(monkeypatch):
    admission = Admission(Adapter(), verify_profile=lambda: DIGEST)
    def fail_start(worker):
        raise RuntimeError('controlled thread start failure')
    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, 'start', fail_start)
        with pytest.raises(RuntimeError, match='controlled thread start failure'):
            with admission.management_guard():
                admission.start_management_task(lambda: pytest.fail('must not run'))
    assert admission.drain(0.1)
    with admission.management_guard():
        with pytest.raises(RuntimeErrorResponse) as busy:
            admission.submit('native-1', input_for(admission))
        assert busy.value.status == 429
    assert admission.drain(0.1)


def test_shutdown_stops_both_input_and_management_admission():
    admission = Admission(Adapter(), verify_profile=lambda: DIGEST)
    admission.begin_shutdown()
    for call in (lambda: admission.submit('native-1', input_for(admission)), admission.management_guard):
        with pytest.raises(RuntimeErrorResponse) as unavailable:
            if call == admission.management_guard:
                with call():
                    pytest.fail('shutdown must reject management')
            else:
                call()
        assert unavailable.value.status == 503
    assert admission.drain(0.1)
