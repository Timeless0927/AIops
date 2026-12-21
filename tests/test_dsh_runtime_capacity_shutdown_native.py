"""N2 native in-flight shutdown and exact self-owned business child failure."""
import json
import time
from types import SimpleNamespace

import pytest
from dsh_capacity_shutdown_fixtures import native_shutdown_case

from apps.aiops_dsh_runtime.lifecycle import RuntimeLifecycle
from apps.aiops_dsh_runtime.lifecycle_budget import Deadline
from apps.aiops_dsh_runtime.service import RuntimeErrorResponse


def start_both(case):
    for native_id, kind in (('A', 'interactive'), ('B', 'alert')):
        assert case.service.submit(native_id, case.input(kind))[0] == 202
        assert case.arrived[kind].wait(6)
    assert any(event['blocked'] == ['alert', 'interactive'] for event in case.events)
    assert case.requests == ['interactive', 'alert']
    assert len(case.children) == 4


def test_native_inflight_shutdown_drains_reverse_completions_under_one_deadline(tmp_path, monkeypatch):
    with native_shutdown_case(tmp_path, monkeypatch) as case:
        start_both(case)
        deadline = Deadline.after(12)
        service = case.service
        began = time.monotonic()
        with case.operations.scope(deadline, cleanup=True):
            service.begin_shutdown()
            for kind in ('interactive', 'alert'):
                with pytest.raises(RuntimeErrorResponse):
                    service.submit('refused-' + kind, case.input(kind, 'refused-' + kind))
            assert case.requests == ['interactive', 'alert']
            case.release['alert'].set()
            case.until(lambda: case.row('alert')['quiesced'] == 1, seconds=6)
            assert service.snapshot()['interactive']['occupied'] == 1
            assert service.snapshot()['alert']['occupied'] == 0
            case.release['interactive'].set()
            assert service.drain(deadline.remaining(), deadline=deadline)
            proofs = {kind: case.row(kind) for kind in ('interactive', 'alert')}
            for row in proofs.values():
                assert row['outcome'] == 'complete' and row['quiesced'] == 1
                assert row['parent_admitted'] == row['parent_settled'] == 1
                assert row['parent_failed'] == 0 and row['provider_applied'] == 1
            assert all(row['occupied'] == 0 for row in service.snapshot().values())
            assert service.close(deadline=deadline) is True
        assert time.monotonic() - began < 12
        assert case.requests == ['interactive', 'alert']
        case.save('n2-result', {'case': 'normal-shutdown', 'service_close': True,
            'elapsed': time.monotonic() - began, 'proofs': proofs, 'snapshot': service.snapshot()})


def test_native_one_business_child_exit_keeps_unknown_and_other_class_independent(tmp_path, monkeypatch):
    with native_shutdown_case(tmp_path, monkeypatch) as case:
        start_both(case)
        service, epoch = case.service, case.service.runtime_epoch
        identity = case.identities['interactive']
        assert case.row('interactive')['child_generation'] == identity['child_generation']
        matching = [entry for entry in case.children if entry['generation'] == identity['child_generation']]
        assert len(matching) == 1
        entry = matching[0]
        child = entry['process']
        leases = [json.loads(path.read_text()) for path in case.root.directory.glob('lease-*.lock')]
        assert any(row.get('pid') == child.pid and row.get('state') == 'ready' for row in leases)
        assert entry['generation'] is not None and child.poll() is None
        child.terminate()
        case.injected.append({'pid': child.pid, 'generation': entry['generation'],
            'signal': 'SIGTERM', 'rc': child.wait(timeout=5)})
        assert case.injected[-1]['rc'] == 0  # rc2 handles TERM; business remains unknown.
        assert service.snapshot()['alert']['occupied'] == 1
        # Release the survivor while the failed E's public read is still
        # resolving; don't consume its real model timeout waiting for unknown.
        case.release['alert'].set()
        case.until(lambda: case.row('alert')['quiesced'] == 1, seconds=6)
        # wait may return before the dead Host's public history RPC times out
        # (10s), after its parent barrier observation (2s). Keep that bounded
        # failure path visible instead of inferring unknown from PID exit.
        case.until(lambda: service.snapshot()['interactive']['unknown'] == 1, seconds=14)
        assert service.runtime_epoch == epoch and service.health()['ready']
        assert service.snapshot()['interactive']['occupied'] == 1
        with pytest.raises(RuntimeErrorResponse) as same:
            service.submit('A', case.input('alert', 'same-native-after-exit'))
        assert (same.value.status, same.value.code) == (409, 'input_in_progress')
        assert service.snapshot()['alert']['occupied'] == 0
        assert service.view('B')['result']['text'] == 'N2 answer alert'
        for _ in range(2):
            assert service.history('B')['events']
        assert case.requests == ['interactive', 'alert']
        assert service.runtime_epoch == epoch
        assert service.snapshot()['alert']['occupied'] == 0
        case.release['interactive'].set()
        assert case.finished['interactive'].wait(3)
        failed = case.row('interactive')
        assert failed['quiesced'] == 0 and failed['outcome'] in {'pending', 'unknown'}
        assert failed['parent_admitted'] is None and failed['provider_applied'] == 0
        assert not service.drain(.05)
        with pytest.raises(RuntimeErrorResponse), service.management_guard():
            pytest.fail('unknown business E excludes management')
        # Only the signal/HTTP Adapter seam is controlled; lifecycle + native
        # close are real. A closed listener needs no background serving thread.
        lifecycle = RuntimeLifecycle(service, SimpleNamespace(server_close=lambda: None),
            drain_seconds=.1, close_seconds=8, operations=case.operations)
        lifecycle.request_stop()
        assert lifecycle.run() == 1
        assert lifecycle.shutdown_failures == ['drain:incomplete', 'sdk:ModelTransportError']
        assert service.snapshot()['interactive']['occupied'] == 1
        assert service.runtime_epoch == epoch and case.requests == ['interactive', 'alert']
        case.save('n2-result', {'case': 'owned-child-exit', 'incomplete_exit': 1,
            'failures': lifecycle.shutdown_failures, 'failed_proof': failed,
            'survivor_proof': case.row('alert'), 'snapshot': service.snapshot(),
            'epoch_preserved': service.runtime_epoch == epoch})
