"""S6-1 public wire contract tests; no Gateway/Connector runtime."""

from copy import deepcopy
import hashlib
import json

import pytest

from aiops.contracts.dsh import DshContractError
from aiops.contracts.governed_action import (
    AUTOMATION_EXECUTION_AVAILABLE, action_hash, validate, validate_frozen_action,
)

T0 = "2026-11-02T00:00:00Z"
T1 = "2026-11-02T00:00:01Z"
T60 = "2026-11-02T00:01:00Z"
T300 = "2026-11-02T00:05:00Z"
H = "a" * 64


def frozen():
    return {
        "schema": "governed_frozen_action.v1", "execution_id": "gx-1",
        "action_revision": "k8s_deployment_restart@1",
        "provider": {"kind": "builtin", "adapter": "k8s.deployment_restart", "adapter_version": 1},
        "resource_type_revision": "k8s.deployment@1",
        "target": {"target_id": "target-1", "identity": {
            "cluster_id": "cluster-1", "namespace": "checkout", "workload_kind": "Deployment", "workload_name": "web"},
            "anchor": {"metadata": {"uid": "uid-1"}}},
        "binding_fingerprint": H, "environment": "test", "arguments": {},
        "preconditions": {"uid": "uid-1", "paused": False, "min_replicas": 1, "rollout_settled": True},
        "execution_timeout_seconds": 300,
    }


