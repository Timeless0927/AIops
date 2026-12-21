"""Actions public transactions with real owners and explicitly synthetic accepted facts.

No runtime, evaluator, Connector worker, network or Kubernetes mutation runs.
The candidate/evidence seams are controlled fixtures, not S7-7 acceptance.
"""
from contextlib import closing
from copy import deepcopy
from itertools import count
from types import SimpleNamespace

import pytest
from governed_action_fixtures import parents, records, state
from test_governed_action_contract import samples

from aiops.contracts.connector_journal import terminal_journal_evidence
from aiops.contracts.governed_action import validate
from apps.aiops_k8s_gateway import (
    connector_command_governed_schema,  # noqa: F401 - accepted transport migration
    connector_commands,
    governed_actions,
    kubernetes_change_executions,  # noqa: F401 - real predecessor schemas, no app startup
)
from apps.aiops_k8s_gateway.connector_commands import ConnectorCommands
from apps.aiops_k8s_gateway.gateway_sessions import GatewaySessions
from apps.aiops_k8s_gateway.governed_action_adapters import timestamp
from apps.aiops_k8s_gateway.governed_actions import GovernedActionError, GovernedActions
from apps.aiops_k8s_gateway.identity_administration import IdentityAdministration
from apps.aiops_k8s_gateway.resource_targets import ResourceTargets


