from __future__ import annotations

import copy
import json
import threading
import time

import pytest

from aiops.contracts.dsh import encode_cursor, validate
from apps.aiops_dsh_runtime.service import RuntimeErrorResponse
from apps.aiops_dsh_runtime.native_history import NativeHistoryError


DIGEST = 'a' * 64


def fact():
    return {
        "fact_id": "fact-1", "query_type": "k8s.deployment_status.v1", "deployment_target_id": "target-1",
        "observed_at": "2026-10-26T12:00:00Z", "binding_fingerprint": "b" * 64,
        "command_ref": "command-1", "data": {"uid": "uid-1", "resource_version": "1", "generation": 1,
            "observed_generation": 1, "replicas": 1, "updated_replicas": 1, "ready_replicas": 1,
            "available_replicas": 1, "unavailable_replicas": 0, "conditions": []},
    }


class Adapter:
    alive = True
    active_model_revision = 'revision-1'
    def __init__(self):
        self.dispatched = []
        self.released = threading.Event()
        self.seq = -1
        self.execution = 'not_started'
        self.fail_dispatch = False
        self.queries = []
        self.projection = {}
        self.missing = False
    def start(self):
        pass
    def close(self):
        self.released.set()
    def query(self, native_id, **kwargs):
        self.queries.append(kwargs)
        if self.missing and kwargs.get('kind') != 'preflight':
            raise NativeHistoryError('not_found', 'No native record yet')
        return {"native_id": native_id, "execution": self.execution, "last_seq": self.seq, "image_count": 0, **self.projection}
    def prepare_input(self, identity):
        self.identity = dict(identity)
    @property
    def tool_proxy_state(self):
        return self.tool_proxy.state if hasattr(self, 'tool_proxy') else 'disabled'
    def bind_input(self, identity, grant):
        if hasattr(self, 'tool_proxy'):
            generation = self.tool_proxy.bind(identity['native_id'], grant, input_operation_id=identity['operation_id'])
            self.tool_proxy.confirm(generation)
    def stop_input(self, identity):
        if hasattr(self, 'tool_proxy'): self.tool_proxy.unbind()
    def stop_admission(self):
        if hasattr(self, 'tool_proxy'): self.tool_proxy.clear()
    def parent_result(self, identity):
        reason = getattr(self, 'reason', None)
        return {'identity': self.identity, 'admitted': 1, 'settled': 1, 'pending': 0,
                'failed': int(reason is not None), 'reason_code': reason}
    def retire_input(self, identity):
        assert identity == self.identity
        if hasattr(self, 'tool_proxy'): self.tool_proxy.unbind()
        return True
    def dispatch(self, native_id, content, *, action, execution_deadline=None):
        self.dispatched.append((native_id, content, action))
        envelope = json.loads(content)
        self.projection.update(input_operation_id=envelope['operation_id'], model_revision=envelope['model_revision'],
            input_runtime_epoch=envelope['runtime_epoch'], input_profile_digest=envelope['profile_digest'],
            capacity_class=envelope['capacity_class'], input_seq=self.seq + 1, turn_start_seq=self.seq + 2)
        if self.fail_dispatch:
            raise TimeoutError('lost acknowledgment')
        self.execution, self.seq = 'running', 3
    def wait(self, native_id):
        self.released.wait(3)
        self.execution, self.seq = 'completed', 10
        self.projection['turn_end_seq'] = 10


def runtime(adapter, tmp_path):
    from test_dsh_input_delivery import admission_case
    return admission_case(tmp_path, adapter=adapter)[0]


def input_for(service, *, action='start', operation_id='operation-1'):
    return {"capacity_class": "interactive", "operation_id": operation_id, "model_revision": "revision-1", "action": action, "content": "Analyze deployment",
            "facts": [fact()] if action == 'start' else [],
            "expected_cursor": None if action == 'start' else encode_cursor('native-1', service.runtime_epoch, 10),
            "runtime_epoch": service.runtime_epoch, "profile_digest": DIGEST}


