"""Scope behavior through real registry interfaces, schema and audits."""
from __future__ import annotations

import copy
import json

import pytest

from apps.aiops_k8s_gateway.mcp_registry import MCPRegistryError
from apps.aiops_k8s_gateway.skill_registry import SkillRegistryError
from apps.aiops_k8s_gateway.resource_types import ResourceTypes
from test_gateway_resource_type_registration import enable, specification
from test_gateway_mcp_registry import _registry as mcp_registry, POLICY, HEALTH
from test_gateway_skill_registry import _registry as skill_registry, REQUIRED_MCP

CANONICAL = [{"resource_type": "synthetic.netdevice@1", "match": {"device": None, "site": "east"}}]
LEGACY = [{"cluster_id": "cluster-a", "namespace": None}]
LEGACY_CANONICAL = [{"resource_type": "k8s.deployment@1", "match": {
    "cluster_id": "cluster-a", "namespace": None, "workload_kind": None, "workload_name": None}}]
TARGET = {"resource_type": "synthetic.netdevice@1", "identity": {"device": "router-1", "site": "east"}}
CONTEXT = dict(actor_id="admin", reason="reviewed scope", request_id="scope-change")


def owners(tmp_path):
    mcp = mcp_registry(tmp_path)
    enable(ResourceTypes(mcp.database))
    return mcp, skill_registry(tmp_path)


def create_mcp(mcp, **scope):
    return mcp.create(name="metrics", endpoint="https://fixture.invalid", credential=None,
                      capabilities=POLICY, enabled=True, **scope, **CONTEXT)


def create_skill(skills, **scope):
    return skills.create(name="triage", instruction="read metrics", workflow=[], required_mcp=[],
                         **scope, **CONTEXT)


def verified(mcp):
    return mcp.verify("mcp-1", probe=lambda *_: HEALTH, **CONTEXT)


def test_canonical_storage_roundtrip_and_immutable_version_history(tmp_path):
    mcp, skills = owners(tmp_path)
    mixed = [*LEGACY_CANONICAL, *CANONICAL]
    integration = create_mcp(mcp, scopes=[*mixed, mixed[0]])
    assert "allowed_scope" not in integration
    assert len(integration["scopes"]) == 2
    skill = create_skill(skills, scopes=mixed)
    assert "applicable_scope" not in skill["versions"][0]
    with mcp.database.connect() as conn:
        assert json.loads(conn.execute("SELECT allowed_scope_json FROM mcp_integrations").fetchone()[0]) == integration["scopes"]
        assert json.loads(conn.execute("SELECT applicable_scope_json FROM skill_versions").fetchone()[0]) == skill["versions"][0]["scopes"]
    updated = mcp.update("mcp-1", name="changed", endpoint=integration["endpoint"], credential=None,
                         capabilities=POLICY, scopes=integration["scopes"], enabled=False,
                         expected_revision=integration["revision"], **CONTEXT)
    assert updated["scopes"] == integration["scopes"]
    skills.create_version("skill-1", instruction="new", workflow=[], required_mcp=[],
                          scopes=LEGACY_CANONICAL, **CONTEXT)
    versions = skills.get("skill-1")["versions"]
    assert versions[0] == skill["versions"][0]
    assert versions[1]["scopes"] == LEGACY_CANONICAL


@pytest.mark.parametrize("match", [
    {"cluster_id": None, "namespace": None, "workload_kind": None, "workload_name": None},
    {"cluster_id": "cluster-a", "namespace": "payments", "workload_kind": "Deployment", "workload_name": None},
    {"cluster_id": "cluster-a", "namespace": "payments", "workload_kind": None, "workload_name": "web"},
])
def test_canonical_k8s_scopes_preserve_cluster_and_workload_selectors(tmp_path, match):
    mcp, skills = owners(tmp_path)
    scopes = [{"resource_type": "k8s.deployment@1", "match": match}]
    assert create_mcp(mcp, scopes=scopes)["scopes"] == scopes
    assert create_skill(skills, scopes=scopes)["versions"][0]["scopes"] == scopes


