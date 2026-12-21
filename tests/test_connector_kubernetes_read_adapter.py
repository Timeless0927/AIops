"""Bounded, synthetic API reads through the real kubectl envelope validator."""

import copy
import json
import subprocess

import pytest

from apps.cluster_connector.kubernetes_read_adapter import execute_deployment_scope_command
from apps.cluster_connector.kubectl_executor import RawReadResult, execute_read_json, validate_command_envelope
from k8s_read_fixtures import resource, workload


def command(include=None, **parameters):
    return {
        "id": "read-1", "cluster_id": "cluster-test", "namespace": "shop", "action": "get_resource",
        "parameters": {"resource_kind": "deployment_scope", "name": "checkout", "output": "json",
                       "include": include or ["events", "pods", "replicasets", "service"],
                       **({"service_name": "checkout-service"} if include is None else {}), **parameters},
    }


class SyntheticAPI:
    def __init__(self):
        self.deployment, self.rs, self.pods, self.service = workload()
        self.calls = []
        self.change = None
        self.now = 100.0
        self.elapsed = 0
        self.events = None
        self.list_resources = set()
        self.wrong_item_kind = {}

    def execute(self, envelope, *, connector_id, connector_cluster_id, allowed_namespaces):
        validate_command_envelope(envelope, connector_cluster_id=connector_cluster_id, allowed_namespaces=allowed_namespaces)
        self.calls.append(envelope)
        self.now += self.elapsed
        kind = envelope.argv[2]
        value = {"deployments": self.deployment, "services": self.service}.get(kind)
        if kind in {"replicasets", "pods", "events"}:
            items = {"replicasets": self.rs, "pods": self.pods, "events": self.events or []}[kind]
            if callable(items):
                items = items(envelope)
            items = copy.deepcopy(items)
            if kind in self.wrong_item_kind:
                items[0]["kind"] = self.wrong_item_kind[kind]
            value = {"apiVersion": "v1" if kind in self.list_resources or kind != "replicasets" else "apps/v1",
                     "kind": "List" if kind in self.list_resources else {
                         "replicasets": "ReplicaSetList", "pods": "PodList", "events": "EventList"
                     }[kind], "items": items}
        result = {"status": "succeeded", "stdout": json.dumps(value), "exit_code": 0, "truncated": False}
        if self.change:
            result.update(self.change(kind))
        return RawReadResult(**result)

    def read(self, request=None, **kwargs):
        execute = kwargs.pop("execute", self.execute)
        return execute_deployment_scope_command(
            request or command(), connector_id="connector-test", connector_cluster_id="cluster-test",
            allowed_namespaces=kwargs.pop("allowed_namespaces", {"shop"}), execute=execute,
            monotonic=lambda: self.now, **kwargs,
        )


def test_bundle_reads_only_verified_ownership_using_anchor_selector_and_uid_fields():
    api = SyntheticAPI()
    api.rs.append(resource("ReplicaSet", "alien-rs", owner="other"))
    api.pods.append(resource("Pod", "alien-pod", owner="alien-rs"))
    result = api.read()
    assert result["status"] == "succeeded"
    bundle = json.loads(result["stdout"])
    assert set(bundle) == {"kind", "version", "deployment", "replicasets", "pods", "service", "events", "event_targets"}
    assert len(bundle["replicasets"]) == len(bundle["pods"]) == 1
    assert bundle["event_targets"] == 4
    assert [call.argv[2] for call in api.calls] == ["deployments", "replicasets", "pods", "services", *(["events"] * 4)]
    for envelope in api.calls:
        assert envelope.argv[-4:] == ("--namespace", "shop", "--output", "json")
        if envelope.argv[2] in {"replicasets", "pods"}:
            assert envelope.argv[3:5] == ("--selector", "app=checkout")
    assert {call.argv[4] for call in api.calls if call.argv[2] == "events"} == {
        f"involvedObject.uid=uid-{name},type=Warning" for name in ("checkout", "checkout-rs", "checkout-pod", "checkout-service")
    }


def test_strip_private_fields_by_whitelist_before_bundle_leaves_connector():
    api = SyntheticAPI()
    for obj in (api.deployment, api.rs[0], api.pods[0], api.service):
        obj["metadata"].update(annotations={"private": "annotation-secret", "deployment.kubernetes.io/revision": "2"},
                                managedFields=[{"private": "managed-secret"}])
        obj.setdefault("spec", {})["template"] = {
            "metadata": {"labels": {"app": "checkout"}, "annotations": {"private": "template-secret"}},
            "spec": {"containers": [{"name": "app", "image": "shop/app:v1", "env": [{"value": "env-secret"}],
                                      "envFrom": [{"secretRef": "envfrom-secret"}], "command": ["command-secret"],
                                      "args": ["args-secret"]}], "volumes": [{"private": "volume-secret"}]},
        }
    api.pods[0]["spec"]["livenessProbe"] = {
        "httpGet": {"path": "/health", "httpHeaders": [{"name": "Authorization", "value": "Bearer probe-secret"}]}
    }
    api.pods[0]["spec"]["containers"] = [{
        "name": "app", "image": "shop/app:v1", "env": [{"value": "env-secret"}],
        "livenessProbe": {"httpGet": {"httpHeaders": [{"name": "Authorization", "value": "Bearer nested-probe"}]}},
        "lifecycle": {"postStart": {"httpGet": {"httpHeaders": [{"name": "Authorization", "value": "Bearer lifecycle"}]}}},
    }]
    result = api.read()
    assert result["status"] == "succeeded"
    assert "probe-secret" not in result["stdout"]
    assert "httpHeaders" not in result["stdout"]
    assert "nested-probe" not in result["stdout"] and "lifecycle" not in result["stdout"]
    bundle = json.loads(result["stdout"])
    assert bundle["replicasets"][0]["metadata"]["annotations"] == {"deployment.kubernetes.io/revision": "2"}
    assert "annotations" not in bundle["deployment"]["metadata"]
    assert bundle["pods"][0]["spec"]["containers"] == [{"name": "app", "image": "shop/app:v1"}]


