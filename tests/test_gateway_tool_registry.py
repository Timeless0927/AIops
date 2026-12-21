"""Tool registration via public owners, actual SQLite and controlled I/O."""
import copy
import sqlite3

import pytest

from aiops.contracts.dsh import DshContractError
from apps.aiops_k8s_gateway.gateway_audit import GatewayAudit
from apps.aiops_k8s_gateway.mcp_registry import MCPRegistry
from apps.aiops_k8s_gateway.resource_types import ResourceTypes
from apps.aiops_k8s_gateway.tool_builtin_adapters import builtin_adapters
from apps.aiops_k8s_gateway.tool_registry import ToolRegistry, ToolRegistryError, merge_input_schema, validate_arguments
from dsh_gateway_fixtures import gateway_state
from test_gateway_resource_type_registration import specification as resource_spec, enable
from test_gateway_tool_display_spec import output_schema, display


def specification():
    return {"tool_id": "netdev_interfaces", "version": 1, "provider_kind": "mcp",
        "provider_ref": {"capability": "interfaces", "capability_version": "v1"},
        "input_schema": {"type": "object", "additionalProperties": False, "properties": {
            "interface": {"type": "string"}, "counts": {"type": "array", "items": {"type": "integer"}}}},
        "input_limits": {"properties": {"interface": {"pattern": "[a-z]+", "maxLength": 10},
                                         "counts": {"maxItems": 2, "items": {"minimum": 0, "maximum": 10}}}},
        "output_schema": output_schema(), "risk": "read", "resource_types": ["synthetic.netdevice@1"],
        "max_result_bytes": 65536, "timeout_seconds": 12, "description": "Read interface state",
        "display": display(), "action_display": None}


def context(registry, fresh="approval", request="request"):
    state = registry.test_state
    if fresh != state.registry_auth_phase:
        state.now[0] += 0.01
        state.sessions.mark_fresh(state.registry_session.token)
        state.registry_auth_phase = fresh
    return dict(session=state.registry_session, reason="test registration", request_id=request)


def setup_registry(tmp_path):
    state = gateway_state(tmp_path)
    enable(ResourceTypes(state.database, clock=lambda: state.now[0]))
    mcp = MCPRegistry(state.database, clock=lambda: state.now[0])
    integration = mcp.create(name="Device Provider", endpoint="http://fixture.invalid", credential=None,
        capabilities=[{"name": "interfaces", "version": "v1", "read_only": True}],
        scopes=[{"resource_type": "synthetic.netdevice@1", "match": {"device": None, "site": None}}],
        enabled=True, actor_id="admin", reason="fixture", request_id="create-provider")
    mcp.verify(integration["id"], actor_id="admin", reason="verify", request_id="verify-provider",
        probe=lambda *_: {"status": "ok", "capabilities": [{"name": "interfaces", "version": "v1",
            "read_only": True, "mutation": False, "path": "/interfaces"}]})
    registry = ToolRegistry(state.database, adapters=builtin_adapters(None), mcp=mcp, clock=lambda: state.now[0])
    registry.test_state = state
    state.registry_session = state.session("admin")
    state.registry_auth_phase = "draft"
    return state, registry, mcp, integration


def draft(registry, value=None):
    return registry.register(specification=value or specification(), **context(registry, "draft", "draft"))


def approve(registry, value=None):
    result = draft(registry, value)
    return registry.transition(result["tool_revision"], state="approved", expected_seq=1, **context(registry))


