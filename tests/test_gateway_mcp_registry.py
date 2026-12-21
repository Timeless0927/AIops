from __future__ import annotations

import json
import hashlib
from pathlib import Path

import pytest

from apps.aiops_k8s_gateway.mcp_registry import MCPRegistry, MCPRegistryError
from apps.aiops_k8s_gateway import connector_enrollments as _connector_enrollments  # noqa: F401


POLICY = [{"name": "query_metrics", "version": "prometheus-query-v1", "read_only": True}]
ALLOWED_SCOPE = [{"cluster_id": "cluster-a", "namespace": "payments"}]
HEALTH = {
    "status": "ok",
    "capabilities": [{
        "name": "query_metrics",
        "version": "prometheus-query-v1",
        "read_only": True,
        "mutation": False,
        "path": "/query_metrics",
    }],
}
FROZEN_SCOPE = {
    "resource_type": "k8s.deployment@1",
    "identity": {"cluster_id": "cluster-a", "namespace": "payments", "workload_kind": "Deployment", "workload_name": "checkout"},
}

SCOPE_CONFIG = """scrape_configs:
  - job_name: kube-state-metrics
    honor_labels: false
    static_configs:
      - targets: [ksm.fixture.invalid:8080]
  - job_name: annotated-pods
    honor_labels: false
    kubernetes_sd_configs:
      - role: pod
    relabel_configs:
      - source_labels: [__meta_kubernetes_namespace]
        target_label: namespace
      - source_labels: [__meta_kubernetes_pod_name]
        target_label: pod
"""


def _scope_reader(integration, request_id, *, config_yaml=SCOPE_CONFIG):
    import yaml
    canonical = json.dumps(yaml.safe_load(config_yaml), ensure_ascii=False,
                           sort_keys=True, separators=(",", ":")).encode()
    sha = lambda text: hashlib.sha256(text.encode()).hexdigest()
    return {"source_type": "prometheus_status_config", "integration_id": integration["id"],
            "integration_revision": integration["revision"],
            "endpoint_digest": sha(integration["endpoint"]), "source_endpoint_digest": sha("https://prom.fixture.invalid"),
            "source_binding_digest": sha("operator-approved-source"),
            "expected_config_digest": hashlib.sha256(canonical).hexdigest(), "config_yaml": config_yaml}


def _registry(tmp_path: Path, *, scope_reader=_scope_reader, verification_id=None) -> MCPRegistry:
    key = tmp_path / "mcp-key"
    key.write_bytes(b"k" * 32)
    return MCPRegistry(
        tmp_path / "gateway.db",
        key_path=key,
        clock=lambda: 1_700_000_000.0,
        id_factory=lambda: "mcp-1",
        revision_id=lambda: "mcp-revision-1",
        nonce_source=lambda size: b"n" * size,
        verification_id=verification_id,
    )


def test_registration_masks_and_encrypts_credential_and_audits_actor_request(tmp_path: Path) -> None:
    registry = _registry(tmp_path)

    created = registry.create(
        name="Prometheus production",
        endpoint="https://mcp.example.test",
        credential="mcp-plaintext-secret",
        capabilities=POLICY,
        scopes=[{"resource_type": "k8s.deployment@1", "match": {**entry, "workload_kind": None, "workload_name": None}} for entry in ALLOWED_SCOPE],
        enabled=True,
        actor_id="user:admin",
        reason="register approved metrics source",
        request_id="mcp-create-1",
    )

    assert created["credential_configured"] is True
    assert created["verification"] == {
        "state": "unverified", "reason_code": "verification_required", "verified_revision": None,
    }
    assert registry.list() == [created]
    serialized = json.dumps(created, ensure_ascii=False)
    assert "mcp-plaintext-secret" not in serialized

    with registry.database.connect() as conn:
        row = conn.execute(
            "SELECT credential_nonce, credential_ciphertext, credential_sha256 FROM mcp_integrations"
        ).fetchone()
        audit = conn.execute(
            "SELECT actor_id, action, reason, request_id, before_json, after_json FROM admin_audit "
            "WHERE target_type = 'mcp_integration'"
        ).fetchone()
    assert bytes(row["credential_ciphertext"]) != b"mcp-plaintext-secret"
    assert "mcp-plaintext-secret" not in json.dumps(dict(row), default=str)
    assert dict(audit) == {
        "actor_id": "user:admin",
        "action": "mcp_integration_create",
        "reason": "register approved metrics source",
        "request_id": "mcp-create-1",
        "before_json": None,
        "after_json": json.dumps(created, ensure_ascii=False, sort_keys=True),
    }