def action_scene(tmp_path):
    setup = state(tmp_path)
    commands = ConnectorCommands(setup.database, clock=lambda: setup.now[0],
        available_connector_in=setup.enrollments.require_available_connector_in,
        lease_identity_matches_in=setup.enrollments.lease_identity_matches_in)
    setup.enrollments.register('owned-credential', 'connector', 'cluster', namespace_scope=['payments'],
        capabilities=['execute', 'execute_governed_action'], commands=commands, request_id='action-register')
    setup.enrollments.heartbeat('owned-credential', 'connector', 'cluster', status='online',
        failure_summary='', request_id='action-heartbeat')
    while (command := commands.poll('connector', 'cluster', 0)) is not None:
        commands.start(command['id'], 'connector', 'cluster', command['lease_id'])
        commands.submit_result(command['id'], 'connector', 'cluster', command['lease_id'], {
            'status': 'succeeded', 'stdout': '{"apiVersion":"v1","kind":"PodList","items":[]}', 'stderr': '',
            'exit_code': 0, 'truncated': False, 'error_code': None, 'error_message': None}, request_id='verify',
            result_handler=setup.enrollments.record_verification_result_in)
    setup.enrollments.update_cluster('cluster', payload={'environment': 'test', 'mutation_enabled': True},
        actor_id=setup.users['admin'], reason='synthetic offline policy', request_id='enable-cluster')
    registration = setup.registry.get('k8s_deployment_restart@1')
    setup.registry.transition(registration['tool_revision'], state='enabled', expected_seq=registration['seq'],
        session=setup.fresh(), reason='offline registration', request_id='enable-action')
    setup.historical_enabled(setup.policy)
    with closing(setup.database.connect()) as conn, conn:
        parents(conn, records(setup))
        target = ResourceTargets.read_in(conn, setup.target_id)
        fingerprint = setup.authorization.fingerprint_in(conn, setup.target_id)
    candidate = {'investigation_id': 'investigation-1', 'incident_id': 'incident-1', 'origin': 'alert',
        'cycle_id': 1, 'input_id': 'synthetic-input', 'id': 'ra-1', 'version': 1, 'stale': False,
        'gate_status': 'complete', 'gate_revision': 1,
        'action_reference': {'action_revision': 'k8s_deployment_restart@1', 'arguments': {}},
        'principal_id': 'synthetic-alert', 'source_id': 'source', 'auth_revision': 1,
        'trigger': {'alertname': 'Unavailable'}, 'target_id': setup.target_id,
        'resource_type_revision': target['resource_type'], 'binding_fingerprint': fingerprint,
        'binding_id': target['binding_id'], 'binding_revision': target['binding_revision'],
        'environment': target['environment'], 'anchor': {'metadata': {'uid': 'uid-1'}}}
    preflight = deepcopy(samples()['GovernedPreflightFact'])
    preflight.update(target_id=setup.target_id, identity=target['identity'], environment=target['environment'],
                     binding_fingerprint=fingerprint, observed_at=timestamp(setup.now[0]))
    facts = [{'evidence': {'tool_revision': 'k8s_deployment_status@1', 'arguments': {}},
        'fact': {'fact_id': 'condition-fact', 'observed_at': timestamp(setup.now[0]), 'gaps': [],
                 'binding_fingerprint': fingerprint, 'data': {'ready_replicas': 1}}}]
    reservation = {'id': 'gx-1', 'incident_id': 'incident-1', 'incident_cycle': 1, 'investigation_id': 'investigation-1',
        'recommended_action_id': 'ra-1', 'recommended_action_version': 1, 'evidence_gate_revision': 1,
        'evidence_refs_json': [preflight['fact_id'], 'condition-fact'], 'preflight_fact_ref': preflight['fact_id'],
        'policy_id': setup.policy['id'], 'policy_revision': 1, 'policy_approval_id': setup.policy_approval['id']}
    ids = count()
    scene = SimpleNamespace(**vars(setup), commands=commands, candidate=candidate,
        preflight=preflight, facts=facts, reservation=reservation, outcome_calls=0)
    def candidate_in(conn, inv, action, version, *, now):
        assert conn.in_transaction
        return deepcopy(scene.candidate) if (inv, action, version) == (scene.candidate['investigation_id'], scene.candidate['id'], scene.candidate['version']) else None
    def evidence_in(conn, candidate, *, now):
        assert conn.in_transaction and candidate == scene.candidate
        return {'preflight': deepcopy(scene.preflight), 'facts': deepcopy(scene.facts)}
    def outcome(execution, *, authorized_scope, request_id):
        assert authorized_scope.actor_id == scene.users['other']
        scene.outcome_calls += 1
        return {'execution_id': execution['id'], 'command_id': execution['command_id'],
            'action_hash': execution['action_hash'], 'target_id': execution['target_id'],
            'binding_fingerprint': fingerprint, 'observed_at': timestamp(scene.now[0]), 'uid': 'uid-1',
            'annotation': execution['id'], 'rollout_settled': True, 'fact_refs': ['synthetic-outcome'], 'gaps': []}
    scene.actions = GovernedActions(setup.database,
        authorize_resource_read_in=setup.authorization.authorize_resource_read_in,
        session_is_current_in=GatewaySessions.is_current_in, user_active_in=IdentityAdministration.user_active_in,
        clock=lambda: scene.now[0], policies=setup.owner, commands=commands, enrollments=setup.enrollments,
        authorities=setup.authorities, candidate_in=candidate_in, evidence_in=evidence_in,
        outcome_reader=outcome, id_factory=lambda prefix: f'{prefix}-{next(ids)}')
    return scene


@pytest.fixture
def actions(tmp_path, monkeypatch):
    monkeypatch.setattr(governed_actions, 'AUTOMATION_EXECUTION_AVAILABLE', True)
    monkeypatch.setattr(connector_commands, 'AUTOMATION_EXECUTION_AVAILABLE', True)
    return action_scene(tmp_path)


def reserve(scene, reservation=None):
    with closing(scene.database.connect()) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        return scene.actions.reserve_in(conn, reservation or scene.reservation, request_id='reserve')


def aggregate(scene):
    return scene.actions.get('gx-1', session=scene.issued['other'])


def dispatch(scene):
    return scene.actions.dispatch_next('connector', 'cluster', request_id='dispatch')


def start(scene, command):
    return scene.commands.start(command['id'], 'connector', 'cluster', command['lease_id'],
                                 governed_start_handler=scene.actions.record_started_in)


def result_value(status='succeeded', error=None):
    return {'status': status, 'stdout': '', 'stderr': '', 'exit_code': 0 if status == 'succeeded' else 1,
        'truncated': False, 'error_code': error, 'error_message': error,
        'execution': {'operation': 'patch', 'target': {'exists': True, 'uid': 'uid-1', 'resource_version': '42'},
                      'post_checks': [{'type': 'annotation_and_rollout', 'status': 'succeeded' if status == 'succeeded' else 'failed'}]}}


