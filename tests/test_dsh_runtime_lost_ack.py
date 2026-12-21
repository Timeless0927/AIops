"""Live lost-ACK ownership through public admission and controlled I/O seams."""
import queue
import threading
import time

import pytest
from test_dsh_input_delivery import InputAdapter, admission_case, admission_input
from test_dsh_runtime_capacity import build_capacity, capacity_input, finish

from apps.aiops_dsh_runtime.lifecycle_budget import Deadline
from apps.aiops_dsh_runtime.service import RuntimeErrorResponse


class LostAckInput(InputAdapter):
    def __init__(self):
        super().__init__('revision-1')
        self.lose_ack = True
        self.wait_entered = threading.Event()
        self.parent_seen = threading.Event()

    def wait(self, native_id):
        self.wait_entered.set()
        return super().wait(native_id)

    def parent_result(self, identity):
        result = super().parent_result(identity)
        self.parent_seen.set()
        return result


def submit_lost(service, value, native='native-1'):
    with pytest.raises(RuntimeErrorResponse) as caught:
        service.submit(native, value)
    assert (caught.value.status, caught.value.code) == (504, 'dispatch_uncertain')
    assert caught.value.admission is None
    return caught.value.payload()


@pytest.mark.parametrize('kind', ['text', 'image', 'planning'])
def test_lost_ack_observes_same_input_once_then_releases(tmp_path, kind):
    service, adapter, deliveries, provider = admission_case(tmp_path, adapter=LostAckInput())
    value = admission_input(service, images=kind == 'image', planning=kind == 'planning')
    try:
        refusal = submit_lost(service, value)
        assert adapter.wait_entered.wait(1), 'The original live input needs its own observer'
        assert not service.drain(0) and service.snapshot()['interactive']['unknown'] == 1
        with pytest.raises(RuntimeErrorResponse), service.management_guard():
            pytest.fail('unsettled input must exclude model administration')
        assert submit_lost(service, value) == refusal
        row = deliveries.lookup_operation(value['operation_id'])
        assert (row['dispatch_state'], row['outcome'], row['provider_applied'], row['quiesced']) == (
            'attempting', 'pending', 0, 0)
        adapter.release.set()
        assert service.drain(2)
        frozen = deliveries.lookup_operation(value['operation_id'])
        assert (frozen['dispatch_state'], frozen['outcome'], frozen['provider_applied'], frozen['quiesced']) == (
            'attempting', 'complete', 1, 1)
        assert frozen['parent_admitted'] == frozen['parent_settled'] == 1
        assert adapter.retired == [adapter.identity]
        before = provider.detail()
        for _ in range(2):
            assert service.view('native-1')['execution'] == 'completed'
            assert submit_lost(service, value) == refusal
            assert deliveries.lookup_operation(value['operation_id']) == frozen
            assert provider.detail() == before
        assert len(adapter.calls) == 1 and service.close() is True
    finally:
        adapter.release.set()
        service.close()


def test_lost_ack_missing_parent_stays_unknown_without_replay(tmp_path):
    service, adapter, deliveries, _ = admission_case(tmp_path, adapter=LostAckInput())
    adapter.parent_count = 0
    value = admission_input(service)
    try:
        submit_lost(service, value)
        assert adapter.wait_entered.wait(1)
        adapter.release.set()
        assert adapter.parent_seen.wait(1)
        for _ in range(2):
            assert service.view('native-1')['execution'] == 'unknown'
            assert not service.drain(0)
            submit_lost(service, value)
        row = deliveries.lookup_operation(value['operation_id'])
        assert (row['outcome'], row['provider_applied'], row['quiesced']) == ('pending', 0, 0)
        assert adapter.retired == [] and len(adapter.calls) == 1
        assert service.close() is False
    finally:
        adapter.release.set()
        service.close()


