"""Real Governed Action owner blocker reads even with automatic execution disabled."""
from contextlib import closing

import pytest
from test_gateway_governed_actions import action_scene, dispatch, reserve, result, start

from apps.aiops_k8s_gateway import connector_commands, governed_actions
from apps.aiops_k8s_gateway.governed_actions import GovernedActionError, GovernedActions


@pytest.mark.parametrize('outcome', ['reserved', 'dispatched', 'started', 'failed', 'post_check_failed', 'unknown_outcome'])
def test_governed_owner_cannot_be_bypassed_by_terminal_parent_or_automation_flag(tmp_path, monkeypatch, outcome):
    s = action_scene(tmp_path)
    monkeypatch.setattr(governed_actions, 'AUTOMATION_EXECUTION_AVAILABLE', True)
    monkeypatch.setattr(connector_commands, 'AUTOMATION_EXECUTION_AVAILABLE', True)
    reserve(s)
    if outcome != 'reserved':
        command = dispatch(s)
        if outcome not in {'dispatched'}:
            start(s, command)
            if outcome == 'failed':
                result(s, command, 'failed', 'execution_failed')
            elif outcome == 'post_check_failed':
                result(s, command, 'failed', 'post_check_failed')
            elif outcome == 'unknown_outcome':
                s.now[0] += 1900
                s.commands.reconcile_unknown_outcomes()
                s.actions.reconcile_transport_failures(now=s.now[0], request_id='unknown')
    monkeypatch.setattr(governed_actions, 'AUTOMATION_EXECUTION_AVAILABLE', False)
    with closing(s.database.connect()) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        blockers = GovernedActions.resolution_blockers_in(conn, 'incident-1')
        assert blockers
        reasons = {item['reason'] for item in blockers}
        if outcome in {'failed', 'post_check_failed'}:
            assert {'manual_gate_open', 'freeze_unreleased', 'disposition_required'} <= reasons


def test_resolved_incident_denies_governed_reservation_even_with_old_fresh_candidate(tmp_path, monkeypatch):
    s = action_scene(tmp_path)
    monkeypatch.setattr(governed_actions, 'AUTOMATION_EXECUTION_AVAILABLE', True)
    monkeypatch.setattr(connector_commands, 'AUTOMATION_EXECUTION_AVAILABLE', True)
    with closing(s.database.connect()) as conn, conn:
        conn.execute("UPDATE incidents SET status='resolved' WHERE id='incident-1'")
    with pytest.raises(GovernedActionError, match='incident_resolved'):
        reserve(s)
    with closing(s.database.connect()) as conn:
        assert conn.execute('SELECT count(*) FROM governed_execution_grants').fetchone()[0] == 0


def test_governed_success_is_not_blocked_after_trusted_postcheck(tmp_path, monkeypatch):
    s = action_scene(tmp_path)
    monkeypatch.setattr(governed_actions, 'AUTOMATION_EXECUTION_AVAILABLE', True)
    monkeypatch.setattr(connector_commands, 'AUTOMATION_EXECUTION_AVAILABLE', True)
    reserve(s)
    command = dispatch(s)
    start(s, command)
    result(s, command)
    with closing(s.database.connect()) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        assert GovernedActions.resolution_blockers_in(conn, 'incident-1') == []
