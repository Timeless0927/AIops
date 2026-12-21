"""Public evaluator behavior with exclusive SQLite and explicit acceptance fixtures.

The original callback cases are explicit synthetic acceptance seams. The S7-7
s4 selector composes actual S4/S3/Evidence owners with controlled I/O responses.
No network, full application, worker or Kubernetes mutation is started.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from itertools import count
from threading import Barrier

import pytest
from governed_action_fixtures import parents, records
from test_gateway_governed_actions import action_scene, dispatch, start
from test_gateway_investigation_action_gate import gate_workflow, wiring  # noqa: F401

from apps.aiops_k8s_gateway import (
    automation_execution,
    connector_commands,
    governed_actions,
    remediation_policies,
)
from apps.aiops_k8s_gateway.automation_execution import (
    AutomationExecution,
    AutomationExecutionError,
    evaluate_conditions,
    resource_key,
)
from apps.aiops_k8s_gateway.governed_action_adapters import timestamp
from apps.aiops_k8s_gateway.resource_catalog import DiscoveryObservation
from apps.aiops_k8s_gateway.resource_targets import ResourceTargets


@pytest.fixture
def scene(tmp_path, monkeypatch):
    monkeypatch.setattr(automation_execution, 'AUTOMATION_EXECUTION_AVAILABLE', True)
    monkeypatch.setattr(governed_actions, 'AUTOMATION_EXECUTION_AVAILABLE', True)
    setup = action_scene(tmp_path)
    setup.feed = []
    setup.acquisitions = []
    setup.during_acquisition = lambda: None
    setup.ids = count()
    setup.feed.append({'event_id': 1, 'state': 'eligible', 'investigation_id': setup.candidate['investigation_id'],
                      'id': setup.candidate['id'], 'version': setup.candidate['version']})

    def feed(conn, after_event_id, limit, now):
        assert conn.in_transaction and limit==100
        items = [deepcopy(event) for event in setup.feed if event['event_id']>after_event_id]
        return {'items': items[:limit], 'next_after_event_id': items[min(len(items), limit)-1]['event_id'] if items else after_event_id,
                'has_more': len(items)>limit}

    def candidate(conn, inv, action, version, *, now):
        assert conn.in_transaction
        current = setup.candidate
        return deepcopy(current) if (inv, action, version)==(current['investigation_id'], current['id'], current['version']) else None

    def acquire(candidate, conditions, *, request_id):
        # The acquisition callback can use separate owner transactions. Its
        # return is an unaccepted preview and must never authorize reservation.
        with closing(setup.database.connect()) as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
        setup.acquisitions.append((deepcopy(candidate), deepcopy(conditions)))
        setup.during_acquisition()
        return {'unaccepted_preview': True}

    def accepted(conn, candidate, *, now):
        assert conn.in_transaction
        return {'preflight': deepcopy(setup.preflight), 'facts': deepcopy(setup.facts)}

    setup.dependencies = {'clock': lambda: setup.now[0], 'actions': setup.actions, 'policies': setup.owner,
        'list_candidates_in': feed, 'candidate_in': candidate, 'acquire_evidence': acquire,
        'evidence_in': accepted, 'id_factory': lambda prefix: prefix+'-auto-'+str(next(setup.ids))}
    setup.evaluator = AutomationExecution(setup.database, **setup.dependencies)
    return setup


def evaluate(scene, request='evaluation'):
    return scene.evaluator.evaluate_pending(now=scene.now[0], request_id=request)


def rows(scene, table):
    with closing(scene.database.connect()) as conn:
        return [dict(row) for row in conn.execute('SELECT * FROM '+table+' ORDER BY rowid')]


def outcome(scene):
    return evaluate(scene)['evaluations'][0]


def next_candidate(scene, index=2):
    values = records(scene, suffix=str(index))
    values['GovernedExecution']['recommended_action_id'] = 'ra-'+str(index)
    with closing(scene.database.connect()) as conn, conn:
        parents(conn, values)
    scene.candidate.update(investigation_id='investigation-'+str(index), incident_id='incident-'+str(index), id='ra-'+str(index))
    scene.feed.append({'event_id': index, 'state': 'eligible', 'investigation_id': scene.candidate['investigation_id'],
                       'id': scene.candidate['id'], 'version': scene.candidate['version']})


def next_target(scene, index):
    names = ['checkout']+['checkout-'+str(i) for i in range(2, index+1)]
    observations = scene.catalog.refresh_discovery('cluster', [DiscoveryObservation(
        namespace='payments', workload_kind='Deployment', workload_name=name) for name in names])
    observed = next(item for item in observations if item['workload_name']==names[-1])
    binding = scene.catalog.confirm_binding(candidate_id=observed['id'], service_id=scene.service['id'],
        actor_id=scene.users['admin'], reason='exclusive offline target', request_id='target')
    with closing(scene.database.connect()) as conn:
        target = ResourceTargets.read_in(conn, binding['deployment_target_id'])
        fingerprint = scene.authorization.fingerprint_in(conn, target['target_id'])
    next_candidate(scene, index)
    scene.candidate.update(target_id=target['target_id'], binding_id=target['binding_id'],
        binding_revision=target['binding_revision'], binding_fingerprint=fingerprint)
    scene.preflight.update(target_id=target['target_id'], identity=target['identity'], binding_fingerprint=fingerprint)
    scene.facts[0]['fact']['binding_fingerprint'] = fingerprint


def test_gate_closed_immediately_audits_once_without_scanning_evidence_or_reserving(scene, monkeypatch):
    monkeypatch.setattr(automation_execution, 'AUTOMATION_EXECUTION_AVAILABLE', False)
    def forbidden(*args, **kwargs):
        pytest.fail('closed evaluator crossed a dependency boundary')
    owner = AutomationExecution(scene.database, clock=forbidden, actions=forbidden, policies=forbidden,
        list_candidates_in=forbidden, candidate_in=forbidden, acquire_evidence=forbidden, evidence_in=forbidden,
        id_factory=forbidden)
    before = len(rows(scene, 'admin_audit'))
    assert owner.evaluate_pending(now=scene.now[0], request_id='closed')['reason']=='automation_unavailable'
    assert len(rows(scene, 'admin_audit'))==before+1
    assert rows(scene, 'admin_audit')[-1]['reason']=='automation_unavailable'
    assert rows(scene, 'automation_evaluations')==rows(scene, 'governed_executions')==[]
    assert rows(scene, 'governed_execution_grants')==[] and scene.acquisitions==[]
    assert rows(scene, 'automation_candidate_cursor')[0]['after_event_id']==0


def test_reserve_public_owner_records_atomic_evaluation_and_restart_does_not_repeat(scene):
    result = outcome(scene)
    assert result['outcome']=='reserved' and result['reason']=='policy_reserved'
    assert result['preflight_fact_ref']==scene.preflight['fact_id']
    assert result['evidence_refs_json']==[scene.preflight['fact_id'], 'condition-fact']
    assert len(rows(scene, 'governed_executions'))==len(rows(scene, 'governed_execution_grants'))==1
    assert len(rows(scene, 'automation_evaluations'))==1 and len(scene.acquisitions)==1
    approval = rows(scene, 'governed_approvals')[0]
    assert approval['approval_source']=='preapproved_policy' and approval['initiator_user_id'] is None
    assert rows(scene, 'kubernetes_phase_approvals')==[]
    assert not any(row['action']=='execute_governed_action' for row in rows(scene, 'connector_commands'))
    scene.evaluator = AutomationExecution(scene.database, **scene.dependencies)
    assert evaluate(scene, 'restart')['evaluations']==[]
    # A later feed revision of the same tuple still returns its original fact.
    scene.feed.append({**scene.feed[0], 'event_id': 2})
    assert evaluate(scene, 'new-feed')['evaluations']==[result]
    assert len(scene.acquisitions)==1 and len(rows(scene, 'governed_execution_grants'))==1
    with closing(scene.database.connect()) as conn:
        assert conn.execute('PRAGMA foreign_key_check').fetchall()==[]


@pytest.mark.parametrize('change', ['paused', 'desired', 'rollout', 'uid', 'missing', 'stale', 'future', 'gaps', 'identity', 'fingerprint', 'timestamp'])
def test_preflight_unusable_never_reserves(scene, change):
    fact = scene.preflight
    if change=='paused':
        fact['data']['paused'] = True
    elif change=='desired':
        fact['data']['desired_replicas'] = 0
    elif change=='rollout':
        fact['data']['ready_replicas'] = 0
    elif change=='uid':
        fact['data']['uid'] = 'recreated'
    elif change=='missing':
        del fact['data']['desired_replicas']
    elif change in ('stale', 'future'):
        fact['observed_at'] = timestamp(scene.now[0]+(1 if change=='future' else -61))
    elif change=='gaps':
        fact['gaps'] = ['missing']
    elif change=='identity':
        fact['identity']['workload_name'] = 'other'
    elif change=='timestamp':
        fact['observed_at'] = 100
    else:
        fact['binding_fingerprint'] = 'f'*64
    assert outcome(scene)['outcome']=='evidence_failed'
    assert rows(scene, 'governed_execution_grants')==[]
    assert len(rows(scene, 'automation_evaluations'))==1


@pytest.mark.parametrize('change', ['condition', 'gap', 'stale', 'binding', 'missing', 'ambiguous', 'read_failed'])
def test_forged_alert_cannot_replace_gateway_facts(scene, change):
    fact = scene.facts[0]['fact']
    if change=='condition':
        fact['data']['ready_replicas'] = 3
    elif change=='gap':
        fact['gaps'] = ['gap']
    elif change=='stale':
        fact['observed_at'] = timestamp(scene.now[0]-61)
    elif change=='binding':
        fact['binding_fingerprint'] = '0'*64
    elif change=='missing':
        scene.facts = []
    elif change=='ambiguous':
        scene.facts *= 2
    else:
        def fail():
            raise OSError('synthetic read failure')
        scene.during_acquisition = fail
    assert outcome(scene)['outcome'] in ('conditions_unmet', 'evidence_failed')
    assert rows(scene, 'governed_executions')==[]


@pytest.mark.parametrize('change', ['environment', 'binding', 'authority', 'mutation', 'approval', 'candidate', 'policy', 'clock'])
def test_delay_revalidates_current_scope_policy_authority_and_age(scene, change):
    def changed():
        if change in ('environment', 'mutation'):
            scene.enrollments.update_cluster('cluster', payload={'environment': 'prod' if change=='environment' else 'test',
                'mutation_enabled': change=='environment'}, actor_id=scene.users['admin'], reason='drift', request_id='drift')
        elif change=='binding':
            scene.catalog.correct_binding(binding_id=scene.candidate['binding_id'], service_id=scene.service['id'],
                actor_id=scene.users['admin'], reason='drift', request_id='drift')
        elif change=='authority':
            scene.authorities.update(scene.authority['id'], active=False, actor_id=scene.users['admin'],
                reason='revoke', request_id='revoke')
        elif change=='approval':
            scene.owner.revoke_approval(scene.policy_approval['id'], session=scene.fresh('approver'),
                reason='revoke', request_id='revoke')
        elif change=='candidate':
            scene.candidate['gate_revision'] += 1
        elif change=='policy':
            current = scene.owner.get(scene.policy['id'])
            scene.owner.transition(current['id'], state='disabled', expected_seq=current['seq'],
                session=scene.fresh(), reason='disable', request_id='disable')
        else:
            scene.now[0] += 61
    scene.during_acquisition = changed
    assert outcome(scene)['outcome']!='reserved'
    assert rows(scene, 'governed_executions')==rows(scene, 'governed_execution_grants')==[]


def test_no_match_and_ambiguous_policy_do_not_acquire(scene):
    scene.candidate['trigger']['alertname'] = 'NotMatched'
    assert outcome(scene)['outcome']=='no_match'
    assert scene.acquisitions==[]
    next_candidate(scene)
    scene.candidate['trigger']['alertname'] = 'Unavailable'
    second = scene.create()
    scene.approve(second, key='second')
    scene.historical_enabled(second)
    assert outcome(scene)['outcome']=='ambiguous_policy'
    assert scene.acquisitions==[] and rows(scene, 'governed_execution_grants')==[]


def test_user_origin_and_missing_dependencies_fail_closed(scene):
    scene.candidate['origin'] = 'user'
    assert outcome(scene)['outcome']=='denied'
    assert scene.acquisitions==[]
    owner = AutomationExecution(scene.database, clock=lambda: scene.now[0])
    with pytest.raises(AutomationExecutionError, match='execution_dependencies_unavailable'):
        owner.evaluate_pending(now=scene.now[0], request_id='missing')


@pytest.mark.parametrize('stage', ['evaluation', 'reservation'])
def test_audit_failure_rolls_back_evaluation_cursor_approval_execution_grant(scene, stage):
    import sqlite3
    action = 'automation_evaluation' if stage=='evaluation' else 'governed_action'
    with closing(scene.database.connect()) as conn, conn:
        conn.execute("CREATE TRIGGER synthetic_audit_failure BEFORE INSERT ON admin_audit "
                     "WHEN NEW.action='"+action+"' BEGIN SELECT RAISE(ABORT,'audit failure'); END")
    before = rows(scene, 'admin_audit')
    with pytest.raises(sqlite3.IntegrityError, match='audit failure'):
        evaluate(scene)
    for table in ('automation_evaluations', 'governed_approvals', 'governed_executions', 'governed_execution_grants', 'governed_execution_events'):
        assert rows(scene, table)==[]
    assert rows(scene, 'admin_audit')==before
    assert rows(scene, 'automation_candidate_cursor')[0]['after_event_id']==0


def test_parallel_evaluation_final_transaction_reserves_once(scene):
    barrier = Barrier(2)
    scene.during_acquisition = lambda: barrier.wait(timeout=15)
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(evaluate, scene, 'worker-'+str(i)) for i in range(2)]
        results = [future.result(timeout=30) for future in futures]
    assert results[0]['evaluations']==results[1]['evaluations']
    assert len(rows(scene, 'automation_evaluations'))==1
    assert len(rows(scene, 'governed_executions'))==len(rows(scene, 'governed_execution_grants'))==1


def test_hard_limit_resource_cannot_reset_via_new_incident_or_reopen_cycle(scene):
    first = outcome(scene)
    scene.grant('other')
    scene.actions.cancel(first['execution_id'], session=scene.fresh('other'), reason='retain quota',
        idempotency_key='cancel', request_id='cancel')
    next_candidate(scene)
    scene.candidate['cycle_id'] = 99
    assert outcome(scene)['outcome']=='limit_exceeded'
    assert len(rows(scene, 'governed_execution_grants'))==1


def test_hard_limit_concurrency_blocks_new_candidate_even_after_window(scene):
    outcome(scene)
    next_candidate(scene)
    scene.now[0] += 1801
    scene.preflight['observed_at'] = scene.facts[0]['fact']['observed_at'] = timestamp(scene.now[0])
    scene.enrollments.heartbeat('owned-credential', 'connector', 'cluster', status='online',
        failure_summary='', request_id='heartbeat')
    assert outcome(scene)['outcome']=='limit_exceeded'
    assert len(rows(scene, 'governed_execution_grants'))==1


def test_hard_limit_global_fourth_resource_denied_and_cancel_does_not_refund(scene):
    scene.grant('other')
    for index in range(1, 5):
        if index>1:
            next_target(scene, index)
        result = outcome(scene)
        if index==4:
            assert result['outcome']=='limit_exceeded'
        else:
            assert result['outcome']=='reserved'
            scene.actions.cancel(result['execution_id'], session=scene.fresh('other'), reason='retain quota',
                idempotency_key='cancel-'+str(index), request_id='cancel')
    assert len(rows(scene, 'governed_execution_grants'))==3


def test_hard_limit_same_resource_new_approved_policy_does_not_reset_quota(scene):
    first = outcome(scene)
    scene.grant('other')
    scene.actions.cancel(first['execution_id'], session=scene.fresh('other'), reason='retain quota',
        idempotency_key='cancel', request_id='cancel')
    current = scene.owner.get(scene.policy['id'])
    scene.owner.transition(current['id'], state='disabled', expected_seq=current['seq'],
        session=scene.fresh(), reason='replace', request_id='disable')
    replacement = scene.create()
    scene.approve(replacement, key='replacement')
    scene.historical_enabled(replacement)
    next_candidate(scene)
    assert outcome(scene)['outcome']=='limit_exceeded'
    assert len(rows(scene, 'governed_execution_grants'))==1


def test_evaluation_denial_is_retained_and_not_retried_when_facts_later_improve(scene):
    scene.facts[0]['fact']['data']['ready_replicas'] = 3
    first = outcome(scene)
    assert first['outcome']=='conditions_unmet'
    scene.facts[0]['fact']['data']['ready_replicas'] = 1
    scene.feed.append({**scene.feed[0], 'event_id': 2})
    assert evaluate(scene)['evaluations']==[first]
    assert len(scene.acquisitions)==1 and rows(scene, 'governed_execution_grants')==[]


def test_unknown_freeze_and_unique_slot_remain_owned_by_actions(scene, monkeypatch):
    monkeypatch.setattr(connector_commands, 'AUTOMATION_EXECUTION_AVAILABLE', True)
    first = outcome(scene)
    command = dispatch(scene)
    start(scene, command)
    scene.now[0] += 301
    assert scene.actions.reconcile_transport_failures(now=scene.now[0], request_id='unknown')==1
    original = rows(scene, 'governed_executions')[0]
    assert original['id']==first['execution_id'] and original['status']=='unknown_outcome'
    assert original['slot_released_at'] is None
    monkeypatch.setattr(remediation_policies, 'AUTOMATION_EXECUTION_AVAILABLE', True)
    policy = scene.owner.get(scene.policy['id'])
    scene.owner.transition(policy['id'], state='enabled', expected_seq=policy['seq'],
        session=scene.fresh(), reason='explicit offline re-enable', request_id='enable')
    scene.preflight['observed_at'] = scene.facts[0]['fact']['observed_at'] = timestamp(scene.now[0])
    scene.enrollments.heartbeat('owned-credential', 'connector', 'cluster', status='online',
        failure_summary='', request_id='heartbeat')
    next_candidate(scene)
    refusal = outcome(scene)
    assert refusal['outcome']=='frozen' and refusal['reason']=='resource_frozen'
    next_target(scene, 3)
    assert outcome(scene)['outcome']=='limit_exceeded'
    assert len(rows(scene, 'governed_execution_grants'))==1
    assert rows(scene, 'governed_executions')[0]==original


def test_feed_skips_invalidated_then_accepts_later_eligible_same_tuple(scene):
    scene.feed[0]['state'] = 'invalidated'
    assert evaluate(scene)['evaluations']==[]
    assert rows(scene, 'automation_evaluations')==[] and scene.acquisitions==[]
    scene.feed.append({**scene.feed[0], 'state': 'eligible', 'event_id': 2})
    assert outcome(scene)['outcome']=='reserved'


def test_resource_key_stable_complete_identity_and_revision_independent():
    identity = {'cluster_id': 'cluster', 'namespace': 'payments', 'workload_kind': 'Deployment', 'workload_name': 'checkout'}
    assert resource_key(identity)==resource_key(dict(reversed(list(identity.items()))))
    assert resource_key(identity)!=resource_key({**identity, 'workload_name': 'other'})
    assert resource_key(identity)!=resource_key({**identity, 'cluster_id': 'other'})


@pytest.mark.parametrize('op,value,expected,matched', [
    ('eq', 1, 1, True), ('eq', True, 1, False), ('ne', True, 1, True),
    ('gt', 2, 1, True), ('lt', 1, 2, True), ('gt', True, 0, False),
    ('in', 'a', ['a', 'b'], True), ('in', 1, [True], False), ('eq', None, None, True),
])
def test_pure_conditions_reuses_typed_rules(op, value, expected, matched):
    condition = {'evidence': {'tool_revision': 'read@1', 'arguments': {}}, 'path': 'data.value', 'op': op, 'value': expected}
    fact = {'evidence': condition['evidence'], 'fact': {'fact_id': 'f', 'binding_fingerprint': 'fp',
        'observed_at': timestamp(100), 'gaps': [], 'data': {'value': value}}}
    assert evaluate_conditions([condition], [fact], fingerprint='fp', now=100, max_age=30) is matched
    assert evaluate_conditions([condition], [fact], fingerprint='changed', now=100, max_age=30) is False
    assert evaluate_conditions([condition], [fact], fingerprint='fp', now=131, max_age=30) is False
    assert evaluate_conditions([condition], [fact], fingerprint='fp', now=99, max_age=30) is False
    assert evaluate_conditions([condition], [{}], fingerprint='fp', now=100, max_age=30) is False
    incomplete = deepcopy(fact)
    del incomplete['fact']['gaps']
    assert evaluate_conditions([condition], [incomplete], fingerprint='fp', now=100, max_age=30) is False
    nonfinite = deepcopy(fact)
    nonfinite['fact']['data']['value'] = float('inf')
    assert evaluate_conditions([condition], [nonfinite], fingerprint='fp', now=100, max_age=30) is False


def test_delay_age_boundary_uses_final_clock(scene):
    # At exactly the allowed age, evidence passes; Actions still owns live
    # connector availability (heartbeat is refreshed as controlled external fact).
    def delayed():
        scene.now[0] += 60
        scene.enrollments.heartbeat('owned-credential', 'connector', 'cluster', status='online',
            failure_summary='', request_id='heartbeat')
    scene.during_acquisition = delayed
    assert outcome(scene)['outcome']=='reserved'


def pre97_database(scene):
    """Explicit synthetic upgrade image; only remove this owner's empty schema."""
    import sqlite3
    with sqlite3.connect(scene.database.db_path) as conn:
        conn.execute('DROP TABLE automation_evaluations')
        conn.execute('DROP TABLE automation_candidate_cursor')
        conn.execute('DELETE FROM schema_migrations WHERE version=97')
        assert conn.execute('SELECT max(version) FROM schema_migrations').fetchone()[0]==96
    return sqlite3


