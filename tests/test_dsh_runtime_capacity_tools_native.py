"""N1 real parallel tools and their second model attempts stay per input."""
import json

from dsh_capacity_multistep_fixtures import capacity_steps
from tool_access_fixtures import query_count, rows

pytest_plugins = ('dsh_tool_native_fixtures',)

def test_native_dual_tools_reverse_completion_keep_callback_and_parent_identity(native_tools, monkeypatch):
    f = native_tools
    with capacity_steps(f, monkeypatch, scenario='tools') as case:
        grants = {kind: f.issue('N1-' + kind) for kind in case.kinds}
        assert all(grants.values()), 'real Gateway grant preparation refused before native prompt'
        case.start_pair(grants=grants)
        case.release['alert'].set()
        case.quiesce('alert')
        assert f.service.snapshot()['interactive']['occupied'] == 1
        case.release['interactive'].set()
        case.quiesce('interactive')
        assert f.service.drain(1)
        assert case.counts == {'interactive': 2, 'alert': 2}
        assert [c['native_id'] for c in case.callbacks] == ['N1-alert', 'N1-interactive']
        for callback in case.callbacks:
            kind = callback['native_id'].removeprefix('N1-')
            proof = case.row(kind)
            assert callback['input_operation_id'] == proof['operation_id']
            assert callback['runtime_epoch'] == proof['runtime_epoch']
            assert callback['tool_call_id'] == 'call_1' and callback['status'] == 'fetched'
            assert proof['parent_admitted'] == 2
            scope = f.root / 'executions' / proof['child_generation']
            captures = list((scope / 'replay').glob('capture-*.json'))
            assert len(captures) == 1
            captured = json.loads(captures[0].read_text())['params']
            binding = json.loads((scope / 'tool-binding.json').read_text())
            assert captured['sessionId'] == proof['native_id']
            # Retirement revokes the completed generation; its captured request
            # remains in that E's unique generation directory.
            registrations = [json.loads(line) for line in
                             (scope / 'control/registrations.jsonl').read_text().splitlines()]
            registered = [ack for ack in registrations if ack['status'] == 'registered']
            assert len(registered) == 1 and registered[0]['native_id'] == proof['native_id']
            assert registered[0]['generation'] < binding['generation']
            assert f.service.view(proof['native_id'])['result']['text'] == 'N1_TOOL_OK_' + kind
        assert query_count(f.gateway) == len(rows(f.gateway, 'tool_calls')) == 2
        for kind in case.kinds:
            assert case.history(kind)
            assert case.history(kind)
        assert len(case.requests) == 4
        case.save('n1-tools', history_model_increment=0)
