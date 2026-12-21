"""Builtin payload boundaries through public contract and direct consumers."""
import copy
import json
from pathlib import Path

import jsonschema
import pytest

from aiops.contracts.dsh import DshContractError, SCHEMAS, validate, validate_json_value
from aiops.contracts.dsh_tool_proxy import TOOL_RESULT_MARKER
from aiops.k8s.tool_contract import TOOL_DEFINITIONS
from apps.aiops_k8s_gateway.resource_authorization import ResourceReadError
from apps.aiops_k8s_gateway.tool_builtin_adapters import builtin_adapters
from apps.aiops_k8s_gateway.tool_display_spec import validate_fact_display
from apps.aiops_k8s_gateway.tool_provider_results import accepted_result
from apps.aiops_k8s_gateway.tool_registry import ToolRegistry, ToolRegistryError, validate_arguments
from dsh_gateway_fixtures import gateway_state


CASES = [("k8s_pods", "DshK8sPods"), ("k8s_events", "DshK8sEvents"),
         ("k8s_service", "DshK8sService")]
TIME = "2026-11-01T00:00:00Z"


def payload(schema):
    if schema == "DshK8sPods":
        return {"replicasets": [{"name": "checkout-rs", "revision": 1, "replicas": 2,
            "ready_replicas": 1, "created_at": TIME}], "pods": [{
            "name": "checkout-0", "uid": "pod-uid", "phase": "Running", "ready": False,
            "restarts": 1, "node_name": None, "started_at": TIME, "replicaset": "checkout-rs",
            "conditions": [{"type": "Ready", "status": "False", "reason": "", "message": "",
                            "last_transition_time": TIME}],
            "containers": [{"name": "app", "image": "checkout:v1", "ready": False, "restart_count": 1,
                "state": {"kind": "waiting", "reason": "ImagePullBackOff", "message": "", "exit_code": None,
                          "started_at": None, "finished_at": None}, "last_state": None}]}], "omitted_pods": 0}
    if schema == "DshK8sEvents":
        return {"events": [{"object_kind": "Pod", "object_name": "checkout-0", "type": "Warning",
            "reason": "Failed", "message": "Image unavailable", "count": 1,
            "first_timestamp": None, "last_timestamp": TIME, "source": "kubelet"}],
            "event_targets": 3, "omitted_events": 0}
    return {"name": "checkout", "uid": "service-uid", "type": "ClusterIP", "cluster_ip": "10.0.0.1",
            "ports": [{"name": None, "port": 80, "target_port": "http", "protocol": "TCP"}],
            "selector": [{"key": "app.kubernetes.io/name", "value": "checkout"},
                         {"key": "empty", "value": ""}],
            "session_affinity": "None", "matches_deployment": True}


@pytest.mark.parametrize("tool,schema", CASES)
def test_payload_display_and_generic_result_round_trip_with_real_public_consumers(tmp_path, tool, schema):
    definition = TOOL_DEFINITIONS[tool]
    data = payload(schema)
    assert validate(schema, data) is data
    assert validate_json_value(definition["output_schema"], data) is data
    assert validate_fact_display(definition["display"], definition["output_schema"]) is definition["display"]
    state = gateway_state(tmp_path)
    scope = state.authorization.authorize_resource_read(state.session(), state.target_id, request_id="authorize")
    registration = {**definition, "tool_revision": tool + "@1"}
    source = {"provider_kind": "builtin", "ref": tool + "@1"}
    raw = {"target_id": state.target_id, "observed_at": TIME, "data": data, "gaps": [],
           "anchor": {"metadata": {"uid": "deployment-uid"}}}
    fact, encoded, anchor = accepted_result(registration, scope, raw, source=source,
        anchor_path="metadata.uid", fact_id="fact-1")
    assert json.loads(encoded) == fact and anchor == raw["anchor"]
    assert fact["data"] == data and fact["tool_revision"] == tool + "@1"
    assert fact["resource_type"] == "k8s.deployment@1" and fact["source"] == source
    validate("DshAcceptedFact", {"tool_revision": tool + "@1", "fact": fact, "display": definition["display"]})
    validate("DshToolCallResult", {"status": "fetched", "request_id": "1" * 32,
        "tool_call_id": "call", "fact": fact,
        "budget": {"calls_remaining": 7, "result_bytes_remaining": 120000}})
    validate("DshToolResultPackage", {TOOL_RESULT_MARKER: True, "fact_id": fact["fact_id"], "fact": fact})
    with pytest.raises(ResourceReadError):
        accepted_result(registration, scope, {**raw, "data": {**data, "env": {}}}, source=source,
                        anchor_path="metadata.uid", fact_id="fact-bad")


