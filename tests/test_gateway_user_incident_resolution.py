"""Manual confirmation: real SQLite owners, controlled clock, no runtime or external I/O."""
import json
import sqlite3
from contextlib import closing
from itertools import count
from types import SimpleNamespace

import pytest
from test_gateway_incident_reports import _incident

from aiops.domain.identity import SQLiteIdentityStore
from apps.aiops_k8s_gateway.change_plan_phases import ChangePlanPhases
from apps.aiops_k8s_gateway.connector_enrollments import ConnectorEnrollments
from apps.aiops_k8s_gateway.gateway_audit import GatewayAudit
from apps.aiops_k8s_gateway.gateway_db import token_hash
from apps.aiops_k8s_gateway.gateway_sessions import GatewaySessions
from apps.aiops_k8s_gateway.governed_actions import GovernedActions
from apps.aiops_k8s_gateway.identity_administration import IdentityAdministration
from apps.aiops_k8s_gateway.incident_reports import IncidentReportError, IncidentReports
from apps.aiops_k8s_gateway.kubernetes_change_authorities import (
    KubernetesChangeAuthorities,
)
from apps.aiops_k8s_gateway.kubernetes_change_executions import (
    KubernetesChangeExecutions,
)
from apps.aiops_k8s_gateway.resource_authorization import ResourceAuthorization
from apps.aiops_k8s_gateway.resource_catalog import ResourceCatalog
from apps.aiops_k8s_gateway.user_incident_resolution import (
    UserIncidentResolution,
    UserIncidentResolutionError,
)
from apps.aiops_k8s_gateway.user_incidents import create_user_incident_in


@pytest.fixture
def scene(tmp_path):
    db, alert_id, _, actor_id = _incident(tmp_path / 'gateway.db')
    with closing(db.connect()) as conn, conn:
        source = conn.execute('SELECT * FROM incidents WHERE id=?', (alert_id,)).fetchone()
        target = ResourceCatalog.read_target_in(conn, source['deployment_target_id'])
        resource = {key: target[key] for key in ('deployment_target_id', 'cluster_id', 'namespace', 'service_id',
                                                'workload_kind', 'workload_name')}
        resource['service_name'] = 'Checkout'
        now = [source['created_at'] + 100]
        seq = count()
        identify = lambda prefix: f'{prefix}-p4-{next(seq)}'
        incident, investigation = create_user_incident_in(conn, problem_summary='User reports checkout failure',
            resource=resource, team_ids=None, now=now[0], id_factory=identify)
        conn.execute('INSERT INTO team_memberships(id,user_id,team_id,created_at,updated_at) VALUES (?,?,?,?,?)',
            ('member', actor_id, target['team_id'], now[0], now[0]))
        conn.execute("INSERT INTO role_bindings(id,user_id,role,scope_type,scope_id,created_at,updated_at) "
            "VALUES (?,?,'sre','team',?,?,?)", ('role', actor_id, target['team_id'], now[0], now[0]))
    store = SQLiteIdentityStore(db.db_path)
    actor = store.get_actor('reporter')
    store.close()
    sessions = GatewaySessions(db, clock=lambda: now[0], token_factory=lambda: 'owned-session',
                               active_actor_lookup=lambda _: actor)
    session = sessions.issue(actor)
    catalog, enrollments = ResourceCatalog(db), ConnectorEnrollments(db)
    authorization = ResourceAuthorization(db, catalog, enrollments, clock=lambda: now[0])
    authorities = KubernetesChangeAuthorities(db, user_active_in=IdentityAdministration.user_active_in,
        catalog=catalog, enrollments=enrollments, clock=lambda: now[0])
    with closing(db.connect()) as conn:
        environment = conn.execute('SELECT environment FROM clusters WHERE cluster_id=?', (target['cluster_id'],)).fetchone()[0]
    authority = authorities.create(user_id=actor_id, environment=environment, scope_type='object',
        scope={'cluster_id': target['cluster_id'], 'api_version': 'apps/v1', 'kind': target['workload_kind'],
               'namespace': target['namespace'], 'name': target['workload_name']},
        actor_id=actor_id, reason='exact offline Authority', request_id='grant')
    audit = GatewayAudit(db, clock=lambda: now[0])
    resolver = UserIncidentResolution(db, clock=lambda: now[0], id_factory=identify,
        user_active_in=IdentityAdministration.user_active_in,
        authorize_resource_read_in=authorization.authorize_resource_read_in,
        authorities=authorities, executions=KubernetesChangeExecutions, governed_actions=GovernedActions,
        phases=ChangePlanPhases, audit=audit)
    return SimpleNamespace(db=db, incident=incident, investigation=investigation, actor=actor, session=session,
        now=now, resolver=resolver, audit=audit, sessions=sessions, target=target, authority=authority,
        body={'reason': '人工确认服务已恢复', 'expected_revision': 1, 'idempotency_key': 'resolve-1'})


