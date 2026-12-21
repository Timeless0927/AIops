"""Migration 73 upgrades real SQLite without replacing existing owners."""
import copy
import json
import sqlite3

import pytest

from aiops.contracts.dsh import canonical_json, validate, validate_json_value
from aiops.k8s.tool_contract import TOOL_DEFINITIONS
from apps.aiops_k8s_gateway import gateway_db
from apps.aiops_k8s_gateway.tool_builtin_adapters import BUILTIN_ADAPTERS
from apps.aiops_k8s_gateway.tool_builtin_schema import SCHEMA_VERSION, _SCHEMA
from apps.aiops_k8s_gateway.tool_registry import ToolRegistry
from tool_access_fixtures import tool_state, rows


@pytest.fixture(autouse=True)
def migration73_boundary(monkeypatch):
    for version in list(gateway_db._MIGRATIONS):
        if version > SCHEMA_VERSION:
            monkeypatch.delitem(gateway_db._MIGRATIONS, version)


@pytest.mark.parametrize('terminal', ['disabled', 'revoked'])
def test_upgrade_preserves_existing_revisions_calls_and_frozen_constraints(tmp_path, monkeypatch, terminal):
    sql = gateway_db._MIGRATIONS[SCHEMA_VERSION]
    monkeypatch.delitem(gateway_db._MIGRATIONS, SCHEMA_VERSION)
    f = tool_state(tmp_path)
    with f.state.database.connect() as conn:
        assert conn.execute('SELECT max(version) FROM schema_migrations').fetchone()[0] == 72
        assert 'deployment_created_at' not in {
            column['name'] for column in conn.execute('PRAGMA table_info(tool_session_anchors)')}
        # Fixed historical schema72 snapshot, not a current ToolAccess call.
        # These rows are the retained data migration73 must leave intact.
        fact = validate('DshToolFact', {
            'fact_id': 'historical-fact', 'tool_revision': 'k8s_deployment_status@1',
            'resource_type': 'k8s.deployment@1', 'target_id': f.scope.deployment_target_id,
            'binding_fingerprint': f.scope.binding_fingerprint, 'observed_at': '2026-10-26T00:00:00Z',
            'source': {'provider_kind': 'builtin', 'ref': 'k8s.deployment_status@1'}, 'gaps': [],
            'data': {'uid': 'historical-uid', 'resource_version': '41', 'generation': 3,
                     'observed_generation': 3, 'replicas': 2, 'updated_replicas': 2,
                     'ready_replicas': 1, 'available_replicas': 1, 'unavailable_replicas': 1, 'conditions': []}})
        output_schema = conn.execute('SELECT output_schema_json FROM tool_registrations '
                                     "WHERE tool_revision='k8s_deployment_status@1'").fetchone()[0]
        validate_json_value(json.loads(output_schema), fact['data'])
        payload = canonical_json(fact)
        grant = conn.execute('SELECT id,tool_session_id FROM tool_grants').fetchone()
        conn.execute("""INSERT INTO tool_calls (id,tool_grant_id,request_id,tool_call_id,tool_revision,
            arguments_sha256,transport_key_id,state,fact_id,result_bytes,created_at,updated_at)
            VALUES ('historical-call',?,'historical-request','historical-tool','k8s_deployment_status@1',
                    ?,'historical-key','fetched','historical-fact',?,1,1)""",
            (grant['id'], 'a' * 64, len(payload)))
        conn.execute('INSERT INTO tool_session_anchors '
                     '(tool_session_id,anchor_json,source_tool_call_id,pinned_at) VALUES (?,?,?,1)',
                     (grant['tool_session_id'], '{"metadata":{"uid":"historical-uid"}}', 'historical-call'))
        expiry = conn.execute("SELECT expires_at FROM chat_sessions WHERE id='chat-1'").fetchone()[0]
        conn.execute("""INSERT INTO tool_fact_payloads (fact_id,tool_call_id,chat_id,chat_expires_at,
            investigation_id,tool_revision,payload_json,created_at)
            VALUES ('historical-fact','historical-call','chat-1',?,NULL,'k8s_deployment_status@1',?,1)""",
            (expiry, payload.decode()))
        conn.execute('UPDATE tool_grants SET calls_used=1,result_bytes_used=? WHERE id=?',
                     (len(payload), grant['id']))
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
    registry = ToolRegistry(f.state.database, adapters=BUILTIN_ADAPTERS, mcp=None, clock=lambda: f.state.now[0])
    admin = f.state.session('admin')
    definition = copy.deepcopy(TOOL_DEFINITIONS['k8s_pods'])
    registry.register(specification={**definition, 'tool_id': 'k8s_pods', 'version': 1,
        'provider_kind': 'builtin', 'provider_ref': {'adapter': 'k8s.pods', 'adapter_version': 1},
        'risk': 'read', 'resource_types': ['k8s.deployment@1'], 'timeout_seconds': 12,
        'description': 'Previously reviewed Pod tool', 'action_display': None},
        session=admin, reason='prior registration', request_id='prior')
    f.state.now[0] += 1
    f.state.sessions.mark_fresh(admin.token)
    for seq, state in enumerate(['approved', 'enabled', terminal], 1):
        registry.transition('k8s_pods@1', state=state, expected_seq=seq, session=admin,
                            reason='existing lifecycle', request_id='prior-' + state)
    saved = {table: rows(f, table) for table in (
        'tool_registrations', 'tool_registration_events', 'tool_sessions', 'tool_grants',
        'tool_calls', 'tool_session_anchors', 'tool_fact_payloads', 'admin_audit')}
    with f.state.database.connect() as conn:
        schema = conn.execute("SELECT type,name,sql FROM sqlite_master WHERE type IN ('index','trigger') ORDER BY name").fetchall()
        assert conn.execute('SELECT max(version) FROM schema_migrations').fetchone()[0] == 72
    monkeypatch.setitem(gateway_db._MIGRATIONS, SCHEMA_VERSION, sql)
    for _ in range(2):
        with f.state.database.connect() as conn:
            assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
            assert conn.execute('SELECT count(*) FROM schema_migrations WHERE version=73').fetchone()[0] == 1
            assert conn.execute('SELECT max(version) FROM schema_migrations').fetchone()[0] == 73
            assert 'deployment_created_at' not in {
                column['name'] for column in conn.execute('PRAGMA table_info(tool_session_anchors)')}
            assert conn.execute("SELECT type,name,sql FROM sqlite_master WHERE type IN ('index','trigger') ORDER BY name").fetchall() == schema
        for table, records in saved.items():
            current = rows(f, table)
            assert all(record in current for record in records)
            if table not in {'tool_registrations', 'tool_registration_events'}:
                assert current == records
    assert registry.get('k8s_pods@1')['state'] == terminal
    assert registry.get('k8s_pods@1')['description'] == 'Previously reviewed Pod tool'
    assert len(registry.get('k8s_pods@1')['events']) == 4
    for tool in ('k8s_events', 'k8s_service'):
        result = registry.get(tool + '@1')
        assert result['state'] == 'enabled' and result['seq'] == 1
        assert result['events'][0]['fresh_auth_ref'] == 'migration:73'
    with f.state.database.connect() as conn:
        for statement in ("UPDATE tool_registrations SET description=description WHERE tool_id='k8s_service'",
                          "DELETE FROM tool_registration_events WHERE tool_revision='k8s_service@1'",
                          "UPDATE tool_calls SET fact_id='forged' WHERE id='historical-call'",
                          "DELETE FROM tool_calls WHERE id='historical-call'",
                          "UPDATE tool_session_anchors SET anchor_json='{}'",
                          "DELETE FROM tool_session_anchors",
                          "UPDATE tool_fact_payloads SET payload_json='{}'"):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(statement)


