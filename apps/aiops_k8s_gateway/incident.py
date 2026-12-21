"""Gateway-owned Alert Signal, Incident and initial Investigation state."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Callable

from . import investigation_dispatch
from .connector_identity import ConnectorIdentity
from .evidence_decisions import project as project_evidence_decisions
from .gateway_db import GatewayDatabase, register_migrations
from .resource_authorization import ResourceAuthorization, ResourceReadError
from .incident_recovery import (
    project_recovery,
    resolve_due_recoveries,
)
from .incident_cycles import read_cycle_in
from .investigation_events import append_event, project_latest_diagnosis_statuses
from .resource_catalog import ResourceCatalog
from .recommendation_display import RecommendationDisplayError, project_in as project_recommendations_in
from .incident_signals import (
    AlertSignal as AlertSignal,
    IncidentError as IncidentError,
    IncidentSignals,
    incident_row,
    list_signals_in,
    visible_rows_in,
)

from .incident_schema import (
    MIGRATIONS as _INCIDENT_MIGRATIONS,
    _SCHEMA_VERSION,
    _SCHEMA,
    _LIFECYCLE_SCHEMA_VERSION,
    _LIFECYCLE_SCHEMA,
)

register_migrations(((_SCHEMA_VERSION, _SCHEMA),))
register_migrations(((_LIFECYCLE_SCHEMA_VERSION, _LIFECYCLE_SCHEMA),))
for _migration in _INCIDENT_MIGRATIONS[2:]:
    register_migrations((_migration,))

class IncidentService:
    """Correlates Alert Signals and projects actor-scoped Incident views."""

    def __init__(
        self,
        database: GatewayDatabase | Path | str,
        catalog: ResourceCatalog,
        connector_identity: ConnectorIdentity,
        *,
        clock: Callable[[], float] = time.time,
        id_factory: Callable[[str], str] | None = None,
        stabilization_seconds: float = 5 * 60,
        reopen_seconds: float = 24 * 60 * 60,
        diagnosis_request_ttl_seconds: float = 15 * 60,
        persist_alert_request_in: Callable | None = None,
        alert_sources=None,
    ) -> None:
        if stabilization_seconds < 0 or reopen_seconds < 0 or diagnosis_request_ttl_seconds <= 0:
            raise ValueError("Incident lifecycle windows must be non-negative and Diagnosis Request TTL must be positive")
        self._database = database if isinstance(database, GatewayDatabase) else GatewayDatabase(database)
        self._clock = clock
        self._id_factory = id_factory or (lambda prefix: f"{prefix}-{uuid.uuid4().hex}")
        self._signals = IncidentSignals(
            self._database, catalog, connector_identity, clock=clock,
            id_factory=self._id_factory, stabilization_seconds=stabilization_seconds,
            reopen_seconds=reopen_seconds, diagnosis_request_ttl_seconds=diagnosis_request_ttl_seconds,
            persist_alert_request_in=persist_alert_request_in,
            alert_sources=alert_sources,
        )

    def ingest(self, signal: AlertSignal, *, webhook_request_id: str | None = None, trusted_ingress: object = None) -> dict[str, object]:
        return self._signals.ingest(signal, webhook_request_id=webhook_request_id, trusted_ingress=trusted_ingress)

    def ingest_source(self, signals, *, verified_ingress, request_id):
        return self._signals.ingest_source(signals, verified_ingress=verified_ingress, request_id=request_id)

    def list_incidents(self, *, team_ids: set[str] | None) -> list[dict[str, object]]:
        with self._database.connect() as conn:
            resolve_due_recoveries(conn, self._clock())
            rows = visible_rows_in(conn, team_ids=team_ids)
            diagnosis_statuses = project_latest_diagnosis_statuses(
                conn, [str(row["id"]) for row in rows],
            )
        return [incident_row(row, diagnosis_statuses.get(str(row["id"]))) for row in rows]

    def reinvestigate(self, incident_id: str, *, session=None, idempotency_key: str | None = None) -> dict[str, object]:
        """Explicitly create the next Investigation after a terminal round."""
        now = self._clock()
        with self._database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            incident = conn.execute("SELECT * FROM incidents WHERE id = ?", (incident_id,)).fetchone()
            if incident is None:
                raise IncidentError("incident_not_found", "Incident was not found")
            try:
                ResourceAuthorization.authorize_user_read_in(conn, session, incident["deployment_target_id"], now=now)
            except ResourceReadError as exc:
                raise IncidentError(exc.code, str(exc)) from exc
            if idempotency_key:
                replay = conn.execute(
                    """
                    SELECT i.id, i.incident_id, i.sequence, i.status
                    FROM investigation_events e JOIN investigations i ON i.id = e.investigation_id
                    WHERE i.incident_id = ? AND e.idempotency_key = ?
                    """,
                    (incident_id, f"reinvestigate:{idempotency_key}"),
                ).fetchone()
                if replay is not None:
                    return dict(replay)
            from .investigation_routing import persist_handoff_in
            from .dsh_investigations import DshInvestigations
            latest = conn.execute(
                "SELECT sequence, status FROM investigations WHERE incident_id = ? ORDER BY sequence DESC LIMIT 1",
                (incident_id,),
            ).fetchone()
            if conn.execute(
                "SELECT 1 FROM investigations WHERE incident_id=? AND status IN ('queued','running','paused','human_led')",
                (incident_id,),
            ).fetchone() is not None:
                raise IncidentError("investigation_active", "Incident already has an active Investigation")
            # Cancellation/expiry cannot disprove a previous dispatch. A later 4xx
            # cannot clear an earlier unknown attempt; only the first rejection can.
            if investigation_dispatch.has_unknown_legacy_request_in(conn, incident_id):
                raise IncidentError("diagnosis_outcome_unknown", "Legacy Diagnosis execution has no known terminal outcome")
            if DshInvestigations.has_unresolved_in(conn, incident_id):
                raise IncidentError("diagnosis_outcome_unknown", "An Investigation input has no known terminal outcome")
            target = ResourceCatalog.read_target_in(conn, incident["deployment_target_id"])
            if (incident["binding_status"] != "bound" or target is None or target["workload_kind"] != "Deployment"
                or not all(target[key] == incident[column] for key, column in (
                    ("deployment_target_id", "deployment_target_id"), ("binding_id", "resource_binding_id"),
                    ("binding_revision", "binding_revision"), ("team_id", "team_id"), ("service_id", "service_id"),
                    ("cluster_id", "cluster_id"), ("namespace", "namespace"), ("workload_kind", "workload_kind"),
                    ("workload_name", "workload_name"),
                ))):
                raise IncidentError("scope_changed", "New Investigation requires the original, currently bound Deployment")
            if read_cycle_in(conn, incident_id) is None:
                raise IncidentError("scope_changed", "New Investigation requires a known Incident cycle")
            sequence = int(latest["sequence"]) + 1 if latest is not None else 1
            investigation_id = self._id_factory("investigation")
            conn.execute(
                "INSERT INTO investigations (id, incident_id, sequence, status, created_at, updated_at) VALUES (?, ?, ?, 'queued', ?, ?)",
                (investigation_id, incident_id, sequence, now, now),
            )
            append_event(
                conn,
                investigation_id=investigation_id,
                event_type="investigation.lifecycle",
                idempotency_key=f"reinvestigate:{idempotency_key or investigation_id}",
                payload={"from": None, "to": "queued", "reason": "reinvestigate"},
                created_at=now,
            )
            persist_handoff_in(conn, investigation_id=investigation_id,
                               deployment_target_id=target["deployment_target_id"],
                               native_id=self._id_factory("native"), now=now, user_id=session.actor.actor_id)
            conn.commit()
        return {"id": investigation_id, "incident_id": incident_id, "sequence": sequence, "status": "queued"}

    def workbench(
        self,
        incident_id: str,
        *,
        team_ids: set[str] | None,
        actor_capabilities: list[str],
        viewer_session=None,
    ) -> dict[str, object] | None:
        with self._database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            now = self._clock()
            resolve_due_recoveries(conn, now)
            rows = visible_rows_in(conn, team_ids=team_ids, incident_id=incident_id)
            if not rows:
                return None
            row = rows[0]
            signals = list_signals_in(conn, incident_id)
            investigation = investigation_dispatch.latest_investigation_in(conn, incident_id)
            recovery = conn.execute(
                "SELECT * FROM recovery_observations WHERE incident_id = ? ORDER BY observed_at DESC, rowid DESC LIMIT 1",
                (incident_id,),
            ).fetchone()
            event_cursor = int(
                conn.execute(
                    "SELECT COALESCE(MAX(event_id), 0) FROM investigation_events WHERE investigation_id = ?",
                    (investigation["id"],) if investigation is not None else ("",),
                ).fetchone()[0]
            )
            try:
                decisions = project_evidence_decisions(
                    conn,
                    str(investigation["id"]) if investigation is not None else None,
                    now=now,
                )
                decisions["recommended_actions"] = project_recommendations_in(
                    conn, investigation_id=str(investigation["id"]) if investigation is not None else None,
                    actions=decisions["recommended_actions"], viewer_session=viewer_session, now=now,
                )
            except RecommendationDisplayError as exc:
                message = "Authentication required" if exc.code == "unauthorized" else "Recommendation display unavailable"
                raise IncidentError(exc.code, message) from exc
            except Exception as exc:
                raise IncidentError("recommendation_display_failed", "Recommendation display unavailable") from exc
            diagnosis_status = project_latest_diagnosis_statuses(conn, [incident_id]).get(incident_id)
        incident = incident_row(row, diagnosis_status)
        snapshot: dict[str, object] = {
            "incident": incident,
            "resource_context": {
                "cluster_id": str(row["cluster_id"]),
                "cluster_name": str(row["cluster_name"]),
                "environment": str(row["environment"]),
                "runtime_status": str(row["runtime_status"]),
                "namespace": str(row["namespace"]),
                "workload_kind": row["workload_kind"],
                "workload_name": row["workload_name"],
                "deployment_target_id": row["deployment_target_id"],
                "service_id": row["current_service_id"],
                "service_name": row["service_name"],
                "team_id": row["current_team_id"],
                "resource_binding_id": row["resource_binding_id"],
                "binding_revision": row["current_binding_revision"],
            },
            "alert_signals": [dict(signal) for signal in signals],
            "investigation": dict(investigation) if investigation is not None else None,
            **decisions,
            "recovery_observation": project_recovery(recovery) if recovery is not None else None,
            "responsibility": {
                "status": "assigned" if row["current_team_id"] else "unassigned",
                "team_id": row["current_team_id"],
                "team_name": row["team_name"],
            },
            "actor_capabilities": sorted(set(actor_capabilities)),
            "event_cursor": event_cursor,
        }
        snapshot["snapshot_revision"] = _snapshot_revision(snapshot)
        return snapshot

    def team_ids_for_actor(self, actor_id: str) -> set[str]:
        with self._database.connect() as conn:
            return self.team_ids_for_actor_in(conn, actor_id)

    @staticmethod
    def team_ids_for_actor_in(conn, actor_id: str) -> set[str]:
        rows = conn.execute(
            "SELECT rb.scope_id FROM role_bindings rb JOIN team_memberships tm ON tm.user_id=rb.user_id AND tm.team_id=rb.scope_id AND tm.active=1 "
            "JOIN teams t ON t.id=tm.team_id AND t.active=1 WHERE rb.user_id=? AND rb.role='sre' AND rb.active=1",
            (actor_id,),
        )
        return {str(row["scope_id"]) for row in rows}

    def planning_facts(
        self, incident_id: str, *, team_ids: set[str] | None,
        desired_outcome: object = None,
    ) -> dict[str, object] | None:
        with self._database.connect() as conn:
            return self.planning_facts_in(conn,incident_id,team_ids=team_ids,desired_outcome=desired_outcome)

    def planning_facts_in(self, conn, incident_id, *, team_ids, desired_outcome=None):
        """Read current planning facts on the caller-owned authorization transaction."""
        rows = visible_rows_in(conn,team_ids=team_ids,incident_id=incident_id)
        if not rows:
            return None
        row = rows[0]
        incident = incident_row(row)
        resource = dict(row)
        resource.update(service_id=row["current_service_id"],team_id=row["current_team_id"],
                        binding_revision=row["current_binding_revision"])
        investigation = conn.execute("SELECT id FROM investigations WHERE incident_id=? ORDER BY sequence DESC LIMIT 1",(incident_id,)).fetchone()
        snapshot = project_evidence_decisions(conn,investigation[0] if investigation else None,now=self._clock())
        incident_keys = ("id", "title", "severity", "status", "lifecycle_state", "binding_status", "evidence_revision")
        resource_keys = (
            "cluster_id", "environment", "runtime_status", "namespace", "workload_kind", "workload_name",
            "deployment_target_id", "service_id", "team_id", "resource_binding_id", "binding_revision",
        )
        evidence = [
            {key: step.get(key) for key in ("id", "purpose", "source", "scope", "state", "evidence_references")}
            for step in snapshot.get("evidence_steps", [])
            if isinstance(step, dict)
        ]
        matched_intents = {
            action.get("change_intent")
            for action in snapshot.get("recommended_actions", [])
            if isinstance(action, dict)
            and isinstance(desired_outcome, str)
            and action.get("summary") == desired_outcome
            and action.get("change_intent") in {"generic", "controlled_restart"}
        }
        return {
            "incident": {key: incident.get(key) for key in incident_keys},
            "resource": {key: resource.get(key) for key in resource_keys},
            "evidence_steps": evidence,
            "change_intent": matched_intents.pop() if len(matched_intents) == 1 else "generic",
        }

    def reconcile_due(self) -> int:
        with self._database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            return resolve_due_recoveries(conn, self._clock())




def _snapshot_revision(snapshot: dict[str, object]) -> str:
    encoded = json.dumps(snapshot, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()[:16]
