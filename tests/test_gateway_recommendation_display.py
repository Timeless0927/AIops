"""Public readonly projection over synthetic durable proposals and real sessions."""
import copy
import json

import pytest
from test_gateway_dsh_investigation_tools import wiring as wiring  # noqa: PLC0414
from test_gateway_investigation_action_gate import (
    gate_workflow as gate_workflow,  # noqa: PLC0414
)
from test_gateway_investigation_action_gate import (
    published_gate,
)

from aiops.contracts.governed_action import AUTOMATION_EXECUTION_AVAILABLE
from apps.aiops_k8s_gateway.investigation_candidates import InvestigationCandidates
from apps.aiops_k8s_gateway.recommendation_display import (
    RecommendationDisplayError,
    project_in,
)

DISPLAY_KEYS = ("action_display", "resource_target", "action_constraints")


@pytest.fixture
def displayed(gate_workflow):
    f = gate_workflow.start()
    f.original = published_gate(f)["recommended_actions"][0]
    f.viewer = f.state.session()
    return f


def project(f, actions=None, *, viewer=None):
    with f.state.database.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        return project_in(conn, investigation_id=f.investigation,
            actions=[f.original] if actions is None else actions,
            viewer_session=f.viewer if viewer is None else viewer, now=f.state.now[0])


def assert_null(action):
    assert {key: action[key] for key in DISPLAY_KEYS} == dict.fromkeys(DISPLAY_KEYS)


def allow_corruption_in(conn, *tables):
    """Fault injection only in each test's new synthetic SQLite, never production setup."""
    conn.execute("PRAGMA foreign_keys=OFF")
    conn.execute("PRAGMA ignore_check_constraints=ON")
    for table in tables:
        triggers = conn.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name=?", (table,)).fetchall()
        for row in triggers:
            conn.execute(f'DROP TRIGGER "{row[0]}"')


@pytest.mark.parametrize("user", [False, True], ids=["alert", "user"])
def test_exact_publication_both_principals_readonly_and_snapshot(gate_workflow, user):
    f = gate_workflow.start(user=user)
    internal = published_gate(f)
    f.original, f.viewer = internal["recommended_actions"][0], f.state.session()
    assert_null(f.original)
    with f.state.database.connect() as conn:
        before = list(conn.iterdump())
        binding = InvestigationCandidates.proposal_binding_in(
            conn, f.investigation, f.original["id"], f.original["version"])
        assert binding["input_id"] == f.runtime.inputs[-1]["operation_id"]
        assert binding["action_hash"] == f.original["hash"]
        assert binding["action_reference"] == f.action_reference
    visible = f.incidents.workbench(f.incident, team_ids=None, actor_capabilities=[], viewer_session=f.viewer)
    action = visible["recommended_actions"][0]
    assert action["action_display"]["label"] == "Restart"
    assert action["action_constraints"] == {"risk": "mutate", "reversible": False,
        "rollback": "none", "post_check": "annotation_and_rollout"}
    target = action["resource_target"]
    assert target == {"target_id": f.state.target_id, "resource_type": "k8s.deployment@1",
        "identity": {key: f.original["target"][key] for key in (
            "cluster_id", "namespace", "workload_kind", "workload_name")},
        "environment": "prod", "service_id": f.state.service_id, "team_id": f.state.team_id,
        "binding_id": f.state.binding_id, "binding_revision": f.original["target"]["binding_revision"]}
    assert {key: value for key, value in action.items() if key not in DISPLAY_KEYS} == {
        key: value for key, value in f.original.items() if key not in DISPLAY_KEYS}
    assert visible["snapshot_revision"] != internal["snapshot_revision"]
    assert visible == f.incidents.workbench(f.incident, team_ids=None, actor_capabilities=[], viewer_session=f.viewer)
    with f.state.database.connect() as conn:
        assert list(conn.iterdump()) == before
    assert AUTOMATION_EXECUTION_AVAILABLE is False


def test_stale_expired_and_incomplete_gate_do_not_hide_display(displayed):
    f = displayed
    # Expiry changes the real Gate; current source and viewer authorization remain valid.
    f.state.now[0] += 301
    wb = f.incidents.workbench(f.incident, team_ids=None, actor_capabilities=[], viewer_session=f.viewer)
    action = wb["recommended_actions"][0]
    assert action["gate"]["status"] == "incomplete"
    assert action["action_display"] is not None
    action["stale"] = True
    action["gate"] = {"status": "incomplete", "reasons": ["missing evidence"]}
    output = project(f, [action])[0]
    assert output["action_display"] is not None and output["stale"] is True
    assert output["gate"] == action["gate"] and output["expires_at"] == action["expires_at"]


@pytest.mark.parametrize("field", ["id", "version", "hash", "action_reference"])
def test_exact_proposal_binding_required(displayed, field):
    f = displayed
    action = copy.deepcopy(f.original)
    action[field] = ({"action_revision": "k8s_deployment_restart@2", "arguments": {}}
                     if field == "action_reference" else 2 if field == "version" else "different")
    assert_null(project(f, [action])[0])


@pytest.mark.parametrize("field", ["deployment_target_id", "cluster_id", "namespace", "workload_kind",
                                  "workload_name", "resource_binding_id", "binding_revision"])
def test_all_seven_recommendation_target_values_must_match(displayed, field):
    f = displayed
    for value in (None, 999 if field == "binding_revision" else "different"):
        action = copy.deepcopy(f.original)
        action["target"][field] = value
        assert_null(project(f, [action])[0])


@pytest.mark.parametrize("change", ["target_snapshot", "resource_snapshot", "binding", "environment", "identity",
                                   "service", "team", "resource_type"])
