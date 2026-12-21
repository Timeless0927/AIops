"""Complete grant catalogs on an isolated real rc2 child, without model calls."""
import copy
import json
from pathlib import Path
import secrets
import stat
import threading
import time
from types import SimpleNamespace

import pytest

from apps.aiops_dsh_runtime.native_lifetime import NativeRoot
from apps.aiops_dsh_runtime.gateway_tool_callback import ToolCallbackError
from apps.aiops_dsh_runtime.sdk_adapter import DshRuntimeConfig, DshSdkAdapter
from apps.aiops_dsh_runtime.tool_gate import ToolCallGate, Admission, Rejection
from apps.aiops_dsh_runtime.tool_proxy import ToolProxy
from test_dsh_runtime_tool_proxy import grant, notification
from test_dsh_tool_registration import acknowledgement, registration


def manifest_grant(*, name='sensor_status', version=7, skill='sensor-guide-v7', **changes):
    return grant(tools=[{'name': name, 'version': version, 'description': 'Read sensor state',
                        'input_schema': {'type': 'object', 'additionalProperties': False,
                                         'properties': {'detail': {'type': 'boolean'}}}}],
                 skills=[{'name': skill, 'description': 'Sensor guidance',
                          'when_to_use': 'Inspect sensor state', 'content': '# Guide\nUse the authorized sensor tool.'}],
                 **changes)


def test_manifest_complete_private_atomic_and_gate_uses_validated_copy(registration):
    proxy, client, path = registration
    value = manifest_grant()
    generation = proxy.bind('native-1', value, input_operation_id='input-1')
    expected = copy.deepcopy(value)
    value['tools'][0]['description'] = 'caller mutation'
    value['skills'][0]['content'] = 'caller mutation'
    binding = json.loads(path.read_text())
    assert binding == {'generation': generation, 'native_id': 'native-1',
                       'tools': expected['tools'], 'skills': expected['skills']}
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert expected['capability'] not in path.read_text() and not path.with_suffix('.tmp').exists()
    acknowledgement(client, binding)
    proxy.confirm(generation)
    cleared = proxy.clear()
    assert cleared == generation + 1
    assert json.loads(path.read_text()) == {'generation': cleared, 'native_id': None, 'tools': [], 'skills': []}


def test_manifest_gate_dynamic_version_and_rebind_clear_isolation():
    identifiers = iter(range(20))
    gate = ToolCallGate(request_id_factory=lambda: f'{next(identifiers):032x}')
    gate.bind('native-1', manifest_grant(), input_operation_id='input-1')
    call = lambda **changes: notification(name='sensor_status', version=7, **changes)
    admitted = gate.admit(call(), now=0)
    assert isinstance(admitted, Admission) and admitted.call['tool_version'] == 7
    gate.settle(admitted.request_id)
    assert gate.admit(notification(name='sensor_status', version=1), now=0) == Rejection('tool_not_allowed')
    gate.bind('native-2', manifest_grant(name='sensor_summary', version=9), input_operation_id='input-2')
    assert gate.admit(call(), now=0) == Rejection('capability_denied')
    assert gate.admit(call(sessionId='native-2'), now=0) == Rejection('tool_not_allowed')
    gate.clear()
    assert gate.manifest() == {'tools': [], 'skills': []}


class SyntheticCallback:
    def __init__(self):
        self.calls = []
        self.zero_remaining = False
        self.exhausted = False

    def call(self, admission, *, runtime_epoch):
        self.calls.append(copy.deepcopy(admission.call))
        if self.exhausted:
            raise ToolCallbackError('budget_exhausted')
        fact = {'fact_id': 'sensor-fact', 'tool_revision':
                f"{admission.call['tool']}@{admission.call['tool_version']}"}
        return {'status': 'fetched', 'fact': fact,
                'budget': {'calls_remaining': 0 if self.zero_remaining else 7, 'result_bytes_remaining': 1000}}


