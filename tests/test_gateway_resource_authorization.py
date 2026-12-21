"""Resource authorization consumes the current actor-scoped workspace contract."""

import pytest
from dsh_gateway_fixtures import gateway_state

from apps.aiops_k8s_gateway.gateway_audit import GatewayAudit
from apps.aiops_k8s_gateway.resource_authorization import ResourceReadError
from apps.aiops_k8s_gateway.resource_catalog import DiscoveryObservation


def test_current_workspace_preserves_exact_authorized_scope_and_audit(tmp_path):
    state = gateway_state(tmp_path)
    session = state.session()
    with state.database.connect() as conn:
        frozen = state.authorization.authorize_resource_read_in(conn, session, state.target_id)
    workspace = state.catalog.list_for_actor(team_ids={state.team_id}, connector_status=[])
    assert "resources" not in workspace
    assert workspace["resource_targets"][0]["target_id"] == state.target_id
    scope = state.authorization.authorize_resource_read(session, state.target_id, request_id="workspace-authorize")
    assert scope == frozen  # includes identity, binding fingerprint, authority and session
    audit = [row for row in GatewayAudit(state.database).recent() if row["request_id"] == "workspace-authorize"]
    assert len(audit) == 1
    assert (audit[0]["actor_id"], audit[0]["action"], audit[0]["result"]) == (
        state.users["alice"], "resource_read_authorize", "authorized")


def test_visible_unbound_and_deleted_candidates_grant_no_resource_read(tmp_path):
    state = gateway_state(tmp_path)
    candidates = state.catalog.refresh_discovery("cluster-test", [
        DiscoveryObservation(namespace="shop", workload_kind="Deployment", workload_name="unbound")])
    workspace = state.catalog.list_for_actor(team_ids={state.team_id}, connector_status=[])
    assert workspace["resource_targets"] == []
    assert {row["target_id"] or row["candidate_id"] for row in workspace["resource_candidates"]} == {
        state.target_id, candidates[0]["id"]}
    for identifier in (state.target_id, candidates[0]["id"]):
        with pytest.raises(ResourceReadError) as caught:
            state.authorization.authorize_resource_read(state.session(), identifier, request_id="candidate-denied")
        assert caught.value.code == "not_found"
    with state.database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM connector_commands WHERE action='get_resource' "
                            "AND json_extract(parameters_json,'$.resource_kind')='deployments'").fetchone()[0] == 0