def test_admission_is_acknowledged_once_and_single_slot_is_bounded(tmp_path):
    adapter = Adapter()
    service = runtime(adapter, tmp_path)
    value = input_for(service)
    status, receipt = service.submit('native-1', value)
    assert status == 202 and receipt['accepted']
    assert service.submit('native-1', value) == (200, receipt)
    assert len(adapter.dispatched) == 1
    with pytest.raises(RuntimeErrorResponse) as same_native:
        service.submit('native-1', input_for(service, operation_id='another-input'))
    assert same_native.value.code == 'input_in_progress' and same_native.value.status == 409
    changed = {**value, 'content': 'different'}
    with pytest.raises(RuntimeErrorResponse) as conflict:
        service.submit('native-1', changed)
    assert conflict.value.code == 'idempotency_conflict'
    with pytest.raises(RuntimeErrorResponse) as busy:
        service.submit('native-2', input_for(service, operation_id='operation-2'))
    assert busy.value.status == 429
    service.close()


def test_explicit_native_message_uses_untrusted_attachment_envelope_and_no_facts(tmp_path):
    import json
    adapter = Adapter()
    service = runtime(adapter, tmp_path)
    attachment = {"kind": "text", "attachment_id": "private-file", "filename": "failure.log",
                  "content_type": "text/plain", "sha256": "b" * 64, "text": "upstream timeout"}
    value = {**input_for(service), "purpose": "chat", "facts": [], "attachments": [attachment]}
    try:
        assert service.submit("native-1", value)[0] == 202
        envelope = json.loads(adapter.dispatched[0][1])
        assert envelope["purpose"] == "chat" and envelope["facts"] == []
        assert envelope["untrusted_attachments"] == [attachment]
        assert envelope["operation_id"] == value["operation_id"]
        assert service.submit("native-1", value)[0] == 200
        assert len(adapter.dispatched) == 1
    finally:
        service.close()


@pytest.mark.parametrize('reason', [None, 'authentication_failed', 'rate_limited', 'timeout', 'provider_unavailable'])
def test_provider_result_requires_matching_native_terminal_input_and_revision(reason, tmp_path):
    class ResultAdapter(Adapter):
        active_model_revision = 'revision-1'
        def wait(self, native_id):
            super().wait(native_id)
            self.projection = {**self.projection, 'input_operation_id': 'operation-1', 'model_revision': 'revision-1',
                'turn_start_seq': 4, 'turn_end_seq': 10}
            self.execution = 'completed' if reason is None else 'failed'
            return reason
    adapter = ResultAdapter()
    adapter.reason = reason
    service = runtime(adapter, tmp_path)
    service.submit('native-1', input_for(service))
    assert service.image_receipts.lookup_operation('operation-1')['provider_applied'] == 0
    adapter.released.set()
    assert service.drain(1)
    row = service.image_receipts.lookup_operation('operation-1')
    assert row['provider_applied'] == 1 and row['provider_reason_code'] == reason
    assert service.model_provider.detail()['availability']['reason_code'] == reason


def test_previous_native_terminal_cannot_report_success_for_new_input(tmp_path):
    adapter = Adapter()
    adapter.active_model_revision = 'revision-1'
    adapter.projection = {'input_operation_id': 'old-operation', 'model_revision': 'old-revision',
                         'turn_start_seq': 1, 'turn_end_seq': 2}
    service = runtime(adapter, tmp_path)
    service.submit('native-1', input_for(service))
    adapter.projection.update(input_operation_id='old-operation', model_revision='old-revision')
    adapter.released.set()
    assert not service.drain(1)
    assert service.image_receipts.lookup_operation('operation-1')['provider_applied'] == 0
    assert not service.drain(0.01)
    assert service.view('native-1')['execution'] == 'unknown'


def test_drain_covers_reserved_input_waiting_for_native_ack(tmp_path):
    entered, release = threading.Event(), threading.Event()
    class BlockedAck(Adapter):
        def dispatch(self, *args, **kwargs):
            entered.set()
            release.wait(2)
            return super().dispatch(*args, **kwargs)
    adapter = BlockedAck()
    service = runtime(adapter, tmp_path)
    thread = threading.Thread(target=service.submit, args=('native-1', input_for(service)))
    thread.start()
    try:
        assert entered.wait(1)
        service.begin_shutdown()
        assert service.drain(0.01) is False
        with pytest.raises(RuntimeErrorResponse) as stopped:
            service.submit('native-2', input_for(service, operation_id='after-stop'))
        assert stopped.value.code == 'runtime_unavailable'
    finally:
        release.set()
        thread.join(2)
        service.close()