def test_migration97_new_install_evaluation_reopen_fk_and_retention(scene):
    import sqlite3
    result = outcome(scene)
    with closing(scene.database.connect()) as conn:
        assert conn.execute('SELECT count(*) FROM schema_migrations WHERE version=97').fetchone()[0]==1
        assert conn.execute('PRAGMA foreign_key_check').fetchall()==[]
    # Foreign identities cannot be written, even on an otherwise valid record.
    value = rows(scene, 'automation_evaluations')[0]
    value.update(recommended_action_id='missing', outcome='denied', execution_id=None)
    statements = [
        ('UPDATE automation_evaluations SET reason=?', ('changed',)),
        ('DELETE FROM automation_evaluations', ()),
        ('INSERT OR REPLACE INTO automation_evaluations SELECT * FROM automation_evaluations', ()),
        ('UPDATE automation_candidate_cursor SET after_event_id=0', ()),
        ('DELETE FROM automation_candidate_cursor', ()),
        ('INSERT OR REPLACE INTO automation_candidate_cursor VALUES(1,0)', ()),
    ]
    for sql, args in statements:
        with closing(scene.database.connect()) as conn, conn, pytest.raises(sqlite3.IntegrityError):
            conn.execute(sql, args)
    with closing(scene.database.connect()) as conn, conn, pytest.raises(sqlite3.IntegrityError, match='FOREIGN KEY'):
        conn.execute('INSERT INTO automation_evaluations ('+','.join(value)+') VALUES ('
            +','.join('?' for _ in value)+')', tuple(value.values()))
    reopened = AutomationExecution(scene.database, **scene.dependencies)
    assert reopened.evaluate_pending(now=scene.now[0], request_id='reopened')['evaluations']==[]
    assert len(rows(scene, 'automation_evaluations'))==1
    assert rows(scene, 'automation_evaluations')[0]['execution_id']==result['execution_id']
    assert len(rows(scene, 'governed_execution_grants'))==1


