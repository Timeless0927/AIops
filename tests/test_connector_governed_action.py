"""Synthetic API server: real adapter, CAS semantics, controlled time; no real K8s."""
import hashlib
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest

from aiops.contracts.governed_action import AUTOMATION_EXECUTION_AVAILABLE
from apps.cluster_connector.governed_action_adapter import (
    GovernedActionOutcomeUnknown,
    execute_governed_action_command,
)


def governed_command():
    action = {
        "schema": "governed_frozen_action.v1", "execution_id": "gx-1",
        "action_revision": "k8s_deployment_restart@1",
        "provider": {"kind": "builtin", "adapter": "k8s.deployment_restart", "adapter_version": 1},
        "resource_type_revision": "k8s.deployment@1",
        "target": {"target_id": "target-1", "identity": {
            "cluster_id": "cluster", "namespace": "payments", "workload_kind": "Deployment", "workload_name": "checkout"},
            "anchor": {"metadata": {"uid": "uid-1"}}},
        "binding_fingerprint": "a" * 64, "environment": "test", "arguments": {},
        "preconditions": {"uid": "uid-1", "paused": False, "min_replicas": 1, "rollout_settled": True},
        "execution_timeout_seconds": 300,
    }
    # Independent canonical wire oracle, not the production hash function.
    digest = hashlib.sha256(json.dumps(action, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return {"id": "command-1", "cluster_id": "cluster", "namespace": "payments",
            "action": "execute_governed_action", "action_hash": digest,
            "execution_grant_id": "grant-1", "execution_grant_expires_at": 160.0,
            "parameters": {"action": action, "grant": {"id": "grant-1", "execution_id": "gx-1", "action_hash": digest}},
            "lease_id": "lease-1", "status": "leased", "attempt_count": 1,
            "lease_expires_at": 150.0, "created_at": 100.0, "result": None}


def live_deployment():
    return {"apiVersion": "apps/v1", "kind": "Deployment",
            "metadata": {"uid": "uid-1", "name": "checkout", "namespace": "payments", "resourceVersion": "41", "generation": 2},
            "spec": {"replicas": 2, "template": {"metadata": {}}},
            "status": {"observedGeneration": 2, "replicas": 2, "updatedReplicas": 2, "readyReplicas": 2, "availableReplicas": 2}}


class Conflict(Exception):
    status = 409


class SyntheticKubernetes:
    def __init__(self, *, drift=None, settle=True, write_error=None):
        self.live = live_deployment()
        self.resource = SimpleNamespace(api_version="apps/v1", kind="Deployment", name="deployments", namespaced=True, verbs=("get", "patch"))
        self.resources = SimpleNamespace(get=lambda **_kwargs: self.resource)
        self.now = 110.0
        self.drift, self.settle, self.write_error = drift, settle, write_error
        self.patches, self.reads, self.effects = [], 0, 0

    def get(self, _resource, **kwargs):
        assert kwargs["namespace"] == "payments" and kwargs["name"] == "checkout"
        assert 0 < kwargs["_request_timeout"] <= 300
        self.reads += 1
        return deepcopy(self.live)

    def patch(self, _resource, **kwargs):
        assert kwargs["content_type"] == "application/json-patch+json"
        assert 0 < kwargs["_request_timeout"] <= 300
        self.patches.append(deepcopy(kwargs))
        candidate = deepcopy(self.live)
        for operation in kwargs["body"]:
            parts = [part.replace("~1", "/").replace("~0", "~") for part in operation["path"].split("/")[1:]]
            parent = candidate
            for part in parts[:-1]:
                parent = parent[part]
            if operation["op"] == "test":
                if parent[parts[-1]] != operation["value"]:
                    raise Conflict()
            else:
                assert operation["op"] == "add"
                parent[parts[-1]] = deepcopy(operation["value"])
        if kwargs.get("dry_run") == "All":
            if self.drift:
                self.drift(self)
            return candidate
        if self.write_error:
            raise self.write_error
        self.effects += 1
        self.live = candidate
        self.live["metadata"].update(resourceVersion="42", generation=3)
        if self.settle:
            self.live["status"]["observedGeneration"] = 3
        return deepcopy(self.live)

    def sleep(self, delay):
        self.now += delay


def execute(client, command=None, **kwargs):
    return execute_governed_action_command(
        command or governed_command(), connector_cluster_id="cluster",
        allowed_namespaces=kwargs.pop("allowed_namespaces", {"payments"}),
        now=110.0, clock=lambda: client.now, sleeper=client.sleep, client_factory=lambda: client, **kwargs,
    )


@pytest.mark.parametrize("annotations", [None, {}, {"keep": "yes"}])
def test_restart_cas_preserves_annotations_and_returns_typed_facts(annotations):
    client = SyntheticKubernetes()
    if annotations is not None:
        client.live["spec"]["template"]["metadata"]["annotations"] = annotations
    result = execute(client)
    assert result["status"] == "succeeded" and result["error_code"] is None
    assert client.effects == 1
    assert client.live["spec"]["template"]["metadata"]["annotations"] == {**(annotations or {}), "aiops.dev/restart-request-id": "gx-1"}
    assert len(client.patches) == 2 and client.patches[0]["dry_run"] == "All"
    assert "dry_run" not in client.patches[1]
    assert client.patches[0]["body"] == client.patches[1]["body"]
    assert client.patches[1]["body"][:2] == [
        {"op": "test", "path": "/metadata/uid", "value": "uid-1"},
        {"op": "test", "path": "/metadata/resourceVersion", "value": "41"}]
    assert result["execution"] == {"operation": "patch", "target": {"exists": True, "uid": "uid-1", "resource_version": "42"},
                                   "post_checks": [{"type": "annotation_and_rollout", "status": "succeeded"}]}
    assert AUTOMATION_EXECUTION_AVAILABLE is False


@pytest.mark.parametrize("change", ["uid", "paused", "spec", "status", "annotations", "new_annotations"])
def test_cas_rejects_any_concurrent_change_without_rebase(change):
    def drift(client):
        obj = client.live
        obj["metadata"]["resourceVersion"] = "42"
        if change == "uid":
            obj["metadata"]["uid"] = "recreated"
        elif change in {"annotations", "new_annotations"}:
            obj["spec"]["template"]["metadata"]["annotations"] = {"concurrent": "kept"}
        elif change == "paused":
            obj["spec"]["paused"] = True
        elif change == "spec":
            obj["spec"]["replicas"] = 3
        else:
            obj["status"]["readyReplicas"] = 1
    client = SyntheticKubernetes(drift=drift)
    if change == "annotations":
        client.live["spec"]["template"]["metadata"]["annotations"] = {"old": "kept"}
    result = execute(client)
    assert (result["status"], result["error_code"]) == ("rejected", "stale_action")
    assert client.effects == 0 and client.reads == 1 and len(client.patches) == 2
    if change in {"annotations", "new_annotations"}:
        assert client.live["spec"]["template"]["metadata"]["annotations"] == {"concurrent": "kept"}


@pytest.mark.parametrize("change", ["uid", "version", "paused", "replicas", "settled", "annotations", "deleted", "identity"])
def test_stale_preconditions_never_patch(change):
    client = SyntheticKubernetes()
    if change == "uid":
        client.live["metadata"]["uid"] = "new-uid"
    elif change == "version":
        client.live["metadata"]["resourceVersion"] = ""
    elif change == "paused":
        client.live["spec"]["paused"] = True
    elif change == "replicas":
        client.live["spec"]["replicas"] = 0
    elif change == "settled":
        client.live["status"]["observedGeneration"] = 1
    elif change == "annotations":
        client.live["spec"]["template"]["metadata"]["annotations"] = None
    elif change == "deleted":
        client.live["metadata"]["deletionTimestamp"] = "2026-11-04T00:00:00Z"
    else:
        client.live["metadata"]["name"] = "other"
    assert execute(client)["error_code"] == "stale_action"
    assert not client.patches and client.effects == 0


@pytest.mark.parametrize("change", ["hash", "grant_hash", "grant_id", "grant_execution", "grant_extra", "action_extra", "revision", "timeout", "cluster", "namespace", "expiry", "nan", "infinity", "bool", "extra"])
def test_invalid_frozen_grant_is_rejected_before_io(change):
    client, command = SyntheticKubernetes(), governed_command()
    if change == "hash":
        command["action_hash"] = "b" * 64
    elif change in {"grant_hash", "grant_id", "grant_execution", "grant_extra"}:
        key = {"grant_hash": "action_hash", "grant_id": "id", "grant_execution": "execution_id", "grant_extra": "extra"}[change]
        command["parameters"]["grant"][key] = "invalid"
    elif change in {"action_extra", "revision", "timeout"}:
        key = {"action_extra": "extra", "revision": "action_revision", "timeout": "execution_timeout_seconds"}[change]
        command["parameters"]["action"][key] = 1
    elif change in {"cluster", "namespace"}:
        command["cluster_id" if change == "cluster" else "namespace"] = "other"
    elif change == "extra":
        command["patch"] = []
    else:
        command["execution_grant_expires_at"] = {"expiry": 110.0, "nan": float("nan"), "infinity": float("inf"), "bool": True}[change]
    assert execute(client, command)["status"] == "rejected"
    assert client.reads == client.effects == 0 and not client.patches


def test_namespace_allowlist_and_control_plane_cannot_be_bypassed():
    client = SyntheticKubernetes()
    assert execute(client, allowed_namespaces={"other"})["error_code"] == "namespace_forbidden"
    command = governed_command()
    action = command["parameters"]["action"]
    action["target"]["identity"]["namespace"] = command["namespace"] = "kube-system"
    digest = hashlib.sha256(json.dumps(action, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    command["action_hash"] = command["parameters"]["grant"]["action_hash"] = digest
    assert execute(client, command, allowed_namespaces={"*"})["status"] == "rejected"
    assert not client.patches


def test_post_check_deadline_is_failed_with_last_observed_facts():
    client = SyntheticKubernetes(settle=False)
    result = execute(client)
    assert (result["status"], result["error_code"]) == ("failed", "post_check_failed")
    assert client.now == 400 and client.effects == 1
    assert result["execution"]["post_checks"] == [{"type": "annotation_and_rollout", "status": "failed"}]


def test_deadline_after_dry_run_does_not_submit_patch():
    client = SyntheticKubernetes(drift=lambda c: setattr(c, "now", 410.0))
    result = execute(client)
    assert result["status"] == "rejected" and result["error_code"] == "execution_timeout"
    assert client.effects == 0 and len(client.patches) == 1


def test_write_timeout_is_unknown_and_never_retried():
    client = SyntheticKubernetes(write_error=TimeoutError("response lost"))
    with pytest.raises(GovernedActionOutcomeUnknown):
        execute(client)
    assert len(client.patches) == 2 and client.effects == 0


def test_unknown_write_can_have_effect_without_a_trustworthy_receipt():
    class AppliedThenLost(SyntheticKubernetes):
        def patch(self, resource, **kwargs):
            response = super().patch(resource, **kwargs)
            if "dry_run" not in kwargs:
                raise TimeoutError("write completed, acknowledgement lost")
            return response
    client = AppliedThenLost()
    with pytest.raises(GovernedActionOutcomeUnknown):
        execute(client)
    assert client.effects == 1
    assert client.live["spec"]["template"]["metadata"]["annotations"]["aiops.dev/restart-request-id"] == "gx-1"


def test_preflight_uses_current_grant_expiry_after_start_round_trip():
    client = SyntheticKubernetes()
    client.now = 161
    result = execute(client)
    assert (result["status"], result["error_code"]) == ("rejected", "execution_grant_invalid")
    assert client.reads == 0 and not client.patches


@pytest.mark.parametrize("drift", ["uid", "annotation"])
def test_recreated_object_or_lost_annotation_is_never_post_check_success(drift):
    class ChangedAfterPatch(SyntheticKubernetes):
        def patch(self, resource, **kwargs):
            response = super().patch(resource, **kwargs)
            if "dry_run" not in kwargs:
                if drift == "uid":
                    self.live["metadata"]["uid"] = "another-uid"
                else:
                    self.live["spec"]["template"]["metadata"]["annotations"].clear()
            return response
    client = ChangedAfterPatch()
    result = execute(client)
    assert (result["status"], result["error_code"]) == ("failed", "post_check_failed")
    assert result["execution"]["post_checks"][0]["status"] == "failed"
    assert client.effects == 1


def test_rejected_preflight_preserves_actual_identity_without_claiming_execution():
    client = SyntheticKubernetes()
    client.live["metadata"].update(uid="replacement", resourceVersion="77")
    result = execute(client)
    assert (result["status"], result["error_code"]) == ("rejected", "stale_action")
    assert result["execution"]["target"] == {"exists": True, "uid": "replacement", "resource_version": "77"}
    assert result["execution"]["post_checks"][0]["status"] == "failed"
    assert not client.patches


def test_late_duplicate_start_ack_cannot_extend_frozen_local_deadline():
    client = SyntheticKubernetes(settle=False)
    client.now = 150
    result = execute_governed_action_command(
        governed_command(), connector_cluster_id="cluster", allowed_namespaces={"payments"},
        now=150, clock=lambda: client.now, sleeper=client.sleep, client_factory=lambda: client)
    assert (result["status"], result["error_code"]) == ("failed", "post_check_failed")
    # Gateway starts no earlier than creation=100; this upper bound survives lost ack.
    assert client.now == 400 and client.effects == 1