def test_complete_durable_snapshots_and_current_scope_required(displayed, change):
    f = displayed
    with f.state.database.connect() as conn:
        allow_corruption_in(conn, "dsh_investigations", "deployment_targets", "resource_bindings")
        if change in {"target_snapshot", "resource_snapshot"}:
            column = change + "_json"
            raw = json.loads(conn.execute(f"SELECT {column} FROM dsh_investigations").fetchone()[0])
            raw.pop("service_id")
            conn.execute(f"UPDATE dsh_investigations SET {column}=?", (json.dumps(raw),))
        elif change == "binding":
            conn.execute("UPDATE resource_bindings SET revision=revision+1")
        elif change == "environment":
            conn.execute("UPDATE clusters SET environment='test'")
        elif change == "identity":
            conn.execute("UPDATE deployment_targets SET workload_name='replacement'")
        elif change == "service":
            conn.execute("UPDATE services SET active=0")
        elif change == "team":
            conn.execute("UPDATE teams SET active=0")
        else:
            raw = json.loads(conn.execute("SELECT resource_snapshot_json FROM dsh_investigations").fetchone()[0])
            raw["resource_type"] = "other@1"
            conn.execute("UPDATE dsh_investigations SET resource_snapshot_json=?", (json.dumps(raw),))
    assert_null(project(f)[0])


@pytest.mark.parametrize("viewer", ["bob", "admin"])
def test_current_viewer_requires_resource_sre_even_for_admin(displayed, viewer):
    f = displayed
    assert_null(project(f, viewer=f.state.session(viewer))[0])


@pytest.mark.parametrize("cause", ["revoke", "expire", "inactive"])
@pytest.mark.parametrize("actions", [[], [{"action_reference": None}]])
def test_viewer_authentication_precedes_all_short_circuits(displayed, cause, actions):
    f = displayed
    if cause == "revoke":
        f.state.sessions.revoke(f.viewer.token)
    else:
        with f.state.database.connect() as conn:
            if cause == "expire":
                conn.execute("UPDATE sessions SET expires_at=created_at+0.001")
                f.state.now[0] += 1
            else:
                conn.execute("UPDATE users SET disabled=1 WHERE id=?", (f.viewer.actor.actor_id,))
    with pytest.raises(RecommendationDisplayError) as error:
        project(f, actions)
    assert error.value.code == "unauthorized"


@pytest.mark.parametrize("user", [False, True])
def test_original_authority_loss_is_null(gate_workflow, user):
    f = gate_workflow.start(user=user)
    f.original, f.viewer = published_gate(f)["recommended_actions"][0], f.state.session()
    if user:
        f.state.sessions.revoke(f.original_session.token)
    else:
        f.incidents.test_sources.revoke("test-source", expected_revision=1, session=f.state.session("admin"),
            reason="withdraw source", request_id="withdraw")
    assert_null(project(f)[0])


@pytest.mark.parametrize("state", ["draft", "approved", "disabled", "revoked"])
def test_only_exact_enabled_revision_displays(displayed, state):
    f = displayed
    with f.state.database.connect() as conn:
        allow_corruption_in(conn, "tool_registration_events")
        conn.execute("UPDATE tool_registration_events SET state=? WHERE tool_revision=? AND seq=3",
            (state, f.action_reference["action_revision"]))
    assert_null(project(f)[0])


@pytest.mark.parametrize("cause", ["missing", "arguments", "type"])
def test_missing_revision_or_legal_mismatch_is_null(displayed, cause):
    f = displayed
    with f.state.database.connect() as conn:
        allow_corruption_in(conn, "tool_registrations", "investigation_action_candidates")
        if cause == "missing":
            conn.execute("UPDATE tool_registrations SET tool_revision='other@1' WHERE tool_revision=?",
                (f.action_reference["action_revision"],))
        elif cause == "type":
            conn.execute("UPDATE tool_registrations SET resource_types_json='[\"other@1\"]' WHERE tool_revision=?",
                (f.action_reference["action_revision"],))
        else:
            f.original["action_reference"]["arguments"] = {"extra": True}
            conn.execute("UPDATE investigation_action_candidates SET action_reference_json=?",
                (json.dumps(f.original["action_reference"]),))
    assert_null(project(f)[0])


@pytest.mark.parametrize("cause", ["proposal_json", "registry_json", "display", "schema", "constraints", "db"])
def test_persistent_and_program_failures_are_not_null(displayed, cause):
    f = displayed
    with f.state.database.connect() as conn:
        allow_corruption_in(conn, "investigation_action_candidates", "tool_registrations", "governed_action_specs")
        if cause == "proposal_json":
            conn.execute("UPDATE investigation_action_candidates SET action_reference_json='broken'")
        elif cause == "constraints":
            conn.execute("UPDATE governed_action_specs SET rollback='invented'")
        elif cause == "db":
            conn.execute("DROP TABLE investigation_action_candidates")
        else:
            column, value = {
                "registry_json": ("action_display_json", "broken"),
                "display": ("action_display_json", '{"label":"<script>"}'),
                "schema": ("input_schema_json", '{}'),
            }[cause]
            conn.execute(f"UPDATE tool_registrations SET {column}=? WHERE tool_revision=?",
                (value, f.action_reference["action_revision"]))
    with pytest.raises(RecommendationDisplayError) as error:
        project(f)
    assert error.value.code == "recommendation_display_failed"


def test_unexpected_authorization_error_is_internal(displayed, monkeypatch):
    from apps.aiops_k8s_gateway.resource_authorization import ResourceAuthorization
    def broken(*args, **kwargs):
        raise KeyError("secret internal detail")
    monkeypatch.setattr(ResourceAuthorization, "authorize_user_read_in", broken)
    with pytest.raises(RecommendationDisplayError) as error:
        project(displayed)
    assert error.value.code == "recommendation_display_failed"