@pytest.mark.parametrize('failure', [None, 'sql', 'version'])
def test_migration97_upgrade_reopen_and_atomic_failure(scene, failure):
    sqlite3 = pre97_database(scene)
    # Parent owner records are real fixture facts and must survive the upgrade.
    with sqlite3.connect(scene.database.db_path) as conn:
        policies = conn.execute('SELECT * FROM remediation_policy_revisions ORDER BY policy_id,revision').fetchall()
        if failure=='sql':
            # The late CREATE conflicts after evaluations DDL has run.
            conn.execute('CREATE TABLE automation_candidate_cursor(marker TEXT)')
            conn.execute("INSERT INTO automation_candidate_cursor VALUES('keep original')")
        elif failure=='version':
            conn.execute("CREATE TRIGGER synthetic_migration97_version_failure BEFORE INSERT ON schema_migrations "
                "WHEN NEW.version=97 BEGIN SELECT RAISE(ABORT,'synthetic version failure'); END")
    if failure:
        with pytest.raises(sqlite3.Error):
            scene.database.connect()
        with sqlite3.connect(scene.database.db_path) as conn:
            names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
            assert 'automation_evaluations' not in names
            assert not any(name.startswith('automation_evaluations_') for name in names)
            assert conn.execute('SELECT count(*) FROM schema_migrations WHERE version=97').fetchone()[0]==0
            assert conn.execute('SELECT * FROM remediation_policy_revisions ORDER BY policy_id,revision').fetchall()==policies
            if failure=='sql':
                assert conn.execute('SELECT * FROM automation_candidate_cursor').fetchall()==[('keep original',)]
                conn.execute('DROP TABLE automation_candidate_cursor')
            else:
                assert 'automation_candidate_cursor' not in names
                conn.execute('DROP TRIGGER synthetic_migration97_version_failure')
    with closing(scene.database.connect()) as conn:
        assert conn.execute('PRAGMA foreign_key_check').fetchall()==[]
        assert [tuple(row) for row in conn.execute('SELECT * FROM remediation_policy_revisions ORDER BY policy_id,revision')]==policies
        assert conn.execute('SELECT after_event_id FROM automation_candidate_cursor').fetchone()[0]==0
    assert outcome(scene)['outcome']=='reserved'
    scene.evaluator = AutomationExecution(scene.database, **scene.dependencies)
    assert evaluate(scene, 'second-open')['evaluations']==[]
    assert len(rows(scene, 'automation_evaluations'))==len(rows(scene, 'governed_execution_grants'))==1


