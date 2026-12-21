"""Policies public lifecycle, real authorization and durable atomic behavior."""
import sqlite3
from contextlib import closing

import pytest
from remediation_policy_fixtures import candidate, content, scene

from aiops.domain.identity import IdentityError
from apps.aiops_k8s_gateway import incident  # noqa: F401 - registered FK parent schema
from apps.aiops_k8s_gateway.remediation_policies import (
    Match,
    RemediationPolicies,
    RemediationPolicyError,
)
from apps.aiops_k8s_gateway.remediation_policy_schema import IDEMPOTENCY_SCHEMA_VERSION
from apps.aiops_k8s_gateway.resource_catalog import DiscoveryObservation
from apps.aiops_k8s_gateway.resource_types import ResourceTypes
from apps.aiops_k8s_gateway.tool_builtin_adapters import BUILTIN_ADAPTERS


@pytest.fixture
def state(tmp_path):
    return scene(tmp_path)


def current(state, policy):
    with closing(state.database.connect()) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        return state.owner.current_approval_in(conn, policy['id'], policy['revision'])


def match(state, value=None):
    with closing(state.database.connect()) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        return state.owner.match_in(conn, value or candidate())


def transition(state, policy, target):
    return state.owner.transition(policy['id'], state=target, expected_seq=state.owner.get(policy['id'])['seq'],
                                  session=state.fresh(), reason='tighten', request_id='transition')


def audit_result(state, request_id, action, result):
    rows = [row for row in state.audit.recent()
            if row['request_id'] == request_id and row['action'] == action]
    assert len(rows) == 1
    assert rows[0]['target_type'] == 'remediation-policy'
    assert rows[0]['result'] == result
    return rows[0]


def audit_rows(state):
    return {row['id']: row for row in state.audit.recent()}


def test_lifecycle_has_real_user_approval_but_enable_gate_remains_closed(state):
    policy = state.create()
    assert (policy['state'], policy['revision'], policy['seq']) == ('draft', 1, 1)
    assert match(state) == 'no_match'
    approval = state.approve(policy)
    assert approval['approver_id'] == state.users['approver']
    assert approval['authority_ids_json'] == [state.authority['id']]
    assert current(state, policy) == approval
    before = state.owner.get(policy['id'])
    with pytest.raises(RemediationPolicyError) as error:
        transition(state, policy, 'enabled')
    assert error.value.code == 'automation_unavailable'
    assert state.owner.get(policy['id']) == before
    audit_result(state, 'transition', 'policy_transition', 'automation_unavailable')
    disabled = transition(state, policy, 'disabled')
    assert disabled['state'] == 'disabled'
    assert state.owner.list() == [disabled]
    assert current(state, disabled) == approval


@pytest.mark.parametrize('scope_type', ['none', 'admin', 'object', 'service'])
def test_authority_cannot_be_implied_by_admin_object_or_service(state, scope_type):
    policy = state.create()
    if scope_type in {'object', 'service'}:
        if scope_type == 'object':
            scope = {'cluster_id': 'cluster', 'api_version': 'apps/v1', 'kind': 'Deployment',
                     'namespace': 'payments', 'name': 'checkout'}
        else:
            team = state.mutate('teams', {'name': 'Payments'})
            service = state.catalog.create_service(team_id=team['id'], name='Checkout', description='',
                actor_id=state.users['admin'], reason='fixture', request_id='service')
            scope = {'service_id': service['id']}
        state.grant('outsider', scope_type, scope)
    name = 'admin' if scope_type == 'admin' else 'outsider'
    before = state.owner.get(policy['id'])
    with pytest.raises(RemediationPolicyError) as error:
        state.approve(policy, name=name)
    assert error.value.code == 'authority_required'
    assert state.owner.get(policy['id']) == before
    row = audit_result(state, 'approve-policy', 'policy_approve', 'authority_required')
    assert row['actor_id'] == state.users[name]