def result(scene, command, status='succeeded', error=None):
    value = result_value(status, error)
    return scene.commands.submit_result(command['id'], 'connector', 'cluster', command['lease_id'], value,
        journal_evidence=terminal_journal_evidence(command['id'], value, recorded_at=scene.now[0]), request_id='result',
        governed_result_handler=scene.actions.record_result_in)


def keep_online(scene):
    scene.enrollments.heartbeat('owned-credential', 'connector', 'cluster', status='online',
        failure_summary='', request_id='heartbeat')


def fresh_facts(scene):
    scene.preflight['observed_at'] = timestamp(scene.now[0])
    scene.facts[0]['fact']['observed_at'] = timestamp(scene.now[0])


def test_gate_reserve_closed_and_legacy_grant_revoked_without_command(actions, monkeypatch):
    assert governed_actions.AUTOMATION_EXECUTION_AVAILABLE is True  # Offline consumer override only.
    reserve(actions)
    monkeypatch.setattr(governed_actions, 'AUTOMATION_EXECUTION_AVAILABLE', False)
    with pytest.raises(GovernedActionError, match='automation_unavailable'):
        reserve(actions)
    assert dispatch(actions) is None
    view = aggregate(actions)
    assert view['execution']['status'] == 'revoked' and view['grant']['revoke_reason'] == 'automation_unavailable'
    assert view['execution']['command_id'] is None


def test_reserve_real_owner_records_and_success_quota_anchor(actions):
    execution = reserve(actions)
    assert validate('GovernedExecution', execution) == execution
    assert aggregate(actions)['approval']['approval_source'] == 'preapproved_policy'
    actions.now[0] += 40
    command = dispatch(actions)
    actions.now[0] += 19
    start(actions, command)
    deadline = aggregate(actions)['execution']['execution_expires_at']
    assert deadline == timestamp(actions.now[0]+300)
    assert start(actions, command)['acknowledged'] is True
    actions.now[0] += 290
    result(actions, command)
    view = aggregate(actions)
    assert view['execution']['status'] == 'succeeded'
    assert view['execution']['quota_anchor_at'] == timestamp(actions.now[0])
    assert view['execution']['slot_released_at'] == view['execution']['quota_anchor_at']
    with closing(actions.database.connect()) as conn:
        usage = actions.actions.usage_in(conn, resource_key=execution['resource_key'], policy_id=execution['policy_id'],
                                         since=timestamp(actions.now[0]-1800))
        assert usage == {'resource': 1, 'policy': 1, 'global': 1, 'concurrent': 0}
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
        assert conn.execute('SELECT count(*) FROM kubernetes_phase_approvals').fetchone()[0] == 0


@pytest.mark.parametrize('change', ['approval', 'authority', 'mutation', 'environment', 'binding', 'policy', 'evidence', 'candidate', 'type'])
def test_revoke_before_dispatch_current_owners(actions, change):
    reserve(actions)
    if change == 'approval':
        actions.owner.revoke_approval(actions.policy_approval['id'], session=actions.fresh('approver'),
            reason='revoke', request_id='revoke')
    elif change == 'authority':
        actions.authorities.update(actions.authority['id'], active=False, actor_id=actions.users['admin'],
                                  reason='revoke', request_id='authority')
    elif change in ('mutation', 'environment'):
        actions.enrollments.update_cluster('cluster', payload={'environment': 'prod' if change == 'environment' else 'test',
            'mutation_enabled': change == 'environment'}, actor_id=actions.users['admin'], reason='change', request_id='cluster')
    elif change == 'binding':
        actions.catalog.correct_binding(binding_id=actions.candidate['binding_id'], service_id=actions.service['id'],
            actor_id=actions.users['admin'], reason='new binding revision', request_id='binding')
    elif change == 'policy':
        current = actions.owner.get(actions.policy['id'])
        actions.owner.transition(current['id'], state='disabled', expected_seq=current['seq'],
                                 session=actions.fresh(), reason='disable', request_id='disable')
    elif change == 'evidence':
        actions.now[0] += 61
    elif change == 'candidate':
        actions.candidate['gate_revision'] += 1
    else:
        # Explicit synthetic current projection drift, no schema/production type change.
        actions.candidate['resource_type_revision'] = 'k8s.deployment@2'
    assert dispatch(actions) is None
    view = aggregate(actions)
    assert view['execution']['status'] in ('revoked', 'expired')
    assert view['grant']['revoked_at'] and not view['resource_freezes']
    assert view['execution']['slot_released_at'] is not None


