"""Forward anchor provenance upgrade, through isolated real SQLite owners."""
import sqlite3

import pytest
from test_gateway_investigation_prefetch_anchor import (  # noqa: F401
    prefetch_scene,
    start_input,
    wiring,
)
from test_gateway_tool_access_anchors import with_creation
from tool_access_fixtures import rows, tool_state

from apps.aiops_k8s_gateway import gateway_db
from apps.aiops_k8s_gateway.tool_access_schema import PREFETCH_ANCHOR_SCHEMA_VERSION


def test_upgrade_preserves_old_anchor_and_rejects_changes(tmp_path, monkeypatch):
    sql = gateway_db._MIGRATIONS[PREFETCH_ANCHOR_SCHEMA_VERSION]
    with monkeypatch.context() as before:
        before.delitem(gateway_db._MIGRATIONS, PREFETCH_ANCHOR_SCHEMA_VERSION)
        f = tool_state(tmp_path)
        with_creation(f)
        f.invoke()
        original = rows(f, 'tool_session_anchors')[0]
    assert gateway_db._MIGRATIONS[PREFETCH_ANCHOR_SCHEMA_VERSION] == sql
    anchor = rows(f, 'tool_session_anchors')[0]
    assert all(anchor[k] == v for k, v in original.items())
    assert all(anchor[k] is None for k in ('source_input_id', 'source_prefetch_attempt_id',
                                          'source_fact_id', 'source_command_ref'))
    with f.state.database.connect() as conn:
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
        assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        assert conn.execute('SELECT count(*) FROM schema_migrations WHERE version=?',
                            (PREFETCH_ANCHOR_SCHEMA_VERSION,)).fetchone()[0] == 1
        for statement in ('UPDATE tool_session_anchors SET deployment_created_at=NULL',
                          'DELETE FROM tool_session_anchors'):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(statement)


def test_failed_upgrade_rolls_back_table_rows_and_version(tmp_path, monkeypatch):
    sql = gateway_db._MIGRATIONS[PREFETCH_ANCHOR_SCHEMA_VERSION]
    with monkeypatch.context() as before:
        before.delitem(gateway_db._MIGRATIONS, PREFETCH_ANCHOR_SCHEMA_VERSION)
        f = tool_state(tmp_path)
        with_creation(f)
        f.invoke()
        original = rows(f, 'tool_session_anchors')
    with monkeypatch.context() as broken:
        broken.setitem(gateway_db._MIGRATIONS, PREFETCH_ANCHOR_SCHEMA_VERSION,
                       sql + 'INSERT INTO nonexistent_prefetch_migration_fixture VALUES (1);')
        with pytest.raises(sqlite3.OperationalError):
            f.state.database.connect()
    with sqlite3.connect(f.state.database.db_path) as conn:
        conn.row_factory = sqlite3.Row
        assert [dict(r) for r in conn.execute('SELECT * FROM tool_session_anchors')] == original
        assert conn.execute('SELECT 1 FROM schema_migrations WHERE version=?',
                            (PREFETCH_ANCHOR_SCHEMA_VERSION,)).fetchone() is None
    assert rows(f, 'tool_session_anchors')[0]['source_input_id'] is None


def test_prefetch_provenance_requires_exactly_one_real_source(prefetch_scene, monkeypatch):  # noqa: F811
    f = prefetch_scene
    start_input(f, monkeypatch)
    original = rows(f, 'tool_session_anchors')[0]
    chat = next(s for s in rows(f, 'tool_sessions') if s['context_kind'] == 'chat')
    with f.state.database.connect() as conn:
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
        assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        for changes, error in (
            ({'source_input_id': None}, 'CHECK constraint'),
            ({'source_tool_call_id': 'not-a-real-call'}, 'CHECK constraint'),
            ({'source_command_ref': 'not-a-real-command'}, 'FOREIGN KEY constraint'),
        ):
            candidate = {**original, 'tool_session_id': chat['id'], **changes}
            with pytest.raises(sqlite3.IntegrityError, match=error):
                conn.execute('INSERT INTO tool_session_anchors (' + ','.join(candidate) + ') VALUES ('
                             + ','.join('?' for _ in candidate) + ')', tuple(candidate.values()))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute('UPDATE tool_session_anchors SET source_fact_id=?', ('other-fact',))
    assert rows(f, 'tool_session_anchors') == [original]
