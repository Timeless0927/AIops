"""Pure Deployment ownership and bounded read rules shared across processes."""

from __future__ import annotations

import re
from typing import Any

MAX_PODS = 200
MAX_EVENT_TARGETS = 8
_INCLUDES = {"events", "pods", "replicasets", "service"}
_DNS_LABEL = re.compile(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?")
_LABEL_NAME = re.compile(r"[A-Za-z0-9](?:[-_.A-Za-z0-9]{0,61}[A-Za-z0-9])?")
_UID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,255}")


class WorkloadScopeError(ValueError):
    def __init__(self, gap: str) -> None:
        super().__init__("Workload scope cannot be verified")
        self.gap = gap


def validate_deployment_scope_parameters(value: object) -> dict[str, Any]:
    """Reject noncanonical wire parameters; never accept caller selectors/UIDs."""
    if not isinstance(value, dict) or set(value) - {
        "resource_kind", "name", "include", "service_name", "event_pod_name", "warning_only", "output",
    }:
        raise ValueError("command_rejected: unsupported deployment_scope parameters")
    include = value.get("include")
    if (value.get("resource_kind") != "deployment_scope" or value.get("output") != "json"
            or not _dns_name(value.get("name")) or not isinstance(include, list) or not include
            or any(not isinstance(item, str) or item not in _INCLUDES for item in include)
            or include != sorted(set(include))):
        raise ValueError("command_rejected: invalid deployment_scope parameters")
    selected = set(include)
    if ("pods" in selected and "replicasets" not in selected
            or "events" in selected and not {"pods", "replicasets"} <= selected):
        raise ValueError("command_rejected: missing deployment_scope dependency")
    if ("service" in selected) != ("service_name" in value) or (
        "service" in selected and not _dns_name(value["service_name"])
    ):
        raise ValueError("command_rejected: invalid service_name")
    if "events" not in selected and {"event_pod_name", "warning_only"} & set(value):
        raise ValueError("command_rejected: event parameters require events")
    if "event_pod_name" in value and not _dns_name(value["event_pod_name"]):
        raise ValueError("command_rejected: invalid event_pod_name")
    if "warning_only" in value and type(value["warning_only"]) is not bool:
        raise ValueError("command_rejected: invalid warning_only")
    normalized = {**value, "include": list(include)}
    if "events" in selected:
        normalized.setdefault("warning_only", True)
    return normalized


def deployment_selector(deployment: object, *, namespace: str, name: str) -> str:
    metadata = _metadata(deployment, "Deployment", namespace, "apps/v1")
    if metadata["name"] != name:
        raise WorkloadScopeError("invalid_response")
    spec = deployment.get("spec", {})
    selector = spec.get("selector") if isinstance(spec, dict) else None
    if (not isinstance(selector, dict) or "matchExpressions" in selector
            or set(selector) != {"matchLabels"} or not _labels(selector.get("matchLabels"))):
        raise WorkloadScopeError("selector_unsupported")
    return ",".join(f"{key}={value}" for key, value in sorted(selector["matchLabels"].items()))


def owned_replicasets(deployment: dict, items: list, *, namespace: str) -> list[dict]:
    uid = _metadata(deployment, "Deployment", namespace, "apps/v1")["uid"]
    return _owned(items, "ReplicaSet", "apps/v1", namespace, {uid})


def owned_pods(replicasets: list[dict], items: list, *, namespace: str) -> list[dict]:
    uids = {_metadata(item, "ReplicaSet", namespace, "apps/v1")["uid"] for item in replicasets}
    pods = _owned(items, "Pod", "v1", namespace, uids)
    if len(pods) > MAX_PODS:
        raise WorkloadScopeError("too_many_objects")
    return pods


def scoped_service(deployment: dict, service: object, *, namespace: str, name: str | None) -> dict:
    if not name or service is None:
        raise WorkloadScopeError("service_unresolved")
    metadata = _metadata(service, "Service", namespace, "v1")
    if metadata["name"] != name:
        raise WorkloadScopeError("invalid_response")
    spec = service.get("spec", {})
    selector = spec.get("selector") if isinstance(spec, dict) else None
    deployment_spec = deployment.get("spec", {})
    template = deployment_spec.get("template", {}) if isinstance(deployment_spec, dict) else {}
    template_metadata = template.get("metadata", {}) if isinstance(template, dict) else {}
    labels = template_metadata.get("labels", {}) if isinstance(template_metadata, dict) else {}
    if (not _labels(selector) or not isinstance(labels, dict)
            or any(labels.get(key) != value for key, value in selector.items())):
        raise WorkloadScopeError("service_selector_mismatch")
    return service


def pod_ready(pod: dict) -> bool:
    status = pod.get("status", {})
    conditions = status.get("conditions", []) if isinstance(status, dict) else []
    return isinstance(conditions, list) and any(
        isinstance(item, dict) and item.get("type") == "Ready" and item.get("status") == "True"
        for item in conditions
    )