@pytest.mark.parametrize("tool,schema", CASES)
def test_registration_uses_current_subset_and_rejects_unknown_builtin(tmp_path, tool, schema):
    state = gateway_state(tmp_path)
    # Approval consumes the implemented Adapter table, not a fake implementation.
    registry = ToolRegistry(state.database, adapters=builtin_adapters(None), mcp=None, clock=lambda: state.now[0])
    admin = state.session("admin")
    def register(adapter):
        return registry.register(specification={
            **copy.deepcopy(TOOL_DEFINITIONS[tool]), "tool_id": tool, "version": 2, "provider_kind": "builtin",
            "provider_ref": {"adapter": adapter, "adapter_version": 1}, "risk": "read",
            "resource_types": ["k8s.deployment@1"], "timeout_seconds": 12,
            "description": "Read bounded resource facts", "action_display": None,
        }, session=admin, reason="schema compatibility", request_id="draft")
    draft = register("k8s." + tool.removeprefix("k8s_"))
    state.now[0] += 1
    state.sessions.mark_fresh(admin.token)
    approved = registry.transition(draft["tool_revision"], state="approved", expected_seq=1,
        session=admin, reason="approve schema", request_id="approve")
    assert approved["output_schema"] == TOOL_DEFINITIONS[tool]["output_schema"]
    # An unimplemented Adapter still fails closed.
    spec = {key: approved[key] for key in ("tool_id", "provider_kind", "input_schema", "input_limits",
        "output_schema", "risk", "resource_types", "max_result_bytes", "timeout_seconds", "description", "display")}
    draft = registry.register(specification={**spec, "version": 3,
        "provider_ref": {"adapter": "unimplemented." + tool, "adapter_version": 1}},
        session=admin, reason="future adapter", request_id="draft2")
    state.now[0] += 1
    state.sessions.mark_fresh(admin.token)
    with pytest.raises(ToolRegistryError) as exc:
        registry.transition(draft["tool_revision"], state="approved", expected_seq=1,
            session=admin, reason="unimplemented", request_id="reject")
    assert exc.value.code == "invalid_provider"


@pytest.mark.parametrize("tool,schema,valid,invalid", [
    ("k8s_pods", "DshK8sPodsInput", {"pod_name": "checkout-0", "only_unready": True}, {"selector": "x=y"}),
    ("k8s_pods", "DshK8sPodsInput", {}, {"pod_name": "OtherTeam"}),
    ("k8s_pods", "DshK8sPodsInput", {}, {"pod_name": "a" * 64}),
    ("k8s_pods", "DshK8sPodsInput", {}, {"pod_name": "a" * 63 + "." + "b" * 63 + "." + "c" * 63 + "." + "d" * 63}),
    ("k8s_pods", "DshK8sPodsInput", {}, {"only_unready": 1}),
    ("k8s_pods", "DshK8sPodsInput", {}, {"pod_name": "checkout" + chr(10)}),
    ("k8s_events", "DshK8sEventsInput", {"object": "pods", "limit": 50, "warning_only": False}, {"limit": True}),
    ("k8s_events", "DshK8sEventsInput", {"limit": 1}, {"limit": 0}),
    ("k8s_events", "DshK8sEventsInput", {}, {"limit": 51}),
    ("k8s_events", "DshK8sEventsInput", {}, {"object": "secrets"}),
    ("k8s_events", "DshK8sEventsInput", {}, {"warning_only": "true"}),
    ("k8s_service", "DshK8sServiceInput", {}, {"namespace": "other"}),
])
def test_model_filters_use_strict_named_schema_and_complete_gateway_input_limits(tool, schema, valid, invalid):
    for validator in (lambda value: validate(schema, value),
                      lambda value: validate_arguments(TOOL_DEFINITIONS[tool], value)):
        assert validator(valid) == valid
        with pytest.raises(DshContractError):
            validator(invalid)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.Draft202012Validator(SCHEMAS[schema]).validate(invalid)


