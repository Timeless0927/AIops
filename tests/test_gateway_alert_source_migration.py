"""Migration86 on fresh ordering and already87 databases, using the real set runner."""
import sqlite3
from contextlib import closing

import pytest

from apps.aiops_k8s_gateway import gateway_db
from apps.aiops_k8s_gateway.alert_source_schema import SCHEMA_VERSION
from dsh_gateway_fixtures import gateway_state


def legacy_database(tmp_path, monkeypatch, *, already87):
    sql = gateway_db._MIGRATIONS[86]
    with monkeypatch.context() as patch:
        patch.delitem(gateway_db._MIGRATIONS, 86)
        if not already87:
            patch.delitem(gateway_db._MIGRATIONS, 87)
        state = gateway_state(tmp_path)
    with closing(sqlite3.connect(state.database.db_path)) as conn:
        conn.execute("""INSERT INTO incidents(id,title,severity,status,created_at,updated_at,cluster_id,namespace,
                     alertname,binding_status) VALUES ('old','Old','medium','active',1,1,'cluster-test','shop','Old','unbound')""")
        conn.execute("""INSERT INTO alert_signals(id,incident_id,cluster_id,fingerprint,alertname,status,severity,
                      started_at,created_at,updated_at) VALUES ('old-signal','old','cluster-test','fp','Old','firing',
                      'medium','unproven old time',1,1)""")
        conn.commit()
    return state, sql


@pytest.mark.parametrize("already87", [False, True])
def test_86_before87_and_87_before86_preserve_legacy_history(tmp_path, monkeypatch, already87):
    state, _ = legacy_database(tmp_path, monkeypatch, already87=already87)
    order = []
    connect = sqlite3.connect

    def traced(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.set_trace_callback(lambda sql: order.append(sql) if "INSERT INTO schema_migrations" in sql else None)
        return conn

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", traced)
        with closing(state.database.connect()) as conn:
            assert SCHEMA_VERSION == 86
            row = conn.execute("SELECT * FROM alert_signals WHERE id='old-signal'").fetchone()
            assert row["started_at"] == "unproven old time" and row["source_id"] is None
            for table in ("alert_sources", "alert_source_proofs", "alert_source_events", "alert_signal_heads"):
                assert conn.execute("SELECT count(*) FROM " + table).fetchone()[0] == 0
            assert not conn.execute("PRAGMA foreign_key_check").fetchall()
            assert {r[0] for r in conn.execute("SELECT version FROM schema_migrations")} == set(gateway_db._MIGRATIONS)
    applied = [86 if "VALUES (86," in sql else 87 for sql in order]
    assert applied == ([86] if already87 else [86, 87])
    with closing(state.database.connect()) as conn:
        assert conn.execute("SELECT count(*) FROM alert_signals").fetchone()[0] == 1


@pytest.mark.parametrize("failure", ["ddl", "version"])
def test_migration_failure_preserves_version_foreign_keys_and_history(tmp_path, monkeypatch, failure):
    state, sql = legacy_database(tmp_path, monkeypatch, already87=True)
    with closing(sqlite3.connect(state.database.db_path)) as conn:
        before = conn.execute("SELECT * FROM schema_migrations ORDER BY version").fetchall()
        history = conn.execute("SELECT * FROM alert_signals").fetchall()
        schema87 = conn.execute("SELECT type,name,sql FROM sqlite_master WHERE name LIKE 'observability_read_%' ORDER BY name").fetchall()
    bad_sql = sql + (" INVALID SQL;" if failure == "ddl" else " INSERT INTO schema_migrations VALUES (86,0);")
    with monkeypatch.context() as patch:
        patch.setitem(gateway_db._MIGRATIONS, 86, bad_sql)
        with pytest.raises(sqlite3.Error):
            state.database.connect()
    with closing(sqlite3.connect(state.database.db_path)) as conn:
        assert conn.execute("SELECT * FROM schema_migrations ORDER BY version").fetchall() == before
        assert conn.execute("SELECT * FROM alert_signals").fetchall() == history
        assert not conn.execute("SELECT name FROM sqlite_master WHERE name LIKE 'alert_source_%'").fetchall()
        assert conn.execute("SELECT type,name,sql FROM sqlite_master WHERE name LIKE 'observability_read_%' ORDER BY name").fetchall() == schema87
    with closing(state.database.connect()) as conn:
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()


def test_source_proofs_revisions_and_receipts_have_immutable_links(tmp_path):
    from test_gateway_alert_sources import source_scene, configure, receive
    s = source_scene(tmp_path)
    configure(s)
    receipt = receive(s)["receipts"][0]
    with closing(s.state.database.connect()) as conn:
        for table in ("alert_source_revisions", "alert_source_proofs", "alert_source_events"):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute("DELETE FROM " + table)
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE alert_source_proofs SET source_id='not-a' WHERE proof_ref=?", (receipt["proof_ref"],))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE alert_signal_heads SET started_at='1970-01-01T00:00:00.000000Z'")