@pytest.mark.parametrize(
    ("resource_name", "include"),
    [
        ("replicasets", ["replicasets"]),
        ("pods", ["pods", "replicasets"]),
        ("events", ["events", "pods", "replicasets"]),
    ],
)
def test_kubectl_generic_v1_list_is_accepted_for_each_scoped_list(resource_name, include):
    api = SyntheticAPI()
    api.list_resources.add(resource_name)
    if resource_name == "events":
        def events(envelope):
            if "uid-checkout,type=" not in envelope.argv[4]:
                return []
            event = resource("Event", "event-1")
            event.update(type="Warning", involvedObject={
                "uid": "uid-checkout", "name": "checkout", "kind": "Deployment", "namespace": "shop"
            })
            return [event]
        api.events = events
    result = api.read(command(include))
    assert result["status"] == "succeeded"
    if resource_name == "events":
        assert len(json.loads(result["stdout"])["events"]) == 1


@pytest.mark.parametrize(
    ("resource_name", "include"),
    [
        ("replicasets", ["replicasets"]),
        ("pods", ["pods", "replicasets"]),
        ("events", ["events", "pods", "replicasets"]),
    ],
)
def test_generic_list_still_rejects_a_wrong_item_kind(resource_name, include):
    api = SyntheticAPI()
    api.list_resources.add(resource_name)
    api.wrong_item_kind[resource_name] = "Service"
    if resource_name == "events":
        api.events = [resource("Event", "event-1")]
    result = api.read(command(include))
    assert result["status"] == "failed" and result["error_code"] == "invalid_response"
    assert result["stdout"] == ""


def test_actual_read_executor_keeps_secret_named_selector_structural_before_redaction():
    api = SyntheticAPI()
    selector = {"matchLabels": {"app.kubernetes.io/secret-agent": "checkout"}}
    api.deployment["spec"]["selector"] = selector
    api.deployment["spec"]["template"]["metadata"]["labels"] = dict(selector["matchLabels"])

    def execute(envelope, *, connector_id, connector_cluster_id, allowed_namespaces):
        validate_command_envelope(envelope, connector_cluster_id=connector_cluster_id,
                                  allowed_namespaces=allowed_namespaces)
        resource_name = envelope.argv[2]
        value = {"deployments": api.deployment, "services": api.service}.get(resource_name)
        if resource_name in {"replicasets", "pods", "events"}:
            items = {"replicasets": api.rs, "pods": api.pods, "events": api.events or []}[resource_name]
            value = {"apiVersion": "apps/v1" if resource_name == "replicasets" else "v1",
                     "kind": {"replicasets": "ReplicaSetList", "pods": "PodList", "events": "EventList"}[resource_name],
                     "items": items}
        payload = json.dumps(value)

        def fake_popen(argv, **kwargs):
            program = f"import sys; sys.stdout.write({payload!r})"
            return subprocess.Popen(["python3", "-c", program], stdout=kwargs["stdout"], stderr=kwargs["stderr"])

        return execute_read_json(envelope, connector_id=connector_id,
                                 connector_cluster_id=connector_cluster_id,
                                 allowed_namespaces=allowed_namespaces, popen_factory=fake_popen)

    result = api.read(command(["pods", "replicasets"]), execute=execute)
    assert result["status"] == "succeeded"
    bundle = json.loads(result["stdout"])
    assert bundle["deployment"]["spec"]["selector"] == selector
    assert bundle["deployment"]["spec"]["template"]["metadata"]["labels"] == selector["matchLabels"]


@pytest.mark.parametrize("change,code", [
    ({"truncated": True}, "output_truncated"),
    ({"status": "failed", "exit_code": 1}, "subread_failed"),
    ({"stdout": "not-json"}, "subread_failed"),
    ({"stdout": "x" * (1024 * 1024 + 1)}, "output_truncated"),
])
def test_subread_truncated_or_invalid_response_returns_no_partial_bundle(change, code):
    api = SyntheticAPI()
    api.change = lambda kind: change if kind == "pods" else {}
    result = api.read()
    assert result["status"] == "failed" and result["error_code"] == code
    assert result["stdout"] == "" and len(api.calls) == 3


