"""Policies migration, durable constraints and real process assembly seam."""
import importlib
import sqlite3
import time
from contextlib import closing

import pytest

from apps.aiops_k8s_gateway import gateway_db
from apps.aiops_k8s_gateway.remediation_policy_schema import SCHEMA_VERSION
from remediation_policy_fixtures import content, scene

TABLES = ('remediation_policies', 'remediation_policy_revisions',
          'remediation_policy_events', 'remediation_policy_approvals')


@pytest.fixture
def approved(tmp_path):
    state = scene(tmp_path)
    policy = state.create()
    approval = state.approve(policy)
    return state, policy, approval


def rows(conn, table):
    return [tuple(row) for row in conn.execute('SELECT * FROM ' + table)]


def insert(conn, table, record, verb='INSERT'):
    conn.execute(verb + ' INTO ' + table + ' (' + ','.join(record) + ') VALUES (' +
                 ','.join('?' for _ in record) + ')', tuple(record.values()))


def test_schema_all_facts_frozen_no_delete_or_replace(approved):
    state, _, _ = approved
    with closing(state.database.connect()) as conn, conn:
        for table in TABLES:
            before = rows(conn, table)
            record = dict(conn.execute('SELECT * FROM ' + table).fetchone())
            for column in record:
                with pytest.raises(sqlite3.IntegrityError):
                    conn.execute(f'UPDATE {table} SET {column}={column}')
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute('DELETE FROM ' + table)
            with pytest.raises(sqlite3.IntegrityError):
                insert(conn, table, record, 'INSERT OR REPLACE')
            assert rows(conn, table) == before
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []


@pytest.mark.parametrize('change', ['hash', 'revision', 'user', 'authority_empty', 'authority_nontext',
                                  'fresh', 'valid_from', 'expires_at', 'initial_revoked'])
def test_schema_approval_cannot_forge_immutable_referents_or_bypass_unique_keys(approved, change):
    state, policy, approval = approved
    state.owner.revoke_approval(approval['id'], session=state.fresh(), reason='withdraw', request_id='withdraw')
    with closing(state.database.connect()) as conn, conn:
        record = dict(conn.execute('SELECT * FROM remediation_policy_approvals').fetchone())
        record.update(id='forged', idempotency_key='forged', revoked_at=None, revoked_by=None, revoke_reason=None)
        field, value = {
            'hash': ('content_hash', 'b'*64), 'revision': ('revision', 2), 'user': ('approver_id', 'missing-user'),
            'authority_empty': ('authority_ids_json', '[]'), 'authority_nontext': ('authority_ids_json', '[null]'),
            'fresh': ('fresh_auth_ref', policy['revisions'][0]['fresh_auth_ref']),
            'valid_from': ('valid_from', '2026-11-02T01:00:00Z'),
            'expires_at': ('expires_at', '2026-11-04T00:00:00Z'),
            'initial_revoked': ('revoked_at', '2026-11-02T00:01:00Z'),
        }[change]
        record[field] = value
        with pytest.raises(sqlite3.IntegrityError):
            insert(conn, 'remediation_policy_approvals', record)
        assert len(rows(conn, 'remediation_policy_approvals')) == 1


def test_schema_one_active_approval_and_actor_key_survive_replace_variants(approved):
    state, _, _ = approved
    with closing(state.database.connect()) as conn, conn:
        record = dict(conn.execute('SELECT * FROM remediation_policy_approvals').fetchone())
        for patch in ({'id': 'other-id'}, {'id': 'other-id', 'idempotency_key': 'another'},
                      {'id': 'other-id', 'approver_id': state.users['other']}):
            with pytest.raises(sqlite3.IntegrityError):
                insert(conn, 'remediation_policy_approvals', {**record, **patch}, 'INSERT OR REPLACE')
        assert len(rows(conn, 'remediation_policy_approvals')) == 1


def test_schema_revoke_is_one_complete_update_and_base_fields_never_change(approved):
    state, _, approval = approved
    with closing(state.database.connect()) as conn, conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE remediation_policy_approvals SET revoked_at='2026-11-02T00:01:00Z'")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE remediation_policy_approvals SET revoked_at='2026-11-02T00:01:00Z',"
                "revoked_by=?,revoke_reason='withdraw',reason='replace reason'", (state.users['admin'],))
    result = state.owner.revoke_approval(approval['id'], session=state.fresh(), reason='withdraw', request_id='withdraw')
    with closing(state.database.connect()) as conn, conn:
        for sql in ("UPDATE remediation_policy_approvals SET revoked_at=NULL,revoked_by=NULL,revoke_reason=NULL",
                    "UPDATE remediation_policy_approvals SET revoke_reason='another'"):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(sql)
    assert state.owner.get(result['policy_id'])['approvals'][0] == result


@pytest.mark.parametrize('patch', [
    {'seq': 100}, {'revision': 2}, {'state': 'approved'}, {'actor_id': 'missing'},
    {'actor_type': 'system'}, {'fresh_auth_ref': None}, {'execution_id': 'forged-execution'},
])
def test_schema_event_requires_contiguous_existing_revision_and_honest_actor(approved, patch):
    state, _, _ = approved
    with closing(state.database.connect()) as conn, conn:
        record = dict(conn.execute('SELECT * FROM remediation_policy_events ORDER BY seq DESC').fetchone())
        record['seq'] += 1
        record.update(patch)
        with pytest.raises(sqlite3.IntegrityError):
            insert(conn, 'remediation_policy_events', record)