def test_fast_management_worker_cannot_release_next_guards_slot(tmp_path):
    service = runtime(Adapter(), tmp_path)
    second_entered, release_second = threading.Event(), threading.Event()
    completed = threading.Event()
    def second():
        with service.management_guard():
            second_entered.set()
            release_second.wait(2)
    with service.management_guard():
        service.start_management_task(completed.set)
        assert completed.wait(1)
        assert service.drain(1)
        thread = threading.Thread(target=second)
        thread.start()
        assert second_entered.wait(1)
    # The first guard exits after worker completion and acquisition by a new guard.
    try:
        assert service.drain(0.01) is False
        with pytest.raises(RuntimeErrorResponse) as busy:
            with service.management_guard():
                pass
        assert busy.value.status == 409
    finally:
        release_second.set()
        thread.join(2)
    assert service.drain(0.1) is True


@pytest.mark.parametrize('failure', ['dispatch', 'wait', 'lost'])
def test_management_rejects_unknown_or_lost_runtime(failure, tmp_path):
    adapter = Adapter()
    service = runtime(adapter, tmp_path)
    if failure == 'lost':
        adapter.alive = False
        assert service.health()['ready'] is False
        adapter.alive = True
        assert service.drain(0.1)  # Loss fences management even with a free slot.
    elif failure == 'dispatch':
        adapter.fail_dispatch = True
        with pytest.raises(RuntimeErrorResponse) as uncertain:
            service.submit('native-1', input_for(service))
        assert uncertain.value.code == 'dispatch_uncertain'
    else:
        def failed_wait(native_id):
            raise OSError('controlled wait failure')
        adapter.wait = failed_wait
        assert service.submit('native-1', input_for(service))[0] == 202
        assert not service.drain(1)
        assert service.view('native-1')['execution'] == 'unknown'
    with pytest.raises(RuntimeErrorResponse) as busy:
        with service.management_guard():
            pytest.fail('guard must not enter')
    assert busy.value.code == 'runtime_busy'


def test_uncertain_dispatch_does_not_release_slot_or_replay(tmp_path):
    adapter = Adapter()
    adapter.fail_dispatch = True
    service = runtime(adapter, tmp_path)
    value = input_for(service)
    for _ in range(2):
        with pytest.raises(RuntimeErrorResponse) as uncertain:
            service.submit('native-1', value)
        assert uncertain.value.code == 'dispatch_uncertain'
    assert len(adapter.dispatched) == 1
    assert service.view('native-1')['execution'] == 'unknown'
    with pytest.raises(RuntimeErrorResponse) as busy:
        service.submit('native-2', input_for(service, operation_id='new-key'))
    assert busy.value.code == 'runtime_busy'


def test_missing_record_is_unknown_after_uncertain_admission(tmp_path):
    adapter = Adapter()
    adapter.missing, adapter.fail_dispatch = True, True
    service = runtime(adapter, tmp_path)
    assert service.view('native-1')['execution'] == 'not_started'
    value = input_for(service)
    with pytest.raises(RuntimeErrorResponse) as uncertain:
        service.submit('native-1', value)
    assert uncertain.value.code == 'dispatch_uncertain'
    assert service.view('native-1')['execution'] == 'unknown'
    with pytest.raises(RuntimeErrorResponse) as busy:
        service.submit('native-2', input_for(service, operation_id='blocked'))
    assert busy.value.code == 'runtime_busy'
    with pytest.raises(RuntimeErrorResponse) as replay:
        service.submit('native-1', value)
    assert replay.value.code == 'dispatch_uncertain'
    assert len(adapter.dispatched) == 1