@pytest.mark.parametrize("schema,change", [
    ("DshK8sPods", lambda v: v.update(omitted_pods=True)),
    ("DshK8sPods", lambda v: v["pods"][0].update(env=[])),
    ("DshK8sPods", lambda v: v["pods"][0]["containers"][0].update(command=[])),
    ("DshK8sPods", lambda v: v["pods"][0]["containers"][0]["state"].update(kind="unknown")),
    ("DshK8sPods", lambda v: v["pods"][0]["conditions"][0].update(message="x" * 257)),
    ("DshK8sPods", lambda v: v.update(pods=v["pods"] * 31)),
    ("DshK8sPods", lambda v: v.update(replicasets=v["replicasets"] * 6)),
    ("DshK8sEvents", lambda v: v.update(event_targets=9)),
    ("DshK8sEvents", lambda v: v.update(omitted_events=-1)),
    ("DshK8sEvents", lambda v: v.update(events=v["events"] * 51)),
    ("DshK8sEvents", lambda v: v["events"][0].update(object_kind="Secret")),
    ("DshK8sEvents", lambda v: v["events"][0].update(message="x" * 1025)),
    ("DshK8sService", lambda v: v.update(selector={"app": "checkout"})),
    ("DshK8sService", lambda v: v.update(selector=[])),
    ("DshK8sService", lambda v: v.update(selector=[{"key": f"k{i:03}", "value": "v"} for i in range(101)])),
    ("DshK8sService", lambda v: v["selector"][0].update(extra="bad")),
    ("DshK8sService", lambda v: v["selector"][0].update(key="bad/key/again")),
    ("DshK8sService", lambda v: v["selector"][0].update(value="x" * 64)),
    ("DshK8sService", lambda v: v["selector"][0].update(value="bad value")),
    ("DshK8sService", lambda v: v["selector"][0].update(value="checkout" + chr(10))),
    ("DshK8sService", lambda v: v["selector"][0].update(key="app" + chr(10))),
    ("DshK8sService", lambda v: v.update(matches_deployment=False)),
    ("DshK8sService", lambda v: v["ports"][0].update(port=False)),
    ("DshK8sService", lambda v: v["ports"][0].update(port=65536)),
    ("DshK8sService", lambda v: v["ports"][0].update(protocol="HTTP")),
])
def test_payload_rejects_out_of_scope_fields_and_hard_bounds(schema, change):
    data = payload(schema)
    change(data)
    with pytest.raises(DshContractError):
        validate(schema, data)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.Draft202012Validator(SCHEMAS[schema], format_checker=jsonschema.FormatChecker()).validate(data)


@pytest.mark.parametrize("selector", [
    [{"key": "z", "value": "v"}, {"key": "a", "value": "v"}],
    [{"key": "a", "value": "v"}, {"key": "a", "value": "v"}],
])
def test_selector_cannot_reorder_or_duplicate_the_complete_map(selector):
    with pytest.raises(DshContractError):
        validate("DshK8sService", {**payload("DshK8sService"), "selector": selector})


@pytest.mark.parametrize("tool,schema", CASES)
def test_openapi_matches_owned_payload_and_supports_existing_generic_fact(tool, schema):
    spec = json.loads(Path("api/openapi/gateway-v1.json").read_text())
    for name in (schema, schema + "Input"):
        assert spec["components"]["schemas"][name] == SCHEMAS[name]
    jsonschema.Draft202012Validator(spec["components"]["schemas"][schema],
        format_checker=jsonschema.FormatChecker()).validate(payload(schema))


def test_selector_maximum_and_long_label_semantics_remain_complete():
    data = payload("DshK8sService")
    data["selector"] = [{"key": f"key{i:03}", "value": "v"} for i in range(100)]
    assert validate("DshK8sService", data)["selector"] == data["selector"]
    prefix = ".".join(["a" * 63] * 3 + ["b" * 61])
    data["selector"] = [{"key": prefix + "/" + "N" * 63, "value": ""}]
    assert validate("DshK8sService", data) is data
    jsonschema.Draft202012Validator(SCHEMAS["DshK8sService"]).validate(data)
    data["selector"][0]["key"] = prefix + "x/ok"
    with pytest.raises(DshContractError):
        validate("DshK8sService", data)


def test_pod_dns_maximum_and_nullable_payload_fields():
    name = ".".join(["a" * 63] * 3 + ["b" * 61])
    assert len(name) == 253
    for tool in ("k8s_pods", "k8s_events"):
        assert validate_arguments(TOOL_DEFINITIONS[tool], {"pod_name": name}) == {"pod_name": name}
    data = payload("DshK8sPods")
    data["replicasets"][0].update(revision=None, replicas=None, ready_replicas=None, created_at=None)
    data["pods"][0].update(phase=None, started_at=None, replicaset=None)
    data["pods"][0]["containers"][0]["state"] = None
    assert validate("DshK8sPods", data) is data
    data["pods"][0]["started_at"] = "not a timestamp"
    with pytest.raises(DshContractError):
        validate("DshK8sPods", data)