def test_registry_lifecycle_revision_immutability_events_and_transactional_audit(tmp_path):
    state, registry, _, _ = setup_registry(tmp_path)
    source = specification()
    current = draft(registry, source)
    source["description"] = "caller mutation"
    assert current["description"] == "Read interface state"
    with pytest.raises(ToolRegistryError) as exc:
        registry.transition(current["tool_revision"], state="approved", expected_seq=1, **context(registry, "draft"))
    assert exc.value.code == "fresh_auth_required"
    for next_state in ("approved", "enabled", "disabled", "enabled", "revoked"):
        current = registry.transition(current["tool_revision"], state=next_state, expected_seq=current["seq"], **context(registry, request=next_state))
    assert [event["state"] for event in current["events"]] == ["draft", "approved", "enabled", "disabled", "enabled", "revoked"]
    assert all(e["actor_id"] == state.users["admin"] and e["reason"] and e["fresh_auth_ref"] for e in current["events"])
    with pytest.raises(ToolRegistryError, match="not allowed"):
        registry.transition(current["tool_revision"], state="enabled", expected_seq=6, **context(registry))
    with pytest.raises(ToolRegistryError) as exc:
        draft(registry)
    assert exc.value.code == "tool_conflict"
    assert draft(registry, {**specification(), "version": 2})["tool_revision"] == "netdev_interfaces@2"
    assert registry.get(current["tool_revision"])["state"] == "revoked"
    assert len(registry.list()) == 6
    with state.database.connect() as conn:
        for statement in ("UPDATE tool_registrations SET description='changed'", "DELETE FROM tool_registrations",
                          "UPDATE tool_registration_events SET reason='changed'", "DELETE FROM tool_registration_events"):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(statement)
    rows = [row for row in GatewayAudit(state.database).recent() if row["target_type"] == "tool-registration"]
    assert len(rows) == 7 and all(row["result"] == "success" for row in rows)


@pytest.mark.parametrize("change,code", [
    (lambda v: v["input_schema"].update(additionalProperties=True), "invalid_schema"),
    (lambda v: v["input_schema"].pop("additionalProperties"), "invalid_schema"),
    (lambda v: v["input_schema"]["properties"].update(device={"type": "string"}), "invalid_schema"),
    (lambda v: v["input_schema"]["properties"].update(identity={"type": "string"}), "invalid_schema"),
    (lambda v: v["input_schema"]["properties"]["counts"].update(maxItems=2), "invalid_schema"),
    (lambda v: v["output_schema"].update(pattern=".*"), "invalid_schema"),
    (lambda v: v["input_schema"]["properties"].update(nested={"type": "object", "properties": {}}), "invalid_schema"),
    (lambda v: v["input_limits"]["properties"].update(absent={"maxLength": 2}), "invalid_input_limits"),
    (lambda v: v["input_limits"]["properties"]["counts"].update(minItems=3), "invalid_input_limits"),
    (lambda v: v["input_limits"]["properties"]["interface"].update(minimum=1), "invalid_input_limits"),
    (lambda v: v["input_limits"]["properties"]["interface"].update(pattern="["), "invalid_input_limits"),
    (lambda v: v["input_limits"]["properties"]["counts"].update(maxItems=True), "invalid_input_limits"),
    (lambda v: v["provider_ref"].update(capability_version="v2"), "invalid_provider"),
    (lambda v: v["display"].update(title="{data.missing}"), "invalid_display"),
])
def test_approval_rejects_schema_identity_shadow_limits_provider_and_display(tmp_path, change, code):
    _, registry, _, _ = setup_registry(tmp_path)
    value = specification()
    change(value)
    current = draft(registry, value)
    with pytest.raises(ValueError) as exc:
        registry.transition(current["tool_revision"], state="approved", expected_seq=1, **context(registry))
    assert exc.value.code == code
    assert registry.get(current["tool_revision"])["seq"] == 1


def test_input_limits_merge_once_checks_array_elements_and_nested_paths(tmp_path):
    _, registry, _, _ = setup_registry(tmp_path)
    registration = approve(registry)
    assert validate_arguments(registration, {"interface": "eth", "counts": [0, 10]})
    assert validate_arguments(registration, {"interface": "eth", "counts": [0.0, 10.0]})
    assert registration["input_schema"] == specification()["input_schema"]
    for value in ({"interface": "ETH"}, {"interface": "a" * 11}, {"counts": [11]},
                  {"counts": [True]}, {"counts": [1, 2, 3]}, {"device": "forged"}):
        with pytest.raises(DshContractError):
            validate_arguments(registration, value)
    schema = {"type": "array", "items": {"type": "array", "items": {"type": "integer"}}}
    limits = {"maxItems": 2, "items": {"maxItems": 1, "items": {"maximum": 5}}}
    assert merge_input_schema(schema, limits)["items"]["items"]["maximum"] == 5
    candidate = {"input_schema": schema, "input_limits": limits}
    assert validate_arguments(candidate, [[1], [5]]) == [[1], [5]]
    for value in ([[6]], [[1, 2]], [[True]]):
        with pytest.raises(DshContractError):
            validate_arguments(candidate, value)


