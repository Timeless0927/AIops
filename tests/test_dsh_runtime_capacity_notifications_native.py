"""Actual old-child frames after revoke, then one real same-native resume."""
import json

import pytest
from dsh_capacity_notification_fixtures import notification_case, read_json
from test_dsh_native_lifetime_integration import until
from test_dsh_runtime_compaction_native import wire
from test_dsh_runtime_service import input_for
from tool_access_fixtures import issuing_input, query_count, rows

from apps.aiops_dsh_runtime.service import RuntimeErrorResponse

pytest_plugins = ('dsh_tool_native_fixtures',)


def test_native_old_request_and_ack_after_unbind_cannot_contaminate_explicit_resume(tmp_path, monkeypatch, request):
    with notification_case(tmp_path, monkeypatch, request) as case:
        f = case.f
        phase = ['OLD']
        f.model.respond = lambda body: (wire('NOTIFICATION_' + phase[0])
            if body['messages'][-1]['role'] == 'tool' else None)
        f.model.hold = True
        grant = f.issue()
        old_operation = issuing_input(f.gateway, grant)
        assert f.submit(tool_grant=grant)[0] == 202
        assert f.model.entered.wait(5)
        old_scope = f.proxy.scope
        case.target = old_scope
        old_directory, old_adapter, _ = next(item for item in case.adapters if item[0].parent == old_scope)
        old_child = next(child for wrapper, child in case.children
                         if wrapper.parent.name == old_scope.name and wrapper.parent.parent.name == 'executions')
        f.model.release.set()
        assert case.unbound.wait(6)
        assert old_child.poll() is None and not old_adapter.lease.retired
        assert case.deliveries.lookup_operation(old_operation)['quiesced'] == 0
        before = read_json(old_scope / 'tool-binding.json')
        assert before['native_id'] is None
        current_generation = before['generation']
        f.proxy.confirm(current_generation)
        saved_request = read_json(old_directory / 'request.json')
        saved_ack = read_json(old_directory / 'ack.json')
        assert saved_request['params']['sessionId'] == saved_ack['params']['native_id'] == 'native-1'
        assert saved_request['params']['callId'] == 'call_1'
        assert saved_ack['params']['generation'] < current_generation
        assert len(f.model.calls) == 2 and query_count(f.gateway) == 1
        with pytest.raises(RuntimeErrorResponse) as busy:
            f.service.submit('native-1', input_for(f.service, operation_id='held-new-input'))
        assert (busy.value.status, busy.value.code) == (409, 'input_in_progress')
        assert f.service.snapshot()['interactive']['occupied'] == 1
        assert len(f.model.calls) == 2 and len(case.sdk_calls) == 1
        (old_directory / 'release.json').write_text(json.dumps({'action': 'release'}))

        def delivered():
            frames = case.frames(old_scope.name)
            return all(sum(frame == {'method': saved['method'], 'params': saved['params']}
                           for frame in observed) == 2
                       for saved in (saved_request, saved_ack) for observed in (frames, case.consumed))

        assert until(delivered, seconds=4)
        identifier = saved_request['params']['requestId']
        response = read_json(old_scope / 'responses' / ('response-' + identifier + '.json'))
        assert response == {'error': 'capability_denied'}
        f.proxy.confirm(current_generation)  # Old registered ACK cannot poison current cleared ACK.
        assert read_json(old_scope / 'tool-binding.json') == before
        assert len(f.model.calls) == 2 and query_count(f.gateway) == 1
        assert len(rows(f.gateway, 'tool_calls')) == 1
        assert old_child.poll() is None and case.deliveries.lookup_operation(old_operation)['quiesced'] == 0
        assert f.service.snapshot()['interactive']['occupied'] == 1
        events = [json.loads(line) for line in (old_directory / 'events.jsonl').read_text().splitlines()]
        assert {event['pid'] for event in events} == {old_child.pid}
        assert [event['kind'] for event in events if event['event'] == 'released'] == ['request', 'ack']
        case.retire.set()
        until(lambda: case.deliveries.lookup_operation(old_operation)['quiesced'] == 1, seconds=6)
        assert old_child.wait(timeout=2) == 0 and old_adapter.lease.retired
        assert f.service.snapshot()['interactive']['occupied'] == 0
        phase[0] = 'NEW'
        new_grant = f.issue()
        new_operation = issuing_input(f.gateway, new_grant)
        assert f.submit(action='continue', tool_grant=new_grant)[0] == 202
        until(lambda: case.deliveries.lookup_operation(new_operation)['quiesced'] == 1, seconds=8)
        old_proof = case.deliveries.lookup_operation(old_operation)
        new_proof = case.deliveries.lookup_operation(new_operation)
        assert new_proof['child_generation'] != old_proof['child_generation'] == old_scope.name
        assert new_proof['before_seq'] >= old_proof['turn_end_seq']
        assert old_proof['parent_admitted'] == old_proof['parent_settled'] == 2
        assert new_proof['parent_admitted'] == new_proof['parent_settled'] == 2
        assert new_proof['parent_failed'] == old_proof['parent_failed'] == 0
        assert f.service.view('native-1')['result']['text'] == 'NOTIFICATION_NEW'
        assert len(f.model.calls) == 4 and query_count(f.gateway) == 2
        assert [call['tool_call_id'] for call in rows(f.gateway, 'tool_calls')] == ['call_1', 'call_1']
        assert case.sdk_calls == [{'method': 'session/prompt', 'native_id': 'native-1'},
            {'method': 'session/resume', 'native_id': 'native-1'},
            {'method': 'session/prompt', 'native_id': 'native-1'}]
        for _ in range(2):
            assert f.service.history('native-1')['events']
        assert len(f.model.calls) == 4 and len(case.sdk_calls) == 3
        new_scope = f.root / 'executions' / new_proof['child_generation']
        assert saved_request['params']['requestId'] not in ''.join(path.name for path in (new_scope / 'responses').glob('*'))
        assert read_json(new_scope / 'tool-binding.json')['native_id'] is None
        (tmp_path / 'notification-result.json').write_text(json.dumps({'old_proof': old_proof,
            'new_proof': new_proof, 'old_source_pid': old_child.pid, 'old_source_events': events,
            'sdk_calls': case.sdk_calls, 'model_requests': 4, 'history_model_increment': 0,
            'late_response': response, 'old_binding_after_late': before,
            'real_proxy_consumed': case.consumed}, indent=2))
