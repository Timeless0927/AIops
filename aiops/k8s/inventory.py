"""Kubernetes inventory value objects shared by Connector discovery."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class KubernetesWorkload:
    kind: str
    name: str
    namespace: str
    labels: dict[str, str] = field(default_factory=dict)
    pod_labels: dict[str, str] = field(default_factory=dict)
    env: dict[str, str] = field(default_factory=dict)
    config_map_refs: tuple[str, ...] = ()


@dataclass(frozen=True)
class KubernetesService:
    name: str
    namespace: str
    labels: dict[str, str] = field(default_factory=dict)
    selector: dict[str, str] = field(default_factory=dict)
    service_type: str = "ClusterIP"


@dataclass(frozen=True)
class KubernetesConfigMap:
    name: str
    namespace: str
    data: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class KubernetesInventory:
    cluster_id: str
    services: tuple[KubernetesService, ...] = ()
    workloads: tuple[KubernetesWorkload, ...] = ()
    config_maps: tuple[KubernetesConfigMap, ...] = ()