# S7-7: actual published S4/S3 Gate, new owner acquisition and real policy/Actions.
@pytest.fixture
def s4_scene(gate_workflow, monkeypatch):  # noqa: F811 - imported pytest fixture
    from types import SimpleNamespace

    from remediation_policy_fixtures import content
    from test_gateway_investigation_automation_evidence import (
        automation_owner,
        published_automation,
    )

    from apps.aiops_k8s_gateway.gateway_audit import GatewayAudit
    from apps.aiops_k8s_gateway.gateway_sessions import GatewaySessions
    from apps.aiops_k8s_gateway.governed_actions import GovernedActions
    from apps.aiops_k8s_gateway.identity_administration import IdentityAdministration
    from apps.aiops_k8s_gateway.kubernetes_change_authorities import (
        KubernetesChangeAuthorities,
    )
    from apps.aiops_k8s_gateway.remediation_policies import RemediationPolicies
    from apps.aiops_k8s_gateway.resource_types import ResourceTypes
    from apps.aiops_k8s_gateway.tool_builtin_adapters import BUILTIN_ADAPTERS

    f, ids = gate_workflow, count()
    state = f.state
    state.enrollments.register('connector-test-secret', 'connector-test', 'cluster-test', namespace_scope=['shop'],
        capabilities=['execute', 'execute_governed_action'], commands=state.commands, request_id='offline-capabilities')
    while (command := state.commands.poll('connector-test', 'cluster-test', 0)) is not None:
        state.commands.start(command['id'], 'connector-test', 'cluster-test', command['lease_id'])
        state.commands.submit_result(command['id'], 'connector-test', 'cluster-test', command['lease_id'], {
            'status': 'succeeded', 'stdout': '{"apiVersion":"v1","kind":"PodList","items":[]}', 'stderr': '',
            'exit_code': 0, 'truncated': False, 'error_code': None, 'error_message': None}, request_id='verify',
            result_handler=state.enrollments.record_verification_result_in)
    state.enrollments.update_cluster('cluster-test', payload={'environment': 'test', 'mutation_enabled': True},
        actor_id=state.users['admin'], reason='exclusive offline fixture', request_id='offline-cluster')
    candidate = published_automation(f)
    evidence = automation_owner(f)
    authorities = KubernetesChangeAuthorities(state.database, user_active_in=state.identities.user_active_in,
        enrollments=state.enrollments, catalog=state.catalog, clock=lambda: state.now[0])
    authority = authorities.create(user_id=state.users['alice'], environment='test', scope_type='namespace',
        scope={'cluster_id': 'cluster-test', 'namespace': 'shop'}, actor_id=state.users['admin'],
        reason='exclusive fixture', request_id='authority')
    policies = RemediationPolicies(state.database, matching_namespace_ids_in=authorities.matching_namespace_ids_in,
        cluster_environment_in=state.enrollments.cluster_environment_in, tool_get_in=f.registry.get_in,
        type_get_in=ResourceTypes.get_in, evidence_readers=BUILTIN_ADAPTERS,
        audit=GatewayAudit(state.database, clock=lambda: state.now[0]), clock=lambda: state.now[0],
        id_factory=lambda prefix: f'{prefix}-s77-{next(ids)}')
    def fresh(name):
        state.now[0] += .01
        session = state.session(name)
        state.sessions.mark_fresh(session.token)
        return session
    value = content()
    value['target_selector']['match'] = {'cluster_id': 'cluster-test', 'namespace': 'shop'}
    value['trigger'] = {'alert_sources': [{'source_id': candidate['source_id'], 'auth_revision': candidate['auth_revision']}],
                        'alertnames': [candidate['trigger']['alertname']]}
    value['conditions'][0].update(op='eq', value=2)
    value.update(valid_from=timestamp(state.now[0]-60), expires_at=timestamp(state.now[0]+3600))
    policy = policies.create(content=value, session=fresh('admin'), reason='offline', request_id='draft')
    approval = policies.approve(policy['id'], 1, policy['revisions'][-1]['content_hash'], session=fresh('alice'),
        idempotency_key='s77-approval', reason='offline', request_id='approve')
    monkeypatch.setattr(remediation_policies, 'AUTOMATION_EXECUTION_AVAILABLE', True)
    policies.transition(policy['id'], state='enabled', expected_seq=policies.get(policy['id'])['seq'],
        session=fresh('admin'), reason='exclusive fixture', request_id='enable')
    monkeypatch.setattr(automation_execution, 'AUTOMATION_EXECUTION_AVAILABLE', True)
    monkeypatch.setattr(governed_actions, 'AUTOMATION_EXECUTION_AVAILABLE', True)
    actions = GovernedActions(state.database, authorize_resource_read_in=state.authorization.authorize_resource_read_in,
        session_is_current_in=GatewaySessions.is_current_in, user_active_in=IdentityAdministration.user_active_in,
        clock=lambda: state.now[0], policies=policies, commands=state.commands, enrollments=state.enrollments,
        authorities=authorities, candidate_in=f.core.read_candidate_in, evidence_in=evidence.accepted_evidence_in,
        id_factory=lambda prefix: f'{prefix}-s77-{next(ids)}')
    dependencies = {'clock': lambda: state.now[0], 'actions': actions, 'policies': policies,
        'list_candidates_in': f.core.list_candidates_in, 'candidate_in': f.core.read_candidate_in,
        'evidence': evidence, 'id_factory': lambda prefix: f'{prefix}-s77-{next(ids)}'}
    return SimpleNamespace(f=f, database=state.database, now=state.now, evidence=evidence, candidate=candidate,
        authorities=authorities, authority=authority, policy=policy, approval=approval, policies=policies, fresh=fresh,
        actions=actions, commands=state.commands, dependencies=dependencies,
        evaluator=AutomationExecution(state.database, **dependencies))