def test_total_output_truncated_even_when_individual_subreads_fit():
    api = SyntheticAPI()
    api.pods[0]["status"]["conditions"][0]["message"] = "b" * 600_000
    api.pods[0]["status"]["containerStatuses"] = [
        {"name": "app", "state": {"waiting": {"message": "c" * 600_000}}}
    ]
    result = api.read(command(["pods", "replicasets"]))
    assert result["status"] == "failed" and result["error_code"] == "output_truncated"
    assert result["stdout"] == ""


def test_selector_unsupported_never_reads_children_and_absent_deployment_is_explicit():
    api = SyntheticAPI()
    api.deployment["spec"]["selector"]["matchExpressions"] = []
    result = api.read()
    assert result["error_code"] == "selector_unsupported" and len(api.calls) == 1
    api = SyntheticAPI()
    api.change = lambda kind: {"status": "failed", "exit_code": 1, "error_code": "execution_failed",
                              "stderr": 'Error from server (NotFound): deployments.apps "checkout" not found'}
    result = api.read()
    assert result["status"] == "succeeded" and len(api.calls) == 1
    assert json.loads(result["stdout"])["deployment"] is None


def test_scope_bounds_reject_more_than_200_pods_before_events():
    api = SyntheticAPI()
    api.pods = [resource("Pod", f"pod-{index}", owner="checkout-rs") for index in range(201)]
    result = api.read()
    assert result["error_code"] == "too_many_objects" and result["stdout"] == ""
    assert [call.argv[2] for call in api.calls] == ["deployments", "replicasets", "pods"]


def test_event_bounds_query_eight_targets_and_report_actual_count():
    api = SyntheticAPI()
    api.rs = [resource("ReplicaSet", f"rs-{index}", owner="checkout", revision=index) for index in range(4)]
    api.pods = [resource("Pod", f"pod-{index}", owner="rs-3") for index in range(20)]
    result = api.read()
    assert result["status"] == "succeeded"
    assert json.loads(result["stdout"])["event_targets"] == 8
    assert len([call for call in api.calls if call.argv[2] == "events"]) == 8


def test_event_pod_name_filters_verified_pods_without_warning_filter_when_false():
    api = SyntheticAPI()
    request = command(["events", "pods", "replicasets"], event_pod_name="checkout-pod", warning_only=False)
    result = api.read(request)
    assert result["status"] == "succeeded" and json.loads(result["stdout"])["event_targets"] == 3
    assert all(",type=" not in call.argv[4] for call in api.calls if call.argv[2] == "events")
    responses = []
    for name in ("other-team-pod", "nonexistent"):
        other = SyntheticAPI()
        other.pods.append(resource("Pod", "other-team-pod", owner="alien-rs"))
        responses.append(other.read(command(["events", "pods", "replicasets"], event_pod_name=name)))
    assert responses[0] == responses[1]
    assert responses[0]["error_code"] == "pod_not_in_scope"


def test_event_response_from_outside_target_is_never_delivered():
    api = SyntheticAPI()
    event = resource("Event", "event-1")
    event["involvedObject"] = {"kind": "Pod", "name": "other-pod", "uid": "uid-other-pod", "namespace": "shop"}
    api.events = [event]
    result = api.read()
    assert result["error_code"] == "invalid_response" and result["stdout"] == ""


def test_warning_only_rejects_normal_event_from_executor_response():
    api = SyntheticAPI()
    event = resource("Event", "event-1")
    event["type"] = "Normal"
    event["involvedObject"] = {
        "kind": "Deployment", "name": "checkout", "uid": "uid-checkout", "namespace": "shop"
    }
    api.events = [event]
    result = api.read()
    assert result["status"] == "failed" and result["error_code"] == "invalid_response"
    assert result["stdout"] == ""


def test_service_selector_mismatch_fails_before_event_reads():
    api = SyntheticAPI()
    api.service["spec"]["selector"] = {"app": "other"}
    result = api.read()
    assert result["error_code"] == "service_selector_mismatch" and result["stdout"] == ""
    assert len(api.calls) == 4


def test_shared_deadline_bounds_entire_command_and_subread_timeouts_shrink():
    api = SyntheticAPI()
    api.elapsed = 4
    result = api.read()
    assert result["error_code"] == "subread_failed" and result["stdout"] == ""
    assert [call.timeout_seconds for call in api.calls] == [10, 6, 2]


@pytest.mark.parametrize("allowed,change", [
    (set(), {}), ({"shop"}, {"cluster_id": "other"}),
    ({"shop"}, {"parameters": command(["pods"])["parameters"]}),
])
def test_invalid_commands_or_cluster_namespace_boundaries_reject_without_io(allowed, change):
    api = SyntheticAPI()
    result = api.read({**command(), **copy.deepcopy(change)}, allowed_namespaces=allowed)
    assert result["status"] == "rejected" and result["error_code"] == "command_rejected"
    assert api.calls == []