@pytest.mark.parametrize('stage', ['reserve', 'dispatch', 'start', 'result'])
def test_audit_failure_rolls_back_entire_action_and_command_transaction(actions, stage):
    if stage != 'reserve':
        reserve(actions)
    command = dispatch(actions) if stage in ('start', 'result') else None
    if stage == 'result':
        start(actions, command)
    before = aggregate(actions) if stage != 'reserve' else None
    before_command = actions.commands.get(command['id']) if command else None
    with closing(actions.database.connect()) as conn, conn:
        conn.execute("CREATE TRIGGER action_reject_audit BEFORE INSERT ON admin_audit "
                     "WHEN NEW.action='governed_action' BEGIN SELECT RAISE(ABORT,'synthetic audit failure'); END")
    import sqlite3
    with pytest.raises(sqlite3.IntegrityError, match='synthetic audit failure'):
        {'reserve': lambda: reserve(actions), 'dispatch': lambda: dispatch(actions),
         'start': lambda: start(actions, command), 'result': lambda: result(actions, command, 'failed', 'post_check_failed')}[stage]()
    if before is None:
        with closing(actions.database.connect()) as conn:
            assert conn.execute('SELECT count(*) FROM governed_executions').fetchone()[0] == 0
    else:
        assert aggregate(actions) == before
    if command:
        assert actions.commands.get(command['id']) == before_command
    assert actions.owner.get(actions.policy['id'])['state'] == 'enabled'


def test_unknown_freeze_effect_observed_is_not_success_and_late_receipt(actions):
    reserve(actions)
    command = dispatch(actions)
    start(actions, command)
    actions.now[0] += 301
    assert actions.actions.reconcile_transport_failures(now=actions.now[0], request_id='timeout') == 1
    assert actions.actions.reconcile_transport_failures(now=actions.now[0], request_id='repeat') == 0
    view = aggregate(actions)
    assert view['execution']['status'] == 'unknown_outcome'
    assert view['execution']['slot_released_at'] is None
    assert len(view['resource_freezes']) == len(view['manual_gates']) == 1
    assert actions.owner.get(actions.policy['id'])['state'] == 'disabled'
    actions.grant('other')
    check = actions.actions.check_outcome('gx-1', session=actions.fresh('other'), reason='inspect',
        idempotency_key='check', request_id='check')
    assert check['effect'] == 'observed' and check['cessation_json']['status'] == 'unproven'
    assert actions.actions.check_outcome('gx-1', session=actions.issued['other'], reason='inspect',
        idempotency_key='check', request_id='repeat') == check
    assert actions.outcome_calls == 1
    with pytest.raises(GovernedActionError, match='execution_still_possible'):
        actions.actions.accept_outcome('gx-1', outcome_check_id=check['id'], outcome_check_hash=check['content_hash'],
            session=actions.issued['other'], reason='cannot prove cessation', idempotency_key='accept', request_id='accept')
    actions.actions.release_freeze(view['resource_freezes'][0]['id'], session=actions.issued['other'],
        reason='independent release', idempotency_key='release', request_id='release')
    view = aggregate(actions)
    assert view['execution']['status'] == 'effect_observed' and view['execution']['slot_released_at'] is None
    assert view['manual_gates'][0]['resolved_at'] is None
    keep_online(actions)
    assert result(actions, command)['late'] is True
    final = aggregate(actions)
    assert final['execution']['status'] == 'succeeded'
    assert final['manual_gates'] == view['manual_gates'] and final['resource_freezes'] == view['resource_freezes']
    assert any(event['after_status'] == 'unknown_outcome' for event in final['events'])
    assert any(event['after_status'] == 'effect_observed' for event in final['events'])


