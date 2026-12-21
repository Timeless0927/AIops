"""Gateway authorization for current resource bindings and read scopes."""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from aiops.contracts.dsh import QUERY_TYPE, canonical_json
from aiops.domain.identity import AuthSession, IdentityError
from aiops.contracts.alert_sources import AlertSourceError

from .alert_sources import AlertSources
from .connector_enrollments import ConnectorEnrollments
from .gateway_audit import insert_admin_audit
from .gateway_db import GatewayDatabase, token_hash
from .gateway_sessions import GatewaySessions
from .identity_administration import IdentityAdministration
from .incident_cycles import read_cycle_in
from .resource_catalog import ResourceCatalog
from .resource_targets import ResourceTargets


class ResourceReadError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.command_ref: str | None = None
        self.pending = False


@dataclass(frozen=True)
class AuthorizedReadScope:
    actor_id: str
    deployment_target_id: str
    service_id: str
    team_id: str
    resource_type_revision: str
    identity: dict[str, str]
    environment: str
    cluster_id: str | None
    namespace: str | None
    workload_kind: str | None
    workload_name: str | None
    binding_fingerprint: str
    authorizing_binding_ids: tuple[str, ...]
    _session: AuthSession | None = field(repr=False, compare=False)
    _alert_investigation_id: str | None = field(default=None, repr=False, compare=False)
    _session_hash: str | None = field(default=None, repr=False, compare=False)

    @property
    def session_hash(self) -> str | None:
        """Fingerprint of the authorizing User session; alert scopes have none."""
        if self._alert_investigation_id is not None:
            return None
        if self._session_hash is not None:
            return self._session_hash
        return token_hash(self._session.token) if self._session is not None else None


