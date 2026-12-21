"""Two-class Admission and execution ownership through public deterministic seams."""
import copy
import json
import queue
import threading
import time
from types import SimpleNamespace

import pytest
from test_dsh_input_delivery import admission_case, signed_input_client
from test_dsh_runtime_service import input_for

from apps.aiops_dsh_runtime.lifecycle_budget import DeadlineExpired
from apps.aiops_dsh_runtime.model_runtime import NativeModelRuntime
from apps.aiops_dsh_runtime.sdk_adapter import DshRuntimeConfig
from apps.aiops_dsh_runtime.service import RuntimeErrorResponse, RuntimeService


class CapacityIO:
    def __init__(self):
        self.states, self.writers, self.transports, self.proxies = {}, {}, [], []
        self.prompts = []
        self.wait_entered = queue.Queue()
        self.close_entered = threading.Event()
        self.close_calls = queue.Queue()
        self.allow_close = threading.Event()
        self.allow_close.set()

    def sdk(self, config):
        io = self
        class SDK:
            alive, quiesced, client = True, False, object()
            def start(self): pass
            def close(self):
                if hasattr(self, 'native_id'):
                    io.close_calls.put(self.native_id)
                    io.close_entered.set()
                    assert io.allow_close.wait(3)
                self.quiesced = True
            def dispatch(self, native_id, content, *, action, images=()):
                envelope = json.loads(content)
                before = io.states.get(native_id, {}).get('last_seq', -1)
                self.native_id, self.release = native_id, threading.Event()
                io.writers[native_id] = self
                io.prompts.append((native_id, envelope, action, images))
                io.states[native_id] = {'native_id': native_id, 'execution': 'running', 'last_seq': before + 2,
                    'input_operation_id': envelope['operation_id'], 'model_revision': envelope['model_revision'],
                    'input_runtime_epoch': envelope['runtime_epoch'], 'input_profile_digest': envelope['profile_digest'],
                    'capacity_class': envelope['capacity_class'], 'input_seq': before + 1,
                    'turn_start_seq': before + 2, 'image_count': len(images)}
            def wait(self, native_id, *, timeout_seconds=None):
                assert timeout_seconds == 900.0
                io.wait_entered.put(native_id)
                assert self.release.wait(3)
                failed = getattr(self, 'failed', False)
                end = io.states[native_id]['turn_start_seq'] + 2
                io.states[native_id].update(execution='failed' if failed else 'completed', last_seq=end,
                    turn_end_seq=end, result={'text': native_id + ' answer', 'fact_refs': []})
            def query(self, native_id, **kwargs):
                return copy.deepcopy(io.states.get(native_id, {'native_id': native_id, 'execution': 'not_started', 'last_seq': -1}))
        return SDK()

    def transport(self, revision, targets, *, on_result):
        class Transport:
            base_url, marker = 'http://127.0.0.1:1/v1', 'synthetic'
            def __init__(self):
                self.count = 0
                self.closed = False
                self.observe = on_result
                self.barrier = True
                self.required = 0
            def start(self): pass
            def close(self): pass
            def result(self, reason):
                self.count += 1
                self.observe(reason)
            def seal_turn(self): self.closed = True
            def sealed_results(self):
                return {'admission_closed': self.closed, 'admitted': self.count, 'pending': 0}
            def begin_turn(self, required, **kwargs): self.required = required
            def wait_for_results(self, timeout_seconds): return self.barrier
            def image_delivery(self): return {'state': getattr(self, 'delivery', 'complete'), 'error_code': None}
        transport = Transport()
        self.transports.append(transport)
        return transport

    def proxy(self, identity):
        class Proxy:
            def __init__(self): self.identity, self.binds, self.stops = dict(identity), [], 0
            def patch(self): return '/synthetic/tool.patch.yml'
            def attach(self, client): self.client = client
            def bind(self, native_id, grant, *, input_operation_id):
                self.binds.append((native_id, copy.deepcopy(grant), input_operation_id))
                return 1
            def configure_turn(self, *args): pass
            def confirm(self, generation): assert generation == 1
            def unbind(self): self.stops += 1
            def clear(self): self.stops += 1
            def detach(self): self.stops += 1
        proxy = Proxy()
        self.proxies.append(proxy)
        return proxy