def test_schema_revoked_cannot_be_revived_by_sql_or_new_revision(approved):
    state, policy, _ = approved
    state.owner.transition(policy['id'], state='revoked', expected_seq=2,
        session=state.fresh(), reason='revoke', request_id='revoke')
    with closing(state.database.connect()) as conn, conn:
        event = dict(conn.execute('SELECT * FROM remediation_policy_events ORDER BY seq DESC').fetchone())
        for status in ('draft', 'disabled', 'enabled'):
            with pytest.raises(sqlite3.IntegrityError):
                insert(conn, 'remediation_policy_events', {**event, 'seq': event['seq']+1, 'state': status})
        revision = dict(conn.execute('SELECT * FROM remediation_policy_revisions').fetchone())
        with pytest.raises(sqlite3.IntegrityError):
            insert(conn, 'remediation_policy_revisions', {**revision, 'revision': 2})


def test_schema_system_receipt_is_unique_even_with_new_seq_and_never_leaks_into_dto(approved):
    state, policy, _ = approved
    state.historical_enabled(policy)
    with closing(state.database.connect()) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        result = state.owner.disable_after_failure_in(conn, policy_id=policy['id'], execution_id='execution-1',
            reason='failure_budget_exhausted', now=state.now[0])
        row = dict(conn.execute("SELECT * FROM remediation_policy_events WHERE actor_type='system'").fetchone())
        with pytest.raises(sqlite3.IntegrityError):
            insert(conn, 'remediation_policy_events', {**row, 'seq': row['seq']+1}, 'INSERT OR REPLACE')
    assert all('execution_id' not in item for item in result['events'])


@pytest.mark.parametrize('failure', [None, 'sql', 'version'])
def test_migration_83_upgrade_preserves_old_rows_and_failure_is_atomic(tmp_path, monkeypatch, failure):
    assert SCHEMA_VERSION == 83
    sql = gateway_db._MIGRATIONS[83]  # migration registry is the integration seam under test
    with monkeypatch.context() as old:
        old.setattr(gateway_db, '_MIGRATIONS', {n: value for n, value in gateway_db._MIGRATIONS.items() if n < 83})
        state = scene(tmp_path)
        with closing(state.database.connect()) as conn:
            tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                                    "AND name NOT LIKE 'sqlite_%' AND name!='schema_migrations'")]
            before = {table: rows(conn, table) for table in tables}
            assert conn.execute("SELECT name FROM sqlite_master WHERE name='remediation_policies'").fetchone() is None
    if failure == 'version':
        with closing(sqlite3.connect(state.database.db_path)) as conn, conn:
            conn.execute("CREATE TRIGGER deny_version BEFORE INSERT ON schema_migrations WHEN NEW.version=83 "
                         "BEGIN SELECT RAISE(ABORT,'controlled version failure'); END")
    if failure:
        with monkeypatch.context() as broken:
            if failure == 'sql':
                broken.setitem(gateway_db._MIGRATIONS, 83, sql + '\nSELECT nonexistent_policy_column;')
            with pytest.raises(sqlite3.DatabaseError):
                state.database.connect()
        with closing(sqlite3.connect(state.database.db_path)) as conn, conn:
            assert conn.execute("SELECT name FROM sqlite_master WHERE name LIKE 'remediation_%'").fetchall() == []
            assert conn.execute('SELECT version FROM schema_migrations WHERE version=83').fetchone() is None
            assert {table: rows(conn, table) for table in tables} == before
            if failure == 'version':
                conn.execute('DROP TRIGGER deny_version')
    for _ in range(2):
        with closing(state.database.connect()) as conn:
            assert conn.execute('PRAGMA foreign_keys').fetchone()[0] == 1
            assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
            assert {table: rows(conn, table) for table in tables} == before
            assert {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")} >= set(TABLES)
            assert conn.execute('SELECT count(*) FROM schema_migrations WHERE version=83').fetchone()[0] == 1
    assert state.create()['state'] == 'draft'


def test_production_assembly_uses_actual_owner_and_same_database_without_starting_app(tmp_path, monkeypatch):
    # Import is inside the externally installed audit guard. No main()/server.
    monkeypatch.setenv('AIOPS_DATA_DIR', str(tmp_path))
    clock_state = []
    monkeypatch.setattr(time, 'time', lambda: clock_state[0].now[0] if clock_state else 1793577600.0)
    main = importlib.import_module('apps.aiops_k8s_gateway.main')
    state = scene(tmp_path, database=main._DATABASE)
    clock_state.append(state)
    owner = main._REMEDIATION_POLICIES
    policy = owner.create(content=content(), session=state.fresh(), reason='production assembly', request_id='assembled')
    approval = owner.approve(policy['id'], 1, policy['revisions'][0]['content_hash'],
        idempotency_key='assembled', session=state.fresh('approver'), reason='assembled approval', request_id='assembled-approval')
    assert approval['authority_ids_json'] == [state.authority['id']]
    assert owner.get(policy['id']) == state.owner.get(policy['id'])
    with closing(main._DATABASE.connect()) as conn:
        assert conn.execute('SELECT version FROM schema_migrations WHERE version=83').fetchone()[0] == 83
        assert conn.execute("SELECT mutation_enabled FROM clusters WHERE cluster_id='cluster'").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM connector_commands WHERE action!='get_resource'").fetchone()[0] == 0