def test_fresh_is_independent_for_each_revision_even_for_same_human(state):
    state.grant('admin')
    policy = state.create()
    def approve_without_reauth():
        return state.owner.approve(policy['id'], policy['revision'], policy['revisions'][-1]['content_hash'],
            idempotency_key='same-human', session=state.issued['admin'], reason='approve policy', request_id='same-human')
    with pytest.raises(RemediationPolicyError) as error:
        approve_without_reauth()
    assert error.value.code == 'fresh_auth_required'
    state.fresh()
    assert approve_without_reauth()['approver_id'] == state.users['admin']
    policy = state.owner.revise(policy['id'], content=content(), expected_revision=1,
        expected_seq=state.owner.get(policy['id'])['seq'], session=state.fresh(), reason='revision', request_id='revise')
    with pytest.raises(RemediationPolicyError) as error:
        state.owner.approve(policy['id'], 2, policy['revisions'][-1]['content_hash'], idempotency_key='revision2',
            session=state.issued['admin'], reason='approve policy', request_id='same-human')
    assert error.value.code == 'fresh_auth_required'


@pytest.mark.parametrize('loss,code', [('session', 'unauthorized'), ('expired', 'unauthorized'),
                                      ('user', 'unauthorized'), ('fresh', 'fresh_auth_required'),
                                      ('future_fresh', 'fresh_auth_required')])
def test_session_and_fresh_are_rechecked_before_new_or_idempotent_approval(state, loss, code):
    policy = state.create()
    approval = state.approve(policy)
    session = state.issued['approver']
    if loss == 'session':
        state.sessions.revoke(session.token)
    elif loss == 'expired':
        state.now[0] += state.sessions.ttl_seconds + 1
    elif loss == 'user':
        state.mutate('users', {'active': False}, state.users['approver'])
    elif loss == 'fresh':
        state.now[0] += 301
    else:
        state.now[0] -= 0.001
    before = state.owner.get(policy['id'])
    with pytest.raises(IdentityError) as error:
        state.owner.approve(policy['id'], 1, approval['content_hash'], idempotency_key='key',
            session=session, reason='approve policy', request_id='replay')
    assert error.value.code == code
    assert state.owner.get(policy['id']) == before
    audit_result(state, 'replay', 'policy_approve', code)


@pytest.mark.parametrize('change', ['policy', 'revision', 'hash', 'reason'])
def test_idempotency_same_actor_changed_intent_conflicts(state, change):
    policy = state.create()
    first = state.approve(policy)
    other = state.create()
    args = [other['id'] if change == 'policy' else policy['id'], 2 if change == 'revision' else 1,
            'b' * 64 if change == 'hash' else first['content_hash']]
    before = state.owner.list()
    with pytest.raises(RemediationPolicyError) as error:
        state.owner.approve(*args, idempotency_key='key', session=state.fresh('approver'),
            reason='different' if change == 'reason' else 'approve policy', request_id='changed-intent')
    assert error.value.code == 'idempotency_conflict'
    assert state.owner.list() == before


def test_idempotency_replay_is_not_a_renewal_and_actor_key_scope_is_independent(state):
    policy = state.create()
    approval = state.approve(policy)
    before = state.owner.get(policy['id'])
    assert state.approve(policy) == approval
    assert state.owner.get(policy['id']) == before
    state.grant('other')
    with pytest.raises(RemediationPolicyError) as error:
        state.approve(policy, name='other')
    assert error.value.code == 'policy_approval_exists'
    revoked = state.owner.revoke_approval(approval['id'], session=state.fresh('approver'), reason='withdraw', request_id='revoke')
    assert state.approve(policy) == revoked
    replacement = state.approve(policy, name='other')
    assert replacement['id'] != approval['id'] and replacement['approver_id'] == state.users['other']