def s4_counts(scene):
    return len(scene.f.sent), len(scene.f.source.sent), len(scene.f.runtime.inputs)


def test_s4_accepted_evidence_reserves_new_facts_and_reopen_never_reacquires(s4_scene):
    from test_gateway_investigation_automation_evidence import retained

    s = s4_scene
    before, count_before = retained(s.f), s4_counts(s)
    result = outcome(s)
    assert result['outcome']=='reserved', result
    assert s4_counts(s)==(count_before[0]+2, count_before[1], count_before[2])
    after = retained(s.f)
    for table in ('dsh_investigation_inputs', 'investigation_action_preflights'):
        assert after[table]==before[table]
    with s.database.connect() as conn:
        conn.execute('BEGIN')
        material = s.evidence.accepted_evidence_in(conn, s.candidate, now=s.now[0])
        assert result['preflight_fact_ref']==material['preflight']['fact_id']
        assert result['evidence_refs_json']==[material['preflight']['fact_id'], material['facts'][0]['fact']['fact_id']]
        assert material['facts'][0]['evidence']==s.policy['revisions'][-1]['content_json']['conditions'][0]['evidence']
        assert conn.execute('PRAGMA foreign_key_check').fetchall()==[]
    assert len(rows(s, 'governed_execution_grants'))==1
    counts = s4_counts(s)
    s.evaluator = AutomationExecution(s.database, **s.dependencies)
    assert evaluate(s)['evaluations']==[] and s4_counts(s)==counts
    # Different valid conditions cannot give this candidate a second acquisition.
    changed = deepcopy(s.policy['revisions'][-1]['content_json']['conditions'])
    changed[0]['value'] = 99
    receipt = s.evidence.acquire(s.candidate, changed, request_id='changed-conditions')
    assert receipt['acquisition_id']==material['acquisition_id'] and s4_counts(s)==counts
    assert len(rows(s, 'automation_evaluations'))==len(rows(s, 'governed_execution_grants'))==1


