"""Owned real SQLite predecessor83 -> S3 84; no app or user DB."""
import json
import sqlite3

import pytest

from apps.aiops_k8s_gateway import gateway_db
from apps.aiops_k8s_gateway.gateway_db import GatewayDatabase
from apps.aiops_k8s_gateway.source_evidence_schema import MIGRATIONS
from test_observability_source_record_chain import chain_state, save
from test_gateway_observability_read_authority_migration import remove_empty87


@pytest.fixture
def schema84_registry(monkeypatch):
    """Exclude only the known successor; retain lazily registered fixture owners."""
    monkeypatch.delitem(gateway_db._MIGRATIONS,85,raising=False)
    monkeypatch.delitem(gateway_db._MIGRATION_FK_OFF,85,raising=False)


def predecessor(path):
    conn=sqlite3.connect(path);conn.row_factory=sqlite3.Row
    conn.executescript('''PRAGMA foreign_keys=ON;
        CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY,applied_at REAL NOT NULL);
        INSERT INTO schema_migrations VALUES(83,0);
        CREATE TABLE tool_calls(id TEXT PRIMARY KEY,request_id TEXT);
        CREATE TABLE source_evidence_sets(set_id TEXT PRIMARY KEY);
        CREATE TABLE source_evidence_call_links(call_id TEXT PRIMARY KEY,set_id TEXT);
        CREATE TABLE admin_audit(id INTEGER PRIMARY KEY);
    ''')
    return conn


def test_84_registers_after_actual_83_without_historical_change(tmp_path):
    conn=predecessor(tmp_path/'predecessor83.db')
    sql=dict(MIGRATIONS)[84]
    conn.executescript('BEGIN IMMEDIATE;'+sql+'INSERT INTO schema_migrations VALUES(84,0);COMMIT;')
    assert [r[0] for r in conn.execute('SELECT version FROM schema_migrations ORDER BY version')]==[83,84]
    assert not conn.execute('PRAGMA foreign_key_check').fetchall()
    assert len(conn.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'source%phase%'").fetchall())==8
    data=[dict(r) for r in conn.execute("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name")]
    (tmp_path/'schema84.json').write_text(json.dumps(data,sort_keys=True),encoding='utf-8')
    conn.close()


def test_migration_fault_rolls_back_schema_and_version(tmp_path):
    conn=predecessor(tmp_path/'migration-fault.db')
    before=conn.execute('SELECT type,name,sql FROM sqlite_master ORDER BY name').fetchall()
    with pytest.raises(sqlite3.OperationalError):
        conn.executescript('BEGIN IMMEDIATE;'+dict(MIGRATIONS)[84]+
            'INSERT INTO missing_owned_table VALUES(84);INSERT INTO schema_migrations VALUES(84,0);COMMIT;')
    assert conn.in_transaction
    conn.rollback()
    assert conn.execute('SELECT type,name,sql FROM sqlite_master ORDER BY name').fetchall()==before
    conn.close()


def test_connect_existing_never_creates_or_migrates(tmp_path):
    missing=tmp_path/'absent.db'
    with pytest.raises(ValueError):GatewayDatabase(missing).connect_existing(remaining_seconds=1)
    assert not missing.exists()
    old=tmp_path/'old.db';conn=predecessor(old);conn.close()
    before=old.read_bytes()
    with pytest.raises(ValueError):GatewayDatabase(old).connect_existing(remaining_seconds=1)
    assert old.read_bytes()==before
    for seconds in (0,13,float('nan'),True):
        with pytest.raises(ValueError):GatewayDatabase(old).connect_existing(remaining_seconds=seconds)


def test_actual_schema_current_connection_lock_is_bounded(tmp_path,monkeypatch,schema84_registry):
    f=chain_state(tmp_path,monkeypatch)
    with f.evidence.db.connect() as owner:
        owner.execute('BEGIN IMMEDIATE')
        with f.evidence.db.connect_existing(remaining_seconds=0.001) as contender:
            assert contender.execute('PRAGMA busy_timeout').fetchone()[0]<=1
            with pytest.raises(sqlite3.OperationalError):contender.execute('BEGIN IMMEDIATE')
    assert f.record_invoke()['status']=='fetched'
    with f.evidence.db.connect_existing(remaining_seconds=1) as conn:
        versions=[r[0] for r in conn.execute('SELECT version FROM schema_migrations ORDER BY version')]
        assert 83 in versions and 84 in versions and 85 not in versions
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
        save(f,'actual-schema',dict(versions=versions,schema=[dict(r) for r in conn.execute(
            'SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name')]))


def actual_predecessor(f):
    """Remove only empty new84 fixture tables, retaining the real accepted83 schema/data."""
    conn=f.evidence.db.connect()
    remove_empty87(conn)
    for table in ('source_evidence_phase_lookups','source_evidence_read_phase_records','source_evidence_phase_ownership'):
        assert conn.execute('SELECT count(*) FROM '+table).fetchone()[0]==0
        conn.execute('DROP TABLE '+table)
    conn.execute('DELETE FROM schema_migrations WHERE version=84');conn.commit()
    versions={r[0] for r in conn.execute('SELECT version FROM schema_migrations')}
    assert 83 in versions and 84 not in versions and 85 not in versions
    assert versions==set(gateway_db._MIGRATIONS)-{84,87}
    assert not conn.execute('PRAGMA foreign_key_check').fetchall()
    return conn


def all_rows(conn):
    names=[r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    return {name:[dict(r) for r in conn.execute('SELECT * FROM "'+name+'"')] for name in names}


@pytest.mark.parametrize('fault',[False,True])
def test_real_83_forward_failure_reopen_preserves_old_facts(tmp_path,monkeypatch,fault,schema84_registry):
    f=chain_state(tmp_path,monkeypatch);conn=actual_predecessor(f)
    before=all_rows(conn)
    assert before['tool_calls'] and before['tool_fact_payloads'] and before['tool_session_anchors']
    schema=[dict(r) for r in conn.execute('SELECT type,name,sql FROM sqlite_master ORDER BY type,name')]
    script='BEGIN IMMEDIATE;'+dict(MIGRATIONS)[84]
    if fault:
        with pytest.raises(sqlite3.OperationalError):conn.executescript(script+'SELECT * FROM owned_missing_table;')
        conn.rollback()
        assert all_rows(conn)==before
        assert [dict(r) for r in conn.execute('SELECT type,name,sql FROM sqlite_master ORDER BY type,name')]==schema
    conn.executescript(script+"INSERT INTO schema_migrations VALUES(84,0);COMMIT;")
    after=all_rows(conn)
    for table in before:
        if table!='schema_migrations':assert after[table]==before[table]
    assert len(after['schema_migrations'])==len(before['schema_migrations'])+1
    conn.close()
    with sqlite3.connect(f.evidence.db.db_path) as reopened:
        reopened.row_factory=sqlite3.Row
        assert all_rows(reopened)==after
        assert not reopened.execute('PRAGMA foreign_key_check').fetchall()
    with f.evidence.db.connect() as upgraded:
        for table in after:
            if table!='schema_migrations':assert all_rows(upgraded)[table]==after[table]
        assert {r[0] for r in upgraded.execute('SELECT version FROM schema_migrations')}==set(gateway_db._MIGRATIONS)
    save(f,'actual-83-forward',dict(before=before,after=after,failed_first=fault,original_schema=schema))
    assert f.record_invoke()['status']=='fetched'
