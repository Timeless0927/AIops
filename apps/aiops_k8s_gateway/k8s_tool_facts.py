"""Pure, bounded K8s tool projection over the Connector's original bundle."""
from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime

from aiops.contracts.dsh import canonical_json, validate
from aiops.k8s.tool_contract import TOOL_DEFINITIONS
from aiops.k8s.workload_scope import (
    WorkloadScopeError, deployment_selector, owned_pods, owned_replicasets,
    pod_ready, scoped_service, select_event_targets, validate_deployment_scope_parameters, validate_events,
)

_TOOLS = {
    "k8s_pods": ("DshK8sPodsInput", "DshK8sPods"),
    "k8s_events": ("DshK8sEventsInput", "DshK8sEvents"),
    "k8s_service": ("DshK8sServiceInput", "DshK8sService"),
}
_BUNDLE_KEYS = {"kind", "version", "deployment", "replicasets", "pods", "service", "events", "event_targets"}


class K8sProjectionError(ValueError):
    def __init__(self, gap: str, *, code: str = "connector_read_failed") -> None:
        super().__init__("Kubernetes tool read could not be verified")
        self.code, self.gap = code, gap


def deployment_scope_parameters(tool: str, arguments: object, *, name: str, service_name: str | None) -> dict:
    """Only trusted tool choice and Catalog binding determine the read scope."""
    arguments = validate_tool_arguments(tool, arguments)
    include = {"pods", "replicasets"} if tool != "k8s_service" else set()
    parameters = {"resource_kind": "deployment_scope", "name": name, "output": "json"}
    if tool == "k8s_events":
        include.add("events")
        parameters["warning_only"] = arguments.get("warning_only", True)
        if "pod_name" in arguments:
            parameters["event_pod_name"] = arguments["pod_name"]
    if tool in {"k8s_events", "k8s_service"} and service_name:
        include.add("service")
        parameters["service_name"] = service_name
    if tool == "k8s_service" and not service_name:
        raise K8sProjectionError("service_unresolved")
    parameters["include"] = sorted(include)
    try:
        return validate_deployment_scope_parameters(parameters)
    except ValueError:
        raise K8sProjectionError("invalid_response") from None


def validate_tool_arguments(tool: str, arguments: object) -> dict:
    """Validate only model-owned filters, retaining an independent snapshot."""
    try:
        validate(_TOOLS[tool][0], arguments)
        return dict(arguments)
    except (KeyError, ValueError, TypeError):
        raise K8sProjectionError("invalid_request", code="invalid_request") from None


def project_deployment_scope(
    bundle: object, *, namespace: str, parameters: dict, tool: str, arguments: dict,
    redact: Callable[[str], str], contains_sensitive: Callable[[str], bool],
) -> dict:
    """Verify the complete original bundle before filtering, redaction or limits.

    Returns Provider anchor/data/gaps; caller supplies target and observation time.
    A failed ownership check never yields partial data or out-of-scope counts.
    """
    try:
        expected = deployment_scope_parameters(tool, arguments, name=parameters["name"],
                                               service_name=parameters.get("service_name"))
        if parameters != expected:
            raise K8sProjectionError("invalid_response")
        deployment, replicasets, pods, service, targets = _verified_bundle(bundle, namespace, parameters)

        def text(value, maximum=256):
            if not isinstance(value, str):
                raise ValueError("Invalid text")
            if contains_sensitive(value):
                return "[REDACTED]"
            return re.sub(r"[\x00-\x1f\x7f]", " ", redact(value))[:maximum]

        if tool == "k8s_pods":
            selected = pods
            if "pod_name" in arguments:
                selected = [pod for pod in pods if pod["metadata"]["name"] == arguments["pod_name"]]
                if not selected:
                    raise K8sProjectionError("pod_not_in_scope")
            if arguments.get("only_unready", False):
                selected = [pod for pod in selected if not pod_ready(pod)]
            selected = sorted(selected, key=lambda pod: (pod_ready(pod), pod["metadata"]["name"]))
            data = {"replicasets": [_replicaset(rs, text) for rs in sorted(replicasets, key=_revision_order, reverse=True)[:5]],
                    "pods": [_pod(pod, replicasets, text) for pod in selected[:30]],
                    "omitted_pods": max(0, len(selected) - 30)}
        elif tool == "k8s_events":
            kinds = {"deployment": "Deployment", "replicasets": "ReplicaSet", "pods": "Pod", "service": "Service"}
            selected = bundle["events"]
            object_filter = arguments.get("object", "all")
            if object_filter != "all":
                selected = [event for event in selected if event["involvedObject"]["kind"] == kinds[object_filter]]
            selected = sorted(selected, key=lambda event: (event["involvedObject"]["kind"],
                               event["involvedObject"]["name"], event["metadata"]["name"], event["metadata"]["uid"]))
            selected.sort(key=lambda event: _timestamp_order(event.get("lastTimestamp") or event.get("eventTime")), reverse=True)
            limit = arguments.get("limit", 30)
            data = {"events": [_event(event, text) for event in selected[:limit]],
                    "event_targets": len(targets), "omitted_events": max(0, len(selected) - limit)}
        else:
            data = _service(service, text)
        validate(_TOOLS[tool][1], data)
        result = {"anchor": {"metadata": {"uid": deployment["metadata"]["uid"]}}, "data": data,
                  "gaps": ["service_unresolved"] if tool == "k8s_events" and service is None else []}
        if "creationTimestamp" in deployment["metadata"]:
            result["anchor"]["metadata"]["creationTimestamp"] = deployment["metadata"]["creationTimestamp"]
        if len(canonical_json(result)) > TOOL_DEFINITIONS[tool]["max_result_bytes"]:
            raise K8sProjectionError("output_truncated")
        if contains_sensitive(result["anchor"]["metadata"]["uid"]):
            raise K8sProjectionError("invalid_response")
        return result
    except K8sProjectionError:
        raise
    except WorkloadScopeError as exc:
        raise K8sProjectionError(exc.gap) from None
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError, UnicodeError):
        raise K8sProjectionError("invalid_response") from None


