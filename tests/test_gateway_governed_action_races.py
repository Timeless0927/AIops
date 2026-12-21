"""Independent SQLite transactions, bounded threads and real Actions callbacks."""
import sqlite3
import threading
from contextlib import closing
from copy import deepcopy

import pytest
from test_gateway_governed_actions import (
    action_scene,
    aggregate,
    dispatch,
    fresh_facts,
    keep_online,
    reserve,
    result,
    start,
)

from apps.aiops_k8s_gateway import connector_commands, governed_actions
from apps.aiops_k8s_gateway.governed_action_adapters import timestamp
from apps.aiops_k8s_gateway.governed_actions import GovernedActionError


@pytest.fixture
def actions(tmp_path, monkeypatch):
    monkeypatch.setattr(governed_actions, 'AUTOMATION_EXECUTION_AVAILABLE', True)
    monkeypatch.setattr(connector_commands, 'AUTOMATION_EXECUTION_AVAILABLE', True)
    return action_scene(tmp_path)


def race(*operations):
    barrier = threading.Barrier(len(operations))
    outcomes, failures = [], []
    def run(operation):
        try:
            barrier.wait(timeout=10)
            outcomes.append(operation())
        except GovernedActionError as exc:
            outcomes.append(exc.code)
        except (ValueError, RuntimeError, AssertionError, sqlite3.Error) as exc:
            failures.append(exc)
    workers = [threading.Thread(target=run, args=(operation,)) for operation in operations]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=20)
    assert all(not worker.is_alive() for worker in workers)
    assert failures == []
    return outcomes


def test_reserve_duplicate_race_has_one_grant_and_no_refund(actions):
    outcomes = race(lambda: reserve(actions), lambda: reserve(actions))
    assert len([value for value in outcomes if isinstance(value, dict)]) == 1
    assert 'duplicate' in outcomes
    with closing(actions.database.connect()) as conn:
        assert conn.execute('SELECT count(*) FROM governed_execution_grants').fetchone()[0] == 1
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []


def test_dispatch_race_consumes_grant_and_leases_exactly_once(actions):
    reserve(actions)
    outcomes = race(lambda: dispatch(actions), lambda: dispatch(actions))
    assert sum(isinstance(value, dict) for value in outcomes) == 1 and None in outcomes
    view = aggregate(actions)
    assert view['grant']['consumed_at'] and view['execution']['status'] == 'dispatched'
    with closing(actions.database.connect()) as conn:
        assert conn.execute("SELECT count(*) FROM connector_commands WHERE action='execute_governed_action'").fetchone()[0] == 1


def test_dispatch_and_revocation_have_one_serial_order(actions):
    reserve(actions)
    session = actions.fresh('approver')
    def revoke():
        actions.owner.revoke_approval(actions.policy_approval['id'], session=session,
            reason='withdraw', request_id='revoke-race')
        return 'revoked'
    race(lambda: dispatch(actions), revoke)
    view = aggregate(actions)
    if view['execution']['status'] == 'dispatched':
        command = actions.commands.get(view['execution']['command_id'])
        before = deepcopy(command)
        with pytest.raises(ValueError):
            start(actions, command)
        assert actions.commands.get(command['id']) == before
    else:
        assert view['execution']['status'] == 'revoked' and view['execution']['command_id'] is None


def test_terminal_receipt_races_timeout_without_second_failure_budget(actions):
    reserve(actions)
    command = dispatch(actions)
    start(actions, command)
    actions.now[0] += 301
    keep_online(actions)
    race(lambda: result(actions, command),
         lambda: actions.actions.reconcile_transport_failures(now=actions.now[0], request_id='timeout-race'))
    view = aggregate(actions)
    assert view['execution']['status'] == actions.commands.get(command['id'])['status'] == 'succeeded'
    assert len(view['manual_gates']) <= 1
    assert sum(event['reason'] == 'failure_budget_exhausted'
        for event in actions.owner.get(actions.policy['id'])['events']) == len(view['manual_gates'])
    assert view['execution']['quota_anchor_at'] == timestamp(actions.now[0])


def test_expired_reservation_is_nonrefundable_and_anchor_moves_to_terminal(actions):
    initial = reserve(actions)
    actions.now[0] += 600
    assert actions.actions.reconcile_transport_failures(now=actions.now[0], request_id='expiry') == 1
    view = aggregate(actions)
    assert view['execution']['status'] == 'expired' and view['execution']['command_id'] is None
    assert view['execution']['quota_anchor_at'] == timestamp(actions.now[0])
    assert actions.actions.reconcile_transport_failures(now=actions.now[0], request_id='repeat') == 0
    # A later Incident cycle does not change resource key, policy id or quota.
    actions.reservation.update(id='gx-2', incident_cycle=2)
    actions.candidate['cycle_id'] = 2
    keep_online(actions)
    fresh_facts(actions)
    with pytest.raises(GovernedActionError, match='limit_exceeded'):
        reserve(actions)
    with closing(actions.database.connect()) as conn:
        usage = actions.actions.usage_in(conn, resource_key=initial['resource_key'], policy_id=initial['policy_id'],
                                         since=timestamp(actions.now[0]-1800))
        assert usage['resource'] == 1 and usage['concurrent'] == 0


def test_unknown_counts_after_arbitrary_cooldown_and_restart(actions):
    execution = reserve(actions)
    command = dispatch(actions)
    start(actions, command)
    actions.now[0] += 10000
    actions.actions.reconcile_transport_failures(now=actions.now[0], request_id='unknown')
    with closing(actions.database.connect()) as conn:
        usage = actions.actions.usage_in(conn, resource_key=execution['resource_key'], policy_id=execution['policy_id'],
                                         since=timestamp(actions.now[0]-1))
        assert usage == {'resource': 1, 'policy': 1, 'global': 1, 'concurrent': 1}
        assert actions.actions.active_lock_in(conn, execution['resource_key'])
