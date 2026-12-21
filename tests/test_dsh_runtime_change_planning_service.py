"""Public runtime admission/completion with controlled native and provider seams."""
import copy
import hashlib
import json
import threading

import pytest

from aiops.contracts.dsh import canonical_json
from aiops.contracts.dsh_change_planning import planning_digest, MAX_PLANNING_OUTPUT_BYTES
from apps.aiops_dsh_runtime.native_history import NativeHistoryError
from apps.aiops_dsh_runtime.service import RuntimeService, RuntimeErrorResponse

PROFILE = 'a' * 64


def planning_input(service, operation='operation-1'):
    planning = {'change_request_id': 'change-1', 'incident_id': 'incident-1',
        'desired_outcome': 'Update exact target', 'context': 'opaque {{secure-input:provided}}',
        'facts': {'incident': {}, 'resource': {}, 'evidence_steps': [], 'change_intent': 'generic'},
        'inputs': [{'question': 'Which value?', 'content': 'Preserve all supplied material'}]}
    return {'capacity_class': 'interactive', 'purpose': 'change_plan', 'operation_id': operation, 'action': 'start',
        'model_revision': 'revision-1', 'runtime_epoch': service.runtime_epoch,
        'profile_digest': PROFILE, 'input_digest': planning_digest(planning), 'planning': planning}


class PlanningNative:
    alive = True
    tool_proxy_state = 'disabled'
    active_model_revision = 'revision-1'

    def __init__(self, text='{"status":"needs_input","question":"Which target?"}'):
        self.text, self.prompts, self.results = text, [], {}
        self.release = threading.Event()
        self.fail_dispatch = False
        self.completion_failure = False
        self.reason = None
        self.parent_observed = True

    def query(self, native_id, *, kind='view', **kwargs):
        if kind == 'preflight':
            return {'native_id': native_id}
        assert kind == 'change_plan', 'Planning completion must not read safeText/view'
        if self.completion_failure and native_id in self.results:
            raise NativeHistoryError('history_unavailable', 'controlled temporary read failure')
        if native_id not in self.results:
            raise NativeHistoryError('not_found', 'No record')
        return copy.deepcopy(self.results[native_id])

    def dispatch(self, native_id, prompt, *, action):
        self.prompts.append((native_id, prompt, action))
        envelope = json.loads(prompt)
        self.results[native_id] = {'native_id': native_id,
            'capacity_class': envelope['capacity_class'],
            'input_operation_id': envelope['operation_id'], 'model_revision': envelope['model_revision'],
            'input_runtime_epoch': envelope['runtime_epoch'], 'input_profile_digest': envelope['profile_digest'],
            'input_digest': planning_digest(envelope['planning']), 'input_seq': 1,
            'turn_start_seq': 0, 'turn_end_seq': -1, 'execution': 'running',
            'tool_activity': 'unknown', 'output': None, 'error_code': None, 'last_seq': 1}
        if self.fail_dispatch:
            raise TimeoutError('lost SDK acknowledgement')

    def finish(self, native_id):
        raw = self.text.encode('utf-8')
        self.results[native_id].update(turn_end_seq=3, last_seq=3, execution='completed', tool_activity='none',
            output={'text': self.text, 'sha256': hashlib.sha256(raw).hexdigest(), 'utf8_bytes': len(raw)}
                if len(raw) <= MAX_PLANNING_OUTPUT_BYTES else None,
            error_code='planning_result_too_large' if len(raw) > MAX_PLANNING_OUTPUT_BYTES else None)

    def wait(self, native_id):
        assert self.release.wait(2)
        self.finish(native_id)
        if self.reason is not None:
            self.results[native_id].update(execution='failed', output=None)
        return self.reason

    def prepare_input(self, identity):
        self.identity = dict(identity)

    def bind_input(self, identity, grant): pass
    def stop_input(self, identity): pass
    def stop_admission(self): pass

    def parent_result(self, identity):
        if not self.parent_observed:
            return None
        return {'identity': self.identity, 'admitted': 1, 'settled': 1, 'pending': 0,
                'failed': int(self.reason is not None), 'reason_code': self.reason}

    def retire_input(self, identity):
        assert identity == self.identity
        return True

    def close(self):
        self.release.set()


def runtime(native, tmp_path):
    from test_dsh_input_delivery import admission_case
    service = admission_case(tmp_path, adapter=native)[0]
    results = []
    record = service.model_provider.record_input_result
    def observe(deliveries, identity):
        result = record(deliveries, identity)
        results.append((identity['model_revision'], deliveries.get(identity)['provider_reason_code']))
        return result
    service.model_provider.record_input_result = observe
    return service, results


