"""Bounded real rc2 step admission and concurrent Connector reads."""
import json
import threading

import pytest

from apps.aiops_k8s_gateway.tool_access import ToolLimits
from dsh_tool_native_fixtures import LoopbackModel, native_tools
from tool_access_fixtures import query_count, reads_with_wait, rows


def journal(f):
    return [json.loads(line) for path in (f.root / 'home/sessions').rglob('*.jsonl')
            for line in path.read_text().splitlines() if line.strip()]


def observations(f):
    return [json.loads(line) for line in (f.root / 'control/scheduling.jsonl').read_text().splitlines()]


def loaded(f):
    value = json.loads((f.root / 'control/loaded.json').read_text())
    assert value['maxParallelToolCalls'] == 2
    assert value['compaction']['config']['auto'] is True
    assert any(entry['id'] == 'compaction-basic' for entry in value['entries'])
    return value


@pytest.mark.parametrize('native_tools', [
    {'limits': ToolLimits(max_calls=1), 'observe_scheduling': True},
], indirect=True)
def test_native_step_ceiling(native_tools, record_property):
    f = native_tools

    def respond(_body):
        # Keep requesting even after a fixed incomplete package, bounded here
        # independently of the production guard so a broken guard cannot run forever.
        assert len(f.model.calls) <= 42, 'production step guard failed to stop the script'
        delta = LoopbackModel.tool('k8s_deployment_status', '{}')
        delta['tool_calls'][0]['id'] = 'step-' + str(len(f.model.calls))
        return delta, 'tool_calls'

    f.model.respond = respond
    f.submit(tool_grant=f.issue())
    assert f.service.drain(30), 'unknown: native ceiling did not reach terminal state'
    view = f.service.view('native-1')
    assert view['execution'] == 'failed' and view['stop_reason'] == 'blocked'
    config = loaded(f)
    assert len(f.model.calls) == 40
    assert len(rows(f.gateway, 'tool_calls')) == 2 and query_count(f.gateway) == 1
    assert rows(f.gateway, 'tool_calls')[-1]['error_code'] == 'budget_exhausted'
    f.service.close()
    events, seen = journal(f), observations(f)
    starts = [event['data']['step'] for event in events if event['type'] == 'step/start']
    assert starts == list(range(1, 41))
    assert [event['data']['step'] for event in events if event['type'] == 'step/end'] == starts
    assert [event for event in events if event['type'] == 'turn/end'][-1]['data']['reason'] == {'kind': 'blocked'}
    proposed = [item['step'] for item in seen if item.get('label') == 'outer' and item.get('phase') == 'enter']
    assert proposed == list(range(1, 42))
    assert any(item.get('step') == 41 and item.get('decision') == 'reject' for item in seen)
    assert len([event for event in events if event['type'] == 'tool/call']) == 40
    assert len([event for event in events if event['type'] == 'tool/result']) == 40
    evidence = {'level': 'L2', 'execution': view['execution'], 'stop_reason': view['stop_reason'],
                'entered_steps': starts, 'proposals': proposed, 'loaded': config,
                'pre_step_41': [item for item in seen if item.get('step') == 41],
                'compaction_events': [event['type'] for event in events if event['type'].startswith('compaction/')],
                'ordering_scope': 'public outer/tail middleware and durable session events only'}
    (f.root / 's2-scheduling-evidence.json').write_text(json.dumps(evidence, indent=2))
    record_property('s2_native_ceiling', json.dumps(evidence))


