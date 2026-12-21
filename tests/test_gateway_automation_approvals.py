"""Actions schema, real current-reader authorization and immutable public views."""
from contextlib import closing
import json
import sqlite3

import pytest

from apps.aiops_k8s_gateway import gateway_db
from apps.aiops_k8s_gateway.governed_action_schema import SCHEMA_VERSION
from apps.aiops_k8s_gateway.governed_actions import GovernedActionError
from governed_action_fixtures import TABLES, state, records, historical, parents, insert, snapshot, corrupt, digest, observed_history


@pytest.fixture
def setup(tmp_path):
    return state(tmp_path)


def test_get_list_revalidates_current_reader(setup):
    value = historical(setup)
    before = snapshot(setup)
    result = setup.actions.get('gx-1', session=setup.issued['other'])
    assert result['execution'] == value['GovernedExecution']
    assert result['approval']['approver_id'] == setup.users['approver']
    assert result['approval']['initiator_user_id'] is None
    for kind, key in [('executions', None), ('resource_freezes', 'ResourceFreeze'), ('manual_gates', 'ManualDispositionGate')]:
        found = setup.actions.list(session=setup.issued['other'], kind=kind)
        assert found == ([result] if key is None else [value[key]])
        for user in ('admin', 'approver', 'outsider'):
            assert setup.actions.list(session=setup.issued[user], kind=kind) == []
    assert snapshot(setup) == before
    with pytest.raises(GovernedActionError, match='not_found'):
        setup.actions.get('gx-1', session=setup.issued['outsider'])
    with closing(setup.database.connect()) as conn, conn:
        conn.execute('UPDATE team_memberships SET active=0 WHERE id=?', (setup.membership['id'],))
    assert setup.actions.list(session=setup.issued['other']) == []


@pytest.mark.parametrize('sql', ["DELETE FROM sessions", "UPDATE users SET disabled=1"])
def test_empty_lists_require_current_active_session(setup, sql):
    with closing(setup.database.connect()) as conn, conn:
        conn.execute(sql)
    for kind in ('executions', 'resource_freezes', 'manual_gates'):
        with pytest.raises(GovernedActionError, match='unauthorized'):
            setup.actions.list(session=setup.issued['other'], kind=kind)


@pytest.mark.parametrize('patch', [
    {'approver_id': 'other-real-user'}, {'policy_revision': 2}, {'policy_content_hash': '0'*64},
    {'approval_source': 'user'}, {'initiator_type': 'user'},
    {'initiator_type': 'user', 'initiator_user_id': 'other-real-user', 'initiator_id': 'different'},
    {'initiator_user_id': 'other-real-user'}, {'initiator_type': 'service'}, {'approver_id': 'missing-user'},
])
def test_policy_approval_user_and_initiator_constraints(setup, patch):
    values = records(setup)
    patch = {k: setup.users['other'] if v == 'other-real-user' else v for k, v in patch.items()}
    values['GovernedApproval'].update(patch)
    before = snapshot(setup)
    with pytest.raises(sqlite3.IntegrityError):
        historical(setup, values)
    assert snapshot(setup) == before


def test_real_user_initiator_and_no_phase_rows(setup):
    values = records(setup)
    values['GovernedApproval'].update(initiator_type='user', initiator_id=setup.users['other'], initiator_user_id=setup.users['other'])
    before = snapshot(setup)
    historical(setup, values)
    after = snapshot(setup)
    for table in ('connector_commands', 'change_requests', 'kubernetes_phase_approvals'):
        assert after.get(table) == before.get(table)
    assert setup.actions.get('gx-1', session=setup.issued['other'])['approval']['initiator_id'] == setup.users['other']


@pytest.mark.parametrize('missing', ['GovernedApproval', 'GovernedExecution', 'GovernedGrant', 'GovernedEvent'])
def test_deferred_execution_approval_grant_relations(setup, missing):
    values = records(setup)
    with pytest.raises(sqlite3.IntegrityError):
        with closing(setup.database.connect()) as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            parents(conn, values)
            for name in ('GovernedApproval', 'GovernedExecution', 'GovernedGrant', 'GovernedEvent'):
                if name != missing:
                    insert(conn, TABLES[name], values[name])
    assert setup.actions.list(session=setup.issued['other']) == []


