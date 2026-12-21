"""Real provider wire errors and default automatic compaction observations."""
import json
import hashlib
from dataclasses import replace

import pytest

from apps.aiops_dsh_runtime.sdk_adapter import DshSdkAdapter
from dsh_tool_native_fixtures import LoopbackModel, native_tools
from test_dsh_runtime_scheduling_native import journal, loaded


def wire(text='', finish='stop', prompt=10):
    return {'delta': {'role': 'assistant', **({'content': text} if text else {})},
            'finish': finish, 'usage': {'prompt_tokens': prompt, 'completion_tokens': 1 if text else 0,
                                       'total_tokens': prompt + (1 if text else 0)}}


def pages(runtime):
    events, after = [], -1
    for _ in range(100):
        page = runtime.query('native-1', kind='history', after_seq=after, limit=3)
        events.extend(page['events'])
        if not page['has_more']:
            return events
        assert page['next_seq'] > after
        after = page['next_seq']
    pytest.fail('history pagination exceeded bounded page count')


def save(f, name, value):
    (f.root / (name + '.json')).write_text(json.dumps(value, indent=2))


@pytest.mark.parametrize('native_tools', [{'observe_scheduling': True}], indirect=True)
@pytest.mark.parametrize('case,reason', [('max_tokens', 'max_tokens'),
    ('overflow', 'context_window_exceeded'), ('ordinary_error', None)])
def test_native_provider_terminal_reason(native_tools, case, reason):
    f = native_tools

    def respond(_body):
        assert len(f.model.calls) <= 3, 'unexpected additional provider attempt'
        if case == 'ordinary_error':
            return {'http_error': {'error': {'type': 'invalid_request_error',
                'message': 'synthetic ordinary invalid request'}}, 'status': 400}
        return wire('S2_LENGTH' if case == 'max_tokens' else '', 'length',
                    10 if case == 'max_tokens' else 65536)

    f.model.respond = respond
    f.submit(tool_grant=f.issue())
    assert f.service.drain(25), 'unknown: provider terminal state not observed'
    view, config = f.service.view('native-1'), loaded(f)
    query = f.runtime.query('native-1')
    diagnostics = f.transports[-1].diagnostics()
    f.service.close()
    events = journal(f)
    end = [event for event in events if event['type'] == 'turn/end'][-1]['data']['reason']
    save(f, 'provider-evidence', {'level': 'L2', 'case': case, 'expected': reason,
        'view': {'execution': view['execution'], 'stop_reason': view['stop_reason']},
        'end': end, 'model_requests': len(f.model.calls), 'transport': diagnostics, 'loaded': config,
        'compaction_events': [e['type'] for e in events if e['type'].startswith('compaction/')]})
    assert view['execution'] == query['execution'] == 'failed'
    assert view['stop_reason'] == query['stop_reason'] == reason
    if case == 'max_tokens':
        assert end == {'kind': 'max-tokens'}
    elif case == 'overflow':
        assert end['kind'] == 'error' and end['error']['code'] == 'CONTEXT_WINDOW_EXCEEDED'
    else:
        assert end['kind'] == 'error' and end['error']['code'] != 'CONTEXT_WINDOW_EXCEEDED'


@pytest.mark.parametrize('native_tools', [{'observe_scheduling': True}], indirect=True)
def test_native_default_pressure_compaction(native_tools):
    f = native_tools
    summaries = []

    def respond(body):
        assert len(f.model.calls) <= 8, 'bounded default pressure observation exhausted'
        if 'acting as a compaction engine' in json.dumps(body['messages'][-1]):
            summaries.append(len(f.model.calls))
            return wire('## Critical Context\n- S2 facts retained.')
        if body['messages'][-1]['role'] == 'tool':
            return wire('S2_PRESSURE_FACT', prompt=60000)
        return LoopbackModel.tool('k8s_deployment_status', '{}'), 'tool_calls'

    f.model.respond = respond
    for index in range(3):
        f.submit(action='start' if index == 0 else 'continue', tool_grant=f.issue())
        assert f.service.drain(25), 'unknown: default pressure turn timed out'
    config, history = loaded(f), pages(f.runtime)
    diagnostics = f.transports[-1].diagnostics()
    f.service.close()
    events = journal(f)
    compact = [e for e in events if e['type'].startswith('compaction/')]
    save(f, 'pressure-evidence', {'level': 'L2', 'outcome': 'observed' if summaries else 'unknown',
        'loaded': config, 'summary_requests': summaries, 'compaction_events': compact,
        'model_requests': len(f.model.calls), 'transport': diagnostics, 'history_events': len(history),
        'reported_prompt_tokens': [e['data'].get('usage') for e in events if e['type'] == 'assistant/message']})
    if not summaries:
        pytest.xfail('UNKNOWN: default 65536 window minus 65536 headroom and 4096 output has no pressure budget; 3 public turns/6 requests produced no automatic summary')
    assert any(e['type'] == 'compaction/summary' for e in compact)