@pytest.mark.parametrize('after_start', [False, True])
def test_lost_ack_worker_start_failure_remains_owned_and_close_is_bounded(tmp_path, monkeypatch, after_start):
    service, adapter, deliveries, _ = admission_case(tmp_path, adapter=LostAckInput())
    value = admission_input(service)
    original = threading.Thread.start
    attempted = threading.Event()

    def fail_start(worker):
        if worker.name.startswith('dsh-native-wait-'):
            if after_start:
                original(worker)
            attempted.set()
            raise RuntimeError('controlled observer launch failure')
        return original(worker)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(threading.Thread, 'start', fail_start)
            refusal = submit_lost(service, value)
            assert attempted.is_set(), 'The observer launch seam must be exercised'
            assert submit_lost(service, value) == refusal
            assert service.close(deadline=Deadline.after(.5)) is False
        assert not adapter.wait_entered.is_set() and adapter.retired == []
        row = deliveries.lookup_operation(value['operation_id'])
        assert (row['outcome'], row['provider_applied'], row['quiesced']) == ('pending', 0, 0)
        assert len(adapter.calls) == 1
    finally:
        adapter.release.set()
        service.close()


@pytest.mark.parametrize('after_start', [False, True])
def test_lost_ack_shutdown_cannot_start_untracked_observer(tmp_path, monkeypatch, after_start):
    service, adapter, deliveries, _ = admission_case(tmp_path, adapter=LostAckInput())
    value = admission_input(service)
    original = threading.Thread.start
    launch_entered, launch_release = threading.Event(), threading.Event()
    result = queue.Queue()

    def blocked_start(worker):
        if worker.name.startswith('dsh-native-wait-'):
            if after_start:
                original(worker)
            launch_entered.set()
            assert launch_release.wait(3)
            if not after_start:
                original(worker)
            return None
        return original(worker)

    def submit():
        try:
            result.put(submit_lost(service, value))
        except BaseException as error:  # noqa: BLE001 - propagate submitter failures to the test thread
            result.put(error)

    submitter = threading.Thread(target=submit, name='fixture-submit')
    try:
        with monkeypatch.context() as patch:
            patch.setattr(threading.Thread, 'start', blocked_start)
            submitter.start()
            assert launch_entered.wait(1), 'Observe the actual launch/close race'
            before = deliveries.lookup_operation(value['operation_id'])
            started = time.monotonic()
            assert service.close(deadline=Deadline.after(.1)) is False
            assert time.monotonic() - started < 1
            assert not adapter.wait_entered.is_set()
            assert deliveries.lookup_operation(value['operation_id']) == before
            launch_release.set()
            submitter.join(2)
            assert not submitter.is_alive()
            outcome = result.get(timeout=1)
            assert isinstance(outcome, dict), repr(outcome)
            assert outcome['error']['code'] == 'dispatch_uncertain'
            assert service.close(deadline=Deadline.after(.5)) is False
        assert not adapter.wait_entered.is_set() and adapter.retired == []
        assert deliveries.lookup_operation(value['operation_id']) == before
        assert len(adapter.calls) == 1
    finally:
        launch_release.set()
        adapter.release.set()
        submitter.join(3)
        service.close()


def test_lost_ack_completion_cannot_release_next_input_or_other_class(tmp_path):
    service, io, deliveries, _ = build_capacity(tmp_path)
    dispatch = service.adapter.dispatch

    def lost_once(native_id, *args, **kwargs):
        dispatch(native_id, *args, **kwargs)
        if native_id == 'A':
            raise TimeoutError('controlled lost ACK after dispatch')

    service.adapter.dispatch = lost_once
    value = capacity_input(service, 'interactive', 'first')
    try:
        refusal = submit_lost(service, value, 'A')
        assert io.wait_entered.get(timeout=1) == 'A'
        finish(io, 'A', 0)
        assert service.drain(2)
        first = deliveries.lookup_operation('first')
        assert first['quiesced'] == first['provider_applied'] == 1
        assert service.submit('B', capacity_input(service, 'interactive', 'next'))[0] == 202
        assert service.submit('C', capacity_input(service, 'alert', 'other'))[0] == 202
        assert {io.wait_entered.get(timeout=1), io.wait_entered.get(timeout=1)} == {'B', 'C'}
        for _ in range(2):
            assert service.view('A')['execution'] == 'completed'
            assert submit_lost(service, value, 'A') == refusal
            assert not service.drain(0)
            assert all(row['occupied'] == 1 for row in service.snapshot().values())
        assert len(io.prompts) == 3 and deliveries.lookup_operation('first') == first
        finish(io, 'B', 1)
        finish(io, 'C', 2)
        assert service.drain(2) and service.close() is True
    finally:
        for writer in io.writers.values():
            writer.release.set()
        service.close()