@pytest.mark.parametrize('kind,field,new', [
    ('GovernedGrant', 'action_hash', 'b'*64), ('GovernedGrant', 'cluster_id', 'missing'),
    ('GovernedExecution', 'policy_approval_id', 'missing'), ('GovernedExecution', 'target_id', 'missing'),
    ('GovernedExecution', 'investigation_id', 'missing'), ('GovernedEvent', 'actor_id', 'missing'),
    ('GovernedEvent', 'seq', 3), ('ResourceFreeze', 'resource_key', 'c'*64),
])
def test_rejects_cross_record_references(setup, kind, field, new):
    values = records(setup)
    values[kind][field] = new
    with pytest.raises(sqlite3.IntegrityError):
        historical(setup, values, parent_values=records(setup))


def test_immutable_facts_and_no_replace(setup):
    values = historical(setup)
    before = snapshot(setup)
    for name in ('GovernedApproval', 'GovernedExecution', 'GovernedGrant', 'GovernedEvent', 'ResourceFreeze', 'ManualDispositionGate'):
        table = TABLES[name]
        with closing(setup.database.connect()) as conn:
            for verb in ('INSERT OR REPLACE', 'REPLACE'):
                with pytest.raises(sqlite3.IntegrityError):
                    insert(conn, table, values[name], verb)
                conn.rollback()
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(f'DELETE FROM {table}')
            conn.rollback()
    with closing(setup.database.connect()) as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE governed_approvals SET initiator_id='changed'")
    assert snapshot(setup) == before


def test_event_projection_and_once_only_updates(setup):
    values = historical(setup)
    with closing(setup.database.connect()) as conn, conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE governed_resource_freezes SET released_at='2026-11-02T00:01:00Z'")
        conn.execute("UPDATE governed_execution_grants SET revoked_at='2026-11-02T00:00:01Z',revoke_reason='closed'")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE governed_execution_grants SET revoked_at=NULL,revoke_reason=NULL")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE governed_execution_grants SET consumed_at='2026-11-02T00:00:02Z'")
    with pytest.raises(sqlite3.IntegrityError):
        with closing(setup.database.connect()) as conn, conn:
            conn.execute("UPDATE governed_executions SET seq=2,status='cancelled'")
    assert setup.actions.get('gx-1', session=setup.issued['other'])['execution']['seq'] == 1


@pytest.mark.parametrize('fraction', ['', '.1', '.12345678901234567890123456789012345678'])
def test_exact_ttl_all_fractional_digits_and_zero_offset(setup, fraction):
    values = records(setup)
    values['GovernedGrant'].update(issued_at='2026-12-31T23:59:59'+fraction+'+00:00', expires_at='2027-01-01T00:00:59'+fraction+'Z')
    historical(setup, values)
    assert setup.actions.get('gx-1', session=setup.issued['other'])['grant'] == values['GovernedGrant']


@pytest.mark.parametrize('expiry', ['2026-11-02T00:00:59.999999999999999999999999Z', '2026-11-02T00:01:00.000000000000000000000001Z'])
def test_grant_ttl_rejects_submicrosecond_difference(setup, expiry):
    values = records(setup)
    values['GovernedGrant']['expires_at'] = expiry
    with pytest.raises(sqlite3.IntegrityError):
        historical(setup, values)


@pytest.mark.parametrize('kind', ['executions', 'resource_freezes', 'manual_gates'])
def test_read_projection_checks_every_dto_without_authorizing(setup, kind):
    historical(setup)
    corrupt(setup, 'governed_executions', 'frozen_action_json=?', ('{bad-json',))
    # Hidden damaged history is filtered before decode in every list.
    assert setup.actions.list(session=setup.issued['outsider'], kind=kind) == []
    with pytest.raises(GovernedActionError, match='governed_record_invalid'):
        setup.actions.list(session=setup.issued['other'], kind=kind)
    with pytest.raises(GovernedActionError, match='not_found'):
        setup.actions.get('gx-1', session=setup.issued['outsider'])