def select_event_targets(
    deployment: dict, replicasets: list[dict], pods: list[dict], service: dict | None, *,
    pod_name: str | None = None,
) -> list[dict]:
    """Use only verified objects: anchor, two latest RS, Service, four Pods."""
    ordered_rs = sorted(replicasets, key=_revision_order, reverse=True)[:2]
    selected_pods = pods
    if pod_name is not None:
        selected_pods = [pod for pod in pods if pod["metadata"]["name"] == pod_name]
        if not selected_pods:
            raise WorkloadScopeError("pod_not_in_scope")
    selected_pods = sorted(selected_pods, key=lambda pod: pod["metadata"]["name"])
    selected_pods.sort(key=_started_at, reverse=True)
    selected_pods.sort(key=pod_ready)
    targets = [deployment, *ordered_rs]
    if service is not None:
        targets.append(service)
    targets.extend(selected_pods[:4])
    return targets[:MAX_EVENT_TARGETS]


def validate_events(
    events: list,
    targets: list[dict],
    *,
    namespace: str,
    warning_only: bool = False,
) -> list[dict]:
    by_uid = {target["metadata"]["uid"]: target for target in targets}
    if len(targets) > MAX_EVENT_TARGETS:
        raise WorkloadScopeError("invalid_response")
    if not isinstance(events, list):
        raise WorkloadScopeError("invalid_response")
    for event in events:
        _metadata(event, "Event", namespace, "v1")
        if warning_only and event.get("type") != "Warning":
            raise WorkloadScopeError("invalid_response")
        involved = event.get("involvedObject")
        target = by_uid.get(involved["uid"]) if isinstance(involved, dict) and isinstance(involved.get("uid"), str) else None
        if (target is None or involved.get("namespace", namespace) != namespace
                or involved.get("kind") != target["kind"]
                or involved.get("name") != target["metadata"]["name"]):
            raise WorkloadScopeError("invalid_response")
    return events


def _dns_name(value: object) -> bool:
    return (isinstance(value, str) and 1 <= len(value) <= 253
            and all(_DNS_LABEL.fullmatch(part) for part in value.split(".")))


def _labels(value: object) -> bool:
    if not isinstance(value, dict) or not value:
        return False
    for key, item in value.items():
        if not isinstance(key, str) or not isinstance(item, str):
            return False
        parts = key.split("/")
        if len(parts) > 2 or not _LABEL_NAME.fullmatch(parts[-1]):
            return False
        if len(parts) == 2 and not _dns_name(parts[0]):
            return False
        if item != "" and not _LABEL_NAME.fullmatch(item):
            return False
    return True


def _metadata(value: object, kind: str, namespace: str, api_version: str) -> dict:
    if not isinstance(value, dict) or value.get("kind") != kind or value.get("apiVersion") != api_version:
        raise WorkloadScopeError("invalid_response")
    metadata = value.get("metadata")
    if (not isinstance(metadata, dict) or metadata.get("namespace") != namespace
            or not _dns_name(metadata.get("name")) or not isinstance(metadata.get("uid"), str)
            or not _UID.fullmatch(metadata["uid"])):
        raise WorkloadScopeError("invalid_response")
    return metadata


def _owned(items: list, kind: str, version: str, namespace: str, owner_uids: set[str]) -> list[dict]:
    if not isinstance(items, list):
        raise WorkloadScopeError("invalid_response")
    selected, seen = [], set()
    for item in items:
        metadata = _metadata(item, kind, namespace, version)
        if metadata["uid"] in seen:
            raise WorkloadScopeError("invalid_response")
        seen.add(metadata["uid"])
        owners = metadata.get("ownerReferences", [])
        if not isinstance(owners, list) or any(not isinstance(owner, dict) for owner in owners):
            raise WorkloadScopeError("invalid_response")
        controllers = [owner for owner in owners if owner.get("controller") is True]
        if len(controllers) > 1:
            raise WorkloadScopeError("invalid_response")
        if controllers and isinstance(controllers[0].get("uid"), str) and controllers[0]["uid"] in owner_uids:
            selected.append(item)
    return selected


def _revision_order(replicaset: dict) -> tuple[int, str, str]:
    metadata = replicaset["metadata"]
    annotations = metadata.get("annotations", {})
    revision = annotations.get("deployment.kubernetes.io/revision", "0") if isinstance(annotations, dict) else "0"
    number = int(revision) if isinstance(revision, str) and revision.isascii() and revision.isdigit() and len(revision) < 20 else 0
    created = metadata.get("creationTimestamp")
    return number, created if isinstance(created, str) else "", metadata["name"]


def _started_at(pod: dict) -> str:
    status = pod.get("status", {})
    started = status.get("startTime") if isinstance(status, dict) else None
    return started if isinstance(started, str) else ""