def test_failed_upgrade_rolls_back_all_seeds_and_version(tmp_path, monkeypatch):
    monkeypatch.delitem(gateway_db._MIGRATIONS, SCHEMA_VERSION)
    f = tool_state(tmp_path)
    before = rows(f, 'tool_registrations')
    with f.state.database.connect() as conn:
        conn.execute("CREATE TRIGGER reject_seed BEFORE INSERT ON tool_registrations "
                     "WHEN NEW.tool_id='k8s_events' BEGIN SELECT RAISE(ABORT,'seed unavailable'); END")
    monkeypatch.setitem(gateway_db._MIGRATIONS, SCHEMA_VERSION, _SCHEMA)
    with pytest.raises(sqlite3.IntegrityError, match='seed unavailable'):
        f.state.database.connect()
    # Raw connection only to this test-owned file, so inspection cannot retry migration.
    with sqlite3.connect(f.state.database.db_path) as conn:
        assert conn.execute('SELECT 1 FROM schema_migrations WHERE version=73').fetchone() is None
        assert conn.execute('SELECT count(*) FROM tool_registrations').fetchone()[0] == len(before)
        assert conn.execute("SELECT count(*) FROM tool_registration_events WHERE fresh_auth_ref='migration:73'").fetchone()[0] == 0
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
        conn.execute('DROP TRIGGER reject_seed')
    with f.state.database.connect() as conn:
        assert conn.execute('SELECT count(*) FROM tool_registrations').fetchone()[0] == 4
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
