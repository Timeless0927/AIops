"""Connector Kubernetes discovery module."""

from __future__ import annotations

from types import SimpleNamespace

from apps.cluster_connector.discovery import discover_candidates, load_inventory
from apps.cluster_connector.stream_client import ConnectorRegistration
from aiops.k8s.inventory import KubernetesInventory, KubernetesService, KubernetesWorkload


def test_load_inventory_projects_the_kubernetes_client_seam() -> None:
    metadata = SimpleNamespace(name="checkout-api", namespace="payments", labels={"app": "checkout"})
    template = SimpleNamespace(
        metadata=SimpleNamespace(labels={"app": "checkout"}),
        spec=SimpleNamespace(containers=[]),
    )
    deployment = SimpleNamespace(metadata=metadata, spec=SimpleNamespace(template=template))
    service = SimpleNamespace(
        metadata=SimpleNamespace(name="checkout", namespace="payments", labels={}),
        spec=SimpleNamespace(selector={"app": "checkout"}, type="ClusterIP"),
    )
    config_map = SimpleNamespace(
        metadata=SimpleNamespace(name="checkout-config", namespace="payments"),
        data={"CHECKOUT_URL": "http://checkout:8080"},
    )

    class FakeCoreClient:
        def list_namespaced_service(self, namespace: str) -> SimpleNamespace:
            assert namespace == "payments"
            return SimpleNamespace(items=[service])

        def list_namespaced_config_map(self, namespace: str) -> SimpleNamespace:
            assert namespace == "payments"
            return SimpleNamespace(items=[config_map])

    class FakeAppsClient:
        def list_namespaced_deployment(self, namespace: str) -> SimpleNamespace:
            assert namespace == "payments"
            return SimpleNamespace(items=[deployment])

        def list_namespaced_stateful_set(self, namespace: str) -> SimpleNamespace:
            assert namespace == "payments"
            return SimpleNamespace(items=[])

    inventory = load_inventory(
        "cluster-prod",
        namespace="payments",
        kube_client=FakeCoreClient(),
        apps_client=FakeAppsClient(),
    )

    assert inventory.cluster_id == "cluster-prod"
    assert inventory.services[0].name == "checkout"
    assert inventory.workloads[0].name == "checkout-api"
    assert inventory.config_maps[0].data["CHECKOUT_URL"] == "http://checkout:8080"


def test_service_selector_matches_pod_template_labels() -> None:
    registration = ConnectorRegistration(
        connector_id="connector-prod",
        cluster_id="cluster-prod",
        namespace_scope=("payments",),
        capabilities=(),
    )
    inventory = KubernetesInventory(
        cluster_id="cluster-prod",
        services=(
            KubernetesService(name="checkout", namespace="payments", selector={"app": "checkout"}),
        ),
        workloads=(
            KubernetesWorkload(
                kind="Deployment",
                name="checkout-api",
                namespace="payments",
                labels={"app": "misleading-workload-metadata"},
                pod_labels={"app": "checkout", "app.kubernetes.io/name": "checkout", "aiops.io/team": "payments"},
            ),
        ),
    )

    candidates = discover_candidates(registration, inventory_factory=lambda cluster_id, namespace: inventory)

    assert candidates == [
        {
            "namespace": "payments",
            "workload_kind": "Deployment",
            "workload_name": "checkout-api",
            "service_name": "checkout",
            "service_hint": "checkout",
            "team_hint": "payments",
        }
    ]