@pytest.mark.parametrize('table,assignment,value', [
    ('governed_resource_freezes', 'resource_key=?', 'b'*64),
    ('governed_manual_gates', 'resource_key=?', 'b'*64),
    ('governed_execution_grants', 'cluster_id=?', 'wrong-cluster'),
    ('governed_executions', 'target_id=?', 'wrong-target'),
])
def test_all_collections_reject_visible_cross_target_relationships(setup, table, assignment, value):
    historical(setup)
    if table == 'governed_executions':
        value, _ = another_target(setup, hidden=False)
    corrupt(setup, table, assignment, (value,))
    for kind in ('executions', 'resource_freezes', 'manual_gates'):
        # Both targets exist and are visible; mismatch cannot be hidden by filtering.
        with pytest.raises(GovernedActionError, match='governed_record_invalid'):
            setup.actions.list(session=setup.issued['other'], kind=kind)


@pytest.mark.parametrize('failure', [None, 'sql', 'version'])
def test_migration_upgrade_reopen_and_atomic_failure(tmp_path, monkeypatch, failure):
    assert SCHEMA_VERSION == 85
    migration = gateway_db._MIGRATIONS[85]
    with monkeypatch.context() as old:
        old.setattr(gateway_db, '_MIGRATIONS', {n: sql for n, sql in gateway_db._MIGRATIONS.items() if n < 85})
        setup = state(tmp_path)
        with closing(setup.database.connect()) as conn:
            tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' AND name!='schema_migrations'")]
            before = {table: [tuple(row) for row in conn.execute(f'SELECT * FROM {table}')] for table in tables}
    if failure == 'version':
        with closing(sqlite3.connect(setup.database.db_path)) as conn, conn:
            conn.execute("CREATE TRIGGER deny_85 BEFORE INSERT ON schema_migrations WHEN NEW.version=85 BEGIN SELECT RAISE(ABORT,'controlled'); END")
    if failure:
        with monkeypatch.context() as broken:
            if failure == 'sql':
                broken.setitem(gateway_db._MIGRATIONS, 85, migration+';SELECT missing_column;')
            with pytest.raises(sqlite3.DatabaseError):
                setup.database.connect()
        with closing(sqlite3.connect(setup.database.db_path)) as conn, conn:
            assert conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name IN ('governed_approvals','governed_executions','governed_execution_grants','governed_execution_events','governed_resource_freezes','governed_outcome_checks','governed_dispositions','governed_manual_gates')").fetchall() == []
            assert conn.execute('SELECT version FROM schema_migrations WHERE version=85').fetchone() is None
            if failure == 'version':
                conn.execute('DROP TRIGGER deny_85')
    for _ in range(2):
        with closing(setup.database.connect()) as conn:
            assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
            assert conn.execute('PRAGMA foreign_keys').fetchone()[0] == 1
            assert conn.execute('SELECT count(*) FROM schema_migrations WHERE version=85').fetchone()[0] == 1
            assert {table: [tuple(row) for row in conn.execute(f'SELECT * FROM {table}')] for table in tables} == before


def test_complete_eight_dtos_metadata_is_not_authority_or_a_stop(setup):
    values = observed_history(setup)
    before = snapshot(setup)
    result = setup.actions.get('gx-1', session=setup.issued['other'])
    assert result['outcome_checks'] == [values['OutcomeCheck']]
    assert result['disposition'] == values['OutcomeDisposition']
    assert result['execution']['status'] == 'unknown_outcome'
    assert result['resource_freezes'][0]['released_at'] is None
    assert result['manual_gates'][0]['resolved_at'] is None
    for name in ('OutcomeCheck', 'OutcomeDisposition'):
        with closing(setup.database.connect()) as conn:
            for sql in (f'DELETE FROM {TABLES[name]}', f'UPDATE {TABLES[name]} SET id=id'):
                with pytest.raises(sqlite3.IntegrityError): conn.execute(sql)
                conn.rollback()
            with pytest.raises(sqlite3.IntegrityError): insert(conn, TABLES[name], values[name], 'INSERT OR REPLACE')
    assert setup.actions.list(session=setup.issued['outsider']) == []
    assert snapshot(setup) == before