def build_capacity(tmp_path):
    _, _, deliveries, provider = admission_case(tmp_path)
    io = CapacityIO()
    runtime = NativeModelRuntime(DshRuntimeConfig(dsh_home=tmp_path/'home', workspace=tmp_path/'work'),
        SimpleNamespace(require_allowed=lambda *_: None), sdk_factory=io.sdk,
        transport_factory=io.transport, tool_proxy_factory=io.proxy)
    service = RuntimeService(runtime, verify_profile=lambda: 'a'*64, model_provider=provider, image_receipts=deliveries)
    service.start()
    service.activate(provider.provider_for_new_job())
    return service, io, deliveries, provider


def capacity_input(service, kind, operation=None):
    return {**input_for(service, operation_id=operation or kind), 'purpose': 'investigation', 'capacity_class': kind}


def finish(io, native_id, index, reason=None):
    io.transports[index].result(reason)
    io.writers[native_id].failed = reason is not None
    io.writers[native_id].release.set()


@pytest.mark.parametrize('first', ['interactive', 'alert'])
def test_reserved_classes_overlap_busy_and_native_exclusion_never_borrow_or_replay(tmp_path, first):
    service, io, deliveries, _ = build_capacity(tmp_path)
    second = 'alert' if first == 'interactive' else 'interactive'
    try:
        assert service.submit('A', capacity_input(service, first))[0] == 202
        with pytest.raises(RuntimeErrorResponse) as same:
            service.submit('A', capacity_input(service, second, 'same-native'))
        assert (same.value.status, same.value.code) == (409, 'input_in_progress')
        assert same.value.admission['dispatch_state'] == 'not_dispatched'
        assert service.snapshot()[second]['occupied'] == 0
        assert service.submit('B', capacity_input(service, second))[0] == 202
        assert len(io.prompts) == 2 and len(io.proxies) == 2
        assert all(service.snapshot()[kind]['occupied'] == 1 for kind in (first, second))
        for kind in (first, second):
            value = capacity_input(service, kind, 'busy-' + kind)
            with pytest.raises(RuntimeErrorResponse) as busy:
                service.submit('third-' + kind, value)
            assert busy.value.status == 429 and busy.value.payload()['admission']['dispatch_state'] == 'not_dispatched'
            assert deliveries.lookup_operation(value['operation_id'])['quiesced'] == 1
        with pytest.raises(RuntimeErrorResponse), service.management_guard():
            pytest.fail('both class owners must exclude management')
        finish(io, 'B', 1)
        assert not service.drain(.05)
        assert service.view('B')['result']['text'] == 'B answer'
        assert service.snapshot()[first]['occupied'] == 1 and service.snapshot()[second]['occupied'] == 0
        finish(io, 'A', 0)
        assert service.drain(1) and len(io.prompts) == 2
        with service.management_guard():
            with pytest.raises(RuntimeErrorResponse) as busy:
                service.submit('managed', capacity_input(service, second, 'management-busy'))
            assert busy.value.status == 429
    finally:
        for writer in io.writers.values(): writer.release.set()
        service.close()


@pytest.mark.parametrize('fault', ['parent', 'image', 'terminal'])
def test_one_unknown_retains_only_its_class_and_epoch_and_blocks_global_management(tmp_path, fault):
    service, io, deliveries, _ = build_capacity(tmp_path)
    epoch = service.runtime_epoch
    try:
        value = capacity_input(service, 'interactive')
        if fault == 'image':
            from image_input_fixtures import image_attachment
            value.update(purpose='chat', facts=[], attachments=[image_attachment()])
        service.submit('A', value)
        io.transports[0].result(None)
        if fault == 'parent': io.transports[0].barrier = False
        if fault == 'image': io.transports[0].delivery = 'unknown'
        if fault == 'terminal': io.states['A']['input_operation_id'] = 'other-input'
        io.writers['A'].release.set()  # Native terminal without complete parent.
        assert not service.drain(.05)
        assert service.view('A')['execution'] == 'unknown'
        assert service.runtime_epoch == epoch and service.health()['ready']
        service.submit('B', capacity_input(service, 'alert'))
        finish(io, 'B', 1)
        assert not service.drain(.1)
        assert service.view('B')['execution'] == 'completed'
        assert service.snapshot()['interactive']['unknown'] == 1
        assert service.snapshot()['alert']['occupied'] == 0
        assert deliveries.lookup_operation('interactive')['quiesced'] == 0
        with pytest.raises(RuntimeErrorResponse), service.management_guard():
            pytest.fail('unknown from either class must exclude management')
        for operation in (lambda: service.adapter.activate(SimpleNamespace(endpoint='synthetic', endpoint_scope='external')), service.adapter.deactivate,
                          lambda: service.adapter.probe(SimpleNamespace(), 'nonce')):
            with pytest.raises(RuntimeError, match='Input executions'):
                operation()
    finally:
        service.close()