def test_mutate_mcp_registration_is_closed_without_retaining_a_draft(tmp_path):
    _, registry, _, _ = setup_registry(tmp_path)
    value = specification()
    value.update(risk="mutate", action_display={"label": "Bounce", "description": "Interrupt interface",
        "argument_fields": [], "impact_template": "Interrupt {interface}"})
    with pytest.raises(ToolRegistryError) as exc:
        draft(registry, value)
    assert exc.value.code == "mutation_transport_closed"
    assert all(item["tool_revision"] != "netdev_interfaces@1" for item in registry.list())


def test_builtin_approval_and_risk_match_use_the_owned_adapter_table(tmp_path):
    _, registry, _, _ = setup_registry(tmp_path)
    value = specification()
    value.update(provider_kind="builtin", provider_ref={"adapter": "k8s.deployment_status", "adapter_version": 1})
    assert approve(registry, value)["state"] == "approved"
    value.update(version=2, provider_ref={"adapter": "missing", "adapter_version": 1})
    with pytest.raises(ToolRegistryError) as exc:
        approve(registry, value)
    assert exc.value.code == "invalid_provider"


@pytest.mark.parametrize("schema", [
    {"type": "array", "items": {"type": "integer"}}, {"type": "array"},
    {"type": "array", "items": {"type": "array", "items": {"type": "integer"}}},
    {"oneOf": [{"type": "string"}, {"type": "null"}]},
    {"description": "Any JSON", "default": {"value": []}, "examples": [1, True]},
    {"type": "integer", "enum": [1, 2], "const": 1},
])
def test_approved_schema_accepts_rc2_array_nullable_literal_and_annotation_forms(tmp_path, schema):
    _, registry, _, _ = setup_registry(tmp_path)
    value = specification()
    value.update(output_schema=schema, display={"title": "Generic result", "sections": []})
    assert approve(registry, value)["state"] == "approved"


@pytest.mark.parametrize("schema", [
    {"type": ["string", "null"]}, {"type": "string", "deprecated": True},
    {"type": "string", "description": 1}, {"type": "integer", "enum": [True]},
    {"type": "boolean", "const": 1}, {"type": "object", "additionalProperties": False, "const": {}},
    {"enum": [1]}, {"type": "string", "enum": ["a"], "const": "b"},
    {"oneOf": [{"type": "string"}]},
    {"type": "string", "oneOf": [{"type": "string"}, {"type": "null"}]},
    {"type": "string", "properties": {}}, {"type": "string", "items": {}},
])
def test_approval_rejects_unsupported_or_misplaced_rc2_schema_keywords(tmp_path, schema):
    _, registry, _, _ = setup_registry(tmp_path)
    value = specification()
    value.update(output_schema=schema, display={"title": "Generic", "sections": []})
    with pytest.raises(ToolRegistryError) as exc:
        approve(registry, value)
    assert exc.value.code == "invalid_schema"


@pytest.mark.parametrize("limits", [
    {"properties": {"counts": {"items": None}}}, {"properties": {"interface": None}},
    {"properties": {"counts": {"items": {"properties": {"absent": {"minimum": 0}}}}}},
    {"properties": {"interface": {"format": "hostname"}}},
])
def test_overlay_tree_rejects_absent_paths_null_nodes_and_unknown_keywords(limits):
    with pytest.raises(ToolRegistryError) as exc:
        merge_input_schema(specification()["input_schema"], limits)
    assert exc.value.code == "invalid_input_limits"


def test_approval_identity_shadow_is_rejected_in_nested_object_and_oneof(tmp_path):
    _, registry, _, _ = setup_registry(tmp_path)
    value = specification()
    value["input_schema"]["properties"]["nested"] = {"oneOf": [
        {"type": "null"}, {"type": "object", "additionalProperties": False,
          "properties": {"site": {"type": "string"}}}]}
    with pytest.raises(ToolRegistryError) as exc:
        approve(registry, value)
    assert exc.value.code == "invalid_schema"