@pytest.mark.parametrize('failure', ['failed', 'rejected', 'post_check_failed', 'delivery'])
def test_failure_freeze_budget_once_and_manual_gate_is_independent(actions, failure):
    reserve(actions)
    command = dispatch(actions)
    if failure == 'delivery':
        actions.now[0] += 31
        actions.actions.reconcile_transport_failures(now=actions.now[0], request_id='delivery')
    else:
        start(actions, command)
        result(actions, command, 'failed' if failure == 'post_check_failed' else failure, failure)
    view = aggregate(actions)
    assert len(view['manual_gates']) == len(view['resource_freezes']) == 1
    assert view['execution']['slot_released_at'] is not None
    assert actions.owner.get(actions.policy['id'])['state'] == 'disabled'
    events = actions.owner.get(actions.policy['id'])['events']
    assert sum(event['reason'] == 'failure_budget_exhausted' for event in events) == 1
    actions.grant('other')
    freeze = view['resource_freezes'][0]
    actions.actions.release_freeze(freeze['id'], session=actions.fresh('other'), reason='manual inspection',
        idempotency_key='release', request_id='release')
    if failure == 'failed':
        replacement = actions.create()
        approval = actions.approve(replacement, key='replacement-policy')
        actions.historical_enabled(replacement)
        actions.reservation.update(policy_id=replacement['id'], policy_approval_id=approval['id'])
    else:
        actions.historical_enabled(actions.policy)
    keep_online(actions)
    fresh_facts(actions)
    with pytest.raises(GovernedActionError, match='manual_disposition_required'):
        reserve(actions)
    with pytest.raises(GovernedActionError, match='manual_disposition_required'):
        actions.actions.resolve_manual_gate(view['manual_gates'][0]['id'], new_approval_ref='claimed-approval',
            completed_disposition_ref='claimed-complete', session=actions.issued['other'], reason='claim',
            idempotency_key='resolve', request_id='resolve')
    assert aggregate(actions)['manual_gates'][0]['resolved_at'] is None


def test_departed_approver_cancel_current_operator_and_idempotency(actions):
    reserve(actions)
    actions.authorities.update(actions.authority['id'], active=False, actor_id=actions.users['admin'],
                              reason='departed', request_id='revoke')
    with pytest.raises(GovernedActionError, match='authority_revoked'):
        actions.actions.cancel('gx-1', session=actions.fresh(), reason='admin has no authority',
            idempotency_key='denied', request_id='denied')
    actions.grant('other')
    kwargs = {'session': actions.fresh('other'), 'reason': 'cancel independently',
              'idempotency_key': 'cancel', 'request_id': 'cancel'}
    view = actions.actions.cancel('gx-1', **kwargs)
    assert view['execution']['status'] == 'cancelled'
    assert actions.actions.cancel('gx-1', **kwargs) == view
    with pytest.raises(GovernedActionError, match='idempotency_conflict'):
        actions.actions.cancel('gx-1', **{**kwargs, 'reason': 'different intent'})
    assert view['events'][-1]['actor_id'] == actions.users['other']


def test_no_production_dependency_or_stopping_proof_is_invented(actions):
    actions.actions._evidence_in = None
    with pytest.raises(GovernedActionError, match='execution_dependencies_unavailable'):
        reserve(actions)