def digest(value):
    # Independent wire-byte oracle, without importing the production canonicalizer.
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def samples():
    action = frozen()
    policy = {
        "action": {"tool_revision": "k8s_deployment_restart@1", "arguments": {}},
        "target_selector": {"resource_type": "k8s.deployment@1", "environment": "test", "match": {
            "cluster_id": "cluster-1", "namespace": "checkout", "workload_kind": "Deployment", "workload_name": None}},
        "trigger": {"alert_sources": [{"source_id": "source-1", "auth_revision": 1}], "alertnames": ["Unavailable"]},
        "conditions": [{"evidence": {"tool_revision": "k8s_deployment_status@1", "arguments": {}},
                        "path": "data.ready_replicas", "op": "lt", "value": 1}],
        "evidence_max_age_seconds": 30,
        "limits": {"per_resource": {"max": 1, "window_seconds": 1800},
                   "per_policy": {"max": 3, "window_seconds": 3600}, "failure_budget": 1},
        "valid_from": T0, "expires_at": "2026-12-02T00:00:00Z",
    }
    policy_ref = {"policy_id": "policy-1", "policy_revision": 1, "policy_approval_id": "pa-1"}
    ra_ref = {"recommended_action_id": "ra-1", "recommended_action_version": 1,
              "evidence_gate_revision": 1, "evidence_refs_json": ["evidence-1"]}
    check = {
        "id": "check-1", "execution_id": "gx-1", "action_hash": action_hash(action), "command_id": "command-1",
        "checked_by": "user-2", "authority_ids_json": ["authority-2"], "current_environment": "test",
        "observed_at": T300, "command_receipt_ref": None, "fact_refs_json": ["fact-2"], "effect": "observed",
        "cessation_json": {"status": "unproven", "execution_id": "gx-1", "grant_id": "grant-1",
                           "command_id": "command-1", "action_hash": action_hash(action), "executor_id": "connector-1/worker-1",
                           "verified_at": None, "proof_refs": [], "summary": "Only rollout was observed", "basis": None},
    }
    check["content_hash"] = digest(check)
    return {
        "GovernedFrozenAction": action,
        "GovernedPreflightFact": {
            "schema": "governed_preflight_fact.v1", "fact_id": "fact-1", "command_ref": "read-1",
            "target_id": "target-1", "resource_type_revision": "k8s.deployment@1",
            "identity": deepcopy(action["target"]["identity"]), "environment": "test", "binding_fingerprint": H,
            "observed_at": T0, "gaps": [], "data": {"uid": "uid-1", "resource_version": "rv-1",
                "generation": 2, "observed_generation": 2, "paused": False, "desired_replicas": 1,
                "updated_replicas": 1, "ready_replicas": 1, "available_replicas": 1, "unavailable_replicas": 0},
        },
        "RemediationPolicyContent": policy,
        "RemediationPolicyRevision": {"policy_id": "policy-1", "revision": 1, "content_json": policy,
            "content_hash": digest(policy), "created_by": "user-1", "fresh_auth_ref": "fresh-draft",
            "reason": "Bounded restart proposal", "created_at": T0},
        "RemediationPolicyEvent": {"policy_id": "policy-1", "seq": 1, "state": "draft", "revision": 1,
            "actor_type": "user", "actor_id": "user-1", "fresh_auth_ref": "fresh-draft", "reason": "Draft", "created_at": T0},
        "RemediationPolicyApproval": {"id": "pa-1", "policy_id": "policy-1", "revision": 1, "content_hash": digest(policy),
            "approver_id": "user-1", "authority_ids_json": ["authority-1"], "fresh_auth_ref": "fresh-approve",
            "idempotency_key": "approve-1", "reason": "Approve this frozen revision", "approved_at": T0,
            "valid_from": T0, "expires_at": policy["expires_at"], "revoked_at": None, "revoked_by": None, "revoke_reason": None},
        "GovernedApproval": {"id": "approval-1", "execution_id": "gx-1", "approval_source": "preapproved_policy",
            **policy_ref, "approver_id": "user-1", "approver_authority_ids_json": ["authority-1"],
            "initiator_type": "alert", "initiator_id": "alert-principal-1", "initiator_user_id": None,
            "action_hash": action_hash(action), "trigger_key": H, "created_at": T0, **ra_ref, "policy_content_hash": digest(policy)},
        "GovernedExecution": {"id": "gx-1", "approval_id": "approval-1",
            "resource_key": digest({"resource_type": "k8s.deployment", "identity": action["target"]["identity"]}),
            "target_id": "target-1", "incident_id": "incident-1", "incident_cycle": 1, "investigation_id": "investigation-1",
            **ra_ref, "preflight_fact_ref": "fact-1", "frozen_action_json": action, "action_hash": action_hash(action),
            **policy_ref, "connector_id": "connector-1", "command_id": None, "status": "reserved", "seq": 1,
            "reserved_at": T0, "dispatched_at": None, "started_at": None, "execution_expires_at": None,
            "quota_anchor_at": T0, "slot_released_at": None, "disposition_id": None},
        "GovernedGrant": {"id": "grant-1", "execution_id": "gx-1", "approval_id": "approval-1", "action_hash": action_hash(action),
            "connector_id": "connector-1", "cluster_id": "cluster-1", "issued_at": T0, "expires_at": T60,
            "consumed_at": None, "revoked_at": None, "revoke_reason": None},
        "GovernedEvent": {"execution_id": "gx-1", "seq": 1, "event_type": "reserved", "before_status": None,
            "after_status": "reserved", "request_id": "request-1", "actor_type": "system", "actor_id": None,
            "reason": "Policy reservation", "created_at": T0, "refs_json": {**ra_ref, **policy_ref,
                "grant_id": "grant-1", "command_id": None, "lease_id": None, "action_hash": action_hash(action),
                "current_environment": "test", "authority_ids_json": ["authority-1"], "preflight_fact_ref": "fact-1",
                "post_check_refs": [], "disposition_ref": None, "denial_reason": None}},
        "ResourceFreeze": {"id": "freeze-1", "resource_key": H, "execution_id": "gx-1", "reason": "unknown_outcome",
            "created_at": T300, "released_at": None, "released_by": None, "fresh_auth_ref": None,
            "release_reason": None, "idempotency_key": None},
        "OutcomeCheck": check,
        "OutcomeDisposition": {"id": "disposition-1", "execution_id": "gx-1", "outcome_check_id": "check-1",
            "outcome_check_hash": H, "actor_id": "user-2", "current_environment": "test", "authority_ids_json": ["authority-2"],
            "fresh_auth_ref": "fresh-dispose", "reason": "Accepted independently verified cessation",
            "idempotency_key": "dispose-1", "accepted_at": T300, "cessation_proof_refs_json": ["shutdown-evidence-1"],
            "disposition": "accepted_reconciled"},
        "ManualDispositionGate": {"id": "gate-1", "resource_key": H, "failed_execution_id": "gx-1", "opened_at": T300,
            "reason": "unknown_outcome", "resolved_at": None, "resolved_by": None, "fresh_auth_ref": None,
            "authority_ids_json": None, "current_environment": None, "new_approval_ref": None,
            "completed_disposition_ref": None, "immutable_refs_hash": None, "resolution_reason": None, "idempotency_key": None},
    }


