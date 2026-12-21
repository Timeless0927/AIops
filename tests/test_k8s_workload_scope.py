"""Pure read-scope rules reject label-only ownership and unbounded targets."""

import copy

import pytest

from aiops.k8s.workload_scope import (
    WorkloadScopeError,
    deployment_selector,
    owned_pods,
    owned_replicasets,
    scoped_service,
    select_event_targets,
    validate_deployment_scope_parameters,
    validate_events,
)
from k8s_read_fixtures import resource, workload


def parameters(include, **extra):
    return {"resource_kind": "deployment_scope", "name": "checkout", "output": "json", "include": include, **extra}


@pytest.mark.parametrize("include", [
    ["replicasets"], ["pods", "replicasets"], ["service"],
    ["events", "pods", "replicasets"], ["events", "pods", "replicasets", "service"],
])
def test_command_include_dependencies_accept_canonical_requests(include):
    value = parameters(include, **({"service_name": "checkout-service"} if "service" in include else {}))
    normalized = validate_deployment_scope_parameters(value)
    assert normalized["include"] == include
    assert (normalized.get("warning_only") is True) == ("events" in include)
    assert value == parameters(include, **({"service_name": "checkout-service"} if "service" in include else {}))


@pytest.mark.parametrize("include", [
    [], ["pods"], ["events"], ["events", "pods"], ["events", "replicasets"],
    ["replicasets", "pods"], ["pods", "pods", "replicasets"], ["secrets"], "pods", [None],
])
def test_command_include_dependencies_reject_missing_or_noncanonical_values(include):
    with pytest.raises(ValueError, match="command_rejected"):
        validate_deployment_scope_parameters(parameters(include))


@pytest.mark.parametrize("extra", [
    {"selector": "app=other"}, {"namespace": "other"}, {"uid": "other"},
    {"object": "all"}, {"only_unready": True}, {"limit": 50},
    {"service_name": "other"}, {"event_pod_name": "other"}, {"warning_only": True},
])
def test_command_parameters_reject_outside_scope_and_gateway_only_filters(extra):
    with pytest.raises(ValueError, match="command_rejected"):
        validate_deployment_scope_parameters(parameters(["pods", "replicasets"], **extra))


def test_command_service_and_event_parameters_are_bounded_and_typed():
    with pytest.raises(ValueError, match="service_name"):
        validate_deployment_scope_parameters(parameters(["service"]))
    value = parameters(["events", "pods", "replicasets"], warning_only=False, event_pod_name="checkout-pod")
    assert validate_deployment_scope_parameters(value) == value
    for extra in ({"warning_only": 1}, {"event_pod_name": "--all"}, {"name": "x;bad"}, {"output": "yaml"}):
        with pytest.raises(ValueError, match="command_rejected"):
            validate_deployment_scope_parameters({**value, **extra})


def test_cross_service_labels_do_not_prove_controller_ownership_or_affect_counts():
    deployment, rs, pods, _ = workload()
    alien_rs = resource("ReplicaSet", "other-rs", owner="other-deployment")
    alien_pod = resource("Pod", "other-pod", owner="other-rs")
    no_controller = resource("Pod", "no-controller", owner="checkout-rs")
    no_controller["metadata"]["ownerReferences"][0]["controller"] = False
    selected_rs = owned_replicasets(deployment, [*rs, alien_rs], namespace="shop")
    selected_pods = owned_pods(selected_rs, [*pods, alien_pod, no_controller], namespace="shop")
    assert selected_rs == rs and len(selected_rs) == 1
    assert selected_pods == pods and len(selected_pods) == 1


@pytest.mark.parametrize("selector", [
    {"matchExpressions": [{"key": "app", "operator": "Exists"}]},
    {"matchLabels": {"app": "checkout"}, "matchExpressions": []},
    {"matchLabels": {}}, {"matchLabels": {"bad/key/extra": "value"}},
    {"matchLabels": {"app": "bad,value"}}, {"matchLabels": {"app": "x" * 64}},
])
def test_selector_unsupported_is_detected_before_any_child_read(selector):
    deployment = resource("Deployment", "checkout")
    deployment["spec"]["selector"] = selector
    with pytest.raises(WorkloadScopeError) as error:
        deployment_selector(deployment, namespace="shop", name="checkout")
    assert error.value.gap == "selector_unsupported"


