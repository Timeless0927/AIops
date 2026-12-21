"""Generation handshake through the public Runtime/notification/file boundary."""
from concurrent.futures import ThreadPoolExecutor
import json
import stat
import threading
import time
from types import SimpleNamespace

import pytest

from apps.aiops_dsh_runtime.service import RuntimeErrorResponse
from apps.aiops_dsh_runtime.tool_gate import ToolCallGate
from apps.aiops_dsh_runtime.tool_proxy import ToolProxy, REGISTRATION_NOTIFICATION
from test_dsh_tool_proxy_lifecycle import Client
from test_dsh_runtime_service import Adapter, input_for
from test_dsh_runtime_tool_proxy import grant
from test_dsh_input_delivery import admission_case


@pytest.fixture
def registration(tmp_path):
    proxy = ToolProxy(ToolCallGate(request_id_factory=lambda: '1' * 32), SimpleNamespace(),
        response_dir=tmp_path / 'responses', runtime_epoch=lambda: 'epoch-1', registration_timeout=0.2)
    proxy.patch()
    client = Client()
    proxy.attach(client)
    yield proxy, client, tmp_path / 'tool-binding.json'
    proxy.detach()


def acknowledgement(client, binding, **changes):
    client.send({'generation': binding['generation'], 'native_id': binding['native_id'],
                 'status': 'registered', **changes}, REGISTRATION_NOTIFICATION)


def test_manifest_has_no_capability_and_each_bind_or_clear_invalidates_confirmation(registration):
    proxy, client, path = registration
    generation = proxy.bind('native-1', grant(), input_operation_id='input-1')
    binding = json.loads(path.read_text())
    assert binding == {'generation': generation, 'native_id': 'native-1', 'tools': grant()['tools'], 'skills': []}
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    acknowledgement(client, binding)
    proxy.confirm(generation)
    next_generation = proxy.bind('native-1', grant(capability='B' * 43), input_operation_id='input-2')
    assert next_generation > generation
    with pytest.raises(RuntimeError, match='registration'):
        proxy.confirm(generation)
    cleared = proxy.clear()
    assert cleared > next_generation
    assert json.loads(path.read_text()) == {'generation': cleared, 'native_id': None, 'tools': [], 'skills': []}
    with pytest.raises(RuntimeError, match='registration'):
        proxy.confirm(next_generation)


@pytest.mark.parametrize('status', ['armed', 'registered'])
def test_exact_generation_can_be_confirmed_before_wait_starts(registration, status):
    proxy, client, path = registration
    generation = proxy.bind('native-1', grant(), input_operation_id='input-1')
    acknowledgement(client, json.loads(path.read_text()), status=status)
    proxy.confirm(generation)


def test_mismatched_ack_cannot_be_masked_by_a_later_success(registration):
    proxy, client, path = registration
    generation = proxy.bind('native-1', grant(), input_operation_id='input-1')
    binding = json.loads(path.read_text())
    acknowledgement(client, binding, generation=generation + 1)
    acknowledgement(client, binding)
    with pytest.raises(RuntimeError, match='registration'):
        proxy.confirm(generation)


@pytest.mark.parametrize('change', [None, {'generation': -1}, {'generation': 999},
                                  {'native_id': 'another-agent'}, {'status': 'failed'}, {'status': 'cleared'}])
def test_absent_stale_mismatched_or_failed_ack_never_dispatches(registration, change):
    proxy, client, path = registration
    adapter = Adapter()
    adapter.tool_proxy = proxy
    service = admission_case(path.parent, adapter=adapter)[0]
    value = input_for(service)
    before = json.loads(path.read_text())['generation']
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            submitted = executor.submit(service.submit, 'native-1', value, tool_grant=grant())
            binding = wait_binding(path, before)
            assert not adapter.dispatched
            if change is not None:
                acknowledgement(client, binding, **change)
            with pytest.raises(RuntimeErrorResponse) as rejected:
                submitted.result(timeout=2)
        assert rejected.value.code == 'runtime_unavailable'
        assert service.drain(0.1) and adapter.dispatched == []
        with pytest.raises(RuntimeErrorResponse) as repeated:
            service.submit('native-1', value, tool_grant=grant())
        assert repeated.value.code == 'runtime_unavailable'
        assert json.loads(path.read_text())['tools'] == []
    finally:
        service.close()


def wait_binding(path, previous):
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        binding = json.loads(path.read_text())
        if binding['generation'] > previous:
            return binding
        threading.Event().wait(0.005)
    raise AssertionError('Runtime did not publish a new generation')


@pytest.mark.parametrize('stop', [False, True])
def test_prompt_waits_for_ack_and_rechecks_shutdown(registration, stop):
    proxy, client, path = registration
    adapter = Adapter()
    adapter.tool_proxy = proxy
    service = admission_case(path.parent, adapter=adapter)[0]
    before = json.loads(path.read_text())['generation']
    dispatched_or_fenced = True
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            submitted = executor.submit(service.submit, 'native-1', input_for(service), tool_grant=grant())
            binding = wait_binding(path, before)
            assert not adapter.dispatched
            if stop:
                try:
                    service.begin_shutdown()
                except RuntimeError as error:
                    # Concurrent pre-prompt cleanup may supersede a publication.
                    # Its failure cannot be represented as proven not-dispatched.
                    assert 'generation changed' in str(error)
            acknowledgement(client, binding)
            if stop:
                with pytest.raises(RuntimeErrorResponse) as refused:
                    submitted.result(timeout=2)
                dispatched_or_fenced = refused.value.code != 'dispatch_uncertain'
                assert ('admission' in refused.value.payload()) is dispatched_or_fenced
                assert not adapter.dispatched
            else:
                assert submitted.result(timeout=2)[0] == 202
                assert len(adapter.dispatched) == 1
        adapter.released.set()
        assert service.drain(1) is dispatched_or_fenced
    finally:
        adapter.released.set()
        service.close()
