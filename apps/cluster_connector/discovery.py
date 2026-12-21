"""Kubernetes Discovery Candidate collection."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from aiops.k8s.inventory import (
    KubernetesConfigMap,
    KubernetesInventory,
    KubernetesService,
    KubernetesWorkload,
)

from .stream_client import ConnectorRegistration


def _workload_from_k8s_item(kind: str, item: Any) -> KubernetesWorkload:
    metadata = getattr(item, "metadata", None)
    spec = getattr(item, "spec", None)
    template = getattr(spec, "template", None)
    pod_spec = getattr(template, "spec", None)
    labels = dict(getattr(metadata, "labels", None) or {})
    pod_labels = dict(getattr(getattr(template, "metadata", None), "labels", None) or {})
    env: dict[str, str] = {}
    config_map_refs: list[str] = []
    for container in getattr(pod_spec, "containers", None) or []:
        for env_var in getattr(container, "env", None) or []:
            name = getattr(env_var, "name", None)
            value = getattr(env_var, "value", None)
            if name and value:
                env[name] = value
        for env_from in getattr(container, "env_from", None) or []:
            cm_ref = getattr(env_from, "config_map_ref", None)
            cm_name = getattr(cm_ref, "name", None)
            if cm_name:
                config_map_refs.append(cm_name)
    return KubernetesWorkload(
        kind=kind,
        name=getattr(metadata, "name", ""),
        namespace=getattr(metadata, "namespace", "default"),
        labels=labels,
        pod_labels=pod_labels,
        env=env,
        config_map_refs=tuple(config_map_refs),
    )


def _service_from_k8s_item(item: Any) -> KubernetesService:
    metadata = getattr(item, "metadata", None)
    spec = getattr(item, "spec", None)
    return KubernetesService(
        name=getattr(metadata, "name", ""),
        namespace=getattr(metadata, "namespace", "default"),
        labels=dict(getattr(metadata, "labels", None) or {}),
        selector=dict(getattr(spec, "selector", None) or {}),
        service_type=getattr(spec, "type", "ClusterIP") or "ClusterIP",
    )


def _config_map_from_k8s_item(item: Any) -> KubernetesConfigMap:
    metadata = getattr(item, "metadata", None)
    return KubernetesConfigMap(
        name=getattr(metadata, "name", ""),
        namespace=getattr(metadata, "namespace", "default"),
        data=dict(getattr(item, "data", None) or {}),
    )


def load_inventory(
    cluster_id: str,
    *,
    namespace: str | None = None,
    kube_client: Any | None = None,
    apps_client: Any | None = None,
) -> KubernetesInventory:
    """Load one Connector inventory from the Kubernetes client seam."""
    try:
        if kube_client is None or apps_client is None:
            from kubernetes import client, config  # type: ignore

            config.load_incluster_config()
            kube_client = client.CoreV1Api()
            apps_client = client.AppsV1Api()
    except Exception as exc:
        raise RuntimeError(f"backend_unavailable: {exc}") from exc

    if namespace:
        svc_items = kube_client.list_namespaced_service(namespace).items
        cm_items = kube_client.list_namespaced_config_map(namespace).items
        deployments = apps_client.list_namespaced_deployment(namespace).items
        statefulsets = apps_client.list_namespaced_stateful_set(namespace).items
    else:
        svc_items = kube_client.list_service_for_all_namespaces().items
        cm_items = kube_client.list_config_map_for_all_namespaces().items
        deployments = apps_client.list_deployment_for_all_namespaces().items
        statefulsets = apps_client.list_stateful_set_for_all_namespaces().items

    return KubernetesInventory(
        cluster_id=cluster_id,
        services=tuple(_service_from_k8s_item(item) for item in svc_items),
        config_maps=tuple(_config_map_from_k8s_item(item) for item in cm_items),
        workloads=tuple(
            [_workload_from_k8s_item("Deployment", item) for item in deployments]
            + [_workload_from_k8s_item("StatefulSet", item) for item in statefulsets]
        ),
    )


def discover_candidates(
    registration: ConnectorRegistration,
    *,
    inventory_factory: Callable[..., KubernetesInventory] | None = None,
) -> list[dict[str, str | None]] | None:
    inventory_loader = inventory_factory or load_inventory
    candidates: list[dict[str, str | None]] = []
    try:
        for namespace in registration.namespace_scope:
            inventory = inventory_loader(
                registration.cluster_id,
                namespace=None if namespace == "*" else namespace,
            )
            candidates.extend(_candidate(workload, inventory.services) for workload in inventory.workloads)
    except Exception:
        return None
    return candidates


def _candidate(
    workload: KubernetesWorkload,
    services: tuple[KubernetesService, ...],
) -> dict[str, str | None]:
    pod_labels = workload.pod_labels or workload.labels
    matches = [
        service
        for service in services
        if service.namespace == workload.namespace
        and service.selector
        and all(pod_labels.get(key) == value for key, value in service.selector.items())
    ]
    return {
        "namespace": workload.namespace,
        "workload_kind": workload.kind,
        "workload_name": workload.name,
        "service_name": matches[0].name if len(matches) == 1 else None,
        "service_hint": pod_labels.get("app.kubernetes.io/name") or pod_labels.get("app"),
        "team_hint": pod_labels.get("aiops.io/team"),
    }