@pytest.mark.parametrize('loss', ['environment', 'authority', 'user', 'outcome', 'type'])
def test_current_approval_checks_current_owner_facts_not_preserved_authority_ids(state, loss):
    policy = state.create()
    state.approve(policy)
    if loss == 'environment':
        state.environment('prod')
    elif loss == 'authority':
        state.authorities.update(state.authority['id'], active=False, actor_id=state.users['admin'],
                                 reason='withdraw', request_id='authority-revoke')
    elif loss == 'user':
        state.mutate('users', {'active': False}, state.users['approver'])
    elif loss == 'outcome':
        state.registry.transition('k8s_restart_outcome@1', state='revoked', expected_seq=2,
                                  session=state.fresh(), reason='withdraw', request_id='outcome')
    else:
        state.fresh()
        with closing(state.database.connect()) as conn:
            fresh = state.sessions.fresh_auth_reference_in(conn, state.issued['admin'], now=state.now[0])
        ResourceTypes(state.database).transition('k8s.deployment@1', state='disabled', expected_seq=3,
            actor_id=state.users['admin'], fresh_auth_ref=fresh, reason='withdraw', request_id='type')
    assert isinstance(current(state, policy), str)
    assert state.owner.get(policy['id'])['approvals'][0]['revoked_at'] is None


def test_environment_is_rechecked_at_approval_and_does_not_block_tightening(state):
    policy = state.create()
    state.environment('prod')
    with pytest.raises(RemediationPolicyError) as error:
        state.approve(policy)
    assert error.value.code == 'policy_environment_changed'
    assert transition(state, policy, 'disabled')['state'] == 'disabled'
    assert transition(state, policy, 'revoked')['state'] == 'revoked'


@pytest.mark.parametrize('who', ['approver', 'other', 'admin', 'outsider'])
def test_revoke_requires_actual_operator_and_tightening_survives_stale_environment(state, who):
    policy = state.create()
    approval = state.approve(policy)
    if who == 'other':
        state.grant('other')
    if who in {'admin', 'approver'}:
        state.environment('prod')
    before = state.owner.get(policy['id'])
    if who == 'outsider':
        with pytest.raises(RemediationPolicyError):
            state.owner.revoke_approval(approval['id'], session=state.fresh(who), reason='withdraw', request_id='revoke')
        assert state.owner.get(policy['id']) == before
    else:
        revoked = state.owner.revoke_approval(approval['id'], session=state.fresh(who), reason='withdraw', request_id='revoke')
        assert revoked['revoked_by'] == state.users[who]
        assert state.owner.get(policy['id'])['events'][-1]['actor_id'] == state.users[who]
        assert isinstance(current(state, policy), str)


def test_revise_disables_historical_enabled_and_never_reuses_old_approval(state):
    policy = state.create()
    state.approve(policy)
    before = state.historical_enabled(policy)
    revised_content = content()
    revised_content['trigger']['alertnames'] = ['AnotherAlert']
    revised = state.owner.revise(policy['id'], content=revised_content, expected_revision=1,
        expected_seq=before['seq'], session=state.fresh(), reason='new content', request_id='revise')
    assert revised['state'] == 'disabled' and revised['revision'] == 2
    assert revised['revisions'][0] == before['revisions'][0]
    assert revised['revisions'][1]['content_hash'] != revised['revisions'][0]['content_hash']
    assert current(state, revised) == 'policy_approval_required'
    with pytest.raises(RemediationPolicyError):
        state.owner.revise(policy['id'], content=content(), expected_revision=1, expected_seq=before['seq'],
            session=state.fresh(), reason='stale', request_id='stale')


def test_revoked_is_irreversible_for_all_public_writes(state):
    policy = state.create()
    approval = state.approve(policy)
    revoked = transition(state, policy, 'revoked')
    for operation in (
        lambda: transition(state, revoked, 'disabled'),
        lambda: state.approve(revoked, key='another'),
        lambda: state.owner.revise(policy['id'], content=content(), expected_revision=1,
            expected_seq=revoked['seq'], session=state.fresh(), reason='revive', request_id='revive'),
    ):
        with pytest.raises(RemediationPolicyError):
            operation()
        assert state.owner.get(policy['id']) == revoked
    with pytest.raises(RemediationPolicyError) as error:
        transition(state, revoked, 'enabled')
    assert error.value.code == 'automation_unavailable'
    state.owner.revoke_approval(approval['id'], session=state.fresh(), reason='withdraw', request_id='withdraw')
    assert state.owner.get(policy['id'])['state'] == 'revoked'