def changed(value, path, replacement):
    result = deepcopy(value)
    node = result
    parts = path.split(".")
    for key in parts[:-1]:
        node = node[int(key)] if isinstance(node, list) else node[key]
    key = int(parts[-1]) if isinstance(node, list) else parts[-1]
    node[key] = replacement
    return result


def test_closed_dtos_roundtrip_without_defaults_or_discarded_fields():
    for name, value in samples().items():
        original = deepcopy(value)
        assert validate(name, value) == original
        assert value == original
        with pytest.raises(DshContractError):
            validate(name, {**value, "unexpected": "must not disappear"})
        missing = deepcopy(value)
        del missing[next(iter(missing))]
        with pytest.raises(DshContractError):
            validate(name, missing)
    with pytest.raises(DshContractError):
        validate("UnknownSchema", {})
    assert AUTOMATION_EXECUTION_AVAILABLE is False


def test_frozen_hash_uses_exact_canonical_utf8_bytes_and_key_order():
    action = frozen()
    assert validate_frozen_action(action) == action
    assert action_hash(action) == digest(action)
    assert action_hash(dict(reversed(list(action.items())))) == action_hash(action)
    unicode_action = changed(action, "target.target_id", "目标-1")
    assert action_hash(unicode_action) == digest(unicode_action)
    assert action_hash(unicode_action) != action_hash(action)
    action["preconditions"]["uid"] = action["target"]["anchor"]["metadata"]["uid"] = "uid-2"
    assert action_hash(action) != action_hash(frozen())


@pytest.mark.parametrize("path,replacement", [
    ("execution_id", "gx-2"), ("target.target_id", "target-2"),
    ("target.identity.cluster_id", "cluster-2"), ("target.identity.namespace", "other"),
    ("target.identity.workload_name", "api"), ("binding_fingerprint", "b" * 64),
    ("environment", "prod"), ("preconditions.min_replicas", 2), ("execution_timeout_seconds", 1800),
])
def test_hash_changes_for_every_variable_frozen_boundary(path, replacement):
    assert action_hash(changed(frozen(), path, replacement)) != action_hash(frozen())


@pytest.mark.parametrize("path,replacement", [
    ("schema", "governed_frozen_action.v2"), ("action_revision", "k8s_deployment_restart@2"),
    ("resource_type_revision", "k8s.deployment@2"), ("environment", "production"),
    ("provider.kind", "mcp"), ("provider.adapter", "other"), ("provider.adapter_version", True),
    ("provider.adapter_version", 1.0), ("target.identity", {"cluster_id": "c", "namespace": "n", "name": "x"}),
    ("target.identity.workload_kind", "StatefulSet"), ("target.identity.workload_name", None),
    ("target.identity.namespace", "*"), ("target.identity.namespace", "kube-system"),
    ("target.identity.cluster_id", "  "), ("binding_fingerprint", "A" * 64),
    ("arguments", {"force": True}), ("preconditions.uid", "wrong-object"),
    ("preconditions.paused", True), ("preconditions.rollout_settled", False),
    ("preconditions.min_replicas", True), ("preconditions.min_replicas", 1.0),
    ("execution_timeout_seconds", 299), ("execution_timeout_seconds", 1801),
    ("execution_timeout_seconds", float("inf")),
])
def test_identity_revision_and_closed_action_rejections(path, replacement):
    with pytest.raises(DshContractError):
        action_hash(changed(frozen(), path, replacement))


def test_preflight_requires_explicit_spec_and_preserves_unhealthy_facts():
    fact = samples()["GovernedPreflightFact"]
    unhealthy = changed(fact, "data.paused", True)
    unhealthy["data"]["desired_replicas"] = 0
    assert validate("GovernedPreflightFact", unhealthy) != validate("GovernedPreflightFact", fact)
    for field in ("paused", "desired_replicas", "resource_version", "generation", "unavailable_replicas"):
        missing = deepcopy(fact)
        del missing["data"][field]
        with pytest.raises(DshContractError):
            validate("GovernedPreflightFact", missing)
    for path, replacement in [("data.ready_replicas", True), ("data.generation", 2.0),
                              ("data.desired_replicas", -1), ("data.resource_version", ""),
                              ("identity.name", "unknown"), ("schema", "governed_preflight_fact.v2")]:
        with pytest.raises(DshContractError):
            validate("GovernedPreflightFact", changed(fact, path, replacement))


