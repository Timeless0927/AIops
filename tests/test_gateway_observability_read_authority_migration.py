"""Real registered Gateway schema upgrade/reopen; only owned SQLite."""
import json
import sqlite3
from contextlib import closing

import pytest

from apps.aiops_k8s_gateway import gateway_db
from apps.aiops_k8s_gateway.observability_read_schema import SCHEMA_VERSION, MIGRATIONS
from test_gateway_observability_read_authority import authority_scene, register

def snapshot(c, tables):
    return {t:[tuple(r) for r in c.execute('SELECT * FROM '+t)] for t in tables}


@pytest.fixture
def predecessor_migrations(monkeypatch):
    # Load the scene's real owners before selecting the historical prefix.
    # No synthetic migration, schema stripping or post-87 database is used.
    from apps.aiops_k8s_gateway import tool_facts  # noqa: F401
    from test_gateway_tool_registry import approve  # noqa: F401

    predecessors = {v: sql for v, sql in gateway_db._MIGRATIONS.items() if v < SCHEMA_VERSION}
    assert SCHEMA_VERSION == 87
    assert {5, 76, 81, 84, 85, 86} <= set(predecessors)
    assert max(predecessors) == 86
    monkeypatch.setattr(gateway_db, '_MIGRATIONS', dict(predecessors))
    return predecessors


def assert_predecessor(c, predecessors):
    versions = snapshot(c, ['schema_migrations'])
    assert {r[0] for r in versions['schema_migrations']} == set(predecessors)
    assert not c.execute("SELECT name FROM sqlite_master WHERE name LIKE 'observability_read_%'").fetchall()
    return versions


def old_history(c):
    call=c.execute("SELECT id,request_id FROM tool_calls WHERE id='read-id'").fetchone()
    c.execute("INSERT INTO source_evidence_sources(source_key) VALUES ('historical-source')")
    c.execute("INSERT INTO source_evidence_records VALUES (?, 'issuer','source_policy','p',1,'historical-source',NULL,?, '{}','old','future')",
              ('c'*64,b'{}'))
    c.execute("INSERT INTO source_evidence_challenges VALUES ('challenge','{}','{}',?,'old-start','old-audience','old','future',NULL)",(call[1],))
    c.execute("INSERT INTO source_evidence_sets VALUES ('old-set','challenge',?,?,'old')",(call[1],'d'*64))
    c.execute("INSERT INTO source_evidence_call_links VALUES (?,'old-set','old')",(call[0],))
    c.execute("INSERT INTO source_evidence_read_receipts VALUES (?,'ownership',?,?,?,?,'old')",('e'*64,'c'*64,b'{}','1'*64,'2'*64))
    c.execute("INSERT INTO source_evidence_read_acceptances VALUES (?,?,'old-set',?,?,?,?,'old')",
              (call[0],call[1],'c'*64,'f'*64,b'{}','3'*64))
    c.execute("INSERT INTO source_evidence_read_phases VALUES (?,'ownership',?,'{}')",(call[0],'e'*64))
    c.execute("INSERT INTO source_evidence_phase_ownership VALUES (?,'old-set',?,?,?,?,?,'old')",
              (call[0],call[1],b'{}',b'{}',b'{}','4'*64))
    audit=c.execute('SELECT max(id) FROM admin_audit').fetchone()[0]
    c.execute("INSERT INTO source_evidence_read_phase_records VALUES ('old-gateway','old-start',?,'ownership',?,'old-set',NULL,?,?,12,0,'future',?)",
              (call[1],call[0],'5'*64,b'{}',audit))
    c.execute("INSERT INTO source_evidence_phase_lookups VALUES ('old-gateway','old-start',?,'ownership','mcp','old-lookup',?,?,'old')",
              (call[1],'6'*64,'7'*64));c.commit()