def test_current_approval_deadline_is_exact_and_old_session_is_not_required(state):
    value = content()
    value['valid_from'] = '2026-11-03T00:00:00.0000000000001Z'
    value['expires_at'] = '2026-11-03T00:00:01.0000000000001Z'
    policy = state.create(value)
    approval = state.approve(policy)
    state.sessions.revoke(state.issued['approver'].token)
    state.now[0] = 1793664000.0
    assert current(state, policy) == 'policy_not_current'
    state.now[0] += 1
    assert current(state, policy) == approval
    state.now[0] += 0.001
    assert current(state, policy) == 'policy_not_current'


@pytest.mark.parametrize('change', ['environment', 'source', 'alert', 'namespace', 'action', 'service'])
def test_match_exact_metadata_and_optional_service_narrowing(state, change):
    value = content()
    value['trigger']['service_ids'] = ['service']
    policy = state.create(value)
    approval = state.approve(policy)
    state.historical_enabled(policy)
    target = candidate()
    target['service_id'] = 'service'
    assert match(state, target) == Match(policy['id'], 1, approval['id'])
    if change == 'environment':
        target['environment'] = 'prod'
    elif change == 'source':
        target['alert_source']['auth_revision'] = 2
    elif change == 'alert':
        target['alertname'] = 'Other'
    elif change == 'namespace':
        target['identity']['namespace'] = 'other'
    elif change == 'action':
        target['action']['tool_revision'] = 'other@1'
    else:
        target['service_id'] = None
    assert match(state, target) == 'no_match'


def test_match_ambiguous_is_audited_without_picking_priority(state):
    for key in ('one', 'two'):
        policy = state.create()
        state.approve(policy, key=key)
        state.historical_enabled(policy)
    assert match(state) == 'ambiguous_policy'
    row = audit_result(state, 'match-request', 'policy_match', 'ambiguous_policy')
    assert row['actor_id'] is None


def test_failure_receipt_is_system_owned_and_late_old_receipt_never_disables_new_revision(state):
    policy = state.create()
    state.approve(policy)
    state.historical_enabled(policy)
    def failure():
        with closing(state.database.connect()) as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            return state.owner.disable_after_failure_in(conn, policy_id=policy['id'], execution_id='execution-1',
                reason='failure_budget_exhausted', now=state.now[0])
    disabled = failure()
    assert disabled['state'] == 'disabled'
    event = disabled['events'][-1]
    assert event['actor_type'] == 'system' and event['actor_id'] is None and event['fresh_auth_ref'] is None
    assert 'execution_id' not in event
    row = audit_result(state, 'execution:execution-1', 'policy_failure', 'success')
    assert row['actor_id'] is None and row['after']['failure_execution_id'] == 'execution-1'
    audit = audit_rows(state)
    assert failure() == disabled
    assert audit_rows(state) == audit
    revised = state.owner.revise(policy['id'], content=content(), expected_revision=1, expected_seq=disabled['seq'],
        session=state.fresh(), reason='new revision', request_id='new-revision')
    state.approve(revised, key='revision2')
    enabled = state.historical_enabled(revised)
    audit = audit_rows(state)
    assert failure() == enabled
    assert state.owner.get(policy['id'])['state'] == 'enabled'
    assert audit_rows(state) == audit


