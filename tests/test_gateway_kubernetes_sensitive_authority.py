"""K06 classification of changes that require Cluster Change Authority."""

from __future__ import annotations

from contextlib import closing
from itertools import count
from pathlib import Path

import pytest

from apps.aiops_k8s_gateway.connector_commands import ConnectorCommands
from apps.aiops_k8s_gateway.connector_enrollments import ConnectorEnrollments
from apps.aiops_k8s_gateway.gateway_db import GatewayDatabase
from apps.aiops_k8s_gateway.identity_administration import IdentityAdministration
from apps.aiops_k8s_gateway.resource_catalog import DiscoveryObservation, ResourceCatalog

from apps.aiops_k8s_gateway.kubernetes_change_authorities import (
    KubernetesChangeAuthorities,
    KubernetesChangeAuthorityError,
    requires_cluster_change_authority,
)


@pytest.mark.parametrize(
    ("target", "rollback"),
    [
        ({"api_version": "rbac.authorization.k8s.io/v1", "kind": "RoleBinding", "namespace": "payments", "name": "ops"}, None),
        ({"api_version": "v1", "kind": "ServiceAccount", "namespace": "payments", "name": "runner"}, None),
        ({"api_version": "apps/v1", "kind": "Deployment", "namespace": "kube-system", "name": "dns"}, None),
        ({"api_version": "apps/v1", "kind": "Deployment", "namespace": "payments", "name": "api"}, {"status": "unavailable", "concrete_loss": "runtime identity is lost"}),
    ],
)
def test_sensitive_and_irreversible_changes_require_cluster_authority(
    target: dict[str, object], rollback: dict[str, object] | None,
) -> None:
    change: dict[str, object] = {"target": target}
    if rollback is not None:
        change["rollback"] = rollback
    assert requires_cluster_change_authority([change]) is True


@pytest.mark.parametrize("payload", [
    [{
        "op": "replace", "path": "/spec/template/spec/serviceAccountName",
        "value": "privileged-runner",
    }],
    {
        "apiVersion": "v1", "kind": "Pod",
        "spec": {"volumes": [{"name": "host", "hostPath": {"path": "/etc/kubernetes"}}]},
    },
    [{
        "op": "add",
        "path": "/spec/template/spec/containers/0/securityContext/capabilities/add/-",
        "value": "SYS_ADMIN",
    }],
])
def test_privileged_workload_effect_requires_cluster_authority(payload: object) -> None:
    assert requires_cluster_change_authority([{
        "target": {
            "api_version": "apps/v1", "kind": "Deployment",
            "namespace": "payments", "name": "api",
        },
        "operation": "patch", "payload": payload,
    }]) is True


def test_controlled_restart_with_unavailable_pod_identity_uses_namespace_authority() -> None:
    assert requires_cluster_change_authority([{
        "target": {
            "api_version": "apps/v1", "kind": "Deployment",
            "namespace": "aiops-verification", "name": "verification-api",
        },
        "operation": "patch",
        "payload": [{
            "op": "add",
            "path": "/spec/template/metadata/annotations/aiops.dev~1verification-run-id",
            "value": "c917e13e-b4f0-4c49-81e8-388cf758571b",
        }],
        "rollback": {
            "status": "unavailable",
            "concrete_loss": "A rollout cannot restore the previous Pod identities.",
        },
    }]) is False


@pytest.fixture
def namespace_authority(tmp_path: Path):
    """Real owner APIs and owned SQLite; no application startup or external I/O."""
    sequence = count()
    def next_id(prefix):
        return f"{prefix}-{next(sequence)}"

    database = GatewayDatabase(tmp_path / "authority.db")
    identity = IdentityAdministration(database, clock=lambda: 1_000.0, id_factory=next_id)
    _, user = identity.mutate(
        collection="users", target_id=None,
        payload={"username": "approver", "display_name": "Approver", "password": "test-password"},
        actor_id="admin", reason="test", action="users_create", request_id="user",
    )
    enrollments = ConnectorEnrollments(
        database, clock=lambda: 1_000.0, id_factory=next_id,
        credential_factory=lambda: "test-credential",
    )
    _, credential = enrollments.create(
        connector_id="connector", cluster_id="cluster", actor_id="admin",
        reason="test", request_id="enroll",
    )
    enrollments.register(
        credential, "connector", "cluster", namespace_scope=["payments"],
        capabilities=[], commands=ConnectorCommands(database, clock=lambda: 1_000.0, id_factory=next_id),
        request_id="register",
    )
    catalog = ResourceCatalog(database, clock=lambda: 1_000.0, id_factory=next_id)
    authorities = KubernetesChangeAuthorities(
        database, user_active_in=identity.user_active_in,
        enrollments=enrollments, catalog=catalog, clock=lambda: 1_000.0, id_factory=next_id,
    )
    return database, identity, str(user["id"]), enrollments, catalog, authorities


