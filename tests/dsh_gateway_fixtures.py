"""Local Gateway state shared by dsh module and HTTP contract tests."""

from __future__ import annotations

import itertools
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from aiops.domain.identity import AuthSession, SQLiteIdentityStore
from apps.aiops_k8s_gateway.connector_commands import ConnectorCommands
from apps.aiops_k8s_gateway.connector_enrollments import ConnectorEnrollments
from apps.aiops_k8s_gateway.gateway_db import GatewayDatabase
from apps.aiops_k8s_gateway.gateway_sessions import GatewaySessions
from apps.aiops_k8s_gateway.identity_administration import IdentityAdministration
from apps.aiops_k8s_gateway.resource_catalog import DiscoveryObservation, ResourceCatalog
from apps.aiops_k8s_gateway.resource_authorization import ResourceAuthorization
from apps.aiops_k8s_gateway.resource_reads import ResourceReads


def deployment() -> dict[str, Any]:
    return {
        "apiVersion": "apps/v1", "kind": "Deployment",
        "metadata": {"namespace": "shop", "name": "checkout", "uid": "uid-checkout", "resourceVersion": "41", "generation": 3,
                     "annotations": {"secret": "annotation-secret"}},
        "spec": {"template": {"spec": {"containers": [{"env": [{"name": "PASSWORD", "value": "env-secret"}]}]}}},
        "status": {"observedGeneration": 3, "replicas": 2, "readyReplicas": 1, "updatedReplicas": 2,
                   "availableReplicas": 1, "unavailableReplicas": 1,
                   "conditions": [{"type": "Available", "status": "False", "reason": "MinimumReplicasUnavailable",
                                   "message": "Deployment has insufficient availability", "lastTransitionTime": "2026-10-26T00:00:00Z"}]},
    }


@dataclass
class GatewayState:
    database: GatewayDatabase
    identities: IdentityAdministration
    sessions: GatewaySessions
    catalog: ResourceCatalog
    enrollments: ConnectorEnrollments
    commands: ConnectorCommands
    authorization: ResourceAuthorization
    reads: ResourceReads
    now: list[float]
    users: dict[str, str]
    team_id: str
    target_id: str
    binding_id: str
    service_id: str
    membership_id: str
    role_id: str

    def session(self, username: str = "alice") -> AuthSession:
        store = SQLiteIdentityStore(self.database.db_path)
        try:
            actor = store.get_actor(username)
        finally:
            store.close()
        assert actor is not None
        return self.sessions.issue(actor)

    def finish_read(self, command_id: str, *, data: object = None, result: dict | None = None) -> dict[str, Any]:
        command = self.commands.poll("connector-test", "cluster-test", 0)
        assert command and command["id"] == command_id
        self.commands.start(command_id, "connector-test", "cluster-test", command["lease_id"])
        self.commands.submit_result(
            command_id, "connector-test", "cluster-test", command["lease_id"],
            result or {"status": "succeeded", "stdout": json.dumps(data if data is not None else deployment()),
                       "stderr": "", "exit_code": 0, "truncated": False, "error_code": None, "error_message": None},
            request_id="resource-fixture-result",
        )
        return self.commands.get(command_id)


def gateway_state(tmp_path: Path, *, capabilities=None) -> GatewayState:
    database = GatewayDatabase(tmp_path / "gateway.db")
    now = [1792972800.0]
    ids = itertools.count(1)
    identities = IdentityAdministration(database, clock=lambda: now[0], id_factory=lambda prefix: f"{prefix}-{next(ids)}")

    def create(collection: str, payload: dict) -> dict:
        return identities.mutate(collection=collection, target_id=None, payload=payload, actor_id="setup",
                                 reason="local test", action=f"{collection}_create", request_id="fixture-setup")[1]

    users = {name: str(create("users", {"username": name, "display_name": name, "password": f"{name}-test-password"})["id"])
             for name in ("alice", "bob", "admin")}
    team_id = str(create("teams", {"name": "Payments", "description": ""})["id"])
    membership = create("team-memberships", {"user_id": users["alice"], "team_id": team_id})
    role = create("role-bindings", {"user_id": users["alice"], "role": "sre", "scope_type": "team", "scope_id": team_id})
    create("role-bindings", {"user_id": users["admin"], "role": "platform_administrator", "scope_type": "platform"})

    def active_actor(username: str):
        store = SQLiteIdentityStore(database.db_path)
        try:
            return store.get_actor(username)
        finally:
            store.close()

    sessions = GatewaySessions(database, clock=lambda: now[0], token_factory=lambda: f"session-secret-{next(ids)}", active_actor_lookup=active_actor)
    enrollments = ConnectorEnrollments(database, clock=lambda: now[0], credential_factory=lambda: "connector-test-secret")
    commands = ConnectorCommands(database, clock=lambda: now[0], available_connector_in=enrollments.require_available_connector_in,
                                 lease_identity_matches_in=enrollments.lease_identity_matches_in)
    enrollments.create(connector_id="connector-test", cluster_id="cluster-test", actor_id="setup", reason="test", request_id="fixture-enroll")
    enrollments.register("connector-test-secret", "connector-test", "cluster-test", commands=commands, capabilities=capabilities, request_id="fixture-register")
    enrollments.heartbeat("connector-test-secret", "connector-test", "cluster-test", status="online", failure_summary="", request_id="fixture-heartbeat")
    verification = commands.poll("connector-test", "cluster-test", 0)
    assert verification
    commands.start(verification["id"], "connector-test", "cluster-test", verification["lease_id"])
    commands.submit_result(verification["id"], "connector-test", "cluster-test", verification["lease_id"],
                           {"status": "succeeded", "stdout": '{"apiVersion":"v1","kind":"PodList","items":[]}', "stderr": "",
                            "exit_code": 0, "truncated": False, "error_code": None, "error_message": None},
                           request_id="fixture-verify", result_handler=enrollments.record_verification_result_in)
    catalog = ResourceCatalog(database, clock=lambda: now[0])
    candidate = catalog.refresh_discovery("cluster-test", [DiscoveryObservation(namespace="shop", workload_kind="Deployment", workload_name="checkout")])[0]
    service = catalog.create_service(team_id=team_id, name="Checkout", description="", actor_id="setup", reason="test", request_id="fixture-service")
    binding = catalog.confirm_binding(candidate_id=candidate["id"], service_id=service["id"], actor_id="setup", reason="test", request_id="fixture-binding")
    authorization = ResourceAuthorization(database, catalog, enrollments, clock=lambda: now[0])
    state = GatewayState(database, identities, sessions, catalog, enrollments, commands, authorization, None, now, users, team_id,
                         str(binding["deployment_target_id"]), str(binding["id"]), str(service["id"]), str(membership["id"]), str(role["id"]))
    state.reads = ResourceReads(database, authorization, commands, clock=lambda: now[0], wait_for_result=state.finish_read)
    return state