@pytest.mark.parametrize('point', ['approval', 'event', 'audit', 'request'])
def test_atomic_approval_event_and_audit_failure_rolls_back_whole_public_result(state, point):
    policy = state.create()
    before = state.owner.get(policy['id'])
    audit = audit_rows(state)
    table = {'approval': 'remediation_policy_approvals', 'event': 'remediation_policy_events',
             'audit': 'admin_audit', 'request': 'remediation_policy_requests'}[point]
    with closing(state.database.connect()) as conn, conn:
        conn.execute('CREATE TRIGGER fail_policy BEFORE INSERT ON ' + table +
                     " BEGIN SELECT RAISE(ABORT,'controlled policy failure'); END")
    with pytest.raises(sqlite3.DatabaseError):
        state.approve(policy)
    assert state.owner.get(policy['id']) == before
    after_audit = audit_rows(state)
    assert {key: row for key, row in after_audit.items() if key in audit} == audit
    added = [row for key, row in after_audit.items() if key not in audit]
    if point == 'audit':
        assert added == []  # The same trigger also denies independent failure audit.
    else:
        assert len(added) == 1
        assert added[0]['action'] == 'policy_approve' and added[0]['result'] == 'policy_write_failed'
        assert added[0]['request_id'] == 'approve-policy'
        assert added[0]['before'] is None and added[0]['after'] is None
    with closing(state.database.connect()) as conn, conn:
        conn.execute('DROP TRIGGER fail_policy')
    assert state.approve(policy)['content_hash'] == before['revisions'][0]['content_hash']


def test_content_hash_and_revision_echo_are_required_for_new_approval(state):
    policy = state.create()
    for revision, digest in ((1, 'b'*64), (2, policy['revisions'][0]['content_hash'])):
        with pytest.raises(RemediationPolicyError) as error:
            state.approve(policy, revision=revision, digest=digest)
        assert error.value.code == 'policy_revision_changed'
    assert state.owner.get(policy['id']) == policy


@pytest.mark.parametrize('operation', ['create', 'revise', 'revoke', 'transition', 'failure'])
def test_atomic_other_policy_writes_and_system_failure_do_not_leave_partial_state(state, operation):
    policy = state.create()
    approval = state.approve(policy)
    policy = state.historical_enabled(policy)
    before = state.owner.list()
    audit = audit_rows(state)
    with closing(state.database.connect()) as conn, conn:
        conn.execute("CREATE TRIGGER fail_policy_write BEFORE INSERT ON admin_audit "
                     "BEGIN SELECT RAISE(ABORT,'controlled audit failure'); END")
    def failure():
        with closing(state.database.connect()) as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            state.owner.disable_after_failure_in(conn, policy_id=policy['id'], execution_id='execution',
                reason='failure_budget_exhausted', now=state.now[0])
    calls = {
        'create': lambda: state.create(),
        'revise': lambda: state.owner.revise(policy['id'], content=content(), expected_revision=1,
            expected_seq=policy['seq'], session=state.fresh(), reason='revise', request_id='revise'),
        'revoke': lambda: state.owner.revoke_approval(approval['id'], session=state.fresh(),
            reason='withdraw', request_id='withdraw'),
        'transition': lambda: transition(state, policy, 'disabled'),
        'failure': failure,
    }
    with pytest.raises(sqlite3.DatabaseError):
        calls[operation]()
    assert state.owner.list() == before
    assert audit_rows(state) == audit


def test_namespace_approval_replay_cannot_bypass_new_environment_or_revoked_authority(state):
    policy = state.create()
    state.approve(policy)
    state.environment('prod')
    with pytest.raises(RemediationPolicyError) as error:
        state.approve(policy)
    assert error.value.code == 'policy_environment_changed'
    state.environment('test')
    state.authorities.update(state.authority['id'], active=False, actor_id=state.users['admin'],
                             reason='withdraw', request_id='withdraw')
    with pytest.raises(RemediationPolicyError) as error:
        state.approve(policy)
    assert error.value.code == 'authority_required'


def reopened_owner(state):
    return RemediationPolicies(state.database, matching_namespace_ids_in=state.authorities.matching_namespace_ids_in,
        cluster_environment_in=state.enrollments.cluster_environment_in, tool_get_in=state.registry.get_in,
        type_get_in=ResourceTypes.get_in, evidence_readers=BUILTIN_ADAPTERS, audit=state.audit,
        clock=lambda: state.now[0], id_factory=lambda prefix: prefix+'-reopened')