def test_hard_limit_global_and_concurrent_across_distinct_catalog_targets(actions):
    from apps.aiops_k8s_gateway.resource_catalog import DiscoveryObservation
    names = ['checkout']
    def select_target(index):
        name = 'checkout-'+str(index)
        names.append(name)
        discovered = actions.catalog.refresh_discovery('cluster', [DiscoveryObservation(
            namespace='payments', workload_kind='Deployment', workload_name=item) for item in names])
        candidate = next(item for item in discovered if item['workload_name'] == name)
        binding = actions.catalog.confirm_binding(candidate_id=candidate['id'], service_id=actions.service['id'],
            actor_id=actions.users['admin'], reason='offline target', request_id='target')
        target_id = binding['deployment_target_id']
        with closing(actions.database.connect()) as conn, conn:
            target = ResourceTargets.read_in(conn, target_id)
            fingerprint = actions.authorization.fingerprint_in(conn, target_id)
            values = records(actions, suffix=str(index), target_id=target_id, identity=target['identity'])
            values['GovernedExecution']['recommended_action_id'] = 'ra-'+str(index)
            parents(conn, values)
        actions.candidate.update(investigation_id='investigation-'+str(index), incident_id='incident-'+str(index),
            id='ra-'+str(index), target_id=target_id, binding_id=target['binding_id'],
            binding_revision=target['binding_revision'], binding_fingerprint=fingerprint)
        actions.preflight.update(target_id=target_id, identity=target['identity'], binding_fingerprint=fingerprint)
        actions.facts[0]['fact']['binding_fingerprint'] = fingerprint
        actions.reservation.update(id='gx-'+str(index), incident_id='incident-'+str(index),
            investigation_id='investigation-'+str(index), recommended_action_id='ra-'+str(index))
    # One in-flight action blocks even a different resource with unused quota.
    reserve(actions)
    select_target(2)
    with pytest.raises(GovernedActionError, match='limit_exceeded'):
        reserve(actions)
    actions.grant('other')
    actions.actions.cancel('gx-1', session=actions.fresh('other'), reason='free slot, retain quota',
        idempotency_key='cancel-first', request_id='cancel-first')
    for index in (2, 3):
        if index == 3:
            select_target(index)
        reserve(actions)
        command = dispatch(actions)
        start(actions, command)
        result(actions, command)
    select_target(4)
    with pytest.raises(GovernedActionError, match='limit_exceeded'):
        reserve(actions)
    with closing(actions.database.connect()) as conn:
        assert conn.execute('SELECT count(*) FROM governed_executions').fetchone()[0] == 3


def test_caller_can_commit_denial_after_reservation_audit_failure_without_partial_rows(actions):
    import sqlite3
    with closing(actions.database.connect()) as conn, conn:
        conn.execute("CREATE TRIGGER action_reject_audit BEFORE INSERT ON admin_audit "
                     "WHEN NEW.action='governed_action' BEGIN SELECT RAISE(ABORT,'synthetic failure'); END")
        conn.execute('BEGIN IMMEDIATE')
        with pytest.raises(sqlite3.IntegrityError):
            actions.actions.reserve_in(conn, actions.reservation, request_id='savepoint')
        # The outer evaluation transaction deliberately commits after catching it.
        assert conn.execute('SELECT count(*) FROM governed_executions').fetchone()[0] == 0
        assert conn.execute('SELECT count(*) FROM governed_approvals').fetchone()[0] == 0
        assert conn.execute('SELECT count(*) FROM governed_execution_grants').fetchone()[0] == 0
        assert conn.execute('SELECT count(*) FROM governed_execution_events').fetchone()[0] == 0


def test_operator_authority_uses_current_environment_and_requires_fresh_auth(actions):
    reserve(actions)
    actions.now[0] += 301
    with pytest.raises(GovernedActionError, match='fresh_auth_required'):
        actions.actions.cancel('gx-1', session=actions.issued['other'], reason='not fresh',
            idempotency_key='not-fresh', request_id='not-fresh')
    actions.enrollments.update_cluster('cluster', payload={'environment': 'prod', 'mutation_enabled': True},
        actor_id=actions.users['admin'], reason='environment moved', request_id='environment')
    actions.grant('other')  # Old test Authority must not authorize a prod disposition.
    with pytest.raises(GovernedActionError, match='authority_revoked'):
        actions.actions.cancel('gx-1', session=actions.fresh('other'), reason='old scope',
            idempotency_key='old-environment', request_id='deny-old')
    authority = actions.authorities.create(user_id=actions.users['other'], environment='prod', scope_type='namespace',
        scope={'cluster_id': 'cluster', 'namespace': 'payments'}, actor_id=actions.users['admin'],
        reason='current prod operator', request_id='authority')
    view = actions.actions.cancel('gx-1', session=actions.issued['other'], reason='current authority',
        idempotency_key='prod', request_id='prod')
    assert view['events'][-1]['refs_json']['current_environment'] == 'prod'
    assert view['events'][-1]['refs_json']['authority_ids_json'] == [authority['id']]


