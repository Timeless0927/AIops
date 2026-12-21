"""Live resource-target projection and governed manual target lifecycle."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid
from collections.abc import Callable
from typing import TYPE_CHECKING

from aiops.contracts.dsh import canonical_json
from .gateway_audit import insert_admin_audit
from .gateway_db import GatewayDatabase
from .resource_types import ResourceTypes, ResourceTypeError

if TYPE_CHECKING:
    from .resource_catalog import ResourceCatalog


class ResourceTargetError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class ResourceTargets:
    def __init__(self, database: GatewayDatabase, catalog: ResourceCatalog, *,
                 clock: Callable[[], float] = time.time,
                 id_factory: Callable[[], str] = lambda: f"target-{uuid.uuid4().hex}") -> None:
        self._database, self._catalog = database, catalog
        self._clock, self._id_factory = clock, id_factory

    @staticmethod
    def read_in(conn: sqlite3.Connection, target_id: str) -> dict | None:
        """Resolve exact live identity and binding; grants no actor rights."""
        row = conn.execute(
            """SELECT dt.*,rb.service_id,rb.team_id,rb.id AS binding_id,rb.revision AS binding_revision,
                      c.environment AS cluster_environment
               FROM deployment_targets dt
               JOIN resource_bindings rb ON rb.deployment_target_id=dt.id
               JOIN services s ON s.id=rb.service_id AND s.team_id=rb.team_id AND s.active=1
               JOIN teams t ON t.id=s.team_id AND t.active=1
               LEFT JOIN clusters c ON c.cluster_id=dt.cluster_id
               LEFT JOIN discovery_candidates dc ON dc.id=dt.candidate_id
                 AND dc.cluster_id=dt.cluster_id AND dc.namespace=dt.namespace
                 AND dc.workload_kind=dt.workload_kind AND dc.workload_name=dt.workload_name
               WHERE dt.id=? AND dt.retired_at IS NULL
                 AND (dt.candidate_id IS NULL OR (dc.id IS NOT NULL AND dc.deleted_at IS NULL))""",
            (target_id,),
        ).fetchone()
        if row is None:
            return None
        registration = ResourceTypes.get_in(conn, row["resource_type"])
        if registration["state"] != "enabled":
            return None
        identity = (json.loads(row["identity_json"]) if row["identity_json"] is not None else
                    {key: row[key] for key in registration["identity_key"] if key in row.keys()})
        try:
            identity = ResourceTypes.validate_identity(registration, identity)
        except ResourceTypeError:
            return None
        environment = row["cluster_environment"] if registration["environment_source"] == "cluster" else row["environment"]
        if environment not in ("prod", "staging", "dev", "test"):
            return None
        return {"target_id": row["id"], "resource_type": row["resource_type"], "identity": identity,
                "environment": environment, "service_id": row["service_id"], "team_id": row["team_id"],
                "binding_id": row["binding_id"], "binding_revision": int(row["binding_revision"])}

    @staticmethod
    def view_in(conn: sqlite3.Connection, target_id: str) -> dict | None:
        """Project one live target with display context; grants no actor rights."""
        target = ResourceTargets.read_in(conn, target_id)
        if target is None:
            return None
        names = conn.execute(
            "SELECT t.name AS team_name,s.name AS service_name,c.display_name AS cluster_name "
            "FROM services s JOIN teams t ON t.id=s.team_id "
            "LEFT JOIN deployment_targets dt ON dt.id=? "
            "LEFT JOIN clusters c ON c.cluster_id=dt.cluster_id WHERE s.id=?",
            (target_id, target["service_id"]),
        ).fetchone()
        context = {key: names[key] for key in ("team_name", "service_name")}
        if names["cluster_name"] is not None:
            context["cluster_name"] = names["cluster_name"]
        return {key: target[key] for key in (
            "target_id", "resource_type", "identity", "environment", "service_id", "team_id",
        )} | {"context": context}

    @staticmethod
    def list_in(conn: sqlite3.Connection, *, team_ids: set[str] | None = None) -> list[dict]:
        """Project enabled live targets for administration or a caller's Teams."""
        if team_ids == set():
            return []
        rows = conn.execute(
            """SELECT dt.id
               FROM deployment_targets dt
               JOIN resource_bindings rb ON rb.deployment_target_id=dt.id
               ORDER BY dt.created_at,dt.id""").fetchall()
        result = []
        for row in rows:
            target = ResourceTargets.view_in(conn, row["id"])
            if target is None or team_ids is not None and target["team_id"] not in team_ids:
                continue
            result.append(target)
        return result

    def register(self, *, resource_type: str, identity: object, environment: object, service_id: str,
                 actor_id: str, fresh_auth_ref: str, reason: str, request_id: str) -> dict:
        _credentials(actor_id, fresh_auth_ref, reason, request_id)
        if not isinstance(resource_type, str) or environment not in ("prod", "staging", "dev", "test"):
            raise ResourceTargetError("invalid_request", "Invalid resource type or environment")
        with self._database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            registration = ResourceTypes.get_in(conn, resource_type)
            if (registration["state"] != "enabled" or registration["location"] != "provider"
                    or registration["discovery"] != "manual"):
                raise ResourceTargetError("resource_type_unavailable", "Type is not enabled for manual registration")
            identity = ResourceTypes.validate_identity(registration, identity)
            encoded = canonical_json(identity)
            key = hashlib.sha256(canonical_json([identity[key] for key in registration["identity_key"]])).hexdigest()
            target_id, now = self._id_factory(), self._clock()
            try:
                conn.execute(
                    "INSERT INTO deployment_targets "
                    "(id,resource_type,identity_json,identity_key,environment,created_at) VALUES (?,?,?,?,?,?)",
                    (target_id, resource_type, encoded.decode(), key, environment, now),
                )
            except sqlite3.IntegrityError as exc:
                raise ResourceTargetError("resource_target_conflict", "Identity is already registered") from exc
            self._catalog.bind_target_in(conn, target_id=target_id, service_id=service_id,
                                         actor_id=actor_id, reason=reason, request_id=request_id)
            target = self.read_in(conn, target_id)
            self._audit(conn, target_id, actor_id, fresh_auth_ref, reason, request_id, "register", None, target)
        return target

    def retire(self, target_id: str, *, actor_id: str, fresh_auth_ref: str, reason: str, request_id: str) -> dict:
        _credentials(actor_id, fresh_auth_ref, reason, request_id)
        with self._database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM deployment_targets WHERE id=?", (target_id,)).fetchone()
            if row is None:
                raise ResourceTargetError("resource_target_not_found", "Resource target not found")
            if row["retired_at"] is not None:
                raise ResourceTargetError("resource_target_conflict", "Resource target is already retired")
            result = {"target_id": target_id, "retired_at": self._clock()}
            conn.execute("UPDATE deployment_targets SET retired_at=? WHERE id=?", (result["retired_at"], target_id))
            self._audit(conn, target_id, actor_id, fresh_auth_ref, reason, request_id, "retire", dict(row), result)
        return result

    def _audit(self, conn, target_id, actor, fresh, reason, request, action, before, after):
        insert_admin_audit(conn, actor_id=actor, target_type="resource-target", target_id=target_id,
                           action=f"resource_target_{action}", reason=reason, before=before,
                           after={**after, "fresh_auth_ref": fresh}, result="success", request_id=request,
                           clock=self._clock)


def _credentials(*values):
    if any(not isinstance(value, str) or not value.strip() or len(value) > 1000 for value in values):
        raise ResourceTargetError("invalid_request", "Actor, fresh authentication, reason and request ID are required")