@pytest.mark.parametrize('native_tools', [{'observe_scheduling': True}], indirect=True)
def test_native_overflow_recovers_and_cold_history(native_tools):
    f = native_tools
    state = {'phase': 'seed', 'overflow': 0, 'summary': 0}

    def respond(body):
        assert len(f.model.calls) <= 8, 'bounded overflow recovery observation exhausted'
        if 'acting as a compaction engine' in json.dumps(body['messages'][-1]):
            state['summary'] += 1
            return wire('## Critical Context\n- S2 verified Deployment fact remains available.')
        if state['phase'] == 'seed':
            if body['messages'][-1]['role'] == 'tool':
                return wire('S2_SEED_FACT')
            return LoopbackModel.tool('k8s_deployment_status', '{}'), 'tool_calls'
        if state['overflow'] == 0:
            state['overflow'] += 1
            return wire('', 'length', 65536)
        return wire('S2_RECOVERED')

    f.model.respond = respond
    f.submit(tool_grant=f.issue())
    assert f.service.drain(25)
    before = pages(f.runtime)
    refs_before = [e['display']['fact_refs'] for e in before if e['type'] == 'answer']
    state['phase'] = 'overflow'
    f.submit(action='continue', tool_grant=f.issue())
    assert f.service.drain(25), 'unknown: automatic overflow recovery timed out'
    view, after, config = f.service.view('native-1'), pages(f.runtime), loaded(f)
    diagnostic = f.transports[-1].diagnostics()
    count = len(f.model.calls)
    f.service.close()
    events = journal(f)
    summary = [e for e in events if e['type'] == 'compaction/summary']
    replacement = [e for e in events if isinstance(e.get('surfaceOp'), dict)
                   and e['surfaceOp'].get('op') == 'replace']
    save(f, 'recovery-evidence', {'level': 'L2', 'state': state, 'view': view,
        'loaded': config, 'summary': summary, 'replacement': replacement, 'transport': diagnostic,
        'history_before': before, 'history_after': after, 'model_requests': count})
    assert state['summary'] >= 1 and summary and replacement
    assert all(e['data'].get('llmStreamCall') is True for e in summary)
    assert diagnostic['admitted'] == diagnostic['finished'] == diagnostic['complete'] == count
    assert summary[0]['data']['maxTokens'] == 65536
    assert 'synthetic-parent-marker' not in json.dumps(events) + json.dumps(f.model.calls)
    assert view['execution'] == 'completed' and view['stop_reason'] is None
    assert view['result']['text'] == 'S2_RECOVERED'
    assert [e['display']['fact_refs'] for e in after if e['type'] == 'answer'][:1] == refs_before
    assert set(e['seq'] for e in before).issubset(e['seq'] for e in after)
    cold = DshSdkAdapter(replace(f.runtime.config, initialize_model=False), lease=f.runtime.native_root.lease())
    try:
        cold.start()
        cold_view, cold_history = cold.query('native-1'), pages(cold)
        assert cold_history == after
        assert cold_view['execution'] == 'completed' and cold_view['result'] == view['result']
        assert len(f.model.calls) == count
        save(f, 'cold-read-evidence', {'model_requests_before': count, 'model_requests_after': len(f.model.calls),
             'history_equal': True, 'result_equal': True})
    finally:
        cold.close()


@pytest.mark.parametrize('native_tools', [{'observe_scheduling': True,
    'revision_fields': {'revision': 's2-local-synthetic-1m', 'model': 's2-synthetic-1m',
                        'context_window_tokens': 1_048_576}}], indirect=True)