def test_settling_close_holds_its_slot_while_other_class_can_finish(tmp_path):
    service, io, _, _ = build_capacity(tmp_path)
    try:
        service.submit('A', capacity_input(service, 'interactive'))
        service.submit('B', capacity_input(service, 'alert'))
        io.allow_close.clear()
        finish(io, 'A', 0)
        assert io.close_entered.wait(1)
        assert service.snapshot()['interactive']['occupied'] == 1
        assert service.view('B')['execution'] == 'running'
        io.allow_close.set()
        finish(io, 'B', 1)
        assert service.drain(1)
        assert all(not item['occupied'] for item in service.snapshot().values())
    finally:
        io.allow_close.set()
        for writer in io.writers.values(): writer.release.set()
        service.close()


def test_signed_busy_proof_operation_conflicts_and_grant_snapshot_are_exact(tmp_path):
    from test_dsh_runtime_tool_proxy import grant

    from apps.aiops_k8s_gateway.dsh_runtime_client import DshRuntimeError
    service, io, _, _ = build_capacity(tmp_path)
    original = grant()
    try:
        value = capacity_input(service, 'interactive')
        service.submit('A', value, tool_grant=original)
        original['capability'] = 'B' * 43
        assert io.proxies[0].binds[0][1]['capability'] == 'A' * 43
        for native_id, changed in (('B', value), ('A', {**value, 'capacity_class': 'alert'})):
            with pytest.raises(RuntimeErrorResponse) as conflict:
                service.submit(native_id, changed, tool_grant=original)
            assert conflict.value.code == 'idempotency_conflict'
        busy = capacity_input(service, 'interactive', 'busy')
        client = signed_input_client(service)
        for _ in range(2):
            with pytest.raises(DshRuntimeError) as refused:
                client.submit('third', busy)
            assert refused.value.code == 'runtime_busy' and refused.value.uncertain is False
        assert len(io.prompts) == 1
        finish(io, 'A', 0)
        assert service.drain(1)
    finally:
        for writer in io.writers.values(): writer.release.set()
        service.close()


def test_recovered_known_class_is_unknown_and_never_replays_or_unlocks_management(tmp_path):
    service, io, deliveries, provider = build_capacity(tmp_path)
    service.submit('A', capacity_input(service, 'alert'))
    io.writers['A'].release.set()
    assert not service.drain(.05)
    assert service.close() is False
    cold_io = CapacityIO()
    runtime = NativeModelRuntime(DshRuntimeConfig(dsh_home=tmp_path/'home', workspace=tmp_path/'work'),
        SimpleNamespace(require_allowed=lambda *_: None), sdk_factory=cold_io.sdk, transport_factory=cold_io.transport)
    cold = RuntimeService(runtime, verify_profile=lambda: 'a'*64, model_provider=provider, image_receipts=deliveries)
    try:
        cold.start()
        assert cold.snapshot()['alert']['occupied'] == cold.snapshot()['alert']['unknown'] == 1
        assert cold.snapshot()['interactive']['occupied'] == 0
        with pytest.raises(RuntimeErrorResponse), cold.management_guard():
            pytest.fail('recovered input excludes model activation/configuration')
        assert not cold.drain(.01) and cold_io.prompts == []
    finally:
        assert cold.close() is False