def keyed_operation(state, operation):
    policy = state.create()
    approval = state.approve(policy)
    current_policy = state.owner.get(policy['id'])
    def call(*, key='new-key', reason='keyed operation'):
        context = dict(session=state.fresh(), reason=reason, request_id='keyed-'+operation, idempotency_key=key)
        if operation == 'create':
            return state.owner.create(content=content(), **context)
        if operation == 'revise':
            return state.owner.revise(policy['id'], content=content(), expected_revision=1,
                                      expected_seq=current_policy['seq'], **context)
        if operation == 'transition':
            return state.owner.transition(policy['id'], state='disabled', expected_seq=current_policy['seq'], **context)
        return state.owner.revoke_approval(approval['id'], **context)
    return call


@pytest.mark.parametrize('operation', ['create', 'revise', 'transition', 'revoke'])
def test_keyed_writes_survive_new_owner_and_reject_changed_intent(state, operation):
    call = keyed_operation(state, operation)
    first = call()
    before, audits = state.owner.list(), state.audit.recent()
    state.owner = reopened_owner(state)
    assert call() == first
    assert state.owner.list() == before and state.audit.recent() == audits
    with pytest.raises(RemediationPolicyError) as error:
        call(reason='different intent')
    assert error.value.code == 'idempotency_conflict'
    assert state.owner.list() == before


@pytest.mark.parametrize('operation', ['create', 'revise', 'transition', 'revoke'])
def test_keyed_request_failure_is_atomic_with_policy_and_success_audit(state, operation):
    call = keyed_operation(state, operation)
    before = state.owner.list()
    with closing(state.database.connect()) as conn, conn:
        conn.execute("CREATE TRIGGER fail_request BEFORE INSERT ON remediation_policy_requests "
                     "BEGIN SELECT RAISE(ABORT,'controlled request failure'); END")
    with pytest.raises(sqlite3.DatabaseError):
        call()
    assert state.owner.list() == before
    rows = [r for r in state.audit.recent() if r['request_id'] == 'keyed-'+operation]
    assert len(rows) == 1 and rows[0]['result'] == 'policy_write_failed'
    with closing(state.database.connect()) as conn, conn:
        conn.execute('DROP TRIGGER fail_request')
    assert call()


def test_key_is_bound_to_actor_operation_and_historical_approval(state):
    created = state.owner.create(content=content(), session=state.fresh(), reason='draft',
                                 request_id='keyed-create', idempotency_key='shared')
    before = state.owner.get(created['id'])
    with pytest.raises(RemediationPolicyError) as error:
        state.owner.transition(created['id'], state='disabled', expected_seq=1, session=state.fresh(),
                               reason='draft', request_id='conflict', idempotency_key='shared')
    assert error.value.code == 'idempotency_conflict'
    state.grant('admin')
    with pytest.raises(RemediationPolicyError) as error:
        state.owner.approve(created['id'], 1, created['revisions'][0]['content_hash'], session=state.fresh(),
                            reason='draft', request_id='conflict', idempotency_key='shared')
    assert error.value.code == 'idempotency_conflict'
    assert state.owner.get(created['id']) == before
    # Historical approvals need no migration/backfill to reserve their key.
    approved = state.approve(created)
    with closing(state.database.connect()) as conn, conn:
        # Model a genuine pre90 row by removing only its new ledger entry.
        conn.execute('DROP TRIGGER remediation_policy_requests_no_delete')
        conn.execute('DELETE FROM remediation_policy_requests WHERE actor_id=?', (state.users['approver'],))
    state.mutate('role-bindings', {'user_id': state.users['approver'], 'role': 'platform_administrator', 'scope_type': 'platform'})
    with pytest.raises(RemediationPolicyError) as error:
        state.owner.create(content=content(), session=state.fresh('approver'), reason='draft',
                           request_id='conflict', idempotency_key=approved['idempotency_key'])
    assert error.value.code == 'idempotency_conflict'