class ResourceAuthorization:
    """Owns authorization decisions; callers receive only a validated scope."""

    def __init__(
        self,
        database: GatewayDatabase,
        catalog: ResourceCatalog,
        enrollments: ConnectorEnrollments,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._database, self._catalog, self._enrollments = database, catalog, enrollments
        self._clock = clock

    def authorize_resource_read(
        self, auth_session: AuthSession, deployment_target_id: str, *, request_id: str,
    ) -> AuthorizedReadScope:
        try:
            if not isinstance(deployment_target_id, str) or not 1 <= len(deployment_target_id) <= 200:
                raise ResourceReadError("invalid_request", "Invalid Deployment Target")
            with self._database.connect() as conn:
                scope = self.authorize_user_read_in(conn, auth_session, deployment_target_id, now=self._clock())
                teams = set(self._team_bindings_in(conn, scope.actor_id))
            if scope.resource_type_revision == "k8s.deployment@1":
                # Only K8s authorization needs Connector status and its rotation cleanup.
                workspace = self._catalog.list_for_actor(
                    team_ids=teams, connector_status=self._enrollments.public_status(),
                )
                if not any(item["target_id"] == deployment_target_id
                           for item in workspace["resource_targets"]):
                    raise ResourceReadError("not_found", "Resource not found")
            with self._database.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                scope = self.revalidate_in(conn, scope)
                self.audit_authorized_in(conn, scope, request_id, "resource_read_authorize", "authorized")
            return scope
        except ResourceReadError as exc:
            self.audit_denial(auth_session, deployment_target_id, request_id, exc.code)
            raise

    def revalidate_in(self, conn: sqlite3.Connection, scope: AuthorizedReadScope) -> AuthorizedReadScope:
        """Recheck current rights and exact binding in a caller-owned transaction."""
        state = conn.execute(
            "SELECT dt.retired_at,(SELECT state FROM resource_type_events e "
            "WHERE e.type_revision=dt.resource_type ORDER BY seq DESC LIMIT 1) AS type_state "
            "FROM deployment_targets dt WHERE dt.id=?", (scope.deployment_target_id,),
        ).fetchone()
        if state is None or state["retired_at"] is not None or state["type_state"] != "enabled":
            raise ResourceReadError("scope_changed", "Resource type or target is unavailable")
        if scope._alert_investigation_id:
            current = self.authorize_alert_read_in(conn, scope._alert_investigation_id)
        elif scope._session_hash:
            current = self.authorize_session_hash_in(conn, scope.actor_id, scope._session_hash, scope.deployment_target_id)
        else:
            current = self.authorize_user_read_in(conn, scope._session, scope.deployment_target_id, now=self._clock())
        if (current.actor_id != scope.actor_id
                or current.binding_fingerprint != scope.binding_fingerprint
                or current.resource_type_revision != scope.resource_type_revision
                or current.environment != scope.environment
                or current.identity != scope.identity):
            raise ResourceReadError("scope_changed", "Resource binding changed")
        return current

    def authorize_resource_read_in(self, conn: sqlite3.Connection, session: AuthSession, target_id: str) -> AuthorizedReadScope:
        """Authorize current catalog scope without Connector I/O in a caller transaction."""
        return self.authorize_user_read_in(conn, session, target_id, now=self._clock())

    def authorize_session_hash_in(
        self, conn: sqlite3.Connection, actor_id: str, session_hash: str, target_id: str,
    ) -> AuthorizedReadScope:
        """Authorize a stored grant hash without treating it as a bearer token."""
        return self._session_scope_in(conn, actor_id, session_hash, target_id, now=self._clock())

    @staticmethod
    def _session_scope_in(conn, actor_id, session_hash, target_id, *, now):
        actor = GatewaySessions.current_actor_hash_in(conn, actor_id, session_hash, now=now)
        if actor is None or actor.actor_id != actor_id or not IdentityAdministration.user_active_in(conn, actor_id):
            raise ResourceReadError("unauthorized", "Authentication required")
        return ResourceAuthorization._actor_scope_in(conn, actor_id, target_id, session_hash=session_hash)

    def require_connector_in(self, conn: sqlite3.Connection, scope: AuthorizedReadScope) -> None:
        if scope.resource_type_revision != "k8s.deployment@1":
            return
        try:
            self._enrollments.require_available_connector_in(conn, scope.cluster_id, now=self._clock())
        except IdentityError as exc:
            raise ResourceReadError("cluster_not_ready", "Connector is unavailable or not read-verified") from exc

    def authorize_alert_read(self, investigation_id: str, *, request_id: str) -> AuthorizedReadScope:
        """Authorize a frozen source principal; never accepts a caller-selected actor."""
        with self._database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            scope = self.authorize_alert_read_in(conn, investigation_id)
            self.require_connector_in(conn, scope)
            self.audit_authorized_in(conn, scope, request_id, "resource_read_authorize", "authorized")
        return scope

    @staticmethod
    def authorize_alert_read_in(conn: sqlite3.Connection, investigation_id: str) -> AuthorizedReadScope:
        """Authorize the frozen alert target in a caller-owned transaction."""
        row = conn.execute(
            """SELECT d.target_snapshot_json,d.resource_snapshot_json,i.incident_id,i.cycle_id,inc.origin,
               EXISTS (SELECT 1 FROM investigations later WHERE later.incident_id=i.incident_id
                       AND later.sequence>i.sequence) AS superseded
               FROM dsh_investigations d JOIN investigations i ON i.id=d.investigation_id
               JOIN incidents inc ON inc.id=i.incident_id WHERE d.investigation_id=?""", (investigation_id,),
        ).fetchone()
        from .investigation_routing import principal_in
        principal = principal_in(conn, investigation_id)
        if row is None or principal is None or principal["user_id"] is not None or row["origin"] != "alert":
            raise ResourceReadError("untrusted_ingress", "Authenticated alert ingress is required")
        if row["superseded"] or row["cycle_id"] is None or row["cycle_id"] != read_cycle_in(conn, row["incident_id"]):
            raise ResourceReadError("scope_changed", "Investigation cycle changed or is unknown")
        try:
            proof = AlertSources.require_current_in(conn, principal["proof_ref"], body_digest=principal["body_digest"],
                                                    normalized_digest=principal["normalized_digest"])
            receipt = AlertSources.receipt_in(conn, principal["trigger_event_id"])
            if (proof["source_id"] != principal["source_id"] or proof["auth_revision"] != principal["auth_revision"]
                    or receipt is None or receipt["proof_ref"] != principal["proof_ref"]
                    or receipt["source_id"] != principal["source_id"] or receipt["disposition"] != "accepted"
                    or receipt["incident_id"] != row["incident_id"]):
                raise AlertSourceError("untrusted_ingress", "Trigger association changed")
        except AlertSourceError as exc:
            raise ResourceReadError(exc.code, str(exc)) from exc
        frozen = json.loads(row["target_snapshot_json"]) if row["target_snapshot_json"] else None
        target = ResourceCatalog.read_target_in(conn, frozen["deployment_target_id"]) if frozen else None
        resource = ResourceAuthorization.resource_target_in(conn, frozen["deployment_target_id"]) if frozen else None
        if (target is None or resource is None or resource["resource_type"] != "k8s.deployment@1"
                or canonical_json(target) != canonical_json(frozen) or target["workload_kind"] != "Deployment"
                or row["resource_snapshot_json"] is None or json.loads(row["resource_snapshot_json"]) != resource
                or target["cluster_id"] not in proof["config"]["allowed_cluster_ids"]
                or target["deployment_target_id"] not in proof["config"]["allowed_target_ids"]):
            raise ResourceReadError("scope_changed", "Exact alert resource binding is unavailable or changed")
        identity = {key: str(target[key]) for key in ("cluster_id", "namespace", "workload_kind", "workload_name")}
        return AuthorizedReadScope(
            actor_id=principal["principal_id"], **{key: str(target[key]) for key in (
                "deployment_target_id", "service_id", "team_id", "cluster_id", "namespace", "workload_kind", "workload_name",
            )}, resource_type_revision="k8s.deployment@1", identity=identity,
            environment=resource["environment"],
            binding_fingerprint=hashlib.sha256(canonical_json(target)).hexdigest(),
            authorizing_binding_ids=(str(target["binding_id"]),), _session=None,
            _alert_investigation_id=investigation_id,
        )

    @staticmethod
    def authorize_evidence_read_in(conn, *, investigation_id, input_id, now) -> AuthorizedReadScope:
        """Read the original input's current authority; no acquisition or audit.

        A published input can retain accepted observations, never a capability
        to acquire more. All identity and current state come from their owners.
        """
        if type(now) not in (int, float) or not math.isfinite(now):
            raise ResourceReadError("invalid_request", "Invalid Evidence time")
        row = conn.execute("""SELECT p.actor_id,p.session_hash,p.admission,d.target_snapshot_json,
            d.resource_snapshot_json,d.binding_fingerprint,i.incident_id,i.cycle_id,r.user_id,r.principal_id,
            EXISTS(SELECT 1 FROM investigations later WHERE later.incident_id=i.incident_id
                   AND later.sequence>i.sequence) AS superseded
            FROM dsh_investigation_inputs p JOIN dsh_investigations d ON d.investigation_id=p.investigation_id
            JOIN investigations i ON i.id=d.investigation_id
            JOIN investigation_principals r ON r.investigation_id=i.id
            WHERE p.investigation_id=? AND p.input_id=?""", (investigation_id, input_id)).fetchone()
        if (row is None or row["admission"] not in {"reserved", "submitted"} or row["superseded"]
                or row["cycle_id"] is None or row["cycle_id"] != read_cycle_in(conn, row["incident_id"])):
            raise ResourceReadError("context_inactive", "Evidence input or current cycle is unavailable")
        frozen = json.loads(row["target_snapshot_json"] or "null")
        target_id = frozen["deployment_target_id"] if frozen else None
        current = ResourceCatalog.read_target_in(conn, target_id) if target_id else None
        resource = ResourceTargets.read_in(conn, target_id) if target_id else None
        if (current is None or current != frozen or resource is None
                or json.loads(row["resource_snapshot_json"] or "null") != resource):
            raise ResourceReadError("scope_changed", "Frozen Evidence target changed")
        if row["user_id"] is not None and row["user_id"] != row["actor_id"]:
            raise ResourceReadError("principal_changed", "Evidence input principal changed")
        if row["session_hash"] is None:
            scope = ResourceAuthorization.authorize_alert_read_in(conn, investigation_id)
            if row["actor_id"] != "system:alert_automation":
                raise ResourceReadError("principal_changed", "Evidence alert principal changed")
        else:
            scope = ResourceAuthorization._session_scope_in(conn, row["actor_id"], row["session_hash"], target_id, now=now)
        state = conn.execute("SELECT state FROM resource_type_events WHERE type_revision=? ORDER BY seq DESC LIMIT 1",
                             (scope.resource_type_revision,)).fetchone()
        if (state is None or state[0] != "enabled" or scope.binding_fingerprint != row["binding_fingerprint"]
                or scope.resource_type_revision != "k8s.deployment@1"):
            raise ResourceReadError("scope_changed", "Evidence resource is unavailable")
        return scope

    def audit_authorized_in(
        self, conn: sqlite3.Connection, scope: AuthorizedReadScope, request_id: str,
        action: str, result: str, command_id: str | None = None,
    ) -> None:
        query_type = QUERY_TYPE if scope.resource_type_revision == "k8s.deployment@1" else None
        insert_admin_audit(
            conn, actor_id=scope.actor_id, target_type="resource_read",
            target_id=scope.deployment_target_id, action=action, reason=query_type or "resource_read",
            before=None, after={
                "binding_fingerprint": scope.binding_fingerprint,
                "authorizing_binding_ids": list(scope.authorizing_binding_ids),
                "query_type": query_type, "command_ref": command_id,
            }, result=result, request_id=request_id, clock=self._clock,
        )

    def audit_denial(
        self, session: AuthSession | str | None, target_id: str | None, request_id: str,
        code: str, command_id: str | None = None,
    ) -> None:
        with self._database.connect() as conn:
            target = conn.execute("SELECT resource_type FROM deployment_targets WHERE id=?",
                                  (target_id if isinstance(target_id, str) else None,)).fetchone()
            query_type = QUERY_TYPE if target is not None and target["resource_type"] == "k8s.deployment@1" else None
            insert_admin_audit(
                conn, actor_id=session.actor.actor_id if isinstance(session, AuthSession) else session if isinstance(session, str) else None,
                target_type="resource_read", target_id=target_id if isinstance(target_id, str) else None,
                action="resource_read_denied", reason=query_type or "resource_read", before=None,
                after={"query_type": query_type, "command_ref": command_id}, result=code,
                request_id=request_id, clock=self._clock,
            )

    @staticmethod
    def authorize_user_read_in(conn: sqlite3.Connection, session: AuthSession, target_id: str, *, now: float) -> AuthorizedReadScope:
        """Authorize a real current User in an existing lifecycle transaction, without external I/O."""
        if (not isinstance(session, AuthSession)
                or not GatewaySessions.is_current_in(conn, session, now=now)
                or not IdentityAdministration.user_active_in(conn, session.actor.actor_id)):
            raise ResourceReadError("unauthorized", "Authentication required")
        return ResourceAuthorization._actor_scope_in(conn, session.actor.actor_id, target_id, session=session)

    @staticmethod
    def _actor_scope_in(conn, actor_id, target_id, *, session=None, session_hash=None) -> AuthorizedReadScope:
        target = ResourceTargets.read_in(conn, target_id)
        bindings = ResourceAuthorization._team_bindings_in(conn, actor_id)
        if target is None or target["team_id"] not in bindings:
            raise ResourceReadError("not_found", "Resource not found")
        fingerprint = ResourceAuthorization.fingerprint_in(conn, target_id)
        if fingerprint is None:
            raise ResourceReadError("not_found", "Resource not found")
        identity = dict(target["identity"])
        fields = {
            "deployment_target_id": target["target_id"], "service_id": target["service_id"],
            "team_id": target["team_id"], "resource_type_revision": target["resource_type"],
            "identity": identity, "environment": target["environment"],
            "cluster_id": identity.get("cluster_id"), "namespace": identity.get("namespace"),
            "workload_kind": identity.get("workload_kind"), "workload_name": identity.get("workload_name"),
        }
        return AuthorizedReadScope(
            actor_id=actor_id, **fields, binding_fingerprint=fingerprint,
            authorizing_binding_ids=tuple(bindings[str(target["team_id"])]), _session=session, _session_hash=session_hash,
        )

    @staticmethod
    def resource_target_in(conn: sqlite3.Connection, target_id: str) -> dict | None:
        return ResourceTargets.read_in(conn, target_id)

    @staticmethod
    def fingerprint_in(conn: sqlite3.Connection, target_id: str) -> str | None:
        target = ResourceTargets.read_in(conn, target_id)
        if target is None:
            return None
        if target["resource_type"] == "k8s.deployment@1":
            legacy = ResourceCatalog.read_target_in(conn, target_id)
            if legacy is None:
                return None
            return hashlib.sha256(canonical_json(legacy)).hexdigest()
        return hashlib.sha256(canonical_json(target)).hexdigest()

    @staticmethod
    def _team_bindings_in(conn: sqlite3.Connection, actor_id: str) -> dict[str, list[str]]:
        rows = conn.execute(
            """SELECT rb.id, rb.scope_id FROM role_bindings rb
               JOIN team_memberships tm ON tm.user_id = rb.user_id AND tm.team_id = rb.scope_id AND tm.active = 1
               JOIN teams t ON t.id = tm.team_id AND t.active = 1
               WHERE rb.user_id = ? AND rb.role = 'sre' AND rb.active = 1 ORDER BY rb.id""", (actor_id,),
        )
        bindings: dict[str, list[str]] = {}
        for row in rows:
            bindings.setdefault(str(row["scope_id"]), []).append(str(row["id"]))
        return bindings