def _verified_bundle(bundle, namespace, parameters):
    if (not isinstance(bundle, dict) or set(bundle) != _BUNDLE_KEYS
            or bundle["kind"] != "AIOpsDeploymentScopeBundle" or type(bundle["version"]) is not int
            or bundle["version"] != 1 or type(bundle["event_targets"]) is not int
            or not 0 <= bundle["event_targets"] <= 8):
        raise K8sProjectionError("invalid_response")
    include = parameters["include"]
    for key in ("replicasets", "pods", "events"):
        if not isinstance(bundle[key], list) or (key not in include and bundle[key]):
            raise K8sProjectionError("invalid_response")
    if ("service" not in include and bundle["service"] is not None
            or "events" not in include and bundle["event_targets"] != 0):
        raise K8sProjectionError("invalid_response")
    deployment = bundle["deployment"]
    if deployment is None:
        if any(bundle[key] for key in ("replicasets", "pods", "service", "events", "event_targets")):
            raise K8sProjectionError("invalid_response")
        raise K8sProjectionError("deployment_absent")
    deployment_selector(deployment, namespace=namespace, name=parameters["name"])
    replicasets = owned_replicasets(deployment, bundle["replicasets"], namespace=namespace)
    pods = owned_pods(replicasets, bundle["pods"], namespace=namespace)
    if len(replicasets) != len(bundle["replicasets"]) or len(pods) != len(bundle["pods"]):
        raise K8sProjectionError("invalid_response")
    service = scoped_service(deployment, bundle["service"], namespace=namespace,
                             name=parameters["service_name"]) if "service" in include else None
    # UID and (kind,name) identify one instance throughout this bundle.
    objects = [deployment, *replicasets, *pods, *([service] if service else []), *bundle["events"]]
    identities = [(item["kind"], item["metadata"]["name"]) for item in objects]
    uids = [item["metadata"]["uid"] for item in objects]
    if len(set(identities)) != len(identities) or len(set(uids)) != len(uids):
        raise K8sProjectionError("invalid_response")
    targets = []
    if "events" in include:
        targets = select_event_targets(deployment, replicasets, pods, service, pod_name=parameters.get("event_pod_name"))
        validate_events(bundle["events"], targets, namespace=namespace, warning_only=parameters["warning_only"])
        if bundle["event_targets"] != len(targets) or any(
                event["involvedObject"].get("namespace") != namespace for event in bundle["events"]):
            raise K8sProjectionError("invalid_response")
    return deployment, replicasets, pods, service, targets


def _timestamp_order(value):
    if value is None:
        return float("-inf")
    if not isinstance(value, str) or not value.endswith("Z"):
        raise ValueError("Invalid timestamp")
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def _revision(rs):
    value = rs["metadata"].get("annotations", {}).get("deployment.kubernetes.io/revision")
    if value is None:
        return None
    if not isinstance(value, str) or not value.isascii() or not value.isdigit() or len(value) >= 20:
        raise ValueError("Invalid revision")
    return int(value)