def resolve(s, **body):
    return s.resolver.resolve(s.session, s.incident, {**s.body, **body}, 'request-p4')


def state(s):
    with closing(s.db.connect()) as conn:
        return (dict(conn.execute('SELECT * FROM incidents WHERE id=?', (s.incident,)).fetchone()),
                [dict(row) for row in conn.execute('SELECT * FROM manual_resolutions')])


def denied(s, code, **body):
    before = state(s)
    with pytest.raises(UserIncidentResolutionError) as caught:
        resolve(s, **body)
    assert caught.value.code == code
    assert state(s) == before
    return caught.value


def test_resolve_is_append_only_durable_replay_and_current_authorization(scene):
    s = scene
    first = resolve(s)
    assert first['resolved_revision'] == 2 and first['resolution_cycle'] == 1
    incident, records = state(s)
    assert incident['manual_resolution_id'] == records[0]['id'] == first['manual_resolution_id']
    assert incident['resolution_revision'] == records[0]['resolved_revision']
    assert json.loads(records[0]['response_json']) == first
    assert resolve(s) == first
    denied(s, 'idempotency_conflict', reason='different body')
    denied(s, 'incident_not_active', idempotency_key='new-key', expected_revision=2)
    with closing(s.db.connect()) as conn, conn:
        assert conn.execute('SELECT count(*) FROM recovery_observations WHERE incident_id=?', (s.incident,)).fetchone()[0] == 0
        conn.execute('UPDATE kubernetes_change_authorities SET active=0 WHERE id=?', (s.authority['id'],))
    denied(s, 'authority_required')
    assert len(state(s)[1]) == 1


@pytest.mark.parametrize('sql,params,code', [
    ("UPDATE incidents SET origin='alert' WHERE id=?", (), 'manual_resolution_ineligible'),
    ("UPDATE incidents SET binding_revision=binding_revision+1 WHERE id=?", (), 'scope_changed'),
    ("UPDATE incidents SET workload_name='another' WHERE id=?", (), 'scope_changed'),
    ("UPDATE incidents SET revision=revision+1 WHERE id=?", (), 'revision_conflict'),
])
def test_origin_revision_and_current_identity(scene, sql, params, code):
    with closing(scene.db.connect()) as conn, conn:
        conn.execute(sql, (*params, scene.incident))
    denied(scene, code)


@pytest.mark.parametrize('status', ['firing', 'recovered'])
def test_any_historical_signal_disqualifies_user_incident(scene, status):
    s = scene
    with closing(s.db.connect()) as conn, conn:
        conn.execute('INSERT INTO alert_signals(id,incident_id,cluster_id,fingerprint,alertname,status,severity,created_at,updated_at) '
            "VALUES ('p4-signal',?,'cluster-prod','p4-fp','Alert',?,'medium',?,?)", (s.incident, status, s.now[0], s.now[0]))
    denied(s, 'manual_resolution_ineligible')


@pytest.mark.parametrize('age,code', [(300, None), (300.001, 'fresh_auth_required'), (-1, 'fresh_auth_required')])
def test_fresh_auth_boundary(scene, age, code):
    s = scene
    with closing(s.db.connect()) as conn, conn:
        conn.execute('UPDATE sessions SET fresh_at=? WHERE token_hash=?', (s.now[0]-age, token_hash(s.session.token)))
    if code:
        denied(s, code)
    else:
        assert resolve(s)['status'] == 'resolved'


