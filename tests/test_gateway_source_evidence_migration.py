"""Forward Source Evidence migration, preserving real Gateway predecessors."""
import json
import sqlite3

import pytest

from apps.aiops_k8s_gateway import gateway_db
from apps.aiops_k8s_gateway.source_evidence_schema import SCHEMA_VERSION, READ_SCHEMA_VERSION, MIGRATIONS
from test_gateway_mcp_verification_migration import predecessor


def test_forward_migration_preserves_legacy_null_and_does_not_backfill(tmp_path, monkeypatch):
    with monkeypatch.context() as prior:
        for version in list(gateway_db._MIGRATIONS):
            if version>=76:prior.delitem(gateway_db._MIGRATIONS,version)
        legacy = predecessor(tmp_path, prior)
        with legacy.database.connect() as conn:
            old = [tuple(r) for r in conn.execute('SELECT * FROM mcp_integrations')]
            audit = [tuple(r) for r in conn.execute('SELECT * FROM admin_audit')]
    with legacy.database.connect() as conn:
        assert conn.execute('SELECT max(version) FROM schema_migrations').fetchone()[0] == max(gateway_db._MIGRATIONS)
        after = [tuple(r) for r in conn.execute('SELECT * FROM mcp_integrations')]
        assert all(a[:len(b)] == b for a,b in zip(after,old))
        assert conn.execute('SELECT current_verification_id FROM mcp_integrations').fetchone()[0] is None
        assert [tuple(r) for r in conn.execute('SELECT * FROM admin_audit')] == audit
        assert conn.execute('SELECT count(*) FROM source_evidence_records').fetchone()[0] == 0
        assert conn.execute('PRAGMA foreign_keys').fetchone()[0] == 1
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
    with legacy.database.connect() as conn:
        assert legacy.provider_bindings_in(conn,target={"resource_type":"k8s.deployment@1",
            "identity":{"cluster_id":"cluster-a","namespace":"payments","workload_kind":"Deployment","workload_name":"web"}})=={}


def test_failed_migration_rolls_back_new_tables_version_and_preserves_old_rows(tmp_path, monkeypatch):
    with monkeypatch.context() as prior:
        for version in list(gateway_db._MIGRATIONS):
            if version>=76:prior.delitem(gateway_db._MIGRATIONS,version)
        legacy = predecessor(tmp_path, prior)
        with legacy.database.connect() as conn:
            before = [tuple(r) for r in conn.execute('SELECT * FROM mcp_integrations')]
            audits = [tuple(r) for r in conn.execute('SELECT * FROM admin_audit')]
            versions = [tuple(r) for r in conn.execute('SELECT * FROM schema_migrations ORDER BY version')]
    with monkeypatch.context() as failure:
        failure.setitem(gateway_db._MIGRATIONS,SCHEMA_VERSION,MIGRATIONS[0][1]+'\nINVALID SQL;')
        with pytest.raises(sqlite3.DatabaseError):
            legacy.database.connect()
    with sqlite3.connect(legacy.database.db_path) as conn:
        assert conn.execute('SELECT * FROM schema_migrations ORDER BY version').fetchall() == versions
        assert not conn.execute("SELECT name FROM sqlite_master WHERE name LIKE 'source_evidence_%'").fetchall()
        assert all(tuple(a[:len(b)])==b for a,b in zip(conn.execute('SELECT * FROM mcp_integrations'),before))
        assert conn.execute('SELECT * FROM admin_audit').fetchall()==audits
    with legacy.database.connect() as conn:
        assert conn.execute('SELECT count(*) FROM source_evidence_records').fetchone()[0]==0
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()


def read_predecessor(tmp_path, monkeypatch):
    """Real Gateway owners through80; seed retained historical bytes without old runtime."""
    from test_observability_source_record_chain import chain_state
    from types import SimpleNamespace
    from apps.aiops_k8s_gateway.dsh_chat_schema import register_fact_observation_migration
    register_fact_observation_migration()
    f=chain_state(tmp_path/'current',monkeypatch)
    with f.evidence.db.connect() as conn:
        tables=[r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        retained={t:[dict(r) for r in conn.execute('SELECT * FROM '+t)] for t in tables}
    db=gateway_db.GatewayDatabase(tmp_path/'predecessor80.db')
    with monkeypatch.context() as prior:
        for version in list(gateway_db._MIGRATIONS):
            if version>80:prior.delitem(gateway_db._MIGRATIONS,version)
        with db.connect() as conn:
            conn.execute('BEGIN IMMEDIATE');conn.execute('PRAGMA defer_foreign_keys=ON')
            for table in [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]:
                if table in ('schema_migrations','sqlite_sequence'):continue
                columns=[r[1] for r in conn.execute('PRAGMA table_info('+table+')')]
                for row in retained.get(table,[]):
                    names=[c for c in columns if c in row]
                    conn.execute('INSERT OR IGNORE INTO '+table+' ('+','.join(names)+') VALUES ('+
                                 ','.join('?' for _ in names)+')',[row[c] for c in names])
            conn.execute("INSERT INTO source_evidence_sources(source_key) VALUES ('old-source')")
            conn.execute("INSERT INTO source_evidence_records VALUES (?, 'old-issuer','source_policy','old',1,'old-source',NULL,?, '{}','old','future')",('c'*64,b'{}'))
            assert conn.execute('SELECT max(version) FROM schema_migrations').fetchone()[0]==80
            assert not conn.execute('PRAGMA foreign_key_check').fetchall()
    return SimpleNamespace(db=db)



def old_read_rows(conn):
    return {table: [tuple(r) for r in conn.execute('SELECT * FROM '+table+' ORDER BY rowid')]
            for table in ('tool_calls', 'tool_fact_payloads', 'source_evidence_records',
                          'source_evidence_sets', 'source_evidence_set_members',
                          'source_evidence_challenges', 'mcp_verifications', 'admin_audit', 'dsh_chat_inputs')}


@pytest.mark.parametrize('failure', [False, True])
def test_read81_real_gateway80_forward_atomic_retry_reopen_preserves_legacy_facts(tmp_path, monkeypatch, failure):
    f = read_predecessor(tmp_path, monkeypatch)
    with sqlite3.connect(f.db.db_path) as conn:
        before = old_read_rows(conn)
        versions = conn.execute('SELECT * FROM schema_migrations ORDER BY version').fetchall()
        assert versions[-1][0] == 80 and before['tool_fact_payloads'] and before['source_evidence_records']
    if failure:
        with monkeypatch.context() as broken:
            broken.setitem(gateway_db._MIGRATIONS, READ_SCHEMA_VERSION, MIGRATIONS[-1][1]+'\nINVALID SQL;')
            with pytest.raises(sqlite3.DatabaseError): f.db.connect()
        with sqlite3.connect(f.db.db_path) as conn:
            assert old_read_rows(conn) == before
            assert conn.execute('SELECT * FROM schema_migrations ORDER BY version').fetchall() == versions
            assert not conn.execute("SELECT name FROM sqlite_master WHERE name LIKE 'source_evidence_read_%'").fetchall()
    for _ in range(2):
        with f.db.connect() as conn:
            assert old_read_rows(conn) == before
            assert conn.execute('SELECT max(version) FROM schema_migrations').fetchone()[0] == max(gateway_db._MIGRATIONS)
            for table in ('acceptances', 'receipts', 'phases'):
                assert conn.execute('SELECT count(*) FROM source_evidence_read_'+table).fetchone()[0] == 0
            assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
            assert conn.execute('PRAGMA foreign_keys').fetchone()[0] == 1
            assert not conn.execute('PRAGMA foreign_key_check').fetchall()
