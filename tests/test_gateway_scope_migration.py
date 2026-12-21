"""Migration71 gates through the real SQLite runner and registry consumers."""
from __future__ import annotations

import itertools
import json
import sqlite3
from pathlib import Path

import pytest

from apps.aiops_k8s_gateway import gateway_db
from apps.aiops_k8s_gateway.gateway_db import GatewayDatabase
from apps.aiops_k8s_gateway.mcp_registry import MCPRegistry
from apps.aiops_k8s_gateway.skill_registry import SkillRegistry, SkillRegistryError
from apps.aiops_k8s_gateway.scope_migration_schema import SCHEMA_VERSION

FIXTURE = Path(__file__).parent / "fixtures/k8s_catalog_v69/catalog.sql"
OLD_SCOPE = [{"cluster_id": "cluster-a", "namespace": "staging"},
             {"cluster_id": "cluster-a", "namespace": None}]
HEALTH = [{"name": "query_metrics", "version": "prometheus-query-v1",
           "read_only": True, "mutation": False, "path": "/query_metrics"}]
REQUIRED = [{"integration_id": "mcp-old", "integration_revision": "original-revision",
             "name": "query_metrics", "version": "prometheus-query-v1"}]


@pytest.fixture(autouse=True)
def migration71_boundary(monkeypatch):
    # This suite compares the exact v70 -> v71 rows, independently of later migrations.
    for version in list(gateway_db._MIGRATIONS):
        if version > SCHEMA_VERSION:
            monkeypatch.delitem(gateway_db._MIGRATIONS, version)


def _v70(tmp_path, monkeypatch):
    path = tmp_path / "gateway.db"
    with sqlite3.connect(path) as conn:
        conn.executescript(FIXTURE.read_text())
    # Advance only through 70 to seed a real predecessor; restore registration
    # before the actual upgrade. Never rewrite a historical migration.
    with monkeypatch.context() as setup:
        setup.delitem(gateway_db._MIGRATIONS, SCHEMA_VERSION)
        with GatewayDatabase(path).connect():
            pass
    return GatewayDatabase(path)


def _seed(database, *, skill_scope=OLD_SCOPE, mcp_scope=OLD_SCOPE):
    with sqlite3.connect(database.db_path) as conn:
        conn.execute("""INSERT INTO mcp_integrations
            (id,name,endpoint,capabilities_json,allowed_scope_json,enabled,revision,verification_state,
             verified_revision,capability_snapshot_json,health_status,created_at,updated_at)
            VALUES ('mcp-old','fixture','https://fixture.invalid',?,?,1,'original-revision','verified',
                    'original-revision',?,'ok',1,1)""",
                     (json.dumps([{k: v for k, v in HEALTH[0].items() if k in ("name", "version", "read_only")}]),
                      json.dumps(mcp_scope), json.dumps(HEALTH)))
        conn.execute("INSERT INTO skills VALUES ('skill-old','fixture',NULL,1,1)")
        conn.execute("""INSERT INTO skill_versions VALUES
            ('skill-old',1,'fixture','[]',?,?,'admin','fixture',1)""",
                     (json.dumps(skill_scope), json.dumps(REQUIRED)))