@pytest.mark.parametrize('sql,code', [
    ('DELETE FROM sessions', 'unauthorized'),
    ('UPDATE users SET disabled=1', 'unauthorized'),
    ("UPDATE clusters SET environment='staging'", 'authority_required'),
    ('UPDATE team_memberships SET active=0', 'not_found'),
    ('UPDATE deployment_targets SET retired_at=1', 'not_found'),
])
def test_current_session_user_scope_and_environment(scene, sql, code):
    with closing(scene.db.connect()) as conn, conn:
        conn.execute(sql)
    denied(scene, code)


@pytest.mark.parametrize('body', [
    {'reason': ' '}, {'reason': 'x'*2001}, {'expected_revision': True}, {'expected_revision': 0},
    {'actor_id': 'forged'}, {'evidence_refs': ['missing-step']}, {'idempotency_key': ''},
])
def test_input_and_foreign_references_do_not_write(scene, body):
    denied(scene, 'invalid_evidence_reference' if body.get('evidence_refs') else 'invalid_request', **body)


@pytest.mark.parametrize('owner', ['_executions', '_governed', '_phases', '_authorities'])
def test_missing_owner_fails_closed(scene, owner):
    setattr(scene.resolver, owner, None)
    assert denied(scene, 'resolution_owner_unavailable').status == 503


@pytest.mark.parametrize('table', ['manual_resolutions', 'incidents', 'admin_audit'])
def test_write_or_success_audit_failure_rolls_back_all_business(scene, table):
    s = scene
    operation = 'UPDATE' if table == 'incidents' else 'INSERT'
    condition = "WHEN NEW.result='success'" if table == 'admin_audit' else ''
    with closing(s.db.connect()) as conn, conn:
        conn.execute(f"CREATE TRIGGER fail_p4 BEFORE {operation} ON {table} {condition} "
                     "BEGIN SELECT RAISE(ABORT,'injected storage failure'); END")
    denied(s, 'resolution_owner_unavailable')
    with closing(s.db.connect()) as conn:
        assert conn.execute("SELECT result FROM admin_audit WHERE action='incident_manual_resolution' ORDER BY id DESC").fetchone()[0] == 'failed'


def test_immutable_record_replace_and_exact_link_are_enforced(scene):
    s = scene
    resolve(s)
    incident, records = state(s)
    with closing(s.db.connect()) as conn:
        for sql in ("UPDATE manual_resolutions SET reason='rewrite'", 'DELETE FROM manual_resolutions',
                    'INSERT OR REPLACE INTO manual_resolutions SELECT * FROM manual_resolutions',
                    'UPDATE incidents SET resolution_revision=999 WHERE manual_resolution_id IS NOT NULL'):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(sql)
            conn.rollback()
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
    assert state(s) == (incident, records)


def test_report_waits_for_terminal_then_freezes_manual_facts_at_resolution_revision(scene):
    s = scene
    result = resolve(s)
    reports = IncidentReports(s.db, clock=lambda: s.now[0])
    assert reports.get(s.incident, team_ids=None, actor_id=s.actor.actor_id)['draft'] is None
    with closing(s.db.connect()) as conn, conn:
        conn.execute("UPDATE investigations SET status='failed' WHERE id=?", (s.investigation,))
        conn.execute('UPDATE incidents SET revision=revision+1 WHERE id=?', (s.incident,))
    draft = reports.get(s.incident, team_ids=None, actor_id=s.actor.actor_id)['draft']
    assert draft['source_revision'] == 3
    assert draft['resolution_basis'] == 'manual_confirmation'
    assert draft['resolution_basis_record']['resolved_revision'] == result['resolved_revision'] == 2
    assert draft['facts']['manual_confirmation']['reason'] == s.body['reason']
    assert draft['facts']['ai_conclusion'] == 'AI 调查未产出有效结论'
    with pytest.raises(IncidentReportError):
        reports.update(s.incident, {'resolution_basis': 'signal_recovery'}, team_ids=None, actor_id=s.actor.actor_id)
    with closing(s.db.connect()) as conn:
        assert conn.execute('SELECT count(*) FROM incident_report_publications').fetchone()[0] == 0
        for column in ('resolution_basis_json', 'facts_json'):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(f"UPDATE incident_report_drafts SET {column}='{{}}'")
            conn.rollback()
    publication = reports.publish(s.incident, team_ids=None, actor_id=s.actor.actor_id)
    with closing(s.db.connect()) as conn:
        original = conn.execute('SELECT report_json FROM incident_report_publications').fetchone()[0]
    assert publication['resolution_basis_record'] == draft['resolution_basis_record']
    reports.get(s.incident, team_ids=None, actor_id=s.actor.actor_id)
    with closing(s.db.connect()) as conn:
        assert conn.execute('SELECT report_json FROM incident_report_publications').fetchone()[0] == original