@pytest.mark.parametrize("path,replacement", [
    ("target_selector.match.workload_name", "web"), ("target_selector.match.namespace", None),
    ("target_selector.match.cluster_id", "*"), ("target_selector.match.namespace", "kube-public"),
    ("target_selector.resource_type", "k8s.deployment@2"), ("target_selector.environment", "unknown"),
    ("conditions.0.value", float("nan")), ("conditions.0.value", float("inf")),
    ("conditions.0.value", float("-inf")),
    ("conditions.0.value", True), ("conditions.0.evidence.arguments", {"x": (1, 2)}),
    ("limits.per_resource.max", 2), ("limits.per_resource.window_seconds", 1799),
    ("limits.per_policy.max", 4), ("evidence_max_age_seconds", False),
    ("expires_at", "2026-12-02T00:00:01Z"), ("expires_at", T0),
    ("valid_from", "2026-11-02T00:00:00+01:00"), ("valid_from", "2026-11-02"),
])
def test_policy_selector_numeric_and_time_boundaries(path, replacement):
    with pytest.raises(DshContractError):
        validate("RemediationPolicyContent", changed(samples()["RemediationPolicyContent"], path, replacement))


def test_policy_explicit_namespace_selector_and_revision_hash():
    policy = samples()["RemediationPolicyContent"]
    for key in ("workload_name", "workload_kind", "namespace", "cluster_id"):
        missing = deepcopy(policy)
        del missing["target_selector"]["match"][key]
        with pytest.raises(DshContractError):
            validate("RemediationPolicyContent", missing)
    revision = samples()["RemediationPolicyRevision"]
    with pytest.raises(DshContractError):
        validate("RemediationPolicyRevision", changed(revision, "content_json.target_selector.environment", "prod"))
    for revision_value in (0, True, 1.0):
        with pytest.raises(DshContractError):
            validate("RemediationPolicyRevision", changed(revision, "revision", revision_value))


def test_approval_separates_real_user_from_alert_initiator_and_expiry():
    approval = samples()["GovernedApproval"]
    user = {**approval, "initiator_type": "user", "initiator_id": "user-2", "initiator_user_id": "user-2"}
    assert validate("GovernedApproval", user)["approver_id"] == "user-1"
    for change in ({"initiator_user_id": "alert-principal-1"}, {"approver_id": None},
                   {"initiator_type": "user"}, {"approval_source": "model"}):
        with pytest.raises(DshContractError):
            validate("GovernedApproval", {**approval, **change})
    with pytest.raises(DshContractError):
        validate("GovernedApproval", {**user, "initiator_user_id": "someone-else"})
    policy_approval = samples()["RemediationPolicyApproval"]
    for change in ({"approved_at": policy_approval["expires_at"]}, {"authority_ids_json": []},
                   {"fresh_auth_ref": " "}, {"revoked_at": T1}):
        with pytest.raises(DshContractError):
            validate("RemediationPolicyApproval", {**policy_approval, **change})


def test_execution_recomputes_hash_identity_and_deadline_without_state_machine():
    execution = samples()["GovernedExecution"]
    for path, replacement in [("action_hash", H), ("target_id", "other"), ("id", "gx-other"),
                              ("frozen_action_json.environment", "prod"), ("resource_key", H),
                              ("status", "rollback_required"), ("status", "started")]:
        with pytest.raises(DshContractError):
            validate("GovernedExecution", changed(execution, path, replacement))
    started = {**execution, "command_id": "command-1", "dispatched_at": T0, "started_at": T0,
               "execution_expires_at": T300, "status": "started"}
    assert validate("GovernedExecution", started) == started
    for change in ({"execution_expires_at": None}, {"execution_expires_at": T60}, {"dispatched_at": None}):
        with pytest.raises(DshContractError):
            validate("GovernedExecution", {**started, **change})
    for invalid in ({**started, "slot_released_at": T0}, {**started, "status": "reserved"}):
        with pytest.raises(DshContractError):
            validate("GovernedExecution", invalid)
    unknown = {**started, "status": "effect_observed", "slot_released_at": T300, "quota_anchor_at": T300}
    with pytest.raises(DshContractError):
        validate("GovernedExecution", unknown)
    assert validate("GovernedExecution", {**unknown, "disposition_id": "disposition-1"})["status"] == "effect_observed"