def _revision_order(rs):
    return (_revision(rs) or 0, rs["metadata"].get("creationTimestamp") or "", rs["metadata"]["name"])


def _replicaset(rs, text):
    return {"name": text(rs["metadata"]["name"], 253), "revision": _revision(rs),
            "replicas": rs.get("status", {}).get("replicas", rs.get("spec", {}).get("replicas")),
            "ready_replicas": rs.get("status", {}).get("readyReplicas"),
            "created_at": rs["metadata"].get("creationTimestamp")}


def _state(value, text):
    if value is None or value == {}:
        return None
    if not isinstance(value, dict) or len(value) != 1:
        raise ValueError("Invalid state")
    kind, details = next(iter(value.items()))
    return {"kind": kind, "reason": text(details.get("reason", "")), "message": text(details.get("message", "")),
            "exit_code": details.get("exitCode"), "started_at": details.get("startedAt"),
            "finished_at": details.get("finishedAt")}


def _pod(pod, replicasets, text):
    status, spec = pod.get("status", {}), pod.get("spec", {})
    containers = []
    statuses = status.get("containerStatuses", [])
    specs = spec.get("containers", [])
    if not isinstance(statuses, list) or not isinstance(specs, list):
        raise ValueError("Invalid containers")
    by_name = {item["name"]: item for item in statuses}
    if len(by_name) != len(statuses) or len({item["name"] for item in specs}) != len(specs):
        raise ValueError("Duplicate container")
    if set(by_name) - {item["name"] for item in specs}:
        raise ValueError("Unexpected container status")
    for item in sorted(specs, key=lambda item: item["name"]):
        current = by_name.get(item["name"], {})
        containers.append({"name": text(item["name"], 253), "image": text(current.get("image", item.get("image", "")), 512),
                           "ready": current.get("ready", False), "restart_count": current.get("restartCount", 0),
                           "state": _state(current.get("state"), text), "last_state": _state(current.get("lastState"), text)})
    conditions = [{"type": text(item["type"]), "status": item["status"], "reason": text(item.get("reason", "")),
                   "message": text(item.get("message", "")), "last_transition_time": item.get("lastTransitionTime")}
                  for item in status.get("conditions", [])]
    owner = next(item for item in pod["metadata"]["ownerReferences"] if item.get("controller") is True)
    rs_name = next(rs["metadata"]["name"] for rs in replicasets if rs["metadata"]["uid"] == owner["uid"])
    return {"name": text(pod["metadata"]["name"], 253), "uid": text(pod["metadata"]["uid"]),
            "phase": text(status["phase"], 253) if status.get("phase") is not None else None,
            "ready": pod_ready(pod), "restarts": sum(item["restart_count"] for item in containers),
            "node_name": text(spec["nodeName"], 253) if spec.get("nodeName") is not None else None,
            "started_at": status.get("startTime"), "replicaset": text(rs_name, 253),
            "conditions": conditions, "containers": containers}


def _event(event, text):
    source = event.get("source", {})
    return {"object_kind": event["involvedObject"]["kind"], "object_name": text(event["involvedObject"]["name"], 253),
            "type": text(event.get("type", ""), 32), "reason": text(event.get("reason", "")),
            "message": text(event.get("message", ""), 1024), "count": event.get("count"),
            "first_timestamp": event.get("firstTimestamp") or event.get("eventTime"),
            "last_timestamp": event.get("lastTimestamp") or event.get("eventTime"),
            "source": text(source.get("component") or event.get("reportingComponent") or "")}


def _service(service, text):
    spec = service.get("spec", {})
    selector = spec["selector"]
    if len(selector) > 100:
        raise K8sProjectionError("output_truncated")
    # Authorize with the original map above, then project its complete display.
    rows = [{"key": text(key, 317), "value": text(value, 63)} for key, value in sorted(selector.items())]
    return {"name": text(service["metadata"]["name"], 253), "uid": text(service["metadata"]["uid"]),
            "type": text(spec.get("type", "ClusterIP"), 32),
            "cluster_ip": text(spec["clusterIP"], 253) if spec.get("clusterIP") is not None else None,
            "ports": [{"name": text(port["name"], 253) if port.get("name") is not None else None,
                       "port": port["port"], "target_port": text(port["targetPort"], 253) if isinstance(port.get("targetPort"), str)
                       else port.get("targetPort", port["port"]), "protocol": port.get("protocol", "TCP")}
                      for port in spec.get("ports", [])],
            "selector": rows, "session_affinity": text(spec.get("sessionAffinity", "None"), 32),
            "matches_deployment": True}
