"""Real rc2 agent creation, scope inheritance and registration failure barriers."""
import json
import threading
import time
from copy import deepcopy

import pytest
from dsh_tool_native_fixtures import native_tools
from tool_access_fixtures import query_count, rows

from apps.aiops_dsh_runtime.service import RuntimeErrorResponse
from apps.aiops_k8s_gateway.tool_access import ToolLimits

TOOL = 'k8s_deployment_status'


def wait_hidden(fixture, native_id='native-1'):
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        snapshot = fixture.control('inspect', native_id)
        if TOOL not in snapshot['visible']:
            return snapshot
        threading.Event().wait(0.01)
    raise AssertionError('unbind did not dispose the scoped tool')


def test_native_unrelated_agent_is_blind_and_inherited_child_is_denied(native_tools):
    f = native_tools
    f.model.hold = True
    f.submit(tool_grant=f.issue())
    assert f.model.entered.wait(5)
    try:
        root = f.control('inspect')
        assert root['live'] and TOOL in root['visible'] and TOOL not in root['global']
        unrelated = f.control('create', 'unrelated')
        assert unrelated['live'] and TOOL not in unrelated['visible']
        child = f.control('create', 'child', parent_id='native-1')
        assert child['live'] and TOOL in child['visible']
        rejected = f.control('execute', 'child')
        assert rejected['isError'] and rejected['error']['message'] == 'capability_denied'
        assert query_count(f.gateway) == 0
        assert list((f.root / 'replay').glob('capture-*.json')) == []
        parent = f.control('execute-with-parent')
        assert not parent['isError']
        call = rows(f.gateway, 'tool_calls')[-1]
        assert call['tool_call_id'] == 'scope-parent-call'
        assert query_count(f.gateway) == 1
    finally:
        f.model.release.set()
    assert f.service.drain(20)
    assert TOOL not in wait_hidden(f)['visible']
    assert TOOL not in wait_hidden(f, 'child')['visible']
    assert query_count(f.gateway) == 2


def test_native_serial_registration_failure_rolls_back_agent(native_tools):
    f = native_tools
    synthetic = deepcopy(f.issue('native-failed'))
    synthetic['tools'][0]['name'] = 'run_code'
    with pytest.raises(RuntimeErrorResponse) as uncertain:
        f.submit('native-failed', tool_grant=synthetic)
    assert uncertain.value.code == 'dispatch_uncertain'
    assert 'run_code' in str(uncertain.value.__cause__)
    result = f.control('inspect', 'native-failed')
    assert not result['live']
    assert TOOL not in result['visible'] and TOOL not in result['global']
    acks = [json.loads(line) for line in (f.binding_path.parent / 'control/registrations.jsonl').read_text().splitlines()]
    failed = [ack for ack in acks if ack['native_id'] == 'native-failed']
    assert [ack['status'] for ack in failed] == ['armed', 'failed']
    generation = failed[0]['generation']
    assert failed[1]['generation'] == generation
    assert json.loads(f.binding_path.read_text())['generation'] > generation
    with pytest.raises(RuntimeError, match='registration'):
        f.proxy.confirm(generation)
    assert f.model.calls == [] and query_count(f.gateway) == 0
    assert f.service.drain(0.1) is False  # Preserve conservative N3 ownership after an attempted RPC.
    f.proxy.clear()


@pytest.mark.parametrize('mode', ['drop', 'mismatch'])
def test_native_existing_agent_generation_failure_sends_no_prompt(native_tools, mode):
    f = native_tools
    f.submit(tool_grant=f.issue())
    assert f.service.drain(20)
    before = f.runtime.query('native-1')
    calls = len(f.model.calls)
    f.settings(ack=mode)
    with pytest.raises(RuntimeErrorResponse) as rejected:
        f.submit(action='continue', tool_grant=f.issue())
    assert rejected.value.code == 'runtime_unavailable'
    assert f.service.drain(0.1)
    after = f.runtime.query('native-1')
    assert after['last_seq'] == before['last_seq'] and len(f.model.calls) == calls
    assert TOOL not in wait_hidden(f)['visible']
    f.settings()
    f.submit(action='continue', tool_grant=f.issue())
    assert f.service.drain(20) and query_count(f.gateway) == 2
    acks = [json.loads(line) for line in (f.root / 'control/registrations.jsonl').read_text().splitlines()]
    completed = [ack['generation'] for ack in acks if ack['native_id'] == 'native-1' and ack['status'] == 'registered']
    assert len(completed) == 3 and completed == sorted(set(completed))


@pytest.mark.parametrize('native_tools', [ToolLimits(max_calls=1)], indirect=True)
def test_native_gateway_first_refusal_is_durable_then_cached(native_tools):
    f = native_tools
    f.model.hold = True
    f.submit(tool_grant=f.issue())
    assert f.model.entered.wait(5)
    try:
        assert not f.control('execute')['isError']
        captures = list((f.root / 'replay').glob('capture-*.json'))
        assert len(captures) == 1 and query_count(f.gateway) == 1
        assert rows(f.gateway, 'tool_calls')[-1]['state'] == 'fetched'
        rejected = f.control('execute')
        assert not rejected['isError']
        package = json.loads(rejected['content'][0]['text'])
        assert package['error'] == 'budget_exhausted' and package['investigation'] == 'incomplete'
        after = list((f.root / 'replay').glob('capture-*.json'))
        assert len(after) == 2
        calls = rows(f.gateway, 'tool_calls')
        assert len(calls) == 2 and calls[-1]['error_code'] == 'budget_exhausted'
        assert f.control('execute') == rejected
        assert list((f.root / 'replay').glob('capture-*.json')) == after
        assert rows(f.gateway, 'tool_calls') == calls
        assert query_count(f.gateway) == 1
    finally:
        f.model.release.set()
    assert f.service.drain(20)