def test_grant_ttl_consumption_and_revocation_are_distinct():
    grant = samples()["GovernedGrant"]
    assert validate("GovernedGrant", {**grant, "consumed_at": T1})["consumed_at"] == T1
    assert validate("GovernedGrant", {**grant, "revoked_at": T300, "revoke_reason": "Expired"})["consumed_at"] is None
    for change in ({"expires_at": T300}, {"consumed_at": T60}, {"revoked_at": T1},
                   {"consumed_at": T1, "revoked_at": T1, "revoke_reason": "Conflict"}):
        with pytest.raises(DshContractError):
            validate("GovernedGrant", {**grant, **change})


def test_outcome_proof_hash_and_manual_disposition_remain_separate():
    check = samples()["OutcomeCheck"]
    assert validate("OutcomeCheck", check)["cessation_json"]["status"] == "unproven"
    for path, replacement in [("effect", "succeeded"), ("cessation_json.status", "proven"),
                              ("cessation_json.execution_id", "gx-other"), ("checked_by", ""),
                              ("content_hash", H)]:
        with pytest.raises(DshContractError):
            validate("OutcomeCheck", changed(check, path, replacement))
    proven = deepcopy(check)
    proven["cessation_json"].update(status="proven", verified_at=T300, proof_refs=["shutdown-1"],
                                   basis="independent_shutdown", summary="Verified shutdown and pending writes cleared")
    proven["content_hash"] = digest({k: v for k, v in proven.items() if k != "content_hash"})
    assert validate("OutcomeCheck", proven)["effect"] == "observed"
    for change in ({"proof_refs": []}, {"verified_at": "2026-11-02T00:05:01Z"}, {"basis": "durable_terminal"}):
        invalid = deepcopy(proven)
        invalid["cessation_json"].update(change)
        invalid["content_hash"] = digest({k: v for k, v in invalid.items() if k != "content_hash"})
        with pytest.raises(DshContractError):
            validate("OutcomeCheck", invalid)
    disposition = samples()["OutcomeDisposition"]
    for change in ({"cessation_proof_refs_json": []}, {"outcome_check_hash": "wrong"}, {"fresh_auth_ref": None}):
        with pytest.raises(DshContractError):
            validate("OutcomeDisposition", {**disposition, **change})


def test_freeze_release_cannot_fill_manual_gate_or_replace_completed_reference():
    freeze = samples()["ResourceFreeze"]
    released = {**freeze, "released_at": T300, "released_by": "user-2", "fresh_auth_ref": "fresh-release",
                "release_reason": "Release only", "idempotency_key": "release-1"}
    assert validate("ResourceFreeze", released)["execution_id"] == "gx-1"
    gate = samples()["ManualDispositionGate"]
    resolved = {**gate, "resolved_at": T300, "resolved_by": "user-2", "fresh_auth_ref": "fresh-resolve",
                "authority_ids_json": ["authority-2"], "current_environment": "test", "new_approval_ref": "phase-approval-2",
                "completed_disposition_ref": "phase-terminal-2", "immutable_refs_hash": H,
                "resolution_reason": "Explicit approved manual work completed", "idempotency_key": "resolve-1"}
    assert validate("ManualDispositionGate", resolved)["new_approval_ref"] == "phase-approval-2"
    for value in ({**gate, "new_approval_ref": "phase-approval-2"}, {**gate, "released_at": T300},
                  {**resolved, "completed_disposition_ref": None}, {**resolved, "completed_disposition_ref": "phase-approval-2"}):
        with pytest.raises(DshContractError):
            validate("ManualDispositionGate", value)
    with pytest.raises(DshContractError):
        validate("ResourceFreeze", {**freeze, "released_at": T300})