@pytest.mark.parametrize('damage', ['receipt_missing', 'nested_receipt', 'grant', 'hash', 'unproven_basis'])
def test_outcome_check_receipt_and_relationships_fail_closed(setup, damage):
    values = observed_history(setup, disposition=False)
    check = values['OutcomeCheck']
    if damage in ('receipt_missing', 'nested_receipt'):
        check['command_receipt_ref'] = None
        if damage == 'nested_receipt': check['cessation_json']['receipt_ref'] = 'not-a-contract-field'
    elif damage == 'grant': check['cessation_json']['grant_id'] = 'another-grant'
    elif damage == 'hash': check['content_hash'] = '0'*64
    else: check['cessation_json']['status'] = 'unproven'
    if damage != 'hash': check['content_hash'] = digest({k:v for k,v in check.items() if k!='content_hash'})
    corrupt(setup, 'governed_outcome_checks', 'command_receipt_ref=?,cessation_json=?,content_hash=?',
        (check['command_receipt_ref'], json.dumps(check['cessation_json']), check['content_hash']))
    for kind in ('executions', 'resource_freezes', 'manual_gates'):
        assert setup.actions.list(session=setup.issued['outsider'], kind=kind) == []
        with pytest.raises(GovernedActionError, match='governed_record_invalid'):
            setup.actions.list(session=setup.issued['other'], kind=kind)


def another_target(setup, *, hidden):
    from apps.aiops_k8s_gateway.resource_catalog import DiscoveryObservation
    team = setup.mutate('teams', {'name': 'Hidden', 'description': ''}) if hidden else setup.team
    service = setup.catalog.create_service(team_id=team['id'], name='Other', description='',
        actor_id=setup.users['admin'], reason='owned target', request_id='other-service')
    identity = {'cluster_id':'cluster','namespace':'payments','workload_kind':'Deployment','workload_name':'other'}
    candidates = setup.catalog.refresh_discovery('cluster', [DiscoveryObservation(
        namespace='payments', workload_kind='Deployment', workload_name='checkout'), DiscoveryObservation(
        namespace='payments', workload_kind='Deployment', workload_name='other')])
    candidate = next(c for c in candidates if c['workload_name']=='other')
    binding = setup.catalog.confirm_binding(candidate_id=candidate['id'], service_id=service['id'],
        actor_id=setup.users['admin'], reason='owned target', request_id='other-binding')
    return binding['deployment_target_id'], identity


def test_mixed_targets_filter_hidden_damage_before_all_three_projections(setup):
    historical(setup)
    target, identity = another_target(setup, hidden=True)
    hidden = records(setup, suffix='2', target_id=target, identity=identity)
    historical(setup, hidden)
    corrupt(setup, 'governed_executions', 'frozen_action_json=?', ('{hidden-bad-json',), where="id='gx-2'")
    for kind, key in (('executions', 'execution'), ('resource_freezes', None), ('manual_gates', None)):
        result = setup.actions.list(session=setup.issued['other'], kind=kind)
        assert len(result) == 1
        assert (result[0][key]['id'] if key else result[0]['id']) in ('gx-1','freeze-1','gate-1')
    with pytest.raises(GovernedActionError, match='not_found'):
        setup.actions.get('gx-2', session=setup.issued['other'])


@pytest.mark.parametrize('loss', ['role', 'target', 'type', 'session_expiry'])
def test_current_authorization_loss_is_immediate(setup, loss):
    historical(setup)
    if loss == 'role':
        with closing(setup.database.connect()) as conn, conn:
            conn.execute('UPDATE role_bindings SET active=0 WHERE id=?', (setup.role['id'],))
    elif loss == 'target':
        from apps.aiops_k8s_gateway.resource_targets import ResourceTargets
        ResourceTargets(setup.database, setup.catalog, clock=lambda:setup.now[0]).retire(setup.target_id,
            actor_id=setup.users['admin'], fresh_auth_ref='owned-fresh', reason='owned retirement', request_id='retire')
    elif loss == 'type':
        from apps.aiops_k8s_gateway.resource_types import ResourceTypes
        types = ResourceTypes(setup.database, clock=lambda:setup.now[0])
        current = types.get('k8s.deployment@1')
        types.transition('k8s.deployment@1', state='disabled', expected_seq=current['seq'],
            actor_id=setup.users['admin'], fresh_auth_ref='owned-fresh', reason='owned disable', request_id='disable')
    else: setup.now[0] += 86400*31
    for kind in ('executions','resource_freezes','manual_gates'):
        if loss == 'session_expiry':
            with pytest.raises(GovernedActionError, match='unauthorized'):
                setup.actions.list(session=setup.issued['other'], kind=kind)
        else: assert setup.actions.list(session=setup.issued['other'], kind=kind) == []