@pytest.mark.parametrize('loss', ['session', 'fresh', 'admin'])
def test_management_replay_rechecks_current_authentication_and_admin(state, loss):
    session = state.fresh()
    kwargs = dict(content=content(), session=session, reason='draft', request_id='keyed', idempotency_key='keyed')
    state.owner.create(**kwargs)
    before = state.owner.list()
    if loss == 'session':
        state.sessions.revoke(session.token)
    elif loss == 'fresh':
        state.now[0] += 301
    else:
        row = next(r for r in state.identity.state()['role_bindings'] if r['user_id'] == state.users['admin'])
        # Keep a second administrator so the identity owner's last-admin guard is respected.
        state.mutate('role-bindings', {'user_id': state.users['other'], 'role': 'platform_administrator', 'scope_type': 'platform'})
        state.mutate('role-bindings', {'active': False}, row['id'])
        # Identity updates revoke old sessions. A newly issued session with
        # the old Actor snapshot must still fail today's administrator check.
        kwargs['session'] = state.sessions.issue(session.actor)
        state.sessions.mark_fresh(kwargs['session'].token)
    with pytest.raises(IdentityError) as error:
        state.owner.create(**kwargs)
    assert error.value.code == {'session': 'unauthorized', 'fresh': 'fresh_auth_required', 'admin': 'forbidden'}[loss]
    assert state.owner.list() == before


def reader_target(state):
    team = state.mutate('teams', {'name': 'Reader Team'})
    membership = state.mutate('team-memberships', {'user_id': state.users['other'], 'team_id': team['id']})
    role = state.mutate('role-bindings', {'user_id': state.users['other'], 'role': 'sre', 'scope_type': 'team', 'scope_id': team['id']})
    candidate_row = state.catalog.refresh_discovery('cluster', [DiscoveryObservation(
        namespace='payments', workload_kind='Deployment', workload_name='checkout')])[0]
    service = state.catalog.create_service(team_id=team['id'], name='Read Target', description='',
        actor_id=state.users['admin'], reason='fixture', request_id='service')
    state.catalog.confirm_binding(candidate_id=candidate_row['id'], service_id=service['id'],
        actor_id=state.users['admin'], reason='fixture', request_id='binding')
    return membership, role


def test_session_reads_filter_each_revision_and_live_catalog_visibility(state):
    policy = state.create()
    membership, _ = reader_target(state)
    reader = state.issued['other']
    assert state.owner.get(policy['id'], session=reader) == policy
    assert state.owner.list(session=state.issued['outsider']) == []
    assert state.owner.get(policy['id'], session=state.issued['admin']) == policy
    assert state.owner.list(session=state.issued['approver']) == []  # Authority alone is no read grant.
    state.now[0] += 301
    assert state.owner.get(policy['id'], session=reader) == policy  # Reads need no fresh-auth.
    state.environment('prod')
    assert state.owner.list(session=reader) == []
    state.environment('test')
    new_content = content()
    new_content['target_selector']['match']['namespace'] = 'other-namespace'
    state.owner.revise(policy['id'], content=new_content, expected_revision=1, expected_seq=1,
                       session=state.fresh(), reason='move selector', request_id='revise')
    assert state.owner.list(session=reader) == []
    with pytest.raises(RemediationPolicyError) as error:
        state.owner.get(policy['id'], session=reader)
    assert error.value.code == 'policy_not_found'
    historical = state.owner.get(policy['id'], session=reader, revision=1)
    assert historical['revisions'] == policy['revisions'] and historical['revision'] == 1
    state.mutate('team-memberships', {'active': False}, membership['id'])
    with pytest.raises(IdentityError) as error:
        state.owner.get(policy['id'], session=reader, revision=1)
    assert error.value.code == 'unauthorized'
    reader = state.sessions.issue(reader.actor)
    with pytest.raises(RemediationPolicyError) as error:
        state.owner.get(policy['id'], session=reader, revision=1)
    assert error.value.code == 'policy_not_found'
    for session in (None, state.issued['outsider']):
        state.sessions.revoke(state.issued['outsider'].token)
        with pytest.raises(IdentityError) as error:
            state.owner.list(session=session)
        assert error.value.code == 'unauthorized'


