from __future__ import annotations

import pytest

from apps.aiops_k8s_gateway.chat_scope import ChatScopeError, freeze_chat_scope


def _workspace() -> dict[str, object]:
    return {
        "services": [
            {"id": "service-checkout", "name": "checkout", "team_id": "team-a"},
            {"id": "service-payment", "name": "payment", "team_id": "team-a"},
        ],
        "resource_targets": [
            {"target_id": "target-checkout", "resource_type": "k8s.deployment@1",
             "identity": {"cluster_id": "cluster-prod", "namespace": "shop",
                          "workload_kind": "Deployment", "workload_name": "checkout-api"},
             "service_id": "service-checkout", "team_id": "team-a", "availability": "available"},
            {"target_id": "target-payment", "resource_type": "k8s.deployment@1",
             "identity": {"cluster_id": "cluster-prod", "namespace": "shop",
                          "workload_kind": "Deployment", "workload_name": "payment-api"},
             "service_id": "service-payment", "team_id": "team-a", "availability": "unavailable"},
        ],
        "resource_candidates": [],
    }


def test_freezes_only_actor_visible_resources_and_supports_scope_narrowing() -> None:
    cluster = freeze_chat_scope({"cluster_id": "cluster-prod"}, workspace=_workspace())
    assert cluster["selection"] == {"cluster_id": "cluster-prod"}
    assert [item["deployment_target_id"] for item in cluster["resources"]] == [
        "target-checkout",
        "target-payment",
    ]
    assert cluster["time_range"] == {"type": "relative", "value": "30m"}
    assert len(cluster["revision"]) == 64

    target = freeze_chat_scope(
        {"cluster_id": "cluster-prod", "deployment_target_id": "target-checkout"},
        workspace=_workspace(),
    )
    assert target["resources"] == [
        {
            "deployment_target_id": "target-checkout",
            "cluster_id": "cluster-prod",
            "namespace": "shop",
            "service_id": "service-checkout",
            "service_name": "checkout",
            "workload_kind": "Deployment",
            "workload_name": "checkout-api",
        }
    ]


def test_unknown_and_unauthorized_scope_have_the_same_non_enumerating_result() -> None:
    for selection in (
        {"cluster_id": "cluster-secret"},
        {"cluster_id": "cluster-prod", "deployment_target_id": "target-secret"},
    ):
        with pytest.raises(ChatScopeError) as exc_info:
            freeze_chat_scope(selection, workspace=_workspace())
        assert exc_info.value.code == "chat_scope_not_found"


def test_incident_scope_is_frozen_from_the_authorized_workbench_projection() -> None:
    scope = freeze_chat_scope(
        {"incident_id": "incident-1"},
        workspace={"services": [], "resource_targets": [], "resource_candidates": []},
        incident={
            "incident": {"id": "incident-1"},
            "resource_context": {
                "cluster_id": "cluster-prod",
                "namespace": "shop",
                "deployment_target_id": "target-checkout",
                "service_id": "service-checkout",
                "service_name": "checkout",
                "workload_kind": "Deployment",
                "workload_name": "checkout-api",
                "resource_binding_id": "binding-1",
            },
        },
    )
    assert scope["selection"] == {"incident_id": "incident-1"}
    assert scope["resources"][0]["deployment_target_id"] == "target-checkout"


def test_scope_preserves_bound_candidate_snapshot_without_admitting_provider_or_unbound():
    workspace = _workspace()
    [live, deleted] = workspace["resource_targets"]
    workspace["resource_targets"] = [live, {"target_id": "provider", "resource_type": "synthetic.netdevice@1",
        "identity": {"device": "router", "site": "east"}, "service_id": "service-payment"}]
    workspace["resource_candidates"] = [
        {**deleted, "candidate_id": "observed-payment", "binding_state": "bound"},
        {**deleted, "candidate_id": "unbound", "target_id": None, "binding_state": "unbound"},
    ]
    original = freeze_chat_scope({"cluster_id": "cluster-prod"}, workspace=_workspace())
    assert freeze_chat_scope({"cluster_id": "cluster-prod"}, workspace=workspace) == original
    for selection in ({"deployment_target_id": "provider"}, {"deployment_target_id": "unbound"}):
        with pytest.raises(ChatScopeError) as caught:
            freeze_chat_scope(selection, workspace=workspace)
        assert caught.value.code == "chat_scope_not_found"