@pytest.mark.parametrize('size', [20000, MAX_PLANNING_OUTPUT_BYTES, MAX_PLANNING_OUTPUT_BYTES + 1])
def test_exact_planning_completion_releases_slot_and_never_reasks_model(size, tmp_path):
    native = PlanningNative('中' * (size // 3) + 'x' * (size % 3))
    service, calls = runtime(native, tmp_path)
    value = planning_input(service)
    assert service.submit('native-1', value)[0] == 202
    envelope = json.loads(native.prompts[0][1])
    assert envelope['planning'] == value['planning']
    assert {key: envelope[key] for key in value} == value
    assert len(native.prompts[0][1].encode()) <= 160 * 1024
    native.release.set()
    assert service.drain(1), 'An exact terminal must release the global slot'
    result = service.change_plan_result('native-1')
    assert result['execution'] == 'completed'
    assert calls == [('revision-1', None)]
    if size <= MAX_PLANNING_OUTPUT_BYTES:
        assert result['output']['text'] == native.text
        assert result['output']['utf8_bytes'] == size
    else:
        assert result['output'] is None and result['error_code'] == 'planning_result_too_large'
    assert service.submit('native-1', value)[0] == 200
    assert service.submit('native-2', planning_input(service, 'operation-2'))[0] == 202
    assert service.drain(1)
    assert len(native.prompts) == 2


def test_uncertain_planning_native_terminal_cannot_release_without_parent_and_close(tmp_path):
    native = PlanningNative('x' * (MAX_PLANNING_OUTPUT_BYTES + 1))
    native.fail_dispatch = True
    entered = threading.Event()
    original_wait = native.wait

    def wait(native_id):
        entered.set()
        return original_wait(native_id)

    native.wait = wait
    native.parent_observed = False
    service, calls = runtime(native, tmp_path)
    try:
        value = planning_input(service)
        with pytest.raises(RuntimeErrorResponse) as lost:
            service.submit('native-1', value)
        assert lost.value.code == 'dispatch_uncertain'
        assert entered.wait(1)
        assert service.change_plan_result('native-1')['execution'] == 'unknown'
        native.finish('native-1')
        for key in ('input_operation_id', 'model_revision', 'input_runtime_epoch', 'input_profile_digest', 'input_digest'):
            original = native.results['native-1'][key]
            native.results['native-1'][key] = 'b' * 64 if 'digest' in key else 'wrong'
            assert service.change_plan_result('native-1')['execution'] == 'unknown'
            assert not service.drain(0.001)
            native.results['native-1'][key] = original
        assert service.change_plan_result('native-1')['execution'] == 'unknown'
        assert not service.drain(.01) and calls == []
        with pytest.raises(RuntimeErrorResponse):
            service.submit('native-1', value)
        assert len(native.prompts) == 1
    finally:
        native.release.set()
        assert service.close() is False


@pytest.mark.parametrize('reason', [None, 'authentication_failed'])
def test_wait_read_failure_keeps_ownership_on_read_only_get(reason, tmp_path):
    native = PlanningNative('x' * 20001)
    native.completion_failure = True
    native.reason = reason
    service, calls = runtime(native, tmp_path)
    assert service.submit('native-1', planning_input(service))[0] == 202
    native.release.set()
    assert not service.drain(1)
    assert not service.drain(0.001) and calls == []
    native.completion_failure = False
    result = service.change_plan_result('native-1')
    assert result['execution'] == 'unknown' and result['output'] is None
    assert not service.drain(.01) and calls == []
    assert len(native.prompts) == 1
    service.close()


@pytest.mark.parametrize('invalid', ['digest', 'snapshot', 'dto', 'action'])
def test_planning_input_budget_digest_and_start_only_reject_before_dispatch(invalid, tmp_path):
    native = PlanningNative()
    service, _ = runtime(native, tmp_path)
    value = planning_input(service)
    expected = 'invalid_request'
    if invalid == 'digest':
        value['planning']['context'] = 'modified after digest'
    elif invalid == 'snapshot':
        value['planning']['facts']['incident']['text'] = '中' * 45000
        value['input_digest'] = planning_digest(value['planning'])
        expected = 'planning_input_too_large'
    elif invalid == 'dto':
        value['operation_id'] = 'x' * (160 * 1024)
        expected = 'planning_input_too_large'
    else:
        value['action'] = 'continue'
    with pytest.raises(RuntimeErrorResponse) as rejected:
        service.submit('native-1', value)
    assert rejected.value.code == expected
    assert rejected.value.status == (413 if expected == 'planning_input_too_large' else 400)
    assert native.prompts == [] and service.drain(0.01)


def test_history_read_uses_original_provenance_without_model_readiness_or_current_profile(tmp_path):
    native = PlanningNative()
    service, _ = runtime(native, tmp_path)
    value = planning_input(service)
    native.dispatch('native-1', canonical_json({'aiops_input_v1': True, **value}).decode(), action='start')
    native.finish('native-1')
    cold = RuntimeService(native, verify_profile=lambda: 'b' * 64,
                          image_receipts=service.image_receipts)
    result = cold.change_plan_result('native-1')
    assert result['input_runtime_epoch'] == value['runtime_epoch']
    assert result['input_profile_digest'] == PROFILE
    assert result['runtime_epoch'] == cold.runtime_epoch != result['input_runtime_epoch']
    assert len(native.prompts) == 1


def test_provider_result_write_failure_is_not_retried_by_read_only_recovery(tmp_path):
    native = PlanningNative('x' * 20001)
    service, calls = runtime(native, tmp_path)
    def record(deliveries, identity):
        calls.append('temporary failure')
        raise OSError('controlled availability write failure')
    service.model_provider.record_input_result = record
    assert service.submit('native-1', planning_input(service))[0] == 202
    native.release.set()
    assert not service.drain(1)
    assert not service.drain(0.001)
    for _ in range(2):
        result = service.change_plan_result('native-1')
        assert result['execution'] == 'unknown' and result['output'] is None
        assert not service.drain(.01)
    assert calls == ['temporary failure'] and len(native.prompts) == 1
    service.close()


def test_snapshot_exact_budget_is_preserved_and_start_cannot_reuse_existing_session(tmp_path):
    native = PlanningNative()
    service, _ = runtime(native, tmp_path)
    value = planning_input(service)
    incident = value['planning']['facts']['incident']
    incident['padding'] = ''
    incident['padding'] = 'x' * (128 * 1024 - len(canonical_json(value['planning'])))
    assert len(canonical_json(value['planning'])) == 128 * 1024
    value['input_digest'] = planning_digest(value['planning'])
    assert service.submit('native-1', value)[0] == 202
    assert json.loads(native.prompts[0][1])['planning'] == value['planning']
    native.release.set()
    assert service.drain(1)
    with pytest.raises(RuntimeErrorResponse) as reused:
        service.submit('native-1', planning_input(service, 'operation-2'))
    assert reused.value.code == 'input_in_progress'
    assert len(native.prompts) == 1 and service.drain(0.1)


def test_concurrent_uncertain_readers_never_apply_result_or_release_slot(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    native = PlanningNative('x' * 20001)
    native.fail_dispatch = True
    entered = threading.Event()
    original_wait = native.wait

    def wait(native_id):
        entered.set()
        return original_wait(native_id)

    native.wait = wait
    native.parent_observed = False
    service, calls = runtime(native, tmp_path)
    try:
        with pytest.raises(RuntimeErrorResponse):
            service.submit('native-1', planning_input(service))
        assert entered.wait(1)
        native.finish('native-1')
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: service.change_plan_result('native-1'), range(4)))
        assert all(result['execution'] == 'unknown' and result['output'] is None for result in results)
        assert not service.drain(.01) and calls == []
        assert len(native.prompts) == 1
    finally:
        native.release.set()
        assert service.close() is False


@pytest.mark.parametrize('reason', [None, 'authentication_failed'])
def test_uncertain_terminal_and_later_parent_observation_do_not_infer_close(reason, tmp_path):
    native = PlanningNative()
    native.fail_dispatch, native.parent_observed, native.reason = True, False, reason
    entered = threading.Event()
    original_wait = native.wait

    def wait(native_id):
        entered.set()
        return original_wait(native_id)

    native.wait = wait
    native.retire_input = lambda identity: False
    service, calls = runtime(native, tmp_path)
    try:
        with pytest.raises(RuntimeErrorResponse):
            service.submit('native-1', planning_input(service))
        assert entered.wait(1)
        native.finish('native-1')
        if reason:
            native.results['native-1'].update(execution='failed', output=None, error_code='native_failed')
        for _ in range(2):
            result = service.change_plan_result('native-1')
            assert result['execution'] == 'unknown' and result['output'] is None
            assert not service.drain(.001) and calls == []
        native.parent_observed = True
        assert service.change_plan_result('native-1')['execution'] == 'unknown'
        assert not service.drain(.01) and calls == [] and len(native.prompts) == 1
    finally:
        native.release.set()
        assert service.close() is False