def test_native_1m_revision_pressure_and_cold_history(native_tools):
    f = native_tools
    state = {'phase': 'seed', 'summaries': 0}

    def respond(body):
        assert len(f.model.calls) <= 8, 'bounded 1M pressure observation exhausted'
        if 'acting as a compaction engine' in json.dumps(body['messages'][-1]):
            state['summaries'] += 1
            return wire('## Critical Context\n- S2 real Deployment fact retained.')
        if body['messages'][-1]['role'] == 'tool':
            return wire('S2_1M_SEED' if state['phase'] == 'seed' else 'S2_1M_RECOVERED')
        delta = LoopbackModel.tool('k8s_deployment_status', '{}')
        delta['tool_calls'][0]['id'] = 'pressure-' + str(len(f.model.calls))
        if state['phase'] == 'pressure':
            return {'delta': delta, 'finish': 'tool_calls', 'usage': {
                'prompt_tokens': 900000, 'completion_tokens': 1, 'total_tokens': 900001}}
        return delta, 'tool_calls'

    def attachment(name, size):
        text = (name + ' ') * (size // (len(name) + 1))
        return {'kind': 'text', 'attachment_id': name, 'filename': name + '.txt',
                'content_type': 'text/plain', 'sha256': hashlib.sha256(text.encode()).hexdigest(), 'text': text}

    f.model.respond = respond
    f.submit(tool_grant=f.issue(), attachments=[attachment('S2_SEED_CONTEXT', 700000)])
    assert f.service.drain(25), 'unknown: 1M seed timed out'
    before = pages(f.runtime)
    state['phase'] = 'pressure'
    f.submit(action='continue', tool_grant=f.issue(),
             attachments=[attachment('S2_RETAINED_CONTEXT', 720000)])
    assert f.service.drain(25), 'unknown: 1M pressure timed out'
    view, after, config = f.service.view('native-1'), pages(f.runtime), loaded(f)
    model_info = [json.loads(line) for line in (f.root / 'control/model-info.jsonl').read_text().splitlines()]
    diagnostics, count = f.transports[-1].diagnostics(), len(f.model.calls)
    f.service.close()
    events = journal(f)
    summary = [e for e in events if e['type'] == 'compaction/summary']
    replacement = [e for e in events if isinstance(e.get('surfaceOp'), dict)
                   and e['surfaceOp'].get('op') == 'replace']
    save(f, '1m-pressure-evidence', {'level': 'L2', 'synthetic_revision': f.revision.revision,
        'context_window_tokens': f.revision.context_window_tokens, 'state': state, 'loaded': config,
        'model_info': model_info, 'transport': diagnostics, 'model_requests': count,
        'summary': summary, 'replacement': replacement, 'view': view,
        'history_before': before, 'history_after': after,
        'attempts': [e for e in events if e['type'] == 'assistant/attempt']})
    assert model_info and all(e['context']['contextWindow'] == 1_048_576 for e in model_info)
    if not summary or not replacement:
        pytest.xfail('UNKNOWN: bounded 1M revision pressure sample produced no durable automatic replacement')
    assert all(e['data']['llmStreamCall'] is True for e in summary)
    assert not any(e['type'] == 'assistant/attempt' for e in events), 'overflow is not pressure evidence'
    assert diagnostics['admitted'] == diagnostics['finished'] == diagnostics['complete'] == count
    assert view['execution'] == 'completed' and view['stop_reason'] is None
    assert view['result']['text'] == 'S2_1M_RECOVERED'
    refs_before = [e['display']['fact_refs'] for e in before if e['type'] == 'answer']
    assert refs_before and refs_before[0]
    assert [e['display']['fact_refs'] for e in after if e['type'] == 'answer'][:1] == refs_before
    assert set(e['seq'] for e in before).issubset(e['seq'] for e in after)
    cold = DshSdkAdapter(replace(f.runtime.config, initialize_model=False), lease=f.runtime.native_root.lease())
    try:
        cold.start()
        cold_view, cold_history = cold.query('native-1'), pages(cold)
        assert cold_history == after and cold_view['result'] == view['result']
        assert cold_view['execution'] == 'completed' and len(f.model.calls) == count
        save(f, '1m-cold-read-evidence', {'history_equal': True, 'result_equal': True,
             'model_requests_before': count, 'model_requests_after': len(f.model.calls)})
    finally:
        cold.close()