@pytest.mark.parametrize('delay,expired', [(60, True), (59.999, False)])
def test_grant_expiry_boundary_uses_exact_clock_and_never_dispatches_expired(actions, delay, expired):
    reserve(actions)
    actions.now[0] += delay
    command = dispatch(actions)
    view = aggregate(actions)
    assert (command is None) == expired
    assert view['execution']['status'] == ('expired' if expired else 'dispatched')
    assert (view['grant']['consumed_at'] is None) == expired


@pytest.mark.parametrize('change', ['condition', 'gaps', 'preflight', 'anchor', 'stale'])
def test_unusable_gateway_evidence_never_reserves(actions, change):
    if change == 'condition':
        actions.facts[0]['fact']['data']['ready_replicas'] = 3
    elif change == 'gaps':
        actions.facts[0]['fact']['gaps'] = ['missing-observation']
    elif change == 'preflight':
        actions.preflight['data']['paused'] = True
    elif change == 'anchor':
        actions.preflight['data']['uid'] = 'recreated'
    else:
        actions.preflight['observed_at'] = timestamp(actions.now[0]-61)
    with pytest.raises(ValueError):
        reserve(actions)
    with closing(actions.database.connect()) as conn:
        assert conn.execute('SELECT count(*) FROM governed_executions').fetchone()[0] == 0
        assert conn.execute('SELECT count(*) FROM governed_execution_grants').fetchone()[0] == 0


def test_release_audit_failure_preserves_freeze_manual_gate_and_execution(actions):
    import sqlite3
    reserve(actions)
    command = dispatch(actions)
    start(actions, command)
    result(actions, command, 'failed', 'post_check_failed')
    actions.grant('other')
    before = aggregate(actions)
    with closing(actions.database.connect()) as conn, conn:
        conn.execute("CREATE TRIGGER action_reject_release BEFORE INSERT ON admin_audit "
            "WHEN NEW.action='governed_action' BEGIN SELECT RAISE(ABORT,'synthetic release audit failure'); END")
    with pytest.raises(sqlite3.IntegrityError, match='synthetic release audit failure'):
        actions.actions.release_freeze(before['resource_freezes'][0]['id'], session=actions.fresh('other'),
            reason='release', idempotency_key='release-failed', request_id='release-failed')
    assert aggregate(actions) == before


@pytest.mark.parametrize('withdraw', ['read_before', 'read_after', 'authority_after'])
def test_outcome_uses_current_operator_read_scope_and_rechecks_after_io(actions, withdraw):
    reserve(actions)
    command = dispatch(actions)
    start(actions, command)
    actions.now[0] += 301
    actions.actions.reconcile_transport_failures(now=actions.now[0], request_id='unknown')
    authority = actions.grant('other')
    session = actions.fresh('other')
    before = aggregate(actions)
    reader = actions.actions._outcome_reader
    def revoke():
        if withdraw == 'authority_after':
            actions.authorities.update(authority['id'], active=False, actor_id=actions.users['admin'],
                reason='withdraw during observation', request_id='withdraw')
        else:
            with actions.database.connect() as conn:
                conn.execute("UPDATE role_bindings SET active=0 WHERE user_id=? AND role='sre'", (actions.users['other'],))
    def delayed(execution, *, authorized_scope, request_id):
        observed = reader(execution, authorized_scope=authorized_scope, request_id=request_id)
        revoke()
        return observed
    if withdraw == 'read_before':
        revoke()
    else:
        actions.actions._outcome_reader = delayed
    with pytest.raises(ValueError):
        actions.actions.check_outcome('gx-1', session=session, reason='observe',
            idempotency_key='withdrawn-check', request_id='withdrawn-check')
    with actions.database.connect() as conn:
        assert conn.execute('SELECT count(*) FROM governed_outcome_checks').fetchone()[0] == 0
        assert conn.execute('SELECT status FROM governed_executions').fetchone()[0] == 'unknown_outcome'
    assert actions.outcome_calls == int(withdraw != 'read_before')
    if withdraw == 'authority_after':
        assert aggregate(actions) == before