@pytest.fixture
def native_manifest(tmp_path):
    pytest.importorskip('deepseek_harness')
    # The reviewed source is the fixed official tag, never a latest/main checkout.
    source = Path('/tmp/dsh-official-rc2/package.json')
    assert json.loads(source.read_text())['version'] == '0.2.1-rc.2'
    root = tmp_path / 'control'
    root.mkdir()
    callback = SyntheticCallback()
    proxy = ToolProxy(ToolCallGate(request_id_factory=lambda: secrets.token_hex(16)), callback,
                      response_dir=tmp_path / 'responses', runtime_epoch=lambda: 'g27-epoch', clock=lambda: 0)
    probe = tmp_path / 'probe.patch.yml'
    probe.write_text('- insert:\n    - id: g27-manifest-probe\n      name: ' +
        json.dumps(str(Path('tests/fixtures/dsh_manifest_probe.js').resolve())) +
        '\n      config:\n        directory: ' + json.dumps(str(root)) + '\n')
    native_root = NativeRoot.acquire(tmp_path / 'home')
    runtime = DshSdkAdapter(DshRuntimeConfig(dsh_home=tmp_path / 'home', workspace=tmp_path / 'work',
        runtime_dir=tmp_path / 'runtime', initialize_model=False,
        extra_patches=(Path('apps/aiops_dsh_runtime/readonly.patch.yml').resolve(), proxy.patch(), probe)), lease=native_root.lease())

    def command(action, agent_id='bound', **changes):
        identifier = secrets.token_hex(16)
        target = root / f'command-{identifier}.json'
        temporary = target.with_suffix('.tmp')
        temporary.write_text(json.dumps({'action': action, 'agent_id': agent_id, **changes}))
        temporary.replace(target)
        response = root / f'result-{identifier}.json'
        deadline = time.monotonic() + 8
        while not response.exists() and time.monotonic() < deadline:
            threading.Event().wait(0.01)
        assert response.exists(), runtime.client._runtime_diagnostics()
        result = json.loads(response.read_text())
        response.unlink()
        if action in {'create', 'inspect'}:
            assert 'tools' in result, result
        return result

    try:
        runtime.start()
        proxy.attach(runtime.client)
        yield SimpleNamespace(proxy=proxy, callback=callback, command=command, root=tmp_path)
    finally:
        proxy.detach()
        runtime.close()
        assert native_root.close()


def names(view):
    return [tool['name'] for tool in view['tools']]


def test_native_manifest_skill_exact_agent_scope_swap_and_clear(native_manifest):
    f = native_manifest
    first = manifest_grant()
    generation = f.proxy.bind('bound', first, input_operation_id='input-1')
    f.proxy.confirm(generation)  # armed, then serial agent/created registration
    view = f.command('create')
    assert 'sensor_status' in names(view) and 'sensor_status' not in [t['name'] for t in view['globalTools']]
    definition = next(tool for tool in view['tools'] if tool['name'] == 'sensor_status')
    assert definition['parameters'] == first['tools'][0]['input_schema']
    assert definition['description'] == first['tools'][0]['description']
    assert [s['name'] for s in view['skills']] == ['sensor-guide-v7'] and view['globalSkills'] == []
    assert view['bodies'][0]['content'] == first['skills'][0]['content']
    assert view['bodies'][0]['whenToUse'] == first['skills'][0]['when_to_use']
    f.proxy.confirm(generation)
    unrelated = f.command('create', 'unrelated')
    child = f.command('create', 'child', parent_id='bound')
    assert unrelated['skills'] == child['skills'] == []
    assert 'sensor_status' not in names(unrelated) and 'sensor_status' in names(child)
    assert f.command('load', 'child', name='sensor-guide-v7')['skill'] is None
    denied = f.command('execute', 'child', name='sensor_status')
    assert denied['isError'] and denied['error']['message'] == 'capability_denied'
    assert f.command('forged', name='sensor_status') == {'error': 'capability_denied'}
    assert f.callback.calls == []
    loaded = f.command('execute', name='skill', args={'name': 'sensor-guide-v7'})
    assert not loaded['isError'] and loaded['value']['content'] == first['skills'][0]['content']
    result = f.command('execute', name='sensor_status', args={'detail': True}, parent=True)
    assert not result['isError'] and f.callback.calls[-1]['tool_version'] == 7
    assert f.callback.calls[-1]['native_id'] == 'bound'
    second = manifest_grant(name='sensor_summary', version=9, skill='summary-guide-v9')
    generation2 = f.proxy.bind('bound', second, input_operation_id='input-2')
    f.proxy.confirm(generation2)
    view = f.command('inspect')
    assert 'sensor_status' not in names(view) and 'sensor_summary' in names(view)
    assert [s['name'] for s in view['skills']] == ['summary-guide-v9']
    assert f.command('load', name='sensor-guide-v7')['skill'] is None
    assert f.command('execute', name='sensor_status')['isError']
    assert len(f.callback.calls) == 1
    f.callback.zero_remaining = True
    for _ in range(2):
        result = f.command('execute', name='sensor_summary')
        assert not result['isError'] and result['value']['aiops_tool_result_v1'] is True
        assert result['value']['fact']['tool_revision'] == 'sensor_summary@9'
    assert len(f.callback.calls) == 3  # Successful remaining=0 never suppresses the next callback.
    f.callback.exhausted = True  # Explicit Gateway Adapter denial, after recording the call.
    incomplete = {'error': 'budget_exhausted', 'investigation': 'incomplete', 'instruction':
        'Evidence budget for this submission is exhausted. Ask the user to explicitly continue the investigation.'
        ' Do not call more tools. Report only what the returned facts verify, list what remains unverified, '
        'and state that the investigation is incomplete.'}
    for _ in range(2):
        denied = f.command('execute', name='sensor_summary')
        assert denied['isError'] is False and denied['value'] == incomplete
        assert len(f.callback.calls) == 4  # First denial forwarded; subsequent denial cached.
    assert [call['tool_version'] for call in f.callback.calls] == [7, 9, 9, 9]
    assert [call['input_operation_id'] for call in f.callback.calls] == ['input-1', 'input-2', 'input-2', 'input-2']
    f.callback.exhausted = False
    fresh = f.proxy.bind('bound', manifest_grant(name='sensor_summary', version=42, skill='summary-guide-v42'), input_operation_id='input-3')
    f.proxy.confirm(fresh)
    assert not f.command('execute', name='sensor_summary')['isError']
    assert len(f.callback.calls) == 5 and f.callback.calls[-1]['tool_version'] == 42
    assert f.callback.calls[-1]['input_operation_id'] == 'input-3'
    cleared = f.proxy.clear()
    f.proxy.confirm(cleared)
    for agent in ('bound', 'child', 'unrelated'):
        view = f.command('inspect', agent)
        assert 'sensor_summary' not in names(view) and view['skills'] == []
    assert f.command('execute', name='sensor_summary')['isError'] and len(f.callback.calls) == 5
    # No session/prompt and no model initialization were requested.
    assert not list((f.root / 'home/sessions').rglob('*.jsonl'))