def test_provider_admission_rechecks_current_verification_and_exact_revision(tmp_path):
    state, registry, mcp, integration = setup_registry(tmp_path)
    draft(registry)
    mcp.update(integration["id"], name=integration["name"], endpoint=integration["endpoint"],
        credential=None, capabilities=integration["capabilities"], scopes=integration["scopes"],
        enabled=True, expected_revision=integration["revision"], actor_id="admin", reason="change", request_id="change")
    with pytest.raises(ToolRegistryError) as exc:
        registry.transition("netdev_interfaces@1", state="approved", expected_seq=1, **context(registry))
    assert exc.value.code == "invalid_provider"
    assert registry.get("netdev_interfaces@1")["seq"] == 1
    assert not [row for row in GatewayAudit(state.database).recent() if row["action"] == "tool_approved"]


@pytest.mark.parametrize("change", [
    lambda v: v.update(version=True), lambda v: v.update(provider_kind="remote"),
    lambda v: v.update(max_result_bytes=65537), lambda v: v.update(timeout_seconds=True),
    lambda v: v.update(description="中" * 171), lambda v: v.update(resource_types=[]),
    lambda v: v["provider_ref"].update(integration_id="forged"),
    lambda v: v["display"].update(sections=[{"type": "html"}]),
])
def test_invalid_draft_wire_values_fail_without_partial_registration(tmp_path, change):
    state, registry, _, _ = setup_registry(tmp_path)
    value = specification()
    change(value)
    with pytest.raises(ToolRegistryError) as exc:
        draft(registry, value)
    assert exc.value.code == "invalid_tool"
    assert len(registry.list()) == 4
    assert not [row for row in GatewayAudit(state.database).recent() if row["target_type"] == "tool-registration"]


@pytest.mark.parametrize("state,seq,code", [("enabled", 1, "invalid_transition"),
    ("disabled", 1, "invalid_transition"), ("draft", 1, "invalid_transition"),
    ("approved", 2, "tool_conflict"), ("approved", True, "invalid_request")])
def test_draft_state_and_revision_failures_do_not_append_events(tmp_path, state, seq, code):
    _, registry, _, _ = setup_registry(tmp_path)
    draft(registry)
    with pytest.raises(ToolRegistryError) as exc:
        registry.transition("netdev_interfaces@1", state=state, expected_seq=seq, **context(registry))
    assert exc.value.code == code
    assert registry.get("netdev_interfaces@1")["seq"] == 1


def test_input_minimum_lengths_and_counts_are_validated_after_merge():
    value = specification()
    value["input_limits"]["properties"]["interface"]["minLength"] = 2
    value["input_limits"]["properties"]["counts"]["minItems"] = 1
    assert validate_arguments(value, {"interface": "eth", "counts": [1]})
    for arguments in ({"interface": "e"}, {"counts": []}, {"counts": [-1]}):
        with pytest.raises(DshContractError):
            validate_arguments(value, arguments)


def test_nullable_scalar_limits_are_applied_once_after_exact_oneof_validation():
    value = {"input_schema": {"oneOf": [{"type": "string"}, {"type": "null"}]},
             "input_limits": {"minLength": 2, "maxLength": 3}}
    assert validate_arguments(value, None) is None
    assert validate_arguments(value, "abc") == "abc"
    for invalid in ("a", "abcd", True):
        with pytest.raises(DshContractError):
            validate_arguments(value, invalid)


def governed_registry(registry):
    """Real Registry with pure synthetic descriptors, an approved outcome and action input."""
    from apps.aiops_k8s_gateway.governed_action_adapters import GovernedAdapterDescription
    state = registry.test_state
    descriptions = {
        ("synthetic.mutate", 1): GovernedAdapterDescription("mutate", ("synthetic.netdevice@1",),
            preflight="server_dry_run", post_check="annotation_and_rollout"),
        ("synthetic.outcome", 1): GovernedAdapterDescription("read", ("synthetic.netdevice@1",),
            outcome_for=("synthetic.mutate", 1)),
    }
    owner = ToolRegistry(state.database, adapters={**builtin_adapters(None), **descriptions}, mcp=None,
                         clock=lambda: state.now[0])
    owner.test_state = state
    outcome = {**specification(), "tool_id": "governed_outcome", "provider_kind": "builtin",
               "provider_ref": {"adapter": "synthetic.outcome", "adapter_version": 1}}
    approve(owner, outcome)
    action = {**specification(), "tool_id": "netdev_change", "provider_kind": "builtin",
        "provider_ref": {"adapter": "synthetic.mutate", "adapter_version": 1}, "risk": "mutate",
        "input_schema": {"type": "object", "additionalProperties": False, "properties": {}}, "input_limits": None,
        "action_display": {"label": "Change", "description": "Change", "argument_fields": [], "impact_template": "Change"},
        "governed_action": {"idempotency": "execution_id", "outcome_query": "governed_outcome@1",
            "preflight": "server_dry_run", "post_check": "annotation_and_rollout", "rollback": "none",
            "reversible": False, "execution_timeout_seconds": 300}}
    return owner, action