def test_migration90_preserves83_and_request_facts_are_immutable(state):
    keyed_operation(state, 'create')()
    with closing(state.database.connect()) as conn, conn:
        assert IDEMPOTENCY_SCHEMA_VERSION == 90
        assert {83, 90} <= {r[0] for r in conn.execute('SELECT version FROM schema_migrations')}
        before = [tuple(r) for r in conn.execute('SELECT * FROM remediation_policy_requests')]
        for sql in ('UPDATE remediation_policy_requests SET operation=operation',
                    'DELETE FROM remediation_policy_requests',
                    'INSERT OR REPLACE INTO remediation_policy_requests SELECT * FROM remediation_policy_requests'):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(sql)
            assert [tuple(r) for r in conn.execute('SELECT * FROM remediation_policy_requests')] == before


@pytest.mark.parametrize('failure', [None, 'sql', 'version'])
def test_migration90_upgrade_is_atomic_and_preserves_existing_policies(tmp_path, monkeypatch, failure):
    from apps.aiops_k8s_gateway import gateway_db
    sql = gateway_db._MIGRATIONS[90]
    with monkeypatch.context() as old:
        old.delitem(gateway_db._MIGRATIONS, 90)
        state = scene(tmp_path)
        policy = state.create()  # The accepted unkeyed owner Interface still works before90.
        before = state.owner.list()
    if failure == 'version':
        with closing(sqlite3.connect(state.database.db_path)) as conn, conn:
            conn.execute("CREATE TRIGGER deny90 BEFORE INSERT ON schema_migrations WHEN NEW.version=90 "
                         "BEGIN SELECT RAISE(ABORT,'controlled version failure'); END")
    if failure:
        with monkeypatch.context() as broken:
            if failure == 'sql':
                broken.setitem(gateway_db._MIGRATIONS, 90, sql+'\nSELECT missing_policy_request_column;')
            with pytest.raises(sqlite3.DatabaseError):
                state.database.connect()
        with closing(sqlite3.connect(state.database.db_path)) as conn, conn:
            assert conn.execute("SELECT name FROM sqlite_master WHERE name='remediation_policy_requests'").fetchone() is None
            assert conn.execute('SELECT version FROM schema_migrations WHERE version=90').fetchone() is None
            if failure == 'version':
                conn.execute('DROP TRIGGER deny90')
    for _ in range(2):
        assert state.owner.list() == before
        with closing(state.database.connect()) as conn:
            assert conn.execute('SELECT count(*) FROM schema_migrations WHERE version=90').fetchone()[0] == 1
            assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
    assert state.owner.transition(policy['id'], state='disabled', expected_seq=1, session=state.fresh(),
        reason='tighten', request_id='keyed', idempotency_key='after-upgrade')['state'] == 'disabled'


def test_execution_policy_projection_uses_caller_transaction_and_does_not_authorize(state):
    policy = state.create()
    before = state.owner.get(policy['id'])
    with closing(state.database.connect()) as conn, conn:
        with pytest.raises(RemediationPolicyError) as denial:
            state.owner.execution_policy_in(conn, policy['id'], 1)
        assert denial.value.code == 'transaction_required'
        conn.execute('BEGIN IMMEDIATE')
        projected = state.owner.execution_policy_in(conn, policy['id'], 1)
        assert projected == {'policy_id': policy['id'], 'revision': 1, 'state': 'draft',
            'content': before['revisions'][0]['content_json'], 'content_hash': before['revisions'][0]['content_hash']}
        assert projected['content']['limits']['failure_budget'] == 1
        assert isinstance(state.owner.current_approval_in(conn, policy['id'], 1), str)
        with pytest.raises(RemediationPolicyError) as denial:
            state.owner.execution_policy_in(conn, policy['id'], 2)
        assert denial.value.code == 'policy_revision_changed'
    assert state.owner.get(policy['id']) == before
    transition(state, policy, 'disabled')
    with closing(state.database.connect()) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        assert state.owner.execution_policy_in(conn, policy['id'], 1)['state'] == 'disabled'