@pytest.mark.parametrize('fault',['ddl','version'])
def test_upgrade_failure_retry_reopen_preserves_history(tmp_path,monkeypatch,predecessor_migrations,fault):
    f=authority_scene(tmp_path)
    with closing(f.db.connect()) as c:
        versions=assert_predecessor(c,predecessor_migrations)
        (tmp_path/'predecessor-versions.json').write_text(json.dumps(sorted(predecessor_migrations)))
        old_history(c)
        old_tables=[r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'source_evidence_%'")]
        before=snapshot(c,old_tables)
        old_schema=[tuple(r) for r in c.execute("SELECT type,name,sql FROM sqlite_master WHERE name LIKE 'source_%' ORDER BY name")]
    broken=dict(MIGRATIONS)[87]+(' INVALID SQL;' if fault=='ddl' else
        " INSERT INTO schema_migrations VALUES (87,0);")
    with monkeypatch.context() as patch:
        patch.setitem(gateway_db._MIGRATIONS,87,broken)
        with pytest.raises(sqlite3.Error):f.db.connect()
    with closing(sqlite3.connect(f.db.db_path)) as c:
        assert snapshot(c,old_tables)==before and snapshot(c,['schema_migrations'])==versions
        assert not c.execute("SELECT name FROM sqlite_master WHERE name LIKE 'observability_read_%'").fetchall()
    monkeypatch.setitem(gateway_db._MIGRATIONS,87,dict(MIGRATIONS)[87])
    with closing(f.db.connect()) as c:
        assert snapshot(c,old_tables)==before
        assert [tuple(r) for r in c.execute("SELECT type,name,sql FROM sqlite_master WHERE name LIKE 'source_%' ORDER BY name")]==old_schema
        assert {r[0] for r in c.execute('SELECT version FROM schema_migrations')}==set(gateway_db._MIGRATIONS)
        assert not c.execute('PRAGMA foreign_key_check').fetchall()
        for table in old_tables:
            if table in ('source_evidence_clock','source_evidence_sources','source_evidence_challenges') or not before[table]:continue
            with pytest.raises(sqlite3.IntegrityError):c.execute('DELETE FROM '+table)
        c.execute('BEGIN IMMEDIATE') if not c.in_transaction else None
        old_key=dict(f.record['record_key'],authenticated_gateway='old-gateway',gateway_startup_id='old-start')
        with pytest.raises(ValueError):
            f.owner.read_phase_in(c,key=old_key,requester=f.requester,profile=f.profile,
                now=f.record['b_authorization']['authorized_at'],monotonic_now=1)
        register(f,c)
        record,_=f.owner.read_phase_in(c,key=f.record['record_key'],requester=f.requester,profile=f.profile,
            now=f.record['b_authorization']['authorized_at'],monotonic_now=1)
        assert record==f.record
        f.owner.claim_phase_in(c,record=record,lookup=f.lookup,requester=f.profile.mcp_identity,
            now=f.record['b_authorization']['authorized_at'])
        with pytest.raises(sqlite3.IntegrityError):
            f.owner.claim_phase_in(c,record=record,lookup=f.lookup,requester=f.profile.mcp_identity,
                now=f.record['b_authorization']['authorized_at'])
        c.commit()
    with closing(f.db.connect_existing(remaining_seconds=1)) as c:
        assert c.execute('SELECT count(*) FROM observability_read_phase_records').fetchone()[0]==1
        assert c.execute('SELECT count(*) FROM observability_read_phase_lookups').fetchone()[0]==1
        assert snapshot(c,old_tables)==before


def test_existing_connection_requires87_and_never_initializes(tmp_path,predecessor_migrations):
    f=authority_scene(tmp_path)
    with closing(f.db.connect()) as c:assert_predecessor(c,predecessor_migrations)
    with pytest.raises(ValueError):f.db.connect_existing(remaining_seconds=1)
    with closing(sqlite3.connect(f.db.db_path)) as c:
        assert not c.execute('SELECT 1 FROM schema_migrations WHERE version=87').fetchall()
    missing=gateway_db.GatewayDatabase(tmp_path/'missing.db')
    with pytest.raises(ValueError):missing.connect_existing(remaining_seconds=1)
    assert not missing.db_path.exists()


def test_fresh_and_upgraded_schema_are_equal(tmp_path,monkeypatch,predecessor_migrations):
    f=authority_scene(tmp_path/'upgrade')
    with closing(f.db.connect()) as c:assert_predecessor(c,predecessor_migrations)
    monkeypatch.setitem(gateway_db._MIGRATIONS,87,dict(MIGRATIONS)[87])
    fresh=gateway_db.GatewayDatabase(tmp_path/'fresh.db')
    def shape(db):
        with closing(db.connect()) as c:
            return [tuple(r) for r in c.execute("SELECT type,name,sql FROM sqlite_master WHERE name LIKE 'observability_read_%' ORDER BY name")]
    assert shape(f.db)==shape(fresh)
