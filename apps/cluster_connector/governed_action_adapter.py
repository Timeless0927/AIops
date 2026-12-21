"""Connector-owned, bounded Deployment restart; no Gateway implementation imports."""

from __future__ import annotations

import math
import re
import time
from collections.abc import Callable
from copy import deepcopy
from typing import Any

from aiops.contracts.governed_action import action_hash, validate_frozen_action
from aiops.contracts.kubernetes_change import (
    CONTROLLED_RESTART_ANNOTATION_PATH,
    CONTROLLED_RESTART_ANNOTATIONS_PATH,
)

_COMMAND_FIELDS = {
    "id", "cluster_id", "namespace", "action", "parameters", "status", "attempt_count",
    "lease_id", "lease_expires_at", "created_at", "result", "execution_grant_id",
    "execution_grant_expires_at", "action_hash",
}
_DNS_LABEL = re.compile(r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?\Z")


class GovernedActionOutcomeUnknown(RuntimeError):
    """A write may have reached Kubernetes; keep journal started, never retry it."""


class _Rejected(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def execute_governed_action_command(
    command: dict[str, object], *, connector_cluster_id: str,
    allowed_namespaces: set[str], now: float, clock: Callable[[], float] = time.time,
    client_factory: Callable[[], Any] | None = None,
    sleeper: Callable[[float], None] = time.sleep,
) -> dict[str, object]:
    """Validate the frozen wire DTO, CAS once and return only observed terminal facts.

    ``now`` is captured before the formal start request. Command creation bounds
    the deadline across a lost start acknowledgement: the wire ack has no deadline.
    Transport uncertainty during a real patch raises instead of forging a receipt.
    """
    write_submitted = False
    write_acknowledged = False
    execution = None
    try:
        if type(now) not in {int, float} or not math.isfinite(now):
            raise _Rejected("execution_grant_invalid")
        frozen = _validate_command(command, connector_cluster_id, allowed_namespaces, clock())
        deadline = min(now, command["created_at"]) + frozen["execution_timeout_seconds"]
        identity = frozen["target"]["identity"]
        client = (client_factory or _client)()
        _remaining(deadline, clock)
        resource = client.resources.get(api_version="apps/v1", kind="Deployment")
        if (
            (getattr(resource, "group_version", None) or getattr(resource, "api_version", None)) != "apps/v1"
            or getattr(resource, "kind", None) != "Deployment"
            or getattr(resource, "name", None) != "deployments"
            or not getattr(resource, "namespaced", False)
            or not {"get", "patch"} <= set(getattr(resource, "verbs", ()) or ())
        ):
            raise _Rejected("discovery_mismatch")
        args = {"name": identity["workload_name"], "namespace": identity["namespace"]}
        live = _object(client.get(resource, **args, _request_timeout=_remaining(deadline, clock)))
        execution = _execution_facts(live, frozen)
        _preconditions(live, frozen)
        patch = _restart_patch(live, frozen["execution_id"])
        client.patch(
            resource, **args, body=deepcopy(patch), dry_run="All",
            content_type="application/json-patch+json", _request_timeout=_remaining(deadline, clock),
        )
        timeout = _remaining(deadline, clock)
        write_submitted = True
        client.patch(
            resource, **args, body=deepcopy(patch),
            content_type="application/json-patch+json", _request_timeout=timeout,
        )
        write_acknowledged = True
        while True:
            if clock() >= deadline:
                return _result("failed", "post_check_failed", execution)
            final = _object(client.get(resource, **args, _request_timeout=_remaining(deadline, clock)))
            execution = _execution_facts(final, frozen)
            same_uid = final.get("metadata", {}).get("uid") == frozen["preconditions"]["uid"]
            passed = execution["post_checks"][0]["status"] == "succeeded"
            if passed and clock() < deadline:
                return _result("succeeded", execution=execution)
            if not same_uid or clock() >= deadline:
                return _result("failed", "post_check_failed", execution)
            sleeper(min(1.0, _remaining(deadline, clock)))
    except _Rejected as exc:
        return _result("failed", "post_check_failed", execution) if write_acknowledged else _result("rejected", exc.code, execution)
    except Exception as exc:
        status = getattr(exc, "status", None)
        if write_submitted and not write_acknowledged and status not in {400, 401, 403, 404, 409, 422}:
            raise GovernedActionOutcomeUnknown("Kubernetes patch outcome is unknown") from exc
        if status in {409, 422} and not write_acknowledged:
            return _result("rejected", "stale_action", execution)
        if write_acknowledged:
            # The request has returned; a failed post-read is not execution success.
            return _result("failed", "post_check_failed", execution)
        return _result("rejected", "kubernetes_api_unavailable", execution)


def _validate_command(command, cluster_id, allowed_namespaces, now):
    try:
        parameters = command.get("parameters")
        if (set(command) - _COMMAND_FIELDS or command.get("action") != "execute_governed_action"
                or command.get("cluster_id") != cluster_id
                or not isinstance(parameters, dict) or set(parameters) != {"action", "grant"}):
            raise ValueError("invalid command")
        frozen = validate_frozen_action(parameters["action"])
        grant = parameters["grant"]
        digest = action_hash(frozen)
        grant_id = command.get("execution_grant_id")
        expiry = command.get("execution_grant_expires_at")
        created_at = command.get("created_at")
        if (not isinstance(grant_id, str) or not grant_id.strip()
                or not isinstance(grant, dict) or set(grant) != {"id", "execution_id", "action_hash"}
                or grant != {"id": grant_id, "execution_id": frozen["execution_id"], "action_hash": digest}
                or command.get("action_hash") != digest
                or type(expiry) not in {int, float} or not math.isfinite(expiry)
                or type(now) not in {int, float} or not math.isfinite(now) or expiry <= now
                or type(created_at) not in {int, float} or not math.isfinite(created_at) or created_at > now):
            raise ValueError("invalid grant")
        identity = frozen["target"]["identity"]
        namespace, name = identity["namespace"], identity["workload_name"]
        if (identity["cluster_id"] != cluster_id or command.get("namespace") != namespace
                or len(namespace) > 63 or not _DNS_LABEL.fullmatch(namespace)
                or len(name) > 253 or any(not _DNS_LABEL.fullmatch(part) for part in name.split("."))):
            raise ValueError("invalid identity")
        if namespace not in allowed_namespaces and "*" not in allowed_namespaces:
            raise _Rejected("namespace_forbidden")
        return deepcopy(frozen)
    except _Rejected:
        raise
    except (ValueError, TypeError, KeyError) as exc:
        raise _Rejected("execution_grant_invalid") from exc


def _preconditions(live, frozen):
    identity = frozen["target"]["identity"]
    metadata, spec = live.get("metadata", {}), live.get("spec", {})
    replicas = spec.get("replicas", 1)
    if (live.get("apiVersion") != "apps/v1" or live.get("kind") != "Deployment"
            or metadata.get("namespace") != identity["namespace"]
            or metadata.get("name") != identity["workload_name"]
            or metadata.get("uid") != frozen["preconditions"]["uid"]
            or not isinstance(metadata.get("resourceVersion"), str) or not metadata["resourceVersion"]
            or metadata.get("deletionTimestamp") is not None
            or spec.get("paused", False) is not False
            or type(replicas) is not int or replicas < frozen["preconditions"]["min_replicas"]
            or not _settled(live)):
        raise _Rejected("stale_action")


def _settled(live):
    metadata, spec, status = live.get("metadata", {}), live.get("spec", {}), live.get("status", {})
    desired = spec.get("replicas", 1)
    generation = metadata.get("generation")
    return (type(generation) is int and type(desired) is int
            and type(status.get("observedGeneration")) is int and status["observedGeneration"] >= generation
            and all(type(status.get(key)) is int and status[key] == desired
                    for key in ("replicas", "updatedReplicas", "readyReplicas", "availableReplicas"))
            and status.get("unavailableReplicas", 0) == 0)


def _execution_facts(live, frozen):
    metadata = live.get("metadata", {})
    annotations = live.get("spec", {}).get("template", {}).get("metadata", {}).get("annotations", {})
    passed = (metadata.get("uid") == frozen["preconditions"]["uid"]
              and bool(metadata.get("resourceVersion")) and isinstance(annotations, dict)
              and annotations.get("aiops.dev/restart-request-id") == frozen["execution_id"]
              and _settled(live))
    return {"operation": "patch",
            "target": {"exists": True, "uid": metadata.get("uid"),
                       "resource_version": metadata.get("resourceVersion")},
            "post_checks": [{"type": "annotation_and_rollout", "status": "succeeded" if passed else "failed"}]}


def _restart_patch(live, execution_id):
    try:
        template_metadata = live["spec"]["template"]["metadata"]
        if not isinstance(template_metadata, dict):
            raise TypeError("missing template metadata")
        patch = [
            {"op": "test", "path": "/metadata/uid", "value": live["metadata"]["uid"]},
            {"op": "test", "path": "/metadata/resourceVersion", "value": live["metadata"]["resourceVersion"]},
        ]
        if "annotations" not in template_metadata:
            patch.append({"op": "add", "path": CONTROLLED_RESTART_ANNOTATIONS_PATH, "value": {}})
        elif not isinstance(template_metadata["annotations"], dict):
            raise ValueError("invalid annotations")
        patch.append({"op": "add", "path": CONTROLLED_RESTART_ANNOTATION_PATH, "value": execution_id})
        return patch
    except (KeyError, TypeError, ValueError) as exc:
        raise _Rejected("stale_action") from exc


def _remaining(deadline, clock):
    current = clock()
    if type(current) not in {int, float} or not math.isfinite(current) or deadline <= current:
        raise _Rejected("execution_timeout")
    return deadline - current


def _object(raw):
    value = raw if isinstance(raw, dict) else raw.to_dict()
    if not isinstance(value, dict):
        raise TypeError("invalid Kubernetes response")
    return deepcopy(value)


def _result(status, code=None, execution=None):
    result = {"status": status, "stdout": "", "stderr": "", "truncated": False,
              "exit_code": 0 if status == "succeeded" else None,
              "error_code": code, "error_message": code}
    if execution is not None:
        result["execution"] = execution
    return result


def _client():
    from kubernetes import client, config
    from kubernetes.config.config_exception import ConfigException
    from kubernetes.dynamic import DynamicClient

    try:
        config.load_incluster_config()
    except ConfigException:
        config.load_kube_config()
    configuration = client.Configuration.get_default_copy()
    configuration.retries = 0
    return DynamicClient(client.ApiClient(configuration))