def test_shutdown_uses_one_deadline_fans_out_both_children_and_keeps_unknown(tmp_path):
    service, io, _, _ = build_capacity(tmp_path)
    service.submit('A', capacity_input(service, 'interactive'))
    service.submit('B', capacity_input(service, 'alert'))
    assert {io.wait_entered.get(timeout=1), io.wait_entered.get(timeout=1)} == {'A', 'B'}
    io.allow_close.clear()
    began = time.monotonic()
    try:
        with pytest.raises(DeadlineExpired):
            service.close(deadline=service.adapter.operations.cleanup_deadline(.15))
        assert time.monotonic() - began < 1
        # Both SDK waits still own their resources; close must not overtake either.
        assert io.close_calls.empty()
        assert not service.drain(0)
        for kind in ('interactive', 'alert'):
            assert service.snapshot()[kind]['occupied'] == 1
    finally:
        io.allow_close.set()
        for writer in io.writers.values(): writer.release.set()
        assert service.adapter.operations.settle(service.adapter.operations.cleanup_deadline(3))
        # An expired close remains latched even after our owned fake I/O exits.
        try:
            assert service.close() is False
        except DeadlineExpired:
            pass


def test_shutdown_closes_both_admissions_but_existing_terminal_proofs_can_drain(tmp_path):
    service, io, _, _ = build_capacity(tmp_path)
    try:
        for native_id, kind in (('A', 'interactive'), ('B', 'alert')):
            service.submit(native_id, capacity_input(service, kind))
        assert {io.wait_entered.get(timeout=1), io.wait_entered.get(timeout=1)} == {'A', 'B'}
        service.begin_shutdown()
        for kind in ('interactive', 'alert'):
            with pytest.raises(RuntimeErrorResponse):
                service.submit('new-' + kind, capacity_input(service, kind, 'new-' + kind))
        finish(io, 'B', 1)
        finish(io, 'A', 0)
        assert service.drain(1) and len(io.prompts) == 2
        assert service.close() is True
    finally:
        for writer in io.writers.values(): writer.release.set()
        service.close()


def test_two_real_tool_proxies_each_admit_two_and_late_results_stay_in_original_paths(tmp_path):
    from dsh_tool_contract_fixtures import tool_fact
    from test_dsh_runtime_tool_proxy import grant, notification
    from test_dsh_tool_proxy_lifecycle import Client

    from apps.aiops_dsh_runtime.tool_gate import ToolCallGate
    from apps.aiops_dsh_runtime.tool_proxy import ToolProxy
    release, entered = threading.Event(), queue.Queue()
    def callback(admission, **kwargs):
        entered.put(admission.call)
        assert release.wait(3)
        return {'status': 'fetched', 'fact': tool_fact()}
    proxies, clients = [], []
    try:
        for index in range(2):
            counter = iter(range(index * 100, index * 100 + 10))
            gate = ToolCallGate(request_id_factory=lambda source=counter: f'{next(source):032x}')
            proxy = ToolProxy(gate, SimpleNamespace(call=callback), response_dir=tmp_path/str(index)/'responses',
                              runtime_epoch=lambda: 'epoch', max_workers=2)
            proxy.patch()
            client = Client()
            proxy.attach(client)
            proxy.bind('native-' + str(index), grant(), input_operation_id='input-' + str(index))
            proxies.append(proxy)
            clients.append(client)
            for request in range(2):
                client.send(notification(sessionId='native-' + str(index), requestId=f'{request:032x}', callId='same-call-id'))
        calls = [entered.get(timeout=1) for _ in range(4)]
        assert {call['input_operation_id'] for call in calls} == {'input-0', 'input-1'}
        assert len({call['request_id'] for call in calls}) == 4
        for index, client in enumerate(clients):
            client.subscription.drained.clear()
            client.send(notification(sessionId='native-' + str(index), requestId='f'*32, callId='third'))
            assert client.subscription.drained.wait(1)
        assert entered.empty()  # No third callback worker despite free capacity in the other gate.
        proxies[0].unbind()
        release.set()
        for proxy in proxies: proxy.detach()
        assert list((tmp_path/'0'/'responses').glob('response-*')) == []
        assert list((tmp_path/'1'/'responses').glob('response-*')) == []  # detach owns final cleanup.
    finally:
        release.set()
        for proxy in proxies: proxy.detach()
