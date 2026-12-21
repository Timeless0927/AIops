"""共享的离线 Investigation 合成数据 setup；不启动应用或访问外部服务。"""

from __future__ import annotations

import itertools
from dataclasses import dataclass
from pathlib import Path

from apps.aiops_k8s_gateway.connector_commands import ConnectorCommands
from apps.aiops_k8s_gateway.connector_enrollments import ConnectorEnrollments
from apps.aiops_k8s_gateway.connector_identity import ConnectorIdentity
from apps.aiops_k8s_gateway.gateway_db import GatewayDatabase
from apps.aiops_k8s_gateway.identity_administration import IdentityAdministration
from apps.aiops_k8s_gateway.incident import AlertSignal, IncidentService
from apps.aiops_k8s_gateway.resource_catalog import (
    DiscoveryObservation,
    ResourceCatalog,
)


@dataclass
class Clock:
    now: float = 1000.0

    def __call__(self) -> float:
        return self.now


def incident_service(db_path: Path, clock: Clock) -> IncidentService:
    database = GatewayDatabase(db_path)
    enrollments = ConnectorEnrollments(database, credential_factory=lambda: "connector-secret")
    _, credential = enrollments.create(
        connector_id="connector-prod",
        cluster_id="cluster-prod",
        actor_id="admin",
        reason="接入生产集群",
        request_id="req-enroll",
    )
    enrollments.register(
        credential, "connector-prod", "cluster-prod",
        commands=ConnectorCommands(database), request_id="req-register",
    )
    _, team = IdentityAdministration(database).mutate(
        collection="teams",
        target_id=None,
        payload={"name": "Payments", "description": "支付责任团队"},
        actor_id="admin",
        reason="建立责任团队",
        action="teams_create",
        request_id="req-team",
    )
    catalog = ResourceCatalog(db_path)
    [candidate] = catalog.refresh_discovery(
        "cluster-prod",
        [DiscoveryObservation(namespace="payments", workload_kind="Deployment", workload_name="checkout-api")],
    )
    service = catalog.create_service(
        team_id=str(team["id"]),
        name="Checkout",
        description="结账服务",
        actor_id="admin",
        reason="登记服务",
        request_id="req-service",
    )
    catalog.confirm_binding(
        candidate_id=str(candidate["id"]),
        service_id=str(service["id"]),
        actor_id="admin",
        reason="确认生产工作负载归属",
        request_id="req-binding",
    )
    ids = itertools.count(1)
    database = GatewayDatabase(db_path)
    return IncidentService(
        database,
        catalog,
        ConnectorIdentity(database),
        clock=clock,
        id_factory=lambda prefix: f"{prefix}-{next(ids)}",
        diagnosis_request_ttl_seconds=30,
    )


def signal(fingerprint: str = "fp-1") -> AlertSignal:
    return AlertSignal(
        fingerprint=fingerprint,
        alertname="HighErrorRate",
        status="firing",
        severity="critical",
        cluster_id="cluster-prod",
        namespace="payments",
        summary="checkout error rate is above 10%",
        workload_kind="Deployment",
        workload_name="checkout-api",
    )