def test_maximum_z_fraction_and_equivalent_zero_offset(setup):
    values = records(setup)
    fraction = '.1234567890123456789012345678901234567890123'
    values['GovernedGrant'].update(issued_at='2026-12-31T23:59:59'+fraction+'Z',expires_at='2027-01-01T00:00:59'+fraction+'Z')
    historical(setup, values)
    assert setup.actions.get('gx-1',session=setup.issued['other'])['grant'] == values['GovernedGrant']


def test_complete_once_only_release_and_resolution_groups(setup):
    historical(setup)
    with closing(setup.database.connect()) as conn, conn:
        for assignment in ("resolved_at='2026-11-02T00:05:01Z'", "resolved_by='missing'"):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute('UPDATE governed_manual_gates SET '+assignment)
        conn.execute("UPDATE governed_resource_freezes SET released_at='2026-11-02T00:05:01Z',released_by=?,fresh_auth_ref='fresh',release_reason='synthetic',idempotency_key='release'", (setup.users['other'],))
        conn.execute("UPDATE governed_manual_gates SET resolved_at='2026-11-02T00:05:01Z',resolved_by=?,fresh_auth_ref='fresh',authority_ids_json='[\"synthetic-authority\"]',current_environment='test',new_approval_ref='new',completed_disposition_ref='prior',immutable_refs_hash=?,resolution_reason='synthetic',idempotency_key='resolve'", (setup.users['other'],'a'*64))
        for table, assignment in (('governed_resource_freezes', "release_reason='changed'"),('governed_manual_gates', "resolved_at=NULL")):
            with pytest.raises(sqlite3.IntegrityError): conn.execute(f'UPDATE {table} SET {assignment}')
    result = setup.actions.get('gx-1',session=setup.issued['other'])
    assert result['resource_freezes'][0]['released_by'] == setup.users['other']
    assert result['manual_gates'][0]['resolved_by'] == setup.users['other']
    assert result['execution']['status'] == 'reserved'  # SQL metadata is no workflow/stop proof.


def test_historical_approval_survives_revoke_and_inactive_approver(setup):
    values = historical(setup)
    setup.owner.revoke_approval(setup.policy_approval['id'], session=setup.fresh(), reason='withdraw', request_id='withdraw')
    with closing(setup.database.connect()) as conn, conn:
        conn.execute('UPDATE users SET disabled=1 WHERE id=?',(setup.users['approver'],))
    assert setup.actions.get('gx-1',session=setup.issued['other'])['approval'] == values['GovernedApproval']


@pytest.mark.parametrize('name', ['GovernedApproval','GovernedExecution','GovernedGrant','ManualDispositionGate'])
def test_natural_keys_cannot_replace_retained_records(setup, name):
    values = historical(setup)
    record = dict(values[name], id='different-id')
    before = snapshot(setup)
    with closing(setup.database.connect()) as conn:
        for verb in ('INSERT OR REPLACE','REPLACE'):
            with pytest.raises(sqlite3.IntegrityError): insert(conn,TABLES[name],record,verb)
            conn.rollback()
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute('INSERT INTO '+TABLES[name]+' SELECT * FROM '+TABLES[name]+" WHERE 1 ON CONFLICT DO UPDATE SET id='different-id'")
    assert snapshot(setup) == before


@pytest.mark.parametrize('field,value', [('frozen_action_json','{bad'),('evidence_refs_json','{bad'),('evidence_refs_json','[1]'),('evidence_refs_json','["same","same"]'),('action_hash','A'*64),('status','rollback_required'),('seq',None)])
def test_sql_primitive_json_and_closed_values_reject_atomically(setup, field, value):
    values = records(setup)
    values['GovernedExecution'][field] = value
    before = snapshot(setup)
    with pytest.raises(sqlite3.IntegrityError): historical(setup,values)
    assert snapshot(setup) == before