def _grant(authorities, user_id, scope_type, scope):
    return authorities.create(
        user_id=user_id, environment="prod", scope_type=scope_type, scope=scope,
        actor_id="admin", reason="test", request_id="grant",
    )


def test_namespace_authority_does_not_follow_platform_admin_role(namespace_authority) -> None:
    database, identity, user_id, _, _, authorities = namespace_authority
    identity.ensure_platform_administrator(user_id)
    with closing(database.connect()) as conn:
        assert authorities.matching_namespace_ids_in(
            conn, actor_id=user_id, environment="prod", cluster_id="cluster", namespace="payments",
        ) is None


@pytest.mark.parametrize("scope_type", ["namespace", "cluster"])
def test_namespace_authority_covers_future_objects_and_rechecks_revocation(
    namespace_authority, scope_type,
) -> None:
    database, _, user_id, enrollments, _, authorities = namespace_authority
    scope = {"cluster_id": "cluster"}
    if scope_type == "namespace":
        scope["namespace"] = "payments"
    grant = _grant(authorities, user_id, scope_type, scope)
    with closing(database.connect()) as conn:
        environment = enrollments.cluster_environment_in(conn, "cluster")
        assert authorities.matching_namespace_ids_in(
            conn, actor_id=user_id, environment=environment,
            cluster_id="cluster", namespace="payments",
        ) == [grant["id"]]
        assert authorities.matching_ids_in(
            conn, actor_id=user_id, environment=environment, cluster_id="cluster",
            targets=[{"api_version": "apps/v1", "kind": "Deployment",
                      "namespace": "payments", "name": "not-yet-discovered"}],
        ) == [grant["id"]]
    authorities.update(
        str(grant["id"]), active=False, actor_id="admin", reason="revoked", request_id="revoke",
    )
    with closing(database.connect()) as conn:
        assert authorities.matching_namespace_ids_in(
            conn, actor_id=user_id, environment="prod", cluster_id="cluster", namespace="payments",
        ) is None


@pytest.mark.parametrize("scope_type", ["object", "service"])
def test_namespace_authority_cannot_be_proved_by_current_object_or_service(
    namespace_authority, scope_type,
) -> None:
    database, identity, user_id, _, catalog, authorities = namespace_authority
    target = {"api_version": "apps/v1", "kind": "Deployment",
              "namespace": "payments", "name": "checkout"}
    if scope_type == "object":
        scope = {"cluster_id": "cluster", **target}
    else:
        _, team = identity.mutate(
            collection="teams", target_id=None, payload={"name": "Payments"},
            actor_id="admin", reason="test", action="teams_create", request_id="team",
        )
        [candidate] = catalog.refresh_discovery("cluster", [DiscoveryObservation(
            namespace="payments", workload_kind="Deployment", workload_name="checkout",
        )])
        service = catalog.create_service(
            team_id=str(team["id"]), name="Checkout", description="", actor_id="admin",
            reason="test", request_id="service",
        )
        catalog.confirm_binding(
            candidate_id=str(candidate["id"]), service_id=str(service["id"]),
            actor_id="admin", reason="test", request_id="binding",
        )
        scope = {"service_id": service["id"]}
    grant = _grant(authorities, user_id, scope_type, scope)
    with closing(database.connect()) as conn:
        # The very same grant covers the concrete existing object, never its namespace.
        assert authorities.matching_ids_in(
            conn, actor_id=user_id, environment="prod", cluster_id="cluster", targets=[target],
        ) == [grant["id"]]
        assert authorities.matching_namespace_ids_in(
            conn, actor_id=user_id, environment="prod", cluster_id="cluster", namespace="payments",
        ) is None
        assert authorities.matching_ids_in(
            conn, actor_id=user_id, environment="prod", cluster_id="cluster",
            targets=[{**target, "name": "future-object"}],
        ) is None


