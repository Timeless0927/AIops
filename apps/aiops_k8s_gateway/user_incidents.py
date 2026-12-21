"""Gateway-owned creation of resource-bound User-origin Incidents."""

from __future__ import annotations

import sqlite3
from typing import Callable

from .incident import IncidentError
from .investigation_events import append_event
from .notification_requests import incident_notification_request, persist_notification_request_in


def create_user_incident_in(
    conn: sqlite3.Connection,
    *,
    problem_summary: str,
    resource: dict[str, object],
    team_ids: set[str] | None,
    now: float,
    id_factory: Callable[[str], str],
    execution: str = "dsh_explicit",
) -> tuple[str, str]:
    """Create a bound User-origin Incident and first Investigation in the caller's transaction."""
    if execution != "dsh_explicit":
        raise IncidentError("invalid_handoff", "Invalid Incident execution policy")
    row = conn.execute(
        """SELECT target.*, binding.id AS resource_binding_id, binding.service_id,
                  binding.team_id, binding.revision AS binding_revision, service.name AS service_name
           FROM deployment_targets target
           LEFT JOIN resource_bindings binding ON binding.deployment_target_id = target.id
           LEFT JOIN services service ON service.id = binding.service_id AND service.active = 1
           LEFT JOIN teams team ON team.id = binding.team_id AND team.active = 1
           WHERE target.id = ?""",
        (str(resource["deployment_target_id"]),),
    ).fetchone()
    if row is None:
        raise IncidentError("chat_scope_not_found", "Chat resource scope not found")
    if row["resource_binding_id"] is None or row["service_name"] is None:
        raise IncidentError("resource_not_bound", "Deployment Target is not bound to an active Service")
    if team_ids is not None and str(row["team_id"]) not in team_ids:
        raise IncidentError("chat_scope_not_found", "Chat resource scope not found")
    if row["resource_type"] != "k8s.deployment@1":
        raise IncidentError("resource_type_unsupported", "User-created Incidents require a K8s target")
    expected = {
        "deployment_target_id": str(row["id"]), "cluster_id": str(row["cluster_id"]),
        "namespace": str(row["namespace"]), "service_id": str(row["service_id"]),
        "service_name": str(row["service_name"]), "workload_kind": str(row["workload_kind"]),
        "workload_name": str(row["workload_name"]),
    }
    if resource != expected:
        raise IncidentError("chat_scope_changed", "Chat resource scope changed")
    incident_id, investigation_id = id_factory("incident"), id_factory("investigation")
    conn.execute(
        """INSERT INTO incidents (
               id, title, severity, status, created_at, updated_at, cluster_id, namespace,
               alertname, binding_status, correlation_key, deployment_target_id,
               resource_binding_id, binding_revision, service_id, team_id, workload_kind,
               workload_name, revision, origin
           ) VALUES (?, ?, 'medium', 'active', ?, ?, ?, ?, 'UserReport', 'bound', NULL,
                     ?, ?, ?, ?, ?, ?, ?, 1, 'user')""",
        (incident_id, problem_summary, now, now, row["cluster_id"], row["namespace"], row["id"],
         row["resource_binding_id"], row["binding_revision"], row["service_id"], row["team_id"],
         row["workload_kind"], row["workload_name"]),
    )
    conn.execute(
        "INSERT INTO investigations (id, incident_id, sequence, status, created_at, updated_at) VALUES (?, ?, 1, 'queued', ?, ?)",
        (investigation_id, incident_id, now, now),
    )
    append_event(
        conn, investigation_id=investigation_id, event_type="investigation.lifecycle",
        idempotency_key="lifecycle:queued", payload={"from": None, "to": "queued", "reason": "user_handoff"},
        actor_id=None, created_at=now,
    )
    from .investigation_routing import persist_handoff_in
    persist_handoff_in(conn, investigation_id=investigation_id,
                       deployment_target_id=str(resource["deployment_target_id"]),
                       native_id=id_factory("native"), now=now)
    request = incident_notification_request(conn, event_type="incident.opened", incident_id=incident_id, now=now)
    persist_notification_request_in(conn, request, now=now)
    return incident_id, investigation_id