@pytest.mark.parametrize('change', ['source', 'integration', 'environment', 'binding', 'registration', 'authority', 'age'])
def test_s4_accepted_evidence_revalidates_after_acquisition_before_reserve(s4_scene, monkeypatch, change):
    from test_gateway_investigation_automation_evidence import invalidate

    s = s4_scene
    acquire = s.evidence.acquire
    def drift(*args, **kwargs):
        receipt = acquire(*args, **kwargs)
        if change=='authority':
            s.authorities.update(s.authority['id'], active=False, actor_id=s.f.state.users['admin'],
                reason='withdraw', request_id='withdraw')
        elif change=='age':
            s.now[0] += 61  # Still within the S4 Gate, outside this policy's maximum.
        else:
            invalidate(s.f, change)
        return receipt
    monkeypatch.setattr(s.evidence, 'acquire', drift)
    s.evaluator = AutomationExecution(s.database, **s.dependencies)
    assert outcome(s)['outcome']!='reserved'
    assert rows(s, 'governed_execution_grants')==rows(s, 'governed_executions')==[]
    counts = s4_counts(s)
    assert evaluate(s)['evaluations']==[] and s4_counts(s)==counts


@pytest.mark.parametrize('failure', ['preview', 'missing_fact', 'partial', 'step', 'receipt'])
def test_s4_preview_or_incomplete_acceptance_never_reserves(s4_scene, monkeypatch, failure):
    s = s4_scene
    if failure=='preview':
        # Looks successful, but no owner call/receipt/Step was ever accepted.
        monkeypatch.setattr(s.evidence, 'acquire', lambda *a, **k: {'status': 'accepted', 'facts': s.f.tool_facts})
    elif failure=='missing_fact':
        # A read return may look like the original Gate fact, without a new fetched call.
        monkeypatch.setattr(s.evidence.tools, 'invoke_automation', lambda *a, **k: {'fact': s.f.tool_facts[0]})
    elif failure=='partial':
        # A partially available rollout is a real unhealthy new observation.
        s.f.read_data['status']['readyReplicas'] = 1
    else:
        table = 'investigation_automation_receipts' if failure=='receipt' else 'evidence_steps'
        condition = "NEW.outcome='accepted'" if failure=='receipt' else "NEW.id LIKE 'preflight:automation:%'"
        with s.database.connect() as conn:
            conn.execute(f"CREATE TRIGGER reject_new_acceptance BEFORE {'INSERT' if failure=='receipt' else 'UPDATE'} "
                         f"ON {table} WHEN {condition} BEGIN SELECT RAISE(ABORT,'acceptance rejected'); END")
    s.evaluator = AutomationExecution(s.database, **s.dependencies)
    if failure in ('step', 'receipt'):
        # SQLite failures are intentionally propagated; retry cannot repeat acquisition.
        import sqlite3
        with pytest.raises(sqlite3.IntegrityError):
            evaluate(s)
        counts = s4_counts(s)
        assert outcome(s)['outcome']!='reserved' and s4_counts(s)==counts
    else:
        assert outcome(s)['outcome']!='reserved'
    assert rows(s, 'governed_execution_grants')==rows(s, 'governed_executions')==[]