def test_health_verified_metrics_stays_closed_without_source_freshness(tmp_path: Path) -> None:
    registry = _registry(tmp_path)
    registry.create(
        name="Prometheus production", endpoint="https://mcp.example.test", credential=None,
        capabilities=POLICY, scopes=[{"resource_type": "k8s.deployment@1", "match": {**entry, "workload_kind": None, "workload_name": None}} for entry in ALLOWED_SCOPE], enabled=True,
        actor_id="user:admin", reason="register", request_id="mcp-create-1",
    )

    verified = registry.verify(
        "mcp-1", actor_id="user:admin", reason="verify exact capability",
        request_id="mcp-verify-1", probe=lambda *_args: HEALTH,
    )
    snapshot = registry.authorized_snapshot(
        FROZEN_SCOPE, actor_id="user:sre", request_id="chat-1",
    )

    assert verified["verification"] == {
        "state": "verified", "reason_code": None, "verified_revision": "mcp-revision-1",
    }
    assert verified["health"] == {"status": "ok", "checked_at": 1_700_000_000.0, "error": None}
    assert set(snapshot) == {"query_metrics"}
    assert registry.authorized_snapshot(
        {**FROZEN_SCOPE, "identity": {**FROZEN_SCOPE["identity"], "namespace": "orders"}},
        actor_id="user:sre", request_id="chat-2",
    ) == {}
    binding = {key: value for key, value in snapshot["query_metrics"].items()
               if key not in {"name", "version", "enabled", "read_only", "mutation"}}
    with pytest.raises(MCPRegistryError):
        registry.invoke_bound(binding, {}, target=FROZEN_SCOPE, actor_id="user:sre", request_id="chat-1",
                              send=lambda *args, **kwargs: pytest.fail("ordinary sender opened observability read"))
    with registry.database.connect() as conn:
        assert conn.execute("SELECT 1 FROM admin_audit WHERE action='mcp_integration_invoke_denied' AND request_id='chat-1'").fetchone()


def test_changed_or_mutation_like_snapshot_fails_closed_and_preserves_comparison(tmp_path: Path) -> None:
    registry = _registry(tmp_path)
    registry.create(
        name="Prometheus production", endpoint="https://mcp.example.test", credential=None,
        capabilities=POLICY, scopes=[{"resource_type": "k8s.deployment@1", "match": {**entry, "workload_kind": None, "workload_name": None}} for entry in ALLOWED_SCOPE], enabled=True,
        actor_id="user:admin", reason="register", request_id="mcp-create-1",
    )
    registry.verify(
        "mcp-1", actor_id="user:admin", reason="initial verification",
        request_id="mcp-verify-1", probe=lambda *_args: HEALTH,
    )
    changed_health = {
        **HEALTH,
        "capabilities": [{**HEALTH["capabilities"][0], "version": "prometheus-query-v2", "mutation": True}],
    }

    changed = registry.verify(
        "mcp-1", actor_id="user:admin", reason="detect drift",
        request_id="mcp-verify-2", probe=lambda *_args: changed_health,
    )

    assert changed["verification"]["state"] == "failed"
    assert changed["verification"]["reason_code"] == "capability_snapshot_changed"
    assert changed["capability_changed"] is True
    assert changed["verified_capability_snapshot"] == HEALTH["capabilities"]
    assert changed["capability_snapshot"] == changed_health["capabilities"]
    assert registry.authorized_snapshot(
        FROZEN_SCOPE, actor_id="user:sre", request_id="chat-after-drift",
    ) == {}


def test_update_disables_and_invalidates_revision_bound_verification(tmp_path: Path) -> None:
    registry = _registry(tmp_path)
    registry.create(
        name="Prometheus production", endpoint="https://mcp.example.test", credential=None,
        capabilities=POLICY, scopes=[{"resource_type": "k8s.deployment@1", "match": {**entry, "workload_kind": None, "workload_name": None}} for entry in ALLOWED_SCOPE], enabled=True,
        actor_id="user:admin", reason="register", request_id="mcp-create-1",
    )
    registry.verify(
        "mcp-1", actor_id="user:admin", reason="verify",
        request_id="mcp-verify-1", probe=lambda *_args: HEALTH,
    )

    updated = registry.update(
        "mcp-1", name="Prometheus production", endpoint="https://mcp.example.test",
        credential=None, capabilities=POLICY, scopes=[{"resource_type": "k8s.deployment@1", "match": {**entry, "workload_kind": None, "workload_name": None}} for entry in ALLOWED_SCOPE], enabled=False,
        expected_revision="mcp-revision-1", actor_id="user:admin", reason="disable unsafe source",
        request_id="mcp-disable-1",
    )

    assert updated["enabled"] is False
    assert updated["verification"] == {
        "state": "unverified", "reason_code": "verification_required", "verified_revision": None,
    }
    assert registry.authorized_snapshot(
        FROZEN_SCOPE, actor_id="user:sre", request_id="investigation-1",
    ) == {}
