"""N1 real dual-E overflow/summary/recovery, without default pressure xfail."""
from dsh_capacity_multistep_fixtures import capacity_steps
from test_dsh_runtime_scheduling_native import journal

pytest_plugins = ('dsh_tool_native_fixtures',)

def test_native_overflow_summary_and_recovery_stay_in_original_execution(native_tools, monkeypatch):
    f = native_tools
    with capacity_steps(f, monkeypatch, scenario='compaction') as case:
        # A real completed turn gives rc2 context eligible for automatic compaction.
        case.submit('interactive')
        seed = case.quiesce('interactive')
        before = case.history('interactive')
        case.start_pair(continue_interactive=True)
        case.release['alert'].set()
        alert = case.quiesce('alert')
        assert f.service.snapshot()['interactive']['occupied'] == 1
        case.release['interactive'].set()
        interactive = case.quiesce('interactive')
        assert f.service.drain(1)
        assert interactive['operation_id'] != seed['operation_id']
        assert interactive['child_generation'] != seed['child_generation']
        assert interactive['before_seq'] >= seed['turn_end_seq']
        assert interactive['parent_admitted'] == 3 and alert['parent_admitted'] == 1
        assert case.counts == {'interactive': 3, 'alert': 1}
        assert [r['kind'] for r in case.requests if r['summary']] == ['interactive']
        assert f.service.view('N1-interactive')['result']['text'] == 'N1_RECOVERED_interactive'
        assert f.service.view('N1-alert')['result']['text'] == 'N1_RECOVERED_alert'
        count = len(case.requests)
        after = case.history('interactive')
        assert {e['seq'] for e in before}.issubset({e['seq'] for e in after})
        for _ in range(2):
            assert case.history('interactive') == after
            assert case.history('alert')
        assert len(case.requests) == count == 5
        assert f.service.close() is True
        compact = [e for e in journal(f) if e['type'] == 'compaction/summary']
        assert len(compact) == 1 and compact[0]['data']['llmStreamCall'] is True
        case.save('n1-compaction', seed_proof=seed, summary_events=compact,
                  history_before=len(before), history_after=len(after), history_model_increment=0)