@pytest.mark.parametrize("scope", [
    [], [{"resource_type": "synthetic.netdevice", "match": {"device": None, "site": "east"}}],
    [{"resource_type": "synthetic.netdevice@2", "match": {"device": None, "site": "east"}}],
    [{"resource_type": "synthetic.netdevice@1", "match": {}}],
    [{"resource_type": "synthetic.netdevice@1", "match": {"device": None}}],
    [{"resource_type": "synthetic.netdevice@1", "match": {"device": None, "site": "east", "extra": None}}],
    [{"resource_type": "synthetic.netdevice@1", "match": {"device": None, "site": "north"}}],
    [{"resource_type": "synthetic.netdevice@1", "match": {"device": False, "site": "east"}}],
    [{"resource_type": "synthetic.netdevice@1", "match": {"device": "", "site": "east"}}],
])
def test_malformed_scopes_rejected_without_rows_and_with_denial_audit(tmp_path, scope):
    mcp, skills = owners(tmp_path)
    with pytest.raises(MCPRegistryError):
        create_mcp(mcp, scopes=scope)
    with pytest.raises(SkillRegistryError):
        create_skill(skills, scopes=scope)
    assert mcp.list() == skills.list() == []
    with mcp.database.connect() as conn:
        audits = conn.execute("SELECT action,result FROM admin_audit WHERE action LIKE '%_denied'").fetchall()
        assert {tuple(row) for row in audits} == {
            ("mcp_integration_create_denied", "rejected"), ("skill_create_denied", "rejected")}


def test_generic_runtime_target_strict_schema_and_exact_registered_revision(tmp_path):
    mcp, skills = owners(tmp_path)
    create_mcp(mcp, scopes=CANONICAL)
    verified(mcp)
    skills.create(name="triage", instruction="read", workflow=[], scopes=CANONICAL,
                  required_mcp=REQUIRED_MCP, **CONTEXT)
    skills.set_enabled("skill-1", version=1, expected_active_version=None, mcp_integrations=mcp.list(), **CONTEXT)
    second = specification()
    second["version"] = 2
    enable(ResourceTypes(mcp.database), second)
    snapshot = mcp.authorized_snapshot(TARGET, **{k:v for k,v in CONTEXT.items() if k != "reason"})
    assert snapshot["query_metrics"]["integration_revision"] == "mcp-revision-1"
    assert skills.authorized_bindings(TARGET, snapshot, actor_id="sre", request_id="target-use")[0]["version"] == 1
    for bad in (
        {"resource_type": "synthetic.netdevice@1", "identity": {"device": "router-1"}},
        {"resource_type": "synthetic.netdevice@1", "identity": {"device": None, "site": "east"}},
        {"resource_type": "synthetic.netdevice@1", "identity": {"device": "router-1", "site": "north"}},
        {"resource_type": "synthetic.netdevice@2", "identity": TARGET["identity"]},
        {"resource_type": "synthetic.netdevice@99", "identity": TARGET["identity"]},
        {"resource_type": [], "identity": TARGET["identity"]},
        {"resources": [{"resource_type": "synthetic.netdevice@1", "cluster_id": "cluster-a", "namespace": "payments"}]},
        {"resources": [{"cluster_id": "cluster-a"}]},
    ):
        assert not mcp.authorized_snapshot(bad, actor_id="sre", request_id="target-denied")
        assert not skills.authorized_bindings(bad, snapshot, actor_id="sre", request_id="target-denied")
    with mcp.database.connect() as conn:
        assert conn.execute("SELECT 1 FROM admin_audit WHERE action='skill_use_denied' AND request_id='target-denied'").fetchone()


