"""Migration 72 from a real v71 database; no implicit verification backfill."""
from __future__ import annotations

import json
import sqlite3

import pytest

from apps.aiops_k8s_gateway import gateway_db
from apps.aiops_k8s_gateway.mcp_registry import MCPRegistryError
from apps.aiops_k8s_gateway.mcp_verification_schema import (
    SCHEMA_VERSION, SCOPE_PROOF_SCHEMA_VERSION, _SCHEMA,
)
from test_gateway_mcp_registry import _registry, POLICY, HEALTH, ALLOWED_SCOPE, FROZEN_SCOPE

TARGET = {"resource_type": "k8s.deployment@1", "identity": {"cluster_id": "cluster-a",
          "namespace": "payments", "workload_kind": "Deployment", "workload_name": "web"}}


def predecessor(tmp_path, monkeypatch):
    owner = _registry(tmp_path)
    # Register current dependencies in another DB before selecting the real v71 schema.
    gateway_db.GatewayDatabase(tmp_path / "registry-baseline.db").connect().close()
    with monkeypatch.context() as prior:
        prior.delitem(gateway_db._MIGRATIONS, SCHEMA_VERSION)
        for version in list(gateway_db._MIGRATIONS):
            if version > 71:
                prior.delitem(gateway_db._MIGRATIONS, version)
        owner.create(name="old verified", endpoint="https://fixture.invalid", credential=None,
                     capabilities=POLICY, scopes=[{"resource_type": "k8s.deployment@1", "match": {**entry, "workload_kind": None, "workload_name": None}} for entry in ALLOWED_SCOPE], enabled=True,
                     actor_id="admin", reason="old create", request_id="old-create")
        with owner.database.connect() as conn:
            conn.execute("""UPDATE mcp_integrations SET verification_state='verified',
                verified_revision=revision, verification_reason=NULL, health_status='ok',
                capability_snapshot_json=?, verified_snapshot_json=?""",
                (json.dumps(HEALTH["capabilities"]), json.dumps(HEALTH["capabilities"])))
            assert conn.execute("SELECT max(version) FROM schema_migrations").fetchone()[0] == 71
    return owner


def test_migration72_requires_explicit_verification_and_preserves_observations(tmp_path, monkeypatch):
    owner = predecessor(tmp_path, monkeypatch)
    with sqlite3.connect(owner.database.db_path) as conn:
        before = conn.execute("SELECT * FROM mcp_integrations").fetchone()
        audit = conn.execute("SELECT * FROM admin_audit").fetchall()
        versions = conn.execute("SELECT * FROM schema_migrations ORDER BY version").fetchall()
    with owner.database.connect() as conn:
        after = tuple(conn.execute("SELECT * FROM mcp_integrations").fetchone())
        assert after == (*before, None)
        migrated_audit = [tuple(r) for r in conn.execute("SELECT * FROM admin_audit ORDER BY id")]
        assert migrated_audit[:len(audit)] == audit
        # Other registered migrations own their cutover audit; MCP adds none implicitly.
        assert [tuple(r) for r in conn.execute(
            "SELECT * FROM admin_audit WHERE target_type='mcp_integration' ORDER BY id"
        )] == [row for row in audit if row[2] == "mcp_integration"]
        assert [tuple(r) for r in conn.execute("SELECT * FROM schema_migrations ORDER BY version")][:len(versions)] == versions
        assert conn.execute("SELECT max(version) FROM schema_migrations").fetchone()[0] == max(gateway_db._MIGRATIONS)
        assert conn.execute("SELECT * FROM mcp_verifications").fetchall() == []
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
        assert owner.provider_bindings_in(conn, target=TARGET) == {}
        legacy_binding = {"integration_id": "mcp-1", "integration_revision": "mcp-revision-1",
                          "verification_id": "missing", "verification_digest": "0" * 64,
                          "capability": "query_metrics", "capability_version": "prometheus-query-v1"}
        assert owner.binding_denial_in(conn, legacy_binding, target=TARGET) == "integration_unavailable"
    assert owner.authorized_snapshot(FROZEN_SCOPE, actor_id="sre", request_id="legacy") == {}
    with owner.database.connect() as conn:
        assert conn.execute("SELECT current_verification_id FROM mcp_integrations").fetchone()[0] is None
        assert not conn.execute("SELECT * FROM mcp_verifications").fetchall()
    owner.verify("mcp-1", actor_id="admin", reason="explicit verification", request_id="reverify", probe=lambda *_: HEALTH)
    with owner.database.connect() as conn:
        current = conn.execute("SELECT current_verification_id FROM mcp_integrations").fetchone()[0]
        assert current
        bindings = owner.provider_bindings_in(conn, target=TARGET)
        assert set(bindings) == {"query_metrics"}
        bound = bindings["query_metrics"]
        assert bound["integration_id"] == "mcp-1" and bound["integration_revision"] == "mcp-revision-1"
        assert bound["verification_id"] == current
        assert owner.binding_denial_in(conn, bound, target=TARGET) is None
        snapshot = [tuple(r) for r in conn.execute("SELECT * FROM mcp_verifications")]
    # Explicit local verification yields identity, never an ordinary observability read permit.
    sent = []
    with pytest.raises(MCPRegistryError, match="not authorized") as denied:
        owner.invoke_bound(bound, {}, target=TARGET, actor_id="sre", request_id="ordinary-read",
                           send=lambda *args, **kwargs: sent.append(args))
    assert denied.value.code == "integration_unavailable" and sent == []
    with owner.database.connect() as conn:
        assert [tuple(r) for r in conn.execute("SELECT * FROM mcp_verifications")] == snapshot
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()