@pytest.mark.parametrize("scope_type", ["namespace", "cluster"])
def test_namespace_authority_requires_active_user(namespace_authority, scope_type) -> None:
    database, identity, user_id, _, _, authorities = namespace_authority
    scope = {"cluster_id": "cluster"}
    if scope_type == "namespace":
        scope["namespace"] = "payments"
    _grant(authorities, user_id, scope_type, scope)
    identity.mutate(
        collection="users", target_id=user_id, payload={"active": False},
        actor_id="admin", reason="departed", action="users_update", request_id="disable",
    )
    with closing(database.connect()) as conn:
        for actor_id in (user_id, "missing-user", "admin"):
            assert authorities.matching_namespace_ids_in(
                conn, actor_id=actor_id, environment="prod", cluster_id="cluster", namespace="payments",
            ) is None


@pytest.mark.parametrize("scope_type", ["namespace", "cluster"])
def test_namespace_authority_uses_callers_current_environment(namespace_authority, scope_type) -> None:
    database, _, user_id, enrollments, _, authorities = namespace_authority
    scope = {"cluster_id": "cluster"}
    if scope_type == "namespace":
        scope["namespace"] = "payments"
    grant = _grant(authorities, user_id, scope_type, scope)
    enrollments.update_cluster(
        "cluster", payload={"environment": "staging"}, actor_id="admin",
        reason="environment changed", request_id="drift",
    )
    with closing(database.connect()) as conn:
        current = enrollments.cluster_environment_in(conn, "cluster")
        assert current == "staging"
        assert authorities.matching_namespace_ids_in(
            conn, actor_id=user_id, environment=current, cluster_id="cluster", namespace="payments",
        ) is None
        # A passed historical value remains only a scope query, not proof it is current.
        assert authorities.matching_namespace_ids_in(
            conn, actor_id=user_id, environment="prod", cluster_id="cluster", namespace="payments",
        ) == [grant["id"]]


@pytest.mark.parametrize(("scope_type", "cluster_id", "namespace", "covered"), [
    ("namespace", "another-cluster", "payments", False),
    ("cluster", "another-cluster", "payments", False),
    ("namespace", "cluster", "another-namespace", False),
    ("cluster", "cluster", "another-namespace", True),
])
def test_namespace_authority_matches_exact_scope(
    namespace_authority, scope_type, cluster_id, namespace, covered,
) -> None:
    database, _, user_id, _, _, authorities = namespace_authority
    scope = {"cluster_id": "cluster"}
    if scope_type == "namespace":
        scope["namespace"] = "payments"
    grant = _grant(authorities, user_id, scope_type, scope)
    with closing(database.connect()) as conn:
        assert authorities.matching_namespace_ids_in(
            conn, actor_id=user_id, environment="prod", cluster_id=cluster_id, namespace=namespace,
        ) == ([grant["id"]] if covered else None)


@pytest.mark.parametrize(("cluster_id", "namespace", "code"), [
    (None, None, "authority_unsupported_location"),
    ("", "payments", "authority_unsupported_location"),
    ("cluster", "", "invalid_request"),
    ("cluster", "*", "invalid_request"),
    ("*", "payments", "invalid_request"),
])
def test_namespace_authority_rejects_unsupported_location_and_nonexact_scope(
    namespace_authority, cluster_id, namespace, code,
) -> None:
    database, _, user_id, _, _, authorities = namespace_authority
    _grant(authorities, user_id, "cluster", {"cluster_id": "cluster"})
    with closing(database.connect()) as conn, pytest.raises(KubernetesChangeAuthorityError) as denied:
        authorities.matching_namespace_ids_in(
            conn, actor_id=user_id, environment="prod", cluster_id=cluster_id, namespace=namespace,
        )
    assert denied.value.code == code