def test_narrow_workload_entry_cannot_cover_legacy_diagnosis_selector(tmp_path):
    mcp, skills = owners(tmp_path)
    exact = [{"resource_type": "k8s.deployment@1", "match": {
        "cluster_id": "cluster-a", "namespace": "payments", "workload_kind": "Deployment", "workload_name": "web"}}]
    create_mcp(mcp, scopes=exact)
    verified(mcp)
    create_skill(skills, scopes=exact)
    skills.set_enabled("skill-1", version=1, expected_active_version=None, mcp_integrations=mcp.list(), **CONTEXT)
    old = {"resources": [{"cluster_id": "cluster-a", "namespace": "payments"}]}
    assert not mcp.authorized_snapshot(old, actor_id="sre", request_id="legacy-use")
    assert not skills.authorized_bindings(old, {}, actor_id="sre", request_id="legacy-use")
    concrete = {"resource_type": "k8s.deployment@1", "identity": exact[0]["match"]}
    assert mcp.authorized_snapshot(concrete, actor_id="sre", request_id="exact-use")


def test_skill_dependency_scope_inclusion_and_projection_use_canonical_entries(tmp_path):
    mcp, skills = owners(tmp_path)
    create_mcp(mcp, scopes=CANONICAL)
    verified(mcp)
    broad = copy.deepcopy(CANONICAL)
    broad[0]["match"]["site"] = None
    skills.create(name="triage", instruction="read", workflow=[], scopes=broad,
                  required_mcp=REQUIRED_MCP, **CONTEXT)
    version = skills.get("skill-1", mcp.list())["versions"][0]
    assert version["dependency"]["reason_code"] == "mcp_scope_not_covered"
    with pytest.raises(SkillRegistryError):
        skills.set_enabled("skill-1", version=1, expected_active_version=None, mcp_integrations=mcp.list(), **CONTEXT)
    assert not skills.get("skill-1")["enabled"]


def test_scope_writes_and_success_audits_share_one_transaction(tmp_path):
    import sqlite3
    mcp, skills = owners(tmp_path)
    with mcp.database.connect() as conn:
        conn.executescript("""CREATE TRIGGER reject_registry_audit BEFORE INSERT ON admin_audit
            WHEN NEW.target_type IN ('mcp_integration','skill') AND NEW.result='success'
            BEGIN SELECT RAISE(ABORT,'registry audit fault'); END;""")
    with pytest.raises(sqlite3.IntegrityError, match="registry audit fault"):
        create_mcp(mcp, scopes=CANONICAL)
    with pytest.raises(sqlite3.IntegrityError, match="registry audit fault"):
        create_skill(skills, scopes=CANONICAL)
    assert mcp.list() == skills.list() == []
    with mcp.database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM skill_versions").fetchone()[0] == 0


def test_retired_registry_shape_cannot_issue_snapshot_while_skill_scope_stays_strict(tmp_path):
    mcp, skills = owners(tmp_path)
    create_mcp(mcp, scopes=[{"resource_type": "k8s.deployment@1", "match": {**entry, "workload_kind": None, "workload_name": None}} for entry in LEGACY])
    verified(mcp)
    create_skill(skills, scopes=[{"resource_type": "k8s.deployment@1", "match": {**entry, "workload_kind": None, "workload_name": None}} for entry in LEGACY])
    skills.set_enabled("skill-1", version=1, expected_active_version=None, mcp_integrations=mcp.list(), **CONTEXT)
    valid = {"resources": [{"cluster_id": "cluster-a", "namespace": "payments"}]}
    snapshot = mcp.authorized_snapshot(valid, actor_id="sre", request_id="valid-legacy")
    assert snapshot == {}
    assert skills.authorized_bindings(valid, snapshot, actor_id="sre", request_id="valid-legacy")
    for resource in ({"cluster_id": "cluster-a", "namespace": None},
                     {"cluster_id": " cluster-a ", "namespace": "payments"},
                     {"cluster_id": "cluster-a", "namespace": "payments", "match": {}},
                     {"cluster_id": "cluster-a", "namespace": "payments", "identity": {}}):
        scope = {"resources": [resource]}
        assert not mcp.authorized_snapshot(scope, actor_id="sre", request_id="invalid-legacy")
        assert not skills.authorized_bindings(scope, snapshot, actor_id="sre", request_id="invalid-legacy")