def phase(s):
    """A real immutable Phase/Approval, with no dispatched operation."""
    from test_gateway_kubernetes_change_executions import _change
    with closing(s.db.connect()) as conn, conn:
        conn.execute("INSERT INTO change_requests(id,incident_id,actor_id,desired_outcome,context,idempotency_key,created_at,updated_at) "
            "VALUES ('change-1',?,?,'recover','','change-1',?,?)", (s.incident, s.actor.actor_id, s.now[0], s.now[0]))
        conn.execute("INSERT INTO change_plan_phases(id,change_request_id,sequence,status,approval_status,created_at,updated_at) "
            "VALUES ('phase-1','change-1',1,'awaiting_approval','approved',?,?)", (s.now[0], s.now[0]))
        conn.execute("INSERT INTO change_plan_revisions(id,change_request_id,phase_id,revision,status,plan_json,created_at) "
            "VALUES ('revision-1','change-1','phase-1',1,'validating',?,?)",
            (json.dumps({'summary': 'recover', 'changes': []}), s.now[0]))
        conn.execute("INSERT INTO kubernetes_phase_approvals(id,phase_id,revision_id,approver_id,authority_ids_json,idempotency_key,"
            "request_hash,reason,request_id,rollback_policy,target_confirmations_json,frozen_changes_json,dry_run_expires_at,approved_at,start_expires_at) "
            "VALUES ('approval-1','phase-1','revision-1',?,'[]','approval-1',?,'approved','approval-1','stop_only','[]',?,?,?,?)",
            (s.actor.actor_id, 'a'*64, json.dumps([{'ordinal': 1, 'canonical_change': _change(), 'dry_run_hash': 'd'*64}]),
             s.now[0]+300, s.now[0], s.now[0]+300))


def executor(s):
    from test_gateway_kubernetes_change_executions import ApprovalBoundary

    from apps.aiops_k8s_gateway.connector_commands import ConnectorCommands
    return KubernetesChangeExecutions(s.db, approvals=ApprovalBoundary(s.actor.actor_id),
        enrollments=SimpleNamespace(execution_connector_in=lambda conn, cluster: 'connector-prod'),
        commands=ConnectorCommands(s.db), clock=lambda: s.now[0], id_factory=lambda prefix: prefix+'-p4')


def start(s):
    return executor(s).start('change-1', phase_id='phase-1', actor_id=s.actor.actor_id,
        reason='explicit approved start', idempotency_key='start-p4', request_id='start-p4')


def test_resolve_expires_unstarted_phase_without_mutating_approval_and_start_denied(scene):
    from apps.aiops_k8s_gateway.kubernetes_change_executions import (
        KubernetesChangeExecutionError,
    )
    s = scene
    phase(s)
    with closing(s.db.connect()) as conn:
        approval = dict(conn.execute('SELECT * FROM kubernetes_phase_approvals').fetchone())
    resolve(s)
    with closing(s.db.connect()) as conn:
        assert dict(conn.execute('SELECT * FROM kubernetes_phase_approvals').fetchone()) == approval
        assert conn.execute("SELECT approval_status FROM change_plan_phases WHERE id='phase-1'").fetchone()[0] == 'expired'
        assert ChangePlanPhases.approval_context_in(conn, 'change-1') is None
        assert json.loads(conn.execute("SELECT payload_json FROM change_request_events WHERE type='change_request.phase_expired'").fetchone()[0])['reason'] == 'incident_manual_resolution'
    with pytest.raises(KubernetesChangeExecutionError, match='Resolved Incident'):
        start(s)
    with closing(s.db.connect()) as conn:
        assert conn.execute('SELECT count(*) FROM kubernetes_execution_grants').fetchone()[0] == 0