def test_governed_projection_immutability_lifecycle_and_conflict(tmp_path):
    state, registry, _, _ = setup_registry(tmp_path)
    owner, action = governed_registry(registry)
    expected = copy.deepcopy(action["governed_action"])
    current = draft(owner, action)
    action["governed_action"]["execution_timeout_seconds"] = 1800
    assert current["governed_action"] == expected
    with state.database.connect() as conn:
        assert owner.get_in(conn, current["tool_revision"])["governed_action"] == expected
    assert owner.get(current["tool_revision"])["governed_action"] == expected
    assert next(item for item in owner.list() if item["tool_revision"] == current["tool_revision"])["governed_action"] == expected
    with pytest.raises(ToolRegistryError) as error:
        draft(owner, action)
    assert error.value.code == "tool_conflict"
    current = owner.transition(current["tool_revision"], state="approved", expected_seq=1, **context(owner))
    assert current["governed_action"] == expected
    with pytest.raises(ToolRegistryError) as error:
        owner.transition(current["tool_revision"], state="enabled", expected_seq=1, **context(owner))
    assert error.value.code == "tool_conflict"
    audit = [row for row in GatewayAudit(state.database).recent() if row["target_id"] == current["tool_revision"]]
    assert all(row["after"]["governed_action"] == expected for row in audit)
    assert all(row["actor_id"] == state.users["admin"] for row in audit)


@pytest.mark.parametrize("change", [
    lambda v: v.pop("governed_action"), lambda v: v.update(governed_action=None),
    lambda v: v["governed_action"].update(extra=1), lambda v: v["governed_action"].pop("post_check"),
    lambda v: v["governed_action"].update(reversible=0),
    lambda v: v["governed_action"].update(execution_timeout_seconds=True),
    lambda v: v["governed_action"].update(execution_timeout_seconds=300.0),
    lambda v: v["governed_action"].update(execution_timeout_seconds=299),
    lambda v: v["governed_action"].update(execution_timeout_seconds=1801),
    lambda v: v["governed_action"].update(outcome_query="governed_outcome@01"),
    lambda v: v["governed_action"].update(outcome_query="absent@1"),
    lambda v: v["governed_action"].update(preflight="expression"),
    lambda v: v["governed_action"].update(idempotency="request_id"),
    lambda v: v["governed_action"].update(rollback="annotation"),
    lambda v: v.update(timeout_seconds=300),
    lambda v: v["input_schema"]["properties"].update(parameter={"type": "string"}),
])
def test_governed_register_rejects_invalid_closed_metadata_without_a_draft(tmp_path, change):
    _, registry, _, _ = setup_registry(tmp_path)
    owner, action = governed_registry(registry)
    change(action)
    with pytest.raises(ToolRegistryError):
        draft(owner, action)
    assert all(item["tool_revision"] != "netdev_change@1" for item in owner.list())


@pytest.mark.parametrize("value", [None, {}, {"idempotency": "execution_id"}])
def test_governed_read_cannot_claim_action_metadata(tmp_path, value):
    _, registry, _, _ = setup_registry(tmp_path)
    with pytest.raises(ToolRegistryError) as error:
        draft(registry, {**specification(), "governed_action": value})
    assert error.value.code == "invalid_tool"


def test_governed_outcome_cannot_enable_before_any_action_references_it(tmp_path):
    _, registry, _, _ = setup_registry(tmp_path)
    owner, _ = governed_registry(registry)
    with pytest.raises(ToolRegistryError) as error:
        owner.transition("governed_outcome@1", state="enabled", expected_seq=2, **context(owner))
    assert error.value.code == "outcome_tool_not_grantable"
    assert owner.get("governed_outcome@1")["seq"] == 2