def test_system_event_cannot_impersonate_user_or_approve_disposition():
    event = samples()["GovernedEvent"]
    for change in ({"actor_id": "fake-user"}, {"event_type": "outcome_accepted"}, {"actor_type": "alert"}):
        with pytest.raises(DshContractError):
            validate("GovernedEvent", {**event, **change})
    assert validate("GovernedEvent", {**event, "actor_type": "user", "actor_id": "user-2",
                                      "event_type": "outcome_accepted"})["actor_id"] == "user-2"
    policy_event = {**samples()["RemediationPolicyEvent"], "actor_type": "system", "actor_id": None,
                    "fresh_auth_ref": None, "state": "disabled", "reason": "failure_budget_exhausted"}
    assert validate("RemediationPolicyEvent", policy_event)["actor_id"] is None
    with pytest.raises(DshContractError):
        validate("RemediationPolicyEvent", {**policy_event, "state": "enabled"})


def test_grant_rejects_submicrosecond_reverse_consumption_and_excess_ttl():
    grant = samples()["GovernedGrant"]
    reversed_consumption = {**grant, "issued_at": "2026-11-02T00:00:00.0000009Z",
        "expires_at": "2026-11-02T00:01:00.0000009Z", "consumed_at": "2026-11-02T00:00:00.0000001Z"}
    for invalid in (reversed_consumption, {**grant, "expires_at": "2026-11-02T00:01:00.0000009Z"}):
        with pytest.raises(DshContractError):
            validate("GovernedGrant", invalid)


def test_cessation_verification_cannot_follow_observation_by_submicrosecond():
    check = samples()["OutcomeCheck"]
    check["cessation_json"].update(status="proven", basis="independent_shutdown", proof_refs=["shutdown-1"],
                                   verified_at="2026-11-02T00:05:00.0000009Z")
    check["content_hash"] = digest({k: v for k, v in check.items() if k != "content_hash"})
    with pytest.raises(DshContractError):
        validate("OutcomeCheck", check)


def test_policy_and_execution_duration_limits_keep_all_fractional_digits():
    records = samples()
    for name in ("RemediationPolicyContent", "RemediationPolicyApproval"):
        invalid = {**records[name], "expires_at": "2026-12-02T00:00:00.000000000000000000000000000001Z"}
        with pytest.raises(DshContractError):
            validate(name, invalid)
    execution = {**records["GovernedExecution"], "status": "started", "command_id": "command-1",
                 "dispatched_at": T0, "started_at": T0,
                 "execution_expires_at": "2026-11-02T00:05:00.000000000000000000000000000001Z"}
    with pytest.raises(DshContractError):
        validate("GovernedExecution", execution)


@pytest.mark.parametrize("fraction,just_before", [
    ("0000009", "0000008999"),
    ("123456789012345678901234567890", "123456789012345678901234567889"),
])
def test_valid_high_precision_instants_and_equivalent_trailing_zeros(fraction, just_before):
    records = samples()
    grant = {**records["GovernedGrant"], "issued_at": f"2026-11-02T00:00:00.{fraction}Z",
             "expires_at": f"2026-11-02T00:01:00.{fraction}00+00:00",
             "consumed_at": f"2026-11-02T00:01:00.{just_before}Z"}
    assert validate("GovernedGrant", grant) == grant
    grant["consumed_at"] = f"2026-11-02T00:00:00.{fraction}0-00:00"
    assert validate("GovernedGrant", grant) == grant
    check = records["OutcomeCheck"]
    check["observed_at"] = f"2026-11-02T00:05:00.{fraction}Z"
    check["cessation_json"].update(status="proven", basis="independent_shutdown", proof_refs=["shutdown-1"],
                                   verified_at=f"2026-11-02T00:05:00.{fraction}00+00:00")
    check["content_hash"] = digest({k: v for k, v in check.items() if k != "content_hash"})
    assert validate("OutcomeCheck", check)["effect"] == "observed"
    for name in ("RemediationPolicyContent", "RemediationPolicyApproval"):
        policy = {**records[name], "valid_from": f"2026-11-02T00:00:00.{fraction}0Z",
                  "expires_at": f"2026-12-02T00:00:00.{fraction}Z"}
        assert validate(name, policy) == policy