@pytest.mark.parametrize('blocker', ['queued', 'rollback', 'postcheck', 'unknown', 'step', 'missing_table'])
def test_phase_owner_checks_all_execution_paths(scene, blocker):
    s = scene
    phase(s)
    execution = start(s)
    with closing(s.db.connect()) as conn, conn:
        if blocker in {'rollback', 'postcheck', 'unknown'}:
            status = {'rollback': 'rolling_back', 'postcheck': 'post_check_failed', 'unknown': 'unknown_outcome'}[blocker]
            conn.execute('UPDATE kubernetes_change_executions SET status=?', (status,))
        if blocker == 'step':
            # Terminal parent alone cannot mask pending forward/rollback/post-check work.
            conn.execute("UPDATE kubernetes_change_executions SET status='failed',completed_at=?", (s.now[0],))
        if blocker == 'missing_table':
            conn.execute('ALTER TABLE kubernetes_change_reconciliations RENAME TO missing_reconciliations')
    failure = denied(s, 'resolution_owner_unavailable' if blocker == 'missing_table' else 'resolution_blocked')
    if blocker != 'missing_table':
        assert failure.blockers
    assert execution['id']


def test_same_write_transaction_serializes_start_and_resolution(scene):
    """Hold real writer lock, queue start, resolve first, then verify no grant can appear."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from apps.aiops_k8s_gateway.kubernetes_change_executions import (
        KubernetesChangeExecutionError,
    )
    s = scene
    phase(s)
    entered = Event()
    class SerializedBlockers:
        @staticmethod
        def resolution_blockers_in(conn, incident):
            # Start reaches its second, BEGIN IMMEDIATE transaction while resolve holds the writer lock.
            entered.set()
            return KubernetesChangeExecutions.resolution_blockers_in(conn, incident)
    s.resolver._executions = SerializedBlockers
    with ThreadPoolExecutor(max_workers=1) as pool:
        def waiting_start():
            assert entered.wait(5)
            return start(s)
        future = pool.submit(waiting_start)
        resolve(s)
        with pytest.raises(KubernetesChangeExecutionError):
            future.result(timeout=10)
    with closing(s.db.connect()) as conn:
        assert conn.execute('SELECT count(*) FROM kubernetes_change_executions').fetchone()[0] == 0


def test_references_are_incident_owned_canonical_and_replay_is_durable(scene):
    s = scene
    with closing(s.db.connect()) as conn, conn:
        for ordinal, step_id in enumerate(('z-step', 'a-step'), 1):
            conn.execute("INSERT INTO evidence_steps(id,investigation_id,sequence,purpose,source,scope_json,state,impact,"
                "evidence_references_json,observed_at,expires_at) VALUES (?,?,?,'observe','k8s','{}','succeeded','context','[]',?,?)",
                (step_id, s.investigation, ordinal, s.now[0], s.now[0]+300))
    first = resolve(s, evidence_refs=['z-step', 'a-step', 'z-step'])
    assert resolve(s, evidence_refs=['a-step', 'z-step']) == first
    assert json.loads(state(s)[1][0]['evidence_refs_json']) == ['a-step', 'z-step']


def test_report_rejects_wrong_exact_link_revision_or_unknown_cycle(scene):
    from apps.aiops_k8s_gateway.incident_report_facts import eligibility_in
    s = scene
    resolve(s)
    with closing(s.db.connect()) as conn, conn:
        conn.execute("UPDATE investigations SET status='failed' WHERE id=?", (s.investigation,))
        incident = dict(conn.execute('SELECT * FROM incidents WHERE id=?', (s.incident,)).fetchone())
        assert eligibility_in(conn, incident)[1] is None
        for changes in ({'manual_resolution_id': 'other'}, {'resolution_revision': 100}, {'resolution_cycle': 2},
                        {'cycle_id': None}, {'cycle_id': 2}):
            assert eligibility_in(conn, {**incident, **changes})[1] is not None
        conn.execute('DELETE FROM investigations WHERE id=?', ('nonexistent',))


@pytest.mark.parametrize('scope_change', [{'name': 'wrong-object'}, {'cluster_id': 'other-cluster'}, {'namespace': 'other-namespace'}])
def test_authority_must_cover_exact_target(scene, scope_change):
    s = scene
    with closing(s.db.connect()) as conn, conn:
        scope = {**s.authority['scope'], **scope_change}
        conn.execute('UPDATE kubernetes_change_authorities SET scope_json=? WHERE id=?',
                     (json.dumps(scope), s.authority['id']))
    denied(s, 'authority_required')


def test_platform_admin_without_authority_is_not_an_approver(scene):
    s = scene
    with closing(s.db.connect()) as conn, conn:
        conn.execute("INSERT INTO role_bindings(id,user_id,role,scope_type,created_at,updated_at) "
                     "VALUES ('admin-p4',?,'platform_administrator','platform',?,?)", (s.actor.actor_id, s.now[0], s.now[0]))
        conn.execute('DELETE FROM team_memberships')
        conn.execute('UPDATE kubernetes_change_authorities SET active=0')
    denied(s, 'authority_required')


def test_report_zero_investigations_not_ready(scene):
    from apps.aiops_k8s_gateway.incident_report_facts import eligibility_in
    s = scene
    resolve(s)
    with closing(s.db.connect()) as conn:
        incident = dict(conn.execute('SELECT * FROM incidents WHERE id=?', (s.incident,)).fetchone())
        # Preserve real parent history: qualification of another resolved Incident with zero Investigations.
        incident['id'] = 'no-investigations'
        assert eligibility_in(conn, incident)[1] == 'All Investigations must be terminal'


def test_terminal_execution_cannot_hide_missing_postcheck(scene):
    s = scene
    phase(s)
    start(s)
    with closing(s.db.connect()) as conn, conn:
        conn.execute("UPDATE kubernetes_change_executions SET status='succeeded',completed_at=?", (s.now[0],))
        conn.execute("UPDATE kubernetes_change_execution_steps SET status='succeeded',completed_at=?,result_json='{}'", (s.now[0],))
    failure = denied(s, 'resolution_blocked')
    assert any(item['owner'] == 'phase_step' for item in failure.blockers)


def test_phase_owner_allows_real_trusted_terminal_execution(tmp_path):
    from test_gateway_kubernetes_change_executions import (
        ApprovalBoundary,
        _execution_result,
        _executions,
        _store,
    )

    from aiops.contracts.connector_journal import terminal_journal_evidence
    from apps.aiops_k8s_gateway.connector_commands import ConnectorCommands
    db, actor = _store(tmp_path)
    owner = _executions(db, ApprovalBoundary(actor))
    owner.start('change-1', phase_id='phase-1', actor_id=actor, reason='approved', idempotency_key='start', request_id='start')
    command = owner.dispatch_next('connector-prod', 'cluster-prod', request_id='dispatch')
    commands = ConnectorCommands(db, clock=lambda: 1002.0)
    commands.start(command['id'], 'connector-prod', 'cluster-prod', command['lease_id'], start_handler=owner.record_started_in)
    result = _execution_result()
    commands.submit_result(command['id'], 'connector-prod', 'cluster-prod', command['lease_id'], result,
        journal_evidence=terminal_journal_evidence(command['id'], result, recorded_at=1002.0),
        request_id='result', result_handler=owner.record_result_in)
    with closing(db.connect()) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        assert owner.resolution_blockers_in(conn, 'incident-1') == []
        conn.execute("UPDATE kubernetes_change_executions SET rollback_policy='rollback_completed'")
        assert owner.resolution_blockers_in(conn, 'incident-1') == []
        conn.execute("UPDATE kubernetes_change_executions SET status='failed'")
        assert any(item['reason'] == 'conditional_rollback_unfinished'
                   for item in owner.resolution_blockers_in(conn, 'incident-1'))