def _rows(conn):
    tables = [row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
    return {table: [tuple(row) for row in conn.execute(f'SELECT * FROM "{table}" ORDER BY rowid')]
            for table in tables}


def _converted(old):
    return [{"resource_type": "k8s.deployment@1",
             "match": {**entry, "workload_kind": None, "workload_name": None}} for entry in old]


def test_migration71_preserves_coverage_revision_history_and_is_idempotent(tmp_path, monkeypatch):
    database = _v70(tmp_path, monkeypatch)
    _seed(database)
    with sqlite3.connect(database.db_path) as conn:
        before = _rows(conn)
    with database.connect() as conn:
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        after = _rows(conn)
    assert json.loads(after["skill_versions"][0][4]) == _converted(OLD_SCOPE)
    assert json.loads(after["mcp_integrations"][0][8]) == _converted(OLD_SCOPE)
    # Only the two designated JSON columns and one version row change.
    for table, index in (("skill_versions", 4), ("mcp_integrations", 8)):
        expected = list(before[table][0])
        expected[index] = after[table][0][index]
        assert after[table][0] == tuple(expected)
    for table in before.keys() - {"skill_versions", "mcp_integrations", "schema_migrations"}:
        assert after[table] == before[table], table
        assert [[type(value) for value in row] for row in after[table]] == [
            [type(value) for value in row] for row in before[table]], table
    assert after["schema_migrations"][:-1] == before["schema_migrations"]
    assert after["schema_migrations"][-1][0] == 71
    with database.connect() as conn:
        assert _rows(conn) == after
    mcp, skills = MCPRegistry(database), SkillRegistry(database)
    assert mcp.get("mcp-old")["scopes"] == _converted(OLD_SCOPE)
    assert skills.get("skill-old")["versions"][0]["scopes"] == _converted(OLD_SCOPE)
    for cluster, namespace in itertools.product(("cluster-a", "cluster-b"), ("staging", "prod")):
        scope = {"resources": [{"cluster_id": cluster, "namespace": namespace}]}
        # Migration 71 preserves the scope, but cannot backfill the later source proof.
        assert mcp.authorized_snapshot(scope, actor_id="actor", request_id="coverage") == {}


@pytest.mark.parametrize("table", ["skill_versions", "mcp_integrations"])
@pytest.mark.parametrize("scope", [
    [], {}, [{"cluster_id": "cluster-a"}], [{"cluster_id": None, "namespace": None}],
    [{"cluster_id": True, "namespace": None}], [{"cluster_id": "", "namespace": None}],
    [{"cluster_id": "cluster-a", "namespace": 1}],
    [{"cluster_id": "cluster-a", "namespace": None, "extra": None}],
    [{"resource_type": "k8s.deployment@1", "match": {}}],
])
def test_migration71_invalid_predecessor_rolls_back_both_owners(tmp_path, monkeypatch, table, scope):
    database = _v70(tmp_path, monkeypatch)
    _seed(database, skill_scope=scope if table == "skill_versions" else OLD_SCOPE,
          mcp_scope=scope if table == "mcp_integrations" else OLD_SCOPE)
    with sqlite3.connect(database.db_path) as conn:
        before = _rows(conn)
    with pytest.raises(sqlite3.DatabaseError):
        database.connect()
    with sqlite3.connect(database.db_path) as conn:
        assert _rows(conn) == before
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='scope_migration_guard'").fetchall()


def test_migration71_midway_write_failure_rolls_back_first_owner_and_can_retry(tmp_path, monkeypatch):
    database = _v70(tmp_path, monkeypatch)
    _seed(database)
    with sqlite3.connect(database.db_path) as conn:
        conn.executescript("""CREATE TRIGGER reject_scope BEFORE UPDATE OF allowed_scope_json ON mcp_integrations
            BEGIN SELECT RAISE(ABORT,'scope write fault'); END;""")
        before = _rows(conn)
    with pytest.raises(sqlite3.IntegrityError, match="scope write fault"):
        database.connect()
    with sqlite3.connect(database.db_path) as conn:
        assert _rows(conn) == before
        conn.execute("DROP TRIGGER reject_scope")
    with database.connect() as conn:
        assert conn.execute("SELECT max(version) FROM schema_migrations").fetchone()[0] == 71


def test_migration71_disjoint_scope_stays_denied_by_management_and_runtime(tmp_path, monkeypatch):
    database = _v70(tmp_path, monkeypatch)
    _seed(database, skill_scope=[{"cluster_id": "cluster-b", "namespace": "prod"}],
          mcp_scope=[{"cluster_id": "cluster-a", "namespace": "staging"}])
    mcp, skills = MCPRegistry(database), SkillRegistry(database)
    assert skills.get("skill-old", mcp.list())["versions"][0]["dependency"]["reason_code"] == "mcp_scope_not_covered"
    with pytest.raises(SkillRegistryError):
        skills.set_enabled("skill-old", version=1, expected_active_version=None, mcp_integrations=mcp.list(),
                           actor_id="admin", reason="review", request_id="disjoint-enable")
    assert not skills.get("skill-old")["enabled"]
    assert not mcp.authorized_snapshot({"resources": [{"cluster_id": "cluster-b", "namespace": "prod"}]},
                                       actor_id="actor", request_id="disjoint-use")
    with database.connect() as conn:
        assert not conn.execute("SELECT 1 FROM admin_audit WHERE request_id='disjoint-enable' AND result='success'").fetchall()