def test_native_manifest_full_catalog_large_skills_and_cross_agent_rebind(native_manifest):
    f = native_manifest
    value = manifest_grant()
    value['tools'] = [{**value['tools'][0], 'name': f'sensor_read_{index}', 'version': index + 2}
                      for index in range(16)]
    value['skills'] = [{'name': f'sensor-guide-{index}', 'description': 'Read sensor',
                        'content': '汉' * 5461 + 'x'} for index in range(8)]
    generation = f.proxy.bind('bound', value, input_operation_id='input-1')
    f.proxy.confirm(generation)
    binding = f.root / 'tool-binding.json'
    assert binding.stat().st_size > 65536
    view = f.command('create')
    assert set(tool['name'] for tool in value['tools']) <= set(names(view))
    assert [s['name'] for s in view['skills']] == [s['name'] for s in value['skills']]
    assert [body['content'] for body in view['bodies']] == [s['content'] for s in value['skills']]
    assert all('whenToUse' not in body for body in view['bodies'])
    assert not f.command('execute', name='sensor_read_0')['isError']
    assert not f.command('execute', name='sensor_read_15')['isError']
    assert [call['tool_version'] for call in f.callback.calls] == [2, 17]
    f.command('create', 'other')
    next_grant = manifest_grant(name='sensor_read_0', version=42, skill='new-guide-v42')
    current = f.proxy.bind('other', next_grant, input_operation_id='input-2')
    f.proxy.confirm(current)
    original = f.command('inspect')
    assert not set(tool['name'] for tool in value['tools']) & set(names(original))
    assert original['skills'] == []
    other = f.command('inspect', 'other')
    assert [s['name'] for s in other['skills']] == ['new-guide-v42']
    assert not f.command('execute', 'other', name='sensor_read_0')['isError']
    assert f.callback.calls[-1]['tool_version'] == 42
    assert f.callback.calls[-1]['native_id'] == 'other'
    assert f.command('load', 'other', name='sensor-guide-0')['skill'] is None
    f.proxy.confirm(f.proxy.clear())
    assert f.command('inspect', 'other')['skills'] == []


def test_native_manifest_registration_failure_rolls_back_without_model(native_manifest):
    f = native_manifest
    generation = f.proxy.bind('failed-agent', manifest_grant(), input_operation_id='input-1')
    f.proxy.confirm(generation)
    view = f.command('create', 'failed-agent', conflict='sensor_status')
    assert 'error' in view and not view['live']
    assert 'sensor_status' not in names(view) and view['skills'] == view['globalSkills'] == []
    with pytest.raises(RuntimeError, match='registration'):
        f.proxy.confirm(generation)
    assert f.callback.calls == []
    f.proxy.confirm(f.proxy.clear())
    assert not list((f.root / 'home/sessions').rglob('*.jsonl'))


def test_native_manifest_same_name_revisions_fail_closed(native_manifest):
    f = native_manifest
    f.command('create')
    value = manifest_grant()
    value['tools'].append({**value['tools'][0], 'version': 8})
    generation = f.proxy.bind('bound', value, input_operation_id='input-1')
    with pytest.raises(RuntimeError, match='registration'):
        f.proxy.confirm(generation)
    view = f.command('inspect')
    assert 'sensor_status' not in names(view) and view['skills'] == []
    assert f.callback.calls == []
    f.proxy.confirm(f.proxy.clear())
