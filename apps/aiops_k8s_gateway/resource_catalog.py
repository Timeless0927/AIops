"""Gateway-owned Resource Catalog module."""

from __future__ import annotations

import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .gateway_audit import insert_admin_audit
from .gateway_db import GatewayDatabase, register_migrations
from . import resource_types_schema  # noqa: F401 - Resource Catalog owns the target-table upgrade
from .resource_targets import ResourceTargets
from .resource_types import ResourceTypes, ResourceTypeError


_SCHEMA_VERSION = 4
_SCHEMA = """
CREATE TABLE services (
    id TEXT PRIMARY KEY,
    team_id TEXT NOT NULL,
    name TEXT NOT NULL CHECK (length(name) > 0),
    description TEXT NOT NULL DEFAULT '',
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE (team_id, name),
    FOREIGN KEY (team_id) REFERENCES teams(id)
);

CREATE TABLE discovery_candidates (
    id TEXT PRIMARY KEY,
    cluster_id TEXT NOT NULL,
    namespace TEXT NOT NULL CHECK (length(namespace) > 0),
    workload_kind TEXT NOT NULL CHECK (length(workload_kind) > 0),
    workload_name TEXT NOT NULL CHECK (length(workload_name) > 0),
    service_name TEXT,
    service_hint TEXT,
    team_hint TEXT,
    first_seen_at REAL NOT NULL,
    last_seen_at REAL NOT NULL,
    UNIQUE (cluster_id, namespace, workload_kind, workload_name),
    FOREIGN KEY (cluster_id) REFERENCES clusters(cluster_id)
);

CREATE TABLE deployment_targets (
    id TEXT PRIMARY KEY,
    candidate_id TEXT NOT NULL UNIQUE,
    cluster_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    workload_kind TEXT NOT NULL,
    workload_name TEXT NOT NULL,
    service_identity TEXT,
    created_at REAL NOT NULL,
    UNIQUE (cluster_id, namespace, workload_kind, workload_name),
    FOREIGN KEY (candidate_id) REFERENCES discovery_candidates(id),
    FOREIGN KEY (cluster_id) REFERENCES clusters(cluster_id)
);

CREATE TABLE resource_bindings (
    id TEXT PRIMARY KEY,
    deployment_target_id TEXT NOT NULL UNIQUE,
    service_id TEXT NOT NULL,
    team_id TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1 CHECK (revision > 0),
    confirmed_by TEXT NOT NULL,
    confirmed_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    FOREIGN KEY (deployment_target_id) REFERENCES deployment_targets(id),
    FOREIGN KEY (service_id) REFERENCES services(id),
    FOREIGN KEY (team_id) REFERENCES teams(id)
);
"""
register_migrations(((_SCHEMA_VERSION, _SCHEMA),))

_DISCOVERY_PRESENCE_SCHEMA_VERSION = 38
register_migrations(((_DISCOVERY_PRESENCE_SCHEMA_VERSION, """
ALTER TABLE discovery_candidates ADD COLUMN deleted_at REAL;
"""),))


@dataclass(frozen=True)
class DiscoveryObservation:
    namespace: str
    workload_kind: str
    workload_name: str
    service_name: str | None = None
    service_hint: str | None = None
    team_hint: str | None = None