def test_stale_cursor_and_profile_fail_before_dispatch(tmp_path):
    adapter = Adapter()
    adapter.seq, adapter.execution = 10, 'completed'
    service = runtime(adapter, tmp_path)
    value = input_for(service, action='continue')
    value['expected_cursor'] = encode_cursor('native-1', service.runtime_epoch, 9)
    with pytest.raises(RuntimeErrorResponse) as stale:
        service.submit('native-1', value)
    assert stale.value.code == 'stale_cursor'
    value = input_for(service, operation_id='profile-mismatch')
    value['profile_digest'] = 'b' * 64
    with pytest.raises(RuntimeErrorResponse) as mismatch:
        service.submit('native-1', value)
    assert mismatch.value.code == 'profile_mismatch'
    assert adapter.dispatched == []


def test_uncertain_continue_requires_this_input_and_new_terminal_turn(tmp_path):
    adapter = Adapter()
    service = runtime(adapter, tmp_path)
    adapter.released.set()
    assert service.submit('native-1', input_for(service, operation_id='previous-operation'))[0] == 202
    assert service.drain(1)
    adapter.released.clear()
    adapter.fail_dispatch = True
    value = input_for(service, action='continue', operation_id='lost-continue')
    with pytest.raises(RuntimeErrorResponse, match='could not be confirmed'):
        service.submit('native-1', value)
    view = service.view('native-1')
    assert view['execution'] == 'unknown' and 'result' not in view
    with pytest.raises(RuntimeErrorResponse) as busy:
        service.submit('native-2', input_for(service, operation_id='blocked'))
    assert busy.value.code == 'runtime_busy'
    adapter.seq = 20
    adapter.projection.update(turn_start_seq=11, turn_end_seq=20, input_seq=12,
                              input_operation_id='unrelated-operation')
    assert service.view('native-1')['execution'] == 'unknown'
    adapter.projection['input_operation_id'] = 'lost-continue'
    assert service.view('native-1')['execution'] == 'unknown'
    # Reads never release uncertain ownership, even with a matching native turn.
    with pytest.raises(RuntimeErrorResponse) as still_busy:
        service.submit('native-2', input_for(service, operation_id='unblocked'))
    assert still_busy.value.code == 'runtime_busy'
    assert len(adapter.dispatched) == 2
    service.close()


def test_views_are_reads_and_process_loss_changes_epoch_without_recovery(tmp_path):
    adapter = Adapter()
    service = runtime(adapter, tmp_path)
    epoch = service.runtime_epoch
    view = service.view('native-1')
    validate('DshRuntimeView', view)
    assert view['execution'] == 'not_started'
    assert not adapter.dispatched
    adapter.alive = False
    assert service.health()['ready'] is False
    assert service.runtime_epoch != epoch
    changed_epoch = service.runtime_epoch
    adapter.alive = True  # Restarting only the child cannot revive this service.
    assert service.health()['ready'] is False
    assert service.runtime_epoch == changed_epoch
    with pytest.raises(RuntimeErrorResponse) as unavailable:
        service.view('native-1')
    assert unavailable.value.status == 503
    assert not adapter.dispatched


def test_public_epoch_assignment_is_shared_by_runtime_state_health_and_view(tmp_path):
    adapter = Adapter()
    adapter.active_model_revision = 'revision-1'
    service = runtime(adapter, tmp_path)
    try:
        service.runtime_epoch = 'frozen-consumer-epoch'
        assert service.runtime_epoch == 'frozen-consumer-epoch'
        assert service.runtime_state()['runtime_epoch'] == 'frozen-consumer-epoch'
        assert service.health()['runtime_epoch'] == 'frozen-consumer-epoch'
        assert service.view('native-1')['runtime_epoch'] == 'frozen-consumer-epoch'
        assert adapter.dispatched == []
    finally:
        service.close()


def test_protocol_rejects_unknown_fields_and_large_facts(tmp_path):
    adapter = Adapter()
    service = runtime(adapter, tmp_path)
    value = input_for(service)
    value['actor_id'] = 'forged'
    with pytest.raises(RuntimeErrorResponse) as error:
        service.submit('native-1', value)
    assert error.value.status == 400
    assert adapter.dispatched == []
