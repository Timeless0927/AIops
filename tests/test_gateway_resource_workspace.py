"""Actor-scoped workspace: live target prerequisites and non-selectable candidates."""
from __future__ import annotations

import json
import socket
from pathlib import Path

import jsonschema
import pytest

from apps.aiops_k8s_gateway.resource_catalog import DiscoveryObservation
from apps.aiops_k8s_gateway.resource_targets import ResourceTargets
from apps.aiops_k8s_gateway.resource_types import ResourceTypes
from apps.aiops_k8s_gateway.resource_authorization import ResourceReadError
from dsh_gateway_fixtures import gateway_state
from test_gateway_resource_type_registration import enable, specification


def observation(name, kind="Deployment"):
    return DiscoveryObservation(namespace="shop", workload_kind=kind, workload_name=name)


def validate_workspace(workspace):
    spec = json.loads(Path("api/openapi/gateway-v1.json").read_text())
    assert "resources" not in workspace
    validator = jsonschema.Draft202012Validator(
        spec["components"]["schemas"]["ResourceWorkspaceResponse"],
        resolver=jsonschema.RefResolver.from_schema(spec),
    )
    body = {"request_id": "workspace-test", "can_administer": False, **workspace}
    validator.validate(body)
    with pytest.raises(jsonschema.ValidationError):
        validator.validate({**body, "resources": []})


@pytest.mark.parametrize(("connector_status", "expected"), [
    ([{"cluster_id": "cluster-test", "state": "online", "read_verification": "verified"}], "available"),
    ([{"cluster_id": "cluster-test", "state": "offline", "read_verification": "verified"}], "unavailable"),
    ([{"cluster_id": "cluster-test", "state": "online", "read_verification": "unverified"}], "unavailable"),
    ([], "unavailable"),
])
def test_workspace_preserves_live_values_and_availability(tmp_path, connector_status, expected):
    state = gateway_state(tmp_path)
    with state.database.connect() as conn:
        original_targets = ResourceTargets.list_in(conn, team_ids={state.team_id})
    workspace = state.catalog.list_for_actor(team_ids={state.team_id}, connector_status=connector_status)
    assert workspace["resource_targets"] == [
        {**original_targets[0], "availability": expected},
    ]
    assert workspace["resource_candidates"] == []
    validate_workspace(workspace)
    # The shared target projection stays independent of workspace prerequisite state.
    with state.database.connect() as conn:
        assert ResourceTargets.list_in(conn, team_ids={state.team_id}) == original_targets


def test_workspace_candidates_preserve_rows_identity_and_visibility(tmp_path):
    state = gateway_state(tmp_path)
    candidates = state.catalog.refresh_discovery("cluster-test", [
        observation("checkout"), observation("worker"), observation("cache", "StatefulSet"),
        observation("other-team"), observation("deleted-unbound"),
    ])
    by_name = {x["workload_name"]: x for x in candidates}
    _, other_team = state.identities.mutate(
        collection="teams", target_id=None, payload={"name": "Other", "description": ""},
        actor_id="setup", reason="test", action="teams_create", request_id="other-team",
    )
    service = state.catalog.create_service(
        team_id=other_team["id"], name="Other", description="", actor_id="setup",
        reason="test", request_id="other-service",
    )
    other_binding = state.catalog.confirm_binding(
        candidate_id=by_name["other-team"]["id"], service_id=service["id"], actor_id="setup",
        reason="test", request_id="other-binding",
    )
    state.catalog.refresh_discovery("cluster-test", [
        observation("worker"), observation("cache", "StatefulSet"), observation("other-team"),
    ])
    status = [{"cluster_id": "cluster-test", "state": "online", "read_verification": "verified"}]
    workspace = state.catalog.list_for_actor(team_ids={state.team_id}, connector_status=status)
    assert workspace["resource_targets"] == []  # deleted checkout is no live target
    rows = {x["identity"]["workload_name"]: x for x in workspace["resource_candidates"]}
    assert set(rows) == {"checkout", "worker", "cache", "deleted-unbound"}
    checkout = rows["checkout"]
    assert checkout == {
        "candidate_id": by_name["checkout"]["id"], "target_id": state.target_id,
        "resource_type": "k8s.deployment@1",
        "identity": {"cluster_id": "cluster-test", "namespace": "shop",
                     "workload_kind": "Deployment", "workload_name": "checkout"},
        "environment": "prod", "service_id": state.service_id, "team_id": state.team_id,
        "context": {"team_name": "Payments", "service_name": "Checkout",
                    "cluster_name": workspace["clusters"][0]["name"]},
        "binding_state": "bound", "availability": "unavailable",
    }
    assert rows["worker"]["candidate_id"] == by_name["worker"]["id"]
    assert rows["worker"]["target_id"] is None
    assert rows["worker"]["resource_type"] == "k8s.deployment@1"
    assert rows["worker"]["availability"] == "unbound"
    assert rows["worker"]["service_id"] is rows["worker"]["team_id"] is None
    assert rows["worker"]["context"]["team_name"] is None
    assert rows["worker"]["context"]["service_name"] is None
    assert rows["cache"]["resource_type"] is None
    assert rows["cache"]["identity"]["workload_kind"] == "StatefulSet"
    assert rows["deleted-unbound"]["binding_state"] == "unbound"
    assert rows["deleted-unbound"]["availability"] == "unavailable"
    # Every formerly visible row survives exactly once with its real identity/status.
    assert [(x["target_id"] or x["candidate_id"], x["identity"]["cluster_id"],
             x["identity"]["namespace"], x["identity"]["workload_kind"], x["identity"]["workload_name"],
             x["service_id"], x["team_id"], x["binding_state"], x["availability"])
            for x in workspace["resource_candidates"]] == [
        (state.target_id, "cluster-test", "shop", "Deployment", "checkout",
         state.service_id, state.team_id, "bound", "unavailable"),
        (by_name["deleted-unbound"]["id"], "cluster-test", "shop", "Deployment", "deleted-unbound",
         None, None, "unbound", "unavailable"),
        (by_name["worker"]["id"], "cluster-test", "shop", "Deployment", "worker",
         None, None, "unbound", "unbound"),
        (by_name["cache"]["id"], "cluster-test", "shop", "StatefulSet", "cache",
         None, None, "unbound", "unbound"),
    ]
    validate_workspace(workspace)
    admin = state.catalog.list_for_actor(team_ids=None, connector_status=status)
    assert {x["target_id"] for x in admin["resource_targets"]} == {other_binding["deployment_target_id"]}
    assert len(admin["resource_candidates"]) == len(rows)
    assert state.catalog.list_for_actor(team_ids=set(), connector_status=status) == {
        "clusters": [], "services": [], "resource_targets": [], "resource_candidates": [],
    }
    outsider = state.catalog.list_for_actor(team_ids={"not-a-team"}, connector_status=status)
    assert all(not values for values in outsider.values())
    for identifier in (by_name["worker"]["id"], state.target_id):
        with pytest.raises(ResourceReadError) as error:
            state.authorization.authorize_resource_read(state.session(), identifier, request_id="candidate-read")
        assert error.value.code == "not_found"
    # Rediscovery returns the same real target and removes only its candidate projection.
    state.catalog.refresh_discovery("cluster-test", [observation("checkout"), observation("worker"),
                                    observation("cache", "StatefulSet"), observation("other-team")])
    live = state.catalog.list_for_actor(team_ids={state.team_id}, connector_status=status)
    assert [x["target_id"] for x in live["resource_targets"]] == [state.target_id]
    assert {x["candidate_id"] for x in live["resource_candidates"]} == {
        by_name[name]["id"] for name in ("worker", "cache", "deleted-unbound")
    }
    assert len(live["resource_targets"]) + len(live["resource_candidates"]) == 4
    assert "resources" not in live


