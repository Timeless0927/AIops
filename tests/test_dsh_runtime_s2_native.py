"""Real rc2 model steps consuming durable Gateway budget refusals."""
import json

import pytest

from apps.aiops_k8s_gateway.tool_access import ToolLimits
from dsh_tool_native_fixtures import LoopbackModel, native_tools
from test_gateway_tool_budget import budget, issue
from tool_access_fixtures import query_count, rows


INSTRUCTIONS = {
    'budget_exhausted': 'Evidence budget for this submission is exhausted. Ask the user to explicitly continue the investigation.',
    'grant_expired': 'The tool grant for this submission has expired. Ask the user to explicitly continue to obtain a new grant.',
    'session_budget_exhausted': 'The tool budget for this Chat session is closed. Ask the user to start a new Chat to continue the investigation.',
}
SUFFIX = (' Do not call more tools. Report only what the returned facts verify, '
          'list what remains unverified, and state that the investigation is incomplete.')


def tool_result(body):
    content = body['messages'][-1]['content']
    if isinstance(content, list):
        content = ''.join(item.get('text', '') for item in content)
    return json.loads(content)


@pytest.mark.parametrize('native_tools', [ToolLimits(max_calls=1)], indirect=True)
@pytest.mark.parametrize('code', ['budget_exhausted', 'grant_expired', 'session_budget_exhausted'])
def test_native_budget_refusal_completes_turn(native_tools, code, record_property):
    f = native_tools
    grant = f.issue()
    if code == 'session_budget_exhausted':
        grant = issue(f.gateway, 1)
    elif code == 'grant_expired':
        f.gateway.state.now[0] += 900
    expected = {'error': code, 'investigation': 'incomplete',
                'instruction': INSTRUCTIONS[code] + SUFFIX}
    observed, ledger_counts = [], []

    def respond(body):
        if body['messages'][-1]['role'] == 'tool':
            result = tool_result(body)
            observed.append(result)
            ledger_counts.append(len(rows(f.gateway, 'tool_calls')))
            if result.get('error') == code:
                assert result == expected
                # Exercise the real registered tool again after its first refusal.
                # The next model request must see the same package, without a callback.
                if sum(item.get('error') == code for item in observed) == 2:
                    return {'role': 'assistant', 'content': 'S2_SCRIPTED_INCOMPLETE'}, 'stop'
        delta = LoopbackModel.tool('k8s_deployment_status', '{}')
        delta['tool_calls'][0]['id'] = 's2-call-' + str(len(f.model.calls))
        return delta, 'tool_calls'

    f.model.respond = respond
    f.submit(tool_grant=grant)
    assert f.service.drain(25), 'unknown: native turn did not reach a terminal state'
    view = f.service.view('native-1')
    assert view['execution'] == 'completed' and view['stop_reason'] is None
    assert view['result']['text'] == 'S2_SCRIPTED_INCOMPLETE'
    assert [item for item in observed if item.get('error')] == [expected, expected]
    calls = rows(f.gateway, 'tool_calls')
    refusals = [call for call in calls if call['error_code'] == code]
    assert len(refusals) == 1 and refusals[0]['state'] == 'failed'
    assert ledger_counts[-2] == ledger_counts[-1] == len(calls)
    assert budget(f.gateway)['state'] == code
    assert rows(f.gateway, 'admin_audit')[-1]['result'] == code
    assert query_count(f.gateway) == (0 if code == 'grant_expired' else 1)
    assert len(calls) == (2 if code == 'budget_exhausted' else 1)
    captures = list((f.root / 'replay').glob('capture-*.json'))
    assert len(captures) == len(calls)
    if code == 'session_budget_exhausted':
        assert issue(f.gateway, 100000) is None
    else:
        assert issue(f.gateway) is not None
    # session/wait establishes the terminal event, while the native disk writer
    # may still be flushing. Close the owned child before inspecting durable files.
    f.service.close()
    journal = [json.loads(line) for path in (f.root / 'home/sessions').rglob('*.jsonl')
               for line in path.read_text().splitlines() if line.strip()]
    native_calls = [event for event in journal if event['type'] == 'tool/call']
    native_results = [event for event in journal if event['type'] == 'tool/result']
    assert len(native_calls) == len(native_results) == len(observed)
    durable_packages = [json.loads(event['data']['message']['content'][0]['text'])
                        for event in native_results]
    assert [item for item in durable_packages if item.get('error')] == [expected, expected]
    by_seq = {event['seq']: event for event in journal if 'seq' in event}
    assert all(by_seq[event['sourceEventSeqs'][0]]['type'] == 'tool/call' for event in native_results)
    assert [event for event in journal if event['type'] == 'turn/end'][-1]['data']['reason']['kind'] == 'completed'
    assert grant['capability'] not in json.dumps(journal) + json.dumps(f.model.calls)
    evidence = {'level': 'L2', 'model': 'scripted local OpenAI SSE',
                'connector': 'isolated owner fixture', 'code': code,
                'model_requests': len(f.model.calls), 'wire_requests': len(captures),
                'durable_calls': len(calls), 'native_calls': len(native_calls),
                'refusal_state': refusals[0]['state'], 'execution': view['execution'],
                'fixed_packages': 2, 'cached_call_has_no_new_wire_or_ledger': True}
    (f.root / 's2-evidence.json').write_text(json.dumps(evidence, indent=2))
    record_property('s2_native_budget', json.dumps(evidence))