class ResourceCatalogError(ValueError):
    def __init__(self, code: str, message: str, *, before: dict[str, object] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.before = before


class ResourceCatalog:
    """Owns discovery candidates, Services, Deployment Targets and bindings."""

    def __init__(
        self,
        database: GatewayDatabase | Path | str,
        *,
        clock: Callable[[], float] = time.time,
        id_factory: Callable[[str], str] | None = None,
    ) -> None:
        self._database = database if isinstance(database, GatewayDatabase) else GatewayDatabase(database)
        self._clock = clock
        self._id_factory = id_factory or (lambda prefix: f"{prefix}-{uuid.uuid4().hex}")

    def refresh_discovery(
        self,
        cluster_id: str,
        observations: list[DiscoveryObservation],
    ) -> list[dict[str, object]]:
        cluster_id = _required(cluster_id, "cluster_id")
        normalized = [_observation_values(observation) for observation in observations]
        now = self._clock()
        ids: list[str] = []
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT 1 FROM clusters WHERE cluster_id = ?", (cluster_id,)).fetchone() is None:
                raise ResourceCatalogError("cluster_not_registered", "Discovery requires a registered Cluster")
            conn.execute(
                "UPDATE discovery_candidates SET deleted_at = ? WHERE cluster_id = ?",
                (now, cluster_id),
            )
            for values in normalized:
                candidate_id = self._id_factory("candidate")
                conn.execute(
                    """
                    INSERT INTO discovery_candidates (
                        id, cluster_id, namespace, workload_kind, workload_name,
                        service_name, service_hint, team_hint, first_seen_at, last_seen_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(cluster_id, namespace, workload_kind, workload_name) DO UPDATE SET
                        service_name = excluded.service_name,
                        service_hint = excluded.service_hint,
                        team_hint = excluded.team_hint,
                        last_seen_at = excluded.last_seen_at,
                        deleted_at = NULL
                    """,
                    (candidate_id, cluster_id, *values, now, now),
                )
                row = conn.execute(
                    """
                    SELECT id FROM discovery_candidates
                    WHERE cluster_id = ? AND namespace = ? AND workload_kind = ? AND workload_name = ?
                    """,
                    (cluster_id, *values[:3]),
                ).fetchone()
                ids.append(str(row["id"]))
            conn.commit()
        candidates = {str(row["id"]): row for row in self.list_state()["discovery_candidates"]}
        return [candidates[candidate_id] for candidate_id in ids]

    def create_service(
        self,
        *,
        team_id: str,
        name: str,
        description: str,
        actor_id: str,
        reason: str,
        request_id: str,
    ) -> dict[str, object]:
        team_id = _required(team_id, "team_id")
        name = _required(name, "name")
        now = self._clock()
        service = {
            "id": self._id_factory("service"),
            "team_id": team_id,
            "name": name,
            "description": description.strip(),
            "active": True,
            "created_at": now,
            "updated_at": now,
        }
        try:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                if conn.execute("SELECT 1 FROM teams WHERE id = ? AND active = 1", (team_id,)).fetchone() is None:
                    raise ResourceCatalogError("team_not_found", "Service requires an active Team")
                conn.execute(
                    """
                    INSERT INTO services (id, team_id, name, description, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (service["id"], team_id, name, service["description"], now, now),
                )
                insert_admin_audit(
                    conn,
                    actor_id=actor_id,
                    target_type="services",
                    target_id=str(service["id"]),
                    action="services_create",
                    reason=_required(reason, "reason"),
                    before=None,
                    after=service,
                    result="success",
                    request_id=request_id,
                )
                conn.commit()
        except sqlite3.IntegrityError as exc:
            raise ResourceCatalogError("service_exists", "Service already exists for this Team") from exc
        return service

    def confirm_binding(
        self,
        *,
        candidate_id: str,
        service_id: str,
        actor_id: str,
        reason: str,
        request_id: str,
    ) -> dict[str, object]:
        candidate_id = _required(candidate_id, "candidate_id")
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            candidate = conn.execute("SELECT * FROM discovery_candidates WHERE id = ?", (candidate_id,)).fetchone()
            if candidate is None:
                raise ResourceCatalogError("candidate_not_found", "Discovery Candidate not found")
            service = _active_service(conn, service_id)
            now = self._clock()
            target_id = self._id_factory("target")
            binding_id = self._id_factory("binding")
            try:
                conn.execute(
                    """
                    INSERT INTO deployment_targets (
                        id, resource_type, candidate_id, cluster_id, namespace, workload_kind,
                        workload_name, service_identity, created_at
                    ) VALUES (?, 'k8s.deployment@1', ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        target_id,
                        candidate_id,
                        candidate["cluster_id"],
                        candidate["namespace"],
                        candidate["workload_kind"],
                        candidate["workload_name"],
                        candidate["service_name"],
                        now,
                    ),
                )
                binding = _binding_record(
                    binding_id,
                    target_id,
                    service,
                    revision=1,
                    actor_id=actor_id,
                    now=now,
                )
                conn.execute(
                    """
                    INSERT INTO resource_bindings (
                        id, deployment_target_id, service_id, team_id, revision,
                        confirmed_by, confirmed_at, updated_at
                    ) VALUES (?, ?, ?, ?, 1, ?, ?, ?)
                    """,
                    (binding_id, target_id, service["id"], service["team_id"], actor_id, now, now),
                )
            except sqlite3.IntegrityError as exc:
                raise ResourceCatalogError("binding_exists", "Discovery Candidate is already bound") from exc
            insert_admin_audit(
                conn,
                actor_id=actor_id,
                target_type="resource-bindings",
                target_id=binding_id,
                action="resource-bindings_create",
                reason=_required(reason, "reason"),
                before=None,
                after=binding,
                result="success",
                request_id=request_id,
            )
            conn.commit()
        return binding

    def correct_binding(
        self,
        *,
        binding_id: str,
        service_id: str,
        actor_id: str,
        reason: str,
        request_id: str,
    ) -> dict[str, object]:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM resource_bindings WHERE id = ?", (binding_id,)).fetchone()
            if row is None:
                raise ResourceCatalogError("binding_not_found", "Resource Binding not found")
            before = _binding_from_row(row)
            try:
                service = _active_service(conn, service_id)
            except ResourceCatalogError as exc:
                raise ResourceCatalogError(exc.code, exc.message, before=before) from exc
            now = self._clock()
            revision = int(row["revision"]) + 1
            conn.execute(
                """
                UPDATE resource_bindings
                SET service_id = ?, team_id = ?, revision = ?, confirmed_by = ?, updated_at = ?
                WHERE id = ?
                """,
                (service["id"], service["team_id"], revision, actor_id, now, binding_id),
            )
            updated = conn.execute("SELECT * FROM resource_bindings WHERE id = ?", (binding_id,)).fetchone()
            after = _binding_from_row(updated)
            insert_admin_audit(
                conn,
                actor_id=actor_id,
                target_type="resource-bindings",
                target_id=binding_id,
                action="resource-bindings_update",
                reason=_required(reason, "reason"),
                before=before,
                after=after,
                result="success",
                request_id=request_id,
            )
            conn.commit()
        return after

    def bind_target_in(
        self, conn: sqlite3.Connection, *, target_id: str, service_id: str,
        actor_id: str, reason: str, request_id: str,
    ) -> dict[str, object]:
        """Create the confirmed binding in the target owner's transaction."""
        service = _active_service(conn, service_id)
        if conn.execute("SELECT 1 FROM teams WHERE id=? AND active=1", (service["team_id"],)).fetchone() is None:
            raise ResourceCatalogError("service_not_found", "Resource Binding requires an active Team")
        now, binding_id = self._clock(), self._id_factory("binding")
        binding = _binding_record(binding_id, target_id, service, revision=1, actor_id=actor_id, now=now)
        conn.execute(
            "INSERT INTO resource_bindings VALUES (?,?,?,?,1,?,?,?)",
            (binding_id, target_id, service["id"], service["team_id"], actor_id, now, now),
        )
        insert_admin_audit(
            conn, actor_id=actor_id, target_type="resource-bindings", target_id=binding_id,
            action="resource-bindings_create", reason=_required(reason, "reason"),
            before=None, after=binding, result="success", request_id=request_id, clock=self._clock,
        )
        return binding

    def resolve_binding(
        self,
        cluster_id: str,
        namespace: str,
        workload_kind: str,
        workload_name: str,
    ) -> dict[str, object] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT rb.* FROM resource_bindings rb
                JOIN deployment_targets dt ON dt.id = rb.deployment_target_id
                WHERE dt.cluster_id = ? AND dt.namespace = ?
                  AND dt.workload_kind = ? AND dt.workload_name = ?
                """,
                (cluster_id, namespace, workload_kind, workload_name),
            ).fetchone()
        return _binding_from_row(row) if row is not None else None

    @staticmethod
    def read_target_in(conn: sqlite3.Connection, deployment_target_id: str) -> dict[str, object] | None:
        """Resolve one live, consistently bound target; this grants no user rights."""
        row = conn.execute(
            """SELECT dt.id AS deployment_target_id, dt.cluster_id, dt.namespace,
                      dt.workload_kind, dt.workload_name, s.id AS service_id, s.team_id,
                      rb.id AS binding_id, rb.revision AS binding_revision
               FROM deployment_targets dt
               JOIN discovery_candidates dc ON dc.id = dt.candidate_id
                 AND dc.cluster_id = dt.cluster_id AND dc.namespace = dt.namespace
                 AND dc.workload_kind = dt.workload_kind AND dc.workload_name = dt.workload_name
               JOIN resource_bindings rb ON rb.deployment_target_id = dt.id
               JOIN services s ON s.id = rb.service_id AND s.team_id = rb.team_id AND s.active = 1
               JOIN teams t ON t.id = s.team_id AND t.active = 1
               WHERE dt.id = ? AND dc.deleted_at IS NULL""",
            (deployment_target_id,),
        ).fetchone()
        return dict(row) if row is not None else None

    @staticmethod
    def service_name_in(conn: sqlite3.Connection, target_id: str) -> str | None:
        """Resolve only the current, confirmed K8s discovery binding's Service."""
        if ResourceCatalog.read_target_in(conn, target_id) is None:
            return None
        row = conn.execute(
            "SELECT dc.service_name FROM deployment_targets dt "
            "JOIN discovery_candidates dc ON dc.id=dt.candidate_id "
            "WHERE dt.id=? AND dt.resource_type='k8s.deployment@1' AND dt.retired_at IS NULL",
            (target_id,),
        ).fetchone()
        return str(row["service_name"]) if row is not None and row["service_name"] else None

    @staticmethod
    def service_active_in(conn: sqlite3.Connection, service_id: str) -> bool:
        return conn.execute(
            "SELECT 1 FROM services WHERE id = ? AND active = 1", (service_id,),
        ).fetchone() is not None

    @staticmethod
    def service_bound_to_cluster_in(
        conn: sqlite3.Connection, *, service_id: str, cluster_id: str,
    ) -> bool:
        return conn.execute(
            """
            SELECT 1 FROM resource_bindings binding
            JOIN deployment_targets target ON target.id = binding.deployment_target_id
            JOIN services service ON service.id = binding.service_id
            WHERE binding.service_id = ? AND target.cluster_id = ? AND service.active = 1
            """,
            (service_id, cluster_id),
        ).fetchone() is not None

    @staticmethod
    def service_covers_target_in(
        conn: sqlite3.Connection,
        *,
        service_id: str,
        cluster_id: str,
        namespace: str | None,
        workload_kind: str,
        workload_name: str,
    ) -> bool:
        if namespace is None:
            return False
        return conn.execute(
            """
            SELECT 1 FROM resource_bindings binding
            JOIN deployment_targets target ON target.id = binding.deployment_target_id
            JOIN services service ON service.id = binding.service_id AND service.active = 1
            WHERE binding.service_id = ? AND target.cluster_id = ? AND target.namespace = ?
              AND target.workload_kind = ? AND target.workload_name = ?
            """,
            (service_id, cluster_id, namespace, workload_kind, workload_name),
        ).fetchone() is not None

    def resolve_alert_resource_in(
        self,
        conn: sqlite3.Connection,
        *,
        cluster_id: str,
        namespace: str,
        workload_kind: str | None,
        workload_name: str | None,
        service_hint: str | None,
    ) -> dict[str, object] | None:
        params: tuple[object, ...]
        if workload_kind and workload_name:
            predicate = "dt.workload_kind = ? AND dt.workload_name = ?"
            params = (cluster_id, namespace, workload_kind, workload_name)
        elif service_hint:
            predicate = "(dt.service_identity = ? OR dc.service_name = ? OR s.name = ?)"
            params = (cluster_id, namespace, service_hint, service_hint, service_hint)
        else:
            return None
        rows = conn.execute(
            f"""
            SELECT dt.id AS deployment_target_id, dt.workload_kind, dt.workload_name,
                   rb.id AS resource_binding_id, rb.revision AS binding_revision,
                   s.id AS service_id, s.name AS service_name,
                   t.id AS team_id, t.name AS team_name
            FROM deployment_targets dt
            JOIN discovery_candidates dc ON dc.id = dt.candidate_id
            JOIN resource_bindings rb ON rb.deployment_target_id = dt.id
            JOIN services s ON s.id = rb.service_id AND s.active = 1
            JOIN teams t ON t.id = rb.team_id AND t.active = 1
            WHERE dt.resource_type = 'k8s.deployment@1'
              AND dt.cluster_id = ? AND dt.namespace = ? AND {predicate}
            ORDER BY dt.id
            LIMIT 2
            """,
            params,
        ).fetchall()
        return dict(rows[0]) if len(rows) == 1 else None

    def execution_target_error(self, target: dict[str, object]) -> ResourceCatalogError | None:
        cluster_id = str(target.get("cluster") or "").strip()
        namespace = str(target.get("namespace") or "").strip()
        deployment = str(target.get("deployment") or "").strip()
        with self._connect() as conn:
            if conn.execute("SELECT 1 FROM clusters WHERE cluster_id = ?", (cluster_id,)).fetchone() is None:
                return None
            row = conn.execute(
                """
                SELECT rb.service_id, rb.team_id, s.name AS service_name, t.name AS team_name
                FROM resource_bindings rb
                JOIN deployment_targets dt ON dt.id = rb.deployment_target_id
                JOIN services s ON s.id = rb.service_id AND s.active = 1
                JOIN teams t ON t.id = rb.team_id AND t.active = 1
                WHERE dt.cluster_id = ? AND dt.namespace = ?
                  AND dt.workload_kind = 'Deployment' AND dt.workload_name = ?
                """,
                (cluster_id, namespace, deployment),
            ).fetchone()
        if row is None:
            return ResourceCatalogError("resource_unbound", "Deployment Target has no confirmed Resource Binding")
        if str(target.get("service") or "") not in {str(row["service_id"]), str(row["service_name"])} or str(
            target.get("team") or ""
        ) not in {str(row["team_id"]), str(row["team_name"])}:
            return ResourceCatalogError("resource_binding_mismatch", "action scope does not match the confirmed Resource Binding")
        return None

    def list_state(self) -> dict[str, list[dict[str, object]]]:
        with self._connect() as conn:
            candidates = conn.execute(
                """
                SELECT dc.*, dt.id AS deployment_target_id, rb.id AS resource_binding_id
                FROM discovery_candidates dc
                LEFT JOIN deployment_targets dt ON dt.candidate_id = dc.id
                LEFT JOIN resource_bindings rb ON rb.deployment_target_id = dt.id
                ORDER BY dc.cluster_id, dc.namespace, dc.workload_kind, dc.workload_name
                """
            ).fetchall()
            services = conn.execute("SELECT * FROM services ORDER BY name, id").fetchall()
            targets = conn.execute(
                "SELECT id,candidate_id,cluster_id,namespace,workload_kind,workload_name,service_identity,created_at "
                "FROM deployment_targets WHERE candidate_id IS NOT NULL ORDER BY cluster_id,namespace,workload_name"
            ).fetchall()
            bindings = conn.execute("SELECT * FROM resource_bindings ORDER BY confirmed_at, id").fetchall()
            resource_targets = ResourceTargets.list_in(conn)
        return {
            "discovery_candidates": [
                {**dict(row), "binding_status": "bound" if row["resource_binding_id"] else "unbound"}
                for row in candidates
            ],
            "services": [{**dict(row), "active": bool(row["active"])} for row in services],
            "deployment_targets": [dict(row) for row in targets],
            "resource_bindings": [_binding_from_row(row) for row in bindings],
            "resource_targets": resource_targets,
        }

    def list_for_actor(
        self,
        *,
        team_ids: set[str] | None,
        connector_status: list[dict[str, object]],
    ) -> dict[str, list[dict[str, object]]]:
        status_by_cluster = {
            str(item["cluster_id"]): item for item in connector_status
            if isinstance(item.get("cluster_id"), str)
        }
        resource_clauses = []
        params: list[object] = []
        if team_ids is not None:
            if not team_ids:
                return {"clusters": [], "services": [], "resource_targets": [],
                        "resource_candidates": []}
            placeholders = ",".join("?" for _ in team_ids)
            resource_clauses.append(
                f"(rb.team_id IN ({placeholders}) OR (rb.id IS NULL AND EXISTS ("
                "SELECT 1 FROM resource_bindings allowed "
                "JOIN deployment_targets allowed_target ON allowed_target.id = allowed.deployment_target_id "
                f"WHERE allowed_target.cluster_id = dc.cluster_id AND allowed.team_id IN ({placeholders}))))"
            )
            params.extend(sorted(team_ids) * 2)
        resource_where = "WHERE " + " AND ".join(resource_clauses) if resource_clauses else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT dc.id, dc.cluster_id, dc.namespace, dc.workload_kind, dc.workload_name,
                       dt.id AS deployment_target_id, dt.resource_type, rb.id AS binding_id,
                       s.id AS service_id, s.team_id, s.name AS service_name, s.active AS service_active,
                       t.name AS team_name, c.display_name AS cluster_name, c.environment, dc.deleted_at
                FROM discovery_candidates dc
                JOIN clusters c ON c.cluster_id = dc.cluster_id
                LEFT JOIN deployment_targets dt ON dt.candidate_id = dc.id
                LEFT JOIN resource_bindings rb ON rb.deployment_target_id = dt.id
                LEFT JOIN services s ON s.id = rb.service_id
                LEFT JOIN teams t ON t.id = s.team_id
                {resource_where}
                ORDER BY dc.cluster_id, dc.namespace, dc.workload_kind, dc.workload_name
                """,
                params,
            ).fetchall()
            if team_ids is None:
                cluster_rows = conn.execute(
                    "SELECT cluster_id, display_name, environment FROM clusters ORDER BY cluster_id",
                ).fetchall()
                service_rows = conn.execute(
                    "SELECT s.id, s.team_id, t.name AS team_name, s.name, s.active "
                    "FROM services s JOIN teams t ON t.id = s.team_id ORDER BY s.name, s.id",
                ).fetchall()
            else:
                placeholders = ",".join("?" for _ in team_ids)
                team_params = sorted(team_ids)
                cluster_rows = conn.execute(
                    "SELECT DISTINCT c.cluster_id, c.display_name, c.environment FROM clusters c "
                    "JOIN deployment_targets dt ON dt.cluster_id = c.cluster_id "
                    "JOIN resource_bindings rb ON rb.deployment_target_id = dt.id "
                    f"WHERE rb.team_id IN ({placeholders}) ORDER BY c.cluster_id",
                    team_params,
                ).fetchall()
                service_rows = conn.execute(
                    "SELECT s.id, s.team_id, t.name AS team_name, s.name, s.active "
                    "FROM services s JOIN teams t ON t.id = s.team_id "
                    f"WHERE s.team_id IN ({placeholders}) ORDER BY s.name, s.id",
                    team_params,
                ).fetchall()
            resource_targets = ResourceTargets.list_in(conn, team_ids=team_ids)
            resource_types = {item["type_revision"]: item for item in ResourceTypes.list_in(conn)}
        services = {
            str(row["id"]): {
                "id": str(row["id"]), "team_id": str(row["team_id"]),
                "team_name": str(row["team_name"]), "name": str(row["name"]),
                "active": bool(row["active"]),
            }
            for row in service_rows
        }
        clusters, cluster_availability = {}, {}
        for row in cluster_rows:
            cluster_id = str(row["cluster_id"])
            connector = status_by_cluster.get(cluster_id, {})
            clusters[cluster_id] = {
                "id": cluster_id, "name": str(row["display_name"]),
                "environment": str(row["environment"]),
                "runtime_status": str(connector.get("state", "offline")),
                "read_verification": str(connector.get("read_verification", "unverified")),
            }
            cluster_availability[cluster_id] = (
                "available" if clusters[cluster_id]["runtime_status"] == "online"
                and clusters[cluster_id]["read_verification"] == "verified" else "unavailable"
            )
        live_ids = {item["target_id"] for item in resource_targets}
        resource_candidates = []
        for row in rows:
            cluster_id = str(row["cluster_id"])
            service_id = row["service_id"]
            bound = row["binding_id"] is not None
            availability = (
                "unavailable" if row["deleted_at"] is not None
                else "unbound" if not bound
                else cluster_availability[cluster_id]
            )
            if row["deployment_target_id"] in live_ids:
                continue
            identity = {"cluster_id": cluster_id, "namespace": str(row["namespace"]),
                        "workload_kind": str(row["workload_kind"]), "workload_name": str(row["workload_name"])}
            resource_type = row["resource_type"] or (
                "k8s.deployment@1" if row["workload_kind"] == "Deployment" else None
            )
            registration = resource_types.get(resource_type)
            if registration is not None:
                try:
                    ResourceTypes.validate_identity(registration, identity)
                except ResourceTypeError:
                    resource_type = None
            else:
                resource_type = None
            resource_candidates.append({
                "candidate_id": str(row["id"]), "target_id": row["deployment_target_id"],
                "resource_type": resource_type, "identity": identity, "environment": str(row["environment"]),
                "service_id": str(service_id) if service_id is not None else None,
                "team_id": str(row["team_id"]) if row["team_id"] is not None else None,
                "context": {"team_name": row["team_name"], "service_name": row["service_name"],
                            "cluster_name": str(row["cluster_name"])},
                "binding_state": "bound" if bound else "unbound", "availability": availability,
            })
        workspace_targets = [item | {"availability": (
            cluster_availability.get(item["identity"].get("cluster_id"), "unavailable")
            if resource_types[item["resource_type"]]["location"] == "cluster" else "unknown"
        )} for item in resource_targets]
        return {
            "clusters": list(clusters.values()),
            "services": list(services.values()),
            "resource_targets": workspace_targets,
            "resource_candidates": resource_candidates,
        }

    def _connect(self) -> sqlite3.Connection:
        return self._database.connect()


def _observation_values(observation: DiscoveryObservation) -> tuple[str, str, str, str | None, str | None, str | None]:
    return (
        _required(observation.namespace, "namespace"),
        _required(observation.workload_kind, "workload_kind"),
        _required(observation.workload_name, "workload_name"),
        _optional(observation.service_name),
        _optional(observation.service_hint),
        _optional(observation.team_hint),
    )


def _required(value: str, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ResourceCatalogError("invalid_request", f"{field} is required")
    return value.strip()


def _optional(value: str | None) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def _active_service(conn: sqlite3.Connection, service_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM services WHERE id = ? AND active = 1", (_required(service_id, "service_id"),)).fetchone()
    if row is None:
        raise ResourceCatalogError("service_not_found", "Resource Binding requires an active Service")
    return row


def _binding_record(
    binding_id: str,
    target_id: str,
    service: sqlite3.Row,
    *,
    revision: int,
    actor_id: str,
    now: float,
) -> dict[str, object]:
    return {
        "id": binding_id,
        "deployment_target_id": target_id,
        "service_id": str(service["id"]),
        "team_id": str(service["team_id"]),
        "revision": revision,
        "confirmed_by": actor_id,
        "confirmed_at": now,
        "updated_at": now,
    }


def _binding_from_row(row: sqlite3.Row) -> dict[str, object]:
    return {
        "id": str(row["id"]),
        "deployment_target_id": str(row["deployment_target_id"]),
        "service_id": str(row["service_id"]),
        "team_id": str(row["team_id"]),
        "revision": int(row["revision"]),
        "confirmed_by": str(row["confirmed_by"]),
        "confirmed_at": float(row["confirmed_at"]),
        "updated_at": float(row["updated_at"]),
    }