def test_s4_evaluation_audit_rollback_reuses_durable_acceptance_without_reacquiring(s4_scene):
    import sqlite3

    s = s4_scene
    before = rows(s, 'automation_candidate_cursor')
    with s.database.connect() as conn:
        conn.execute("CREATE TRIGGER reject_evaluation BEFORE INSERT ON admin_audit "
                     "WHEN NEW.action='automation_evaluation' BEGIN SELECT RAISE(ABORT,'evaluation audit rejected'); END")
    with pytest.raises(sqlite3.IntegrityError, match='evaluation audit rejected'):
        evaluate(s)
    assert rows(s, 'automation_candidate_cursor')==before
    assert rows(s, 'governed_execution_grants')==rows(s, 'governed_executions')==rows(s, 'automation_evaluations')==[]
    counts = s4_counts(s)
    with s.database.connect() as conn:
        conn.execute('DROP TRIGGER reject_evaluation')
    s.evaluator = AutomationExecution(s.database, **s.dependencies)
    assert outcome(s)['outcome']=='reserved' and s4_counts(s)==counts


def test_s4_closed_gate_never_invokes_formal_owner(s4_scene, monkeypatch):
    from aiops.contracts.governed_action import AUTOMATION_EXECUTION_AVAILABLE

    assert AUTOMATION_EXECUTION_AVAILABLE is False
    s = s4_scene
    monkeypatch.setattr(automation_execution, 'AUTOMATION_EXECUTION_AVAILABLE', False)
    before = s4_counts(s)
    assert evaluate(s)['reason']=='automation_unavailable' and s4_counts(s)==before
    assert rows(s, 'automation_evaluations')==rows(s, 'governed_execution_grants')==[]