def test_selector_uses_anchor_sorted_valid_kubernetes_labels():
    deployment = resource("Deployment", "checkout")
    deployment["spec"]["selector"] = {"matchLabels": {"example.io/Tier": "Api_1", "app": ""}}
    assert deployment_selector(deployment, namespace="shop", name="checkout") == "app=,example.io/Tier=Api_1"
    with pytest.raises(WorkloadScopeError) as error:
        deployment_selector(deployment, namespace="other", name="checkout")
    assert error.value.gap == "invalid_response"


def test_service_must_have_catalog_name_and_selector_subset_of_template():
    deployment, _, _, service = workload()
    assert scoped_service(deployment, service, namespace="shop", name="checkout-service") == service
    for name, selector, gap in ((None, {"app": "checkout"}, "service_unresolved"),
                                ("checkout-service", {}, "service_selector_mismatch"),
                                ("checkout-service", {"tier": "other"}, "service_selector_mismatch")):
        service["spec"]["selector"] = selector
        with pytest.raises(WorkloadScopeError) as error:
            scoped_service(deployment, service, namespace="shop", name=name)
        assert error.value.gap == gap


def test_event_bounds_choose_anchor_latest_two_rs_service_and_four_unready_recent_pods():
    deployment, _, _, service = workload()
    rs = [resource("ReplicaSet", f"rs-{revision}", owner="checkout", revision=revision) for revision in range(1, 5)]
    pods = [resource("Pod", f"pod-{index}", owner="rs-4", ready=index == 5,
                     started=f"2026-10-30T00:00:0{index}Z") for index in range(6)]
    targets = select_event_targets(deployment, rs, pods, service)
    assert [item["metadata"]["name"] for item in targets] == [
        "checkout", "rs-4", "rs-3", "checkout-service", "pod-4", "pod-3", "pod-2", "pod-1",
    ]
    assert len(targets) == 8
    assert select_event_targets(deployment, rs, pods, service, pod_name="pod-0")[-1] == pods[0]
    for name in ("other-team-pod", "nonexistent"):
        with pytest.raises(WorkloadScopeError) as error:
            select_event_targets(deployment, rs, pods, service, pod_name=name)
        assert str(error.value) == "Workload scope cannot be verified"
        assert error.value.gap == "pod_not_in_scope"


def test_events_reject_outside_uid_namespace_or_object_identity():
    deployment, rs, pods, service = workload()
    targets = select_event_targets(deployment, rs, pods, service)
    event = resource("Event", "event-1")
    event["involvedObject"] = {"uid": "uid-checkout-pod", "name": "checkout-pod", "kind": "Pod", "namespace": "shop"}
    assert validate_events([event], targets, namespace="shop") == [event]
    for field, value in (("uid", "uid-other-pod"), ("namespace", "other"), ("name", "other")):
        invalid = copy.deepcopy(event)
        invalid["involvedObject"][field] = value
        with pytest.raises(WorkloadScopeError) as error:
            validate_events([invalid], targets, namespace="shop")
        assert error.value.gap == "invalid_response"


def test_warning_only_requires_warning_event_type():
    deployment, rs, pods, service = workload()
    targets = select_event_targets(deployment, rs, pods, service)
    event = resource("Event", "event-1")
    event["involvedObject"] = {"uid": "uid-checkout-pod", "name": "checkout-pod", "kind": "Pod", "namespace": "shop"}
    with pytest.raises(WorkloadScopeError) as error:
        validate_events([event], targets, namespace="shop", warning_only=True)
    assert error.value.gap == "invalid_response"
    event["type"] = "Warning"
    assert validate_events([event], targets, namespace="shop", warning_only=True) == [event]


def test_pod_bounds_reject_more_than_200_owned_objects():
    _, rs, _, _ = workload()
    pods = [resource("Pod", f"pod-{index}", owner="checkout-rs") for index in range(201)]
    assert len(owned_pods(rs, pods[:200], namespace="shop")) == 200
    with pytest.raises(WorkloadScopeError) as error:
        owned_pods(rs, pods, namespace="shop")
    assert error.value.gap == "too_many_objects"
