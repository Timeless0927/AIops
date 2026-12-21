"""Read a bounded Deployment bundle through the Connector kubectl boundary."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from copy import deepcopy
from typing import Any

from aiops.k8s import CommandEnvelope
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
from toolsets.k8s_redact import redact_k8s_output

from .kubectl_executor import RawReadResult, execute_read_json

_MAX_BYTES = 1024 * 1024
_TIMEOUT_SECONDS = 10


class _ReadFailed(ValueError):
    def __init__(self, code: str) -> None:
        self.code = code


def execute_deployment_scope_command(
    command: dict[str, Any], *, connector_id: str, connector_cluster_id: str,
    allowed_namespaces: set[str],
    execute: Callable[..., RawReadResult] = execute_read_json,
    monotonic: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """All subreads share one deadline; failure never returns a partial bundle."""
    try:
        parameters = validate_deployment_scope_parameters(command.get("parameters"))
        namespace = command.get("namespace")
        if (command.get("action") != "get_resource" or command.get("cluster_id") != connector_cluster_id
                or not isinstance(namespace, str) or not namespace
                or (namespace not in allowed_namespaces and "*" not in allowed_namespaces)):
            raise ValueError("command_rejected")
        deadline = monotonic() + _TIMEOUT_SECONDS

        def get(resource: str, name: str | None = None, *, selector=None, uid=None) -> Any:
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise _ReadFailed("subread_failed")
            argv = ["kubectl", "get", resource]
            if name is not None:
                argv.append(name)
            if selector is not None:
                argv.extend(("--selector", selector))
            if uid is not None:
                field = f"involvedObject.uid={uid}"
                if parameters["warning_only"]:
                    field += ",type=Warning"
                argv.extend(("--field-selector", field))
            argv.extend(("--namespace", namespace, "--output", "json"))
            envelope = CommandEnvelope(
                envelope_version="v1", task_id=command.get("id"), command_id=command.get("id"),
                cluster_id=connector_cluster_id, namespace=namespace, action_type="read", argv=tuple(argv),
                timeout_seconds=remaining, output_limit_bytes=_MAX_BYTES, risk_level="low",
                grant_id=f"read:{command.get('id')}",
            )
            result = execute(envelope, connector_id=connector_id, connector_cluster_id=connector_cluster_id,
                             allowed_namespaces=allowed_namespaces)
            if monotonic() >= deadline:
                raise _ReadFailed("subread_failed")
            if result.truncated is not False:
                raise _ReadFailed("output_truncated")
            if (resource == "deployments" and result.status == "failed"
                    and result.error_code == "execution_failed" and "(NotFound)" in result.stderr):
                return None
            if result.status != "succeeded" or type(result.exit_code) is not int or result.exit_code != 0:
                raise _ReadFailed("subread_failed")
            if not isinstance(result.stdout, str) or len(result.stdout.encode()) > _MAX_BYTES:
                raise _ReadFailed("output_truncated")
            try:
                value = json.loads(result.stdout)
            except (ValueError, TypeError, RecursionError) as exc:
                raise _ReadFailed("subread_failed") from exc
            if name is not None:
                if not isinstance(value, dict):
                    raise _ReadFailed("subread_failed")
                return value
            kind = {"replicasets": "ReplicaSetList", "pods": "PodList", "events": "EventList"}[resource]
            version = "apps/v1" if resource == "replicasets" else "v1"
            if (not isinstance(value, dict) or not isinstance(value.get("items"), list)
                    or not ((value.get("kind") == kind and value.get("apiVersion") == version)
                            or (value.get("kind") == "List" and value.get("apiVersion") == "v1"))):
                raise _ReadFailed("subread_failed")
            return value["items"]

        deployment = get("deployments", parameters["name"])
        bundle: dict[str, Any] = {
            "kind": "AIOpsDeploymentScopeBundle", "version": 1, "deployment": deployment,
            "replicasets": [], "pods": [], "service": None, "events": [], "event_targets": 0,
        }
        if deployment is not None:
            selector = deployment_selector(deployment, namespace=namespace, name=parameters["name"])
            include = parameters["include"]
            if "replicasets" in include:
                bundle["replicasets"] = owned_replicasets(deployment, get("replicasets", selector=selector), namespace=namespace)
            if "pods" in include:
                bundle["pods"] = owned_pods(bundle["replicasets"], get("pods", selector=selector), namespace=namespace)
            if "service" in include:
                name = parameters["service_name"]
                bundle["service"] = scoped_service(deployment, get("services", name), namespace=namespace, name=name)
            if "events" in include:
                targets = select_event_targets(deployment, bundle["replicasets"], bundle["pods"], bundle["service"],
                                               pod_name=parameters.get("event_pod_name"))
                for target in targets:
                    events = get("events", uid=target["metadata"]["uid"])
                    # Each subread must match its own UID, not merely the union.
                    bundle["events"].extend(validate_events(
                        events, [target], namespace=namespace, warning_only=parameters["warning_only"]
                    ))
                bundle["event_targets"] = len(targets)
        projected = _project_bundle(bundle)
        stdout = json.dumps(_redact_projected_bundle(projected), ensure_ascii=False,
                            separators=(",", ":"), sort_keys=True)
        if len(stdout.encode()) > _MAX_BYTES:
            raise _ReadFailed("output_truncated")
        if monotonic() >= deadline:
            raise _ReadFailed("subread_failed")
        return _response("succeeded", stdout=stdout)
    except WorkloadScopeError as exc:
        return _response("failed", code=exc.gap)
    except _ReadFailed as exc:
        return _response("failed", code=exc.code)
    except (TypeError, ValueError, RecursionError):
        return _response("rejected", code="command_rejected")
    except (OSError, TimeoutError):
        return _response("failed", code="subread_failed")


def _response(status: str, *, stdout: str = "", code: str | None = None) -> dict[str, Any]:
    return {
        "status": status, "stdout": stdout, "stderr": "", "exit_code": 0 if status == "succeeded" else None,
        "truncated": code == "output_truncated", "error_code": code,
        "error_message": "Deployment scope read failed" if code else None,
    }


def _project_bundle(bundle: dict[str, Any]) -> dict[str, Any]:
    """Keep only fields needed for scope revalidation and Gateway facts."""
    return {
        "kind": bundle["kind"],
        "version": bundle["version"],
        "deployment": _project_object(bundle["deployment"]) if bundle["deployment"] is not None else None,
        "replicasets": [_project_object(item) for item in bundle["replicasets"]],
        "pods": [_project_object(item) for item in bundle["pods"]],
        "service": _project_object(bundle["service"]) if bundle["service"] is not None else None,
        "events": [_project_object(item) for item in bundle["events"]],
        "event_targets": bundle["event_targets"],
    }


def _project_object(value: dict[str, Any]) -> dict[str, Any]:
    kind = value.get("kind")
    output = {"apiVersion": value.get("apiVersion"), "kind": kind,
              "metadata": _project_metadata(value)}
    spec = value.get("spec") if isinstance(value.get("spec"), dict) else {}
    status = value.get("status") if isinstance(value.get("status"), dict) else {}
    if kind == "Deployment":
        template = spec.get("template") if isinstance(spec.get("template"), dict) else {}
        template_metadata = template.get("metadata") if isinstance(template.get("metadata"), dict) else {}
        output["spec"] = {
            "selector": deepcopy(spec.get("selector")),
            "template": {"metadata": {"labels": deepcopy(template_metadata.get("labels", {}))}},
        }
    elif kind == "ReplicaSet":
        output["spec"] = {key: deepcopy(spec[key]) for key in ("replicas",) if key in spec}
        output["status"] = {key: deepcopy(status[key]) for key in ("replicas", "readyReplicas") if key in status}
    elif kind == "Pod":
        output["spec"] = {
            key: deepcopy(spec[key]) for key in ("nodeName",) if key in spec
        }
        output["spec"]["containers"] = [
            {key: deepcopy(container[key]) for key in ("name", "image") if key in container}
            for container in spec.get("containers", []) if isinstance(container, dict)
        ]
        output["status"] = _project_pod_status(status)
    elif kind == "Service":
        output["spec"] = {
            key: deepcopy(spec[key]) for key in ("type", "clusterIP", "selector", "sessionAffinity") if key in spec
        }
        if "ports" in spec and isinstance(spec["ports"], list):
            output["spec"]["ports"] = [
                {key: deepcopy(port[key]) for key in ("name", "port", "targetPort", "protocol") if key in port}
                for port in spec["ports"] if isinstance(port, dict)
            ]
    elif kind == "Event":
        output.update({
            key: deepcopy(value[key]) for key in (
                "involvedObject", "type", "reason", "message", "count", "firstTimestamp",
                "lastTimestamp", "eventTime", "source", "reportingComponent", "reportingInstance",
            ) if key in value
        })
        if isinstance(output.get("involvedObject"), dict):
            output["involvedObject"] = {
                key: deepcopy(output["involvedObject"][key])
                for key in ("apiVersion", "kind", "name", "namespace", "uid")
                if key in output["involvedObject"]
            }
        if isinstance(output.get("source"), dict):
            output["source"] = {key: output["source"][key] for key in ("component", "host")
                                if key in output["source"]}
    return output


def _project_metadata(value: dict[str, Any]) -> dict[str, Any]:
    metadata = value.get("metadata") if isinstance(value.get("metadata"), dict) else {}
    output = {key: deepcopy(metadata[key]) for key in (
        "name", "namespace", "uid", "creationTimestamp", "labels"
    ) if key in metadata}
    owners = metadata.get("ownerReferences")
    if isinstance(owners, list):
        output["ownerReferences"] = [
            {key: deepcopy(owner[key]) for key in (
                "apiVersion", "kind", "name", "uid", "controller", "blockOwnerDeletion"
            ) if key in owner}
            for owner in owners if isinstance(owner, dict)
        ]
    if value.get("kind") == "ReplicaSet":
        annotations = metadata.get("annotations")
        if isinstance(annotations, dict) and "deployment.kubernetes.io/revision" in annotations:
            output["annotations"] = {
                "deployment.kubernetes.io/revision": deepcopy(annotations["deployment.kubernetes.io/revision"])
            }
    return output


def _project_pod_status(status: dict[str, Any]) -> dict[str, Any]:
    output = {key: deepcopy(status[key]) for key in ("phase", "startTime") if key in status}
    if isinstance(status.get("conditions"), list):
        output["conditions"] = [
            {key: deepcopy(item[key]) for key in ("type", "status", "reason", "message", "lastTransitionTime")
             if key in item} for item in status["conditions"] if isinstance(item, dict)
        ]
    container_statuses = status.get("containerStatuses")
    if isinstance(container_statuses, list):
        output["containerStatuses"] = [_project_container_status(item) for item in container_statuses
                                        if isinstance(item, dict)]
    return output


def _project_container_status(value: dict[str, Any]) -> dict[str, Any]:
    output = {key: deepcopy(value[key]) for key in (
        "name", "image", "ready", "restartCount", "state", "lastState"
    ) if key in value}
    for state_key in ("state", "lastState"):
        state = output.get(state_key)
        if isinstance(state, dict):
            output[state_key] = {
                phase: {
                    key: deepcopy(details[key]) for key in (
                        "kind", "reason", "message", "exitCode", "startedAt", "finishedAt"
                    ) if key in details
                }
                for phase, details in state.items() if phase in {"waiting", "running", "terminated"}
                and isinstance(details, dict)
            }
    return output


def _redact_projected_bundle(projected: dict[str, Any]) -> dict[str, Any]:
    # Label names are structural data, not credential field names. Encode only
    # these three scope maps as pairs so the redactor processes all their text
    # without treating a legal label key containing "secret" as a secret field.
    paths = (
        ("deployment", "spec", "selector", "matchLabels"),
        ("deployment", "spec", "template", "metadata", "labels"),
        ("service", "spec", "selector"),
    )
    for path in paths:
        parent = _scope_map_parent(projected, path)
        if parent is not None and isinstance(parent.get(path[-1]), dict):
            parent[path[-1]] = list(parent[path[-1]].items())
    serialized = json.dumps(projected, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    redacted = redact_k8s_output(serialized, "kubectl get deployment-scope")
    if hasattr(redacted, "__await__"):
        import asyncio

        redacted = asyncio.run(redacted)
    try:
        output = json.loads(str(redacted))
    except (TypeError, ValueError, RecursionError):
        raise _ReadFailed("subread_failed")
    for path in paths:
        parent = _scope_map_parent(output, path)
        if parent is not None and isinstance(parent.get(path[-1]), list):
            try:
                parent[path[-1]] = dict(parent[path[-1]])
            except (TypeError, ValueError):
                raise _ReadFailed("subread_failed")
    return output


def _scope_map_parent(bundle: dict, path: tuple[str, ...]) -> dict | None:
    parent = bundle
    for key in path[:-1]:
        parent = parent.get(key) if isinstance(parent, dict) else None
    return parent if isinstance(parent, dict) else None