@pytest.mark.parametrize('native_tools', [{'observe_scheduling': True}], indirect=True)
def test_native_parallel_limit(native_tools, record_property):
    f = native_tools
    lock, release, two_entered = threading.Lock(), threading.Event(), threading.Event()
    active, peak, timeline = set(), [0], []
    claims = {}

    def finish(command_id):
        with lock:
            active.add(command_id)
            timeline.append({'kind': 'enter', 'command': command_id, 'active': len(active)})
            peak[0] = max(peak[0], len(active))
            if len(active) == 2:
                two_entered.set()
        try:
            assert release.wait(8), 'inconclusive: two actual Connector reads did not overlap'
            # Serialize only synthetic Connector acknowledgement, after measuring
            # real overlapping ResourceReads wait calls; no fake scheduling queue.
            with lock:
                while command_id not in claims:
                    command = f.gateway.state.commands.poll('connector-test', 'cluster-test', 0)
                    assert command is not None
                    claims[command['id']] = command
                command = claims.pop(command_id)
                from dsh_gateway_fixtures import deployment
                owner = f.gateway.state.commands
                owner.start(command_id, 'connector-test', 'cluster-test', command['lease_id'])
                owner.submit_result(command_id, 'connector-test', 'cluster-test', command['lease_id'],
                    {'status': 'succeeded', 'stdout': json.dumps(deployment()), 'stderr': '',
                     'exit_code': 0, 'truncated': False, 'error_code': None, 'error_message': None},
                    request_id='s2-parallel-result')
                return owner.get(command_id)
        finally:
            with lock:
                active.remove(command_id)
                timeline.append({'kind': 'exit', 'command': command_id, 'active': len(active)})

    f.gateway.core = f.gateway.build(reads_with_wait(f.gateway, finish), runtime_health=f.service.health)
    f.callback_server.tool_access = f.gateway.core

    def respond(body):
        assert len(f.model.calls) <= 2, 'unexpected retry or additional model step'
        if body['messages'][-1]['role'] == 'tool':
            return {'role': 'assistant', 'content': 'S2_PARALLEL_COMPLETE'}, 'stop'
        calls = []
        for index in range(3):
            call = LoopbackModel.tool('k8s_deployment_status', '{}')['tool_calls'][0]
            calls.append({**call, 'index': index, 'id': 'parallel-' + str(index)})
        return {'role': 'assistant', 'tool_calls': calls}, 'tool_calls'

    f.model.respond = respond
    try:
        f.submit(tool_grant=f.issue())
        assert two_entered.wait(8), 'inconclusive: actual Connector peak never reached two'
        with lock:
            assert len(active) == peak[0] == 2
            assert len([item for item in timeline if item['kind'] == 'enter']) == 2
            assert len([item for item in observations(f) if item['kind'] == 'tool-start']) == 2
            assert len(list((f.root / 'replay').glob('capture-*.json'))) == 2
            timeline.append({'kind': 'release', 'active': len(active)})
        release.set()
        assert f.service.drain(25), 'unknown: concurrent native turn did not terminate'
    finally:
        release.set()
    view = f.service.view('native-1')
    assert view['execution'] == 'completed' and view['result']['text'] == 'S2_PARALLEL_COMPLETE'
    config = loaded(f)
    assert peak[0] == 2 and not active
    assert len(f.model.calls) == 2 and query_count(f.gateway) == 3
    calls = rows(f.gateway, 'tool_calls')
    assert len(calls) == 3 and all(call['state'] == 'fetched' and call['error_code'] is None for call in calls)
    assert len(list((f.root / 'replay').glob('capture-*.json'))) == 3
    third = [index for index, item in enumerate(timeline) if item['kind'] == 'enter'][2]
    assert third > next(index for index, item in enumerate(timeline) if item['kind'] == 'release')
    f.service.close()
    events, seen = journal(f), observations(f)
    native_calls = [event for event in events if event['type'] == 'tool/call']
    results = [event for event in events if event['type'] == 'tool/result']
    assert [event['data']['callId'] for event in native_calls] == ['parallel-0', 'parallel-1', 'parallel-2']
    assert len(results) == 3 and all(not event['data']['message']['isError'] for event in results)
    by_seq = {event['seq']: event for event in events if 'seq' in event}
    assert all(by_seq[event['sourceEventSeqs'][0]]['type'] == 'tool/call' for event in results)
    assert len([item for item in seen if item['kind'] == 'tool-start']) == 3
    third_start = [index for index, item in enumerate(seen) if item['kind'] == 'tool-start'][2]
    assert any(item.get('type') == 'tool/result' for item in seen[:third_start])
    evidence = {'level': 'L2', 'loaded': config, 'peak': peak[0], 'connector_timeline': timeline,
                'native_call_ids': [event['data']['callId'] for event in native_calls],
                'wire_requests': 3, 'durable_results': 3, 'tool_busy': 0, 'model_requests': 2}
    (f.root / 's2-scheduling-evidence.json').write_text(json.dumps(evidence, indent=2))
    record_property('s2_native_parallel', json.dumps(evidence))