def test_migration72_verification_rows_are_immutable_and_foreign_keys_enforced(tmp_path):
    owner = _registry(tmp_path)
    owner.create(name="verified", endpoint="https://fixture.invalid", credential=None, capabilities=POLICY,
                 scopes=[{"resource_type": "k8s.deployment@1", "match": {**entry, "workload_kind": None, "workload_name": None}} for entry in ALLOWED_SCOPE], enabled=True, actor_id="admin", reason="create", request_id="create")
    owner.verify("mcp-1", actor_id="admin", reason="verify", request_id="verify", probe=lambda *_: HEALTH)
    with owner.database.connect() as conn:
        original = tuple(conn.execute("SELECT * FROM mcp_verifications").fetchone())
        for column in ("id", "integration_id", "integration_revision", "observed_json",
                       "digest", "verified_by", "verified_at", "observability_scope_proof_json"):
            with pytest.raises(sqlite3.IntegrityError, match="immutable"):
                conn.execute(f"UPDATE mcp_verifications SET {column}={column}")
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute("DELETE FROM mcp_verifications")
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            conn.execute("UPDATE mcp_integrations SET current_verification_id='absent'")
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            conn.execute(
                """INSERT INTO mcp_verifications
                   (id,integration_id,integration_revision,observed_json,digest,verified_by,verified_at)
                   VALUES ('invalid','absent','r','[]',?,'admin',1)""", ("0" * 64,),
            )
        assert tuple(conn.execute("SELECT * FROM mcp_verifications").fetchone()) == original


def test_migration72_failure_rolls_back_schema_pointer_and_version(tmp_path, monkeypatch):
    owner = predecessor(tmp_path, monkeypatch)
    with sqlite3.connect(owner.database.db_path) as conn:
        before = conn.execute("SELECT * FROM mcp_integrations").fetchall()
    with monkeypatch.context() as failure:
        failure.setitem(gateway_db._MIGRATIONS, SCHEMA_VERSION, _SCHEMA + "\nINVALID SQL;")
        with pytest.raises(sqlite3.DatabaseError):
            owner.database.connect()
    with sqlite3.connect(owner.database.db_path) as conn:
        assert conn.execute("SELECT * FROM mcp_integrations").fetchall() == before
        assert not conn.execute("SELECT name FROM sqlite_master WHERE name LIKE 'mcp_verifications%'").fetchall()
        assert "current_verification_id" not in [r[1] for r in conn.execute("PRAGMA table_info(mcp_integrations)")]
        assert not conn.execute("SELECT 1 FROM schema_migrations WHERE version=72").fetchall()
    with owner.database.connect() as conn:
        assert conn.execute("SELECT current_verification_id FROM mcp_integrations").fetchone()[0] is None


def test_migration74_preserves_v72_observations_and_rollback_keeps_proof_absent(tmp_path, monkeypatch):
    from apps.aiops_k8s_gateway.mcp_verification_schema import _SCOPE_PROOF_SCHEMA
    owner = _registry(tmp_path)
    with monkeypatch.context() as prior:
        prior.delitem(gateway_db._MIGRATIONS, SCOPE_PROOF_SCHEMA_VERSION)
        owner.create(name='old source', endpoint='https://fixture.invalid', credential=None,
                     capabilities=POLICY, scopes=[{"resource_type": "k8s.deployment@1", "match": {**entry, "workload_kind": None, "workload_name": None}} for entry in ALLOWED_SCOPE], enabled=True,
                     actor_id='admin', reason='predecessor', request_id='predecessor')
        with owner.database.connect() as conn:
            conn.execute("INSERT INTO mcp_verifications VALUES ('old','mcp-1','mcp-revision-1',?,?,'admin',1)",
                         (json.dumps(HEALTH['capabilities']), '0' * 64))
            before = tuple(conn.execute('SELECT * FROM mcp_verifications').fetchone())
            audit = [tuple(r) for r in conn.execute('SELECT * FROM admin_audit')]
    with monkeypatch.context() as failed:
        failed.setitem(gateway_db._MIGRATIONS, SCOPE_PROOF_SCHEMA_VERSION, _SCOPE_PROOF_SCHEMA + '\nINVALID SQL;')
        with pytest.raises(sqlite3.DatabaseError):
            owner.database.connect()
    with sqlite3.connect(owner.database.db_path) as conn:
        assert conn.execute('SELECT * FROM mcp_verifications').fetchone() == before
        assert 'observability_scope_proof_json' not in [r[1] for r in conn.execute('PRAGMA table_info(mcp_verifications)')]
        assert not conn.execute('SELECT 1 FROM schema_migrations WHERE version=74').fetchall()
    with owner.database.connect() as conn:
        assert tuple(conn.execute('SELECT * FROM mcp_verifications').fetchone()) == (*before, None)
        assert [tuple(r) for r in conn.execute('SELECT * FROM admin_audit')] == audit
        assert conn.execute('PRAGMA foreign_keys').fetchone()[0] == 1
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
        with pytest.raises(sqlite3.IntegrityError, match='immutable'):
            conn.execute("UPDATE mcp_verifications SET observability_scope_proof_json='{}'")