@pytest.mark.parametrize("non_live", ["retired", "type_disabled", "service_inactive", "team_inactive"])
def test_workspace_non_live_bound_candidates_remain_visible(tmp_path, non_live):
    state = gateway_state(tmp_path)
    if non_live == "retired":
        ResourceTargets(state.database, state.catalog, clock=lambda: state.now[0]).retire(
            state.target_id, actor_id="setup", fresh_auth_ref="fresh",
            reason="retired", request_id="retired",
        )
    elif non_live == "type_disabled":
        ResourceTypes(state.database).transition(
            "k8s.deployment@1", state="disabled", expected_seq=3,
            actor_id="setup", fresh_auth_ref="fresh", reason="disabled", request_id="disabled",
        )
    else:
        # Inactive owner state is a persisted input to the catalog read projection.
        table, identifier = ("services", state.service_id) if non_live == "service_inactive" else ("teams", state.team_id)
        with state.database.connect() as conn:
            conn.execute(f"UPDATE {table} SET active=0 WHERE id=?", (identifier,))
    workspace = state.catalog.list_for_actor(team_ids={state.team_id}, connector_status=[
        {"cluster_id": "cluster-test", "state": "online", "read_verification": "verified"},
    ])
    assert workspace["resource_targets"] == []
    [candidate] = workspace["resource_candidates"]
    assert candidate["target_id"] == state.target_id
    assert candidate["candidate_id"] != state.target_id
    assert candidate["binding_state"] == "bound"
    assert candidate["availability"] == "available"  # preserve existing prerequisite semantics
    assert candidate["identity"] == {"cluster_id": "cluster-test", "namespace": "shop",
                                     "workload_kind": "Deployment", "workload_name": "checkout"}
    assert (candidate["service_id"], candidate["team_id"]) == (state.service_id, state.team_id)
    validate_workspace(workspace)


def test_workspace_provider_unknown_and_read_has_no_external_or_state_effects(tmp_path, monkeypatch):
    state = gateway_state(tmp_path)
    enable(ResourceTypes(state.database), specification())
    target = ResourceTargets(state.database, state.catalog, clock=lambda: state.now[0]).register(
        resource_type="synthetic.netdevice@1", identity={"device": "router", "site": "east"},
        environment="prod", service_id=state.service_id, actor_id="setup",
        fresh_auth_ref="fresh", reason="test", request_id="provider-register",
    )

    def no_network(*args, **kwargs):
        pytest.fail("workspace must not open a Provider, model, or other network connection")

    with state.database.connect() as conn:
        before = list(conn.iterdump())
    monkeypatch.setattr(socket, "socket", no_network)
    for connector_status in ([], [{"cluster_id": "cluster-test", "state": "online", "read_verification": "verified"}]):
        workspace = state.catalog.list_for_actor(team_ids={state.team_id}, connector_status=connector_status)
        provider = next(x for x in workspace["resource_targets"] if x["target_id"] == target["target_id"])
        assert provider["availability"] == "unknown"
        assert provider["identity"] == {"device": "router", "site": "east"}
        assert provider["context"] == {"team_name": "Payments", "service_name": "Checkout"}
        assert workspace["resource_candidates"] == []
        assert {x["target_id"] for x in workspace["resource_targets"]} == {state.target_id, target["target_id"]}
        validate_workspace(workspace)
    with state.database.connect() as conn:
        assert list(conn.iterdump()) == before  # no grant, model, command, or audit write
