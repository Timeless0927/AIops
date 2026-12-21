"""Incident Module: Alert Signal ingestion, correlation and shared Incident projection."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Callable

from aiops.contracts.alert_sources import AlertSourceError, canonical, digest, normalized_digest
from . import alert_source_schema as _source_schema  # noqa: F401 - register before any signal access
from .connector_identity import ConnectorIdentity
from .gateway_db import GatewayDatabase
from .incident_recovery import cancel_recovery, resolve_due_recoveries, start_recovery_if_ready
from .investigation_events import append_event, project_latest_diagnosis_statuses
from .notification_requests import incident_notification_request, persist_notification_request_in
from .resource_catalog import ResourceCatalog

_SEVERITY_RANK = {"low": 0, "medium": 1, "high": 2, "critical": 3}

@dataclass(frozen=True)
class AlertSignal:
    fingerprint: str
    alertname: str
    status: str
    severity: str
    cluster_id: str
    namespace: str
    summary: str = ""
    workload_kind: str | None = None
    workload_name: str | None = None
    service_hint: str | None = None
    started_at: str | None = None

class IncidentError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message

class IncidentSignals:
    """Own the complete signal write transaction and its original projection snapshot."""

    def __init__(
        self, database: GatewayDatabase, catalog: ResourceCatalog,
        connector_identity: ConnectorIdentity, *, clock: Callable[[], float],
        id_factory: Callable[[str], str], stabilization_seconds: float,
        reopen_seconds: float, diagnosis_request_ttl_seconds: float,
        persist_alert_request_in: Callable | None, alert_sources=None,
    ) -> None:
        self._database = database
        self._catalog = catalog
        self._connector_identity = connector_identity
        self._clock = clock
        self._id_factory = id_factory
        self._stabilization_seconds = stabilization_seconds
        self._reopen_seconds = reopen_seconds
        self._diagnosis_request_ttl_seconds = diagnosis_request_ttl_seconds
        if persist_alert_request_in is None:
            from .investigation_routing import persist_alert_request_in
        self._persist_alert_request = persist_alert_request_in
        self._sources = alert_sources

    def ingest(self, signal: AlertSignal, *, webhook_request_id: str | None = None, trusted_ingress: object = None) -> dict[str, object]:
        signal = _validated(signal)
        webhook_request_id = _optional(webhook_request_id, 128)
        now = self._clock()
        with self._database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            resolve_due_recoveries(conn, now)
            existing_signal = conn.execute(
                """
                SELECT a.*, i.status AS incident_status, i.resolved_at
                FROM alert_signals a JOIN incidents i ON i.id = a.incident_id
                WHERE a.cluster_id = ? AND a.fingerprint = ? AND a.source_id IS NULL
                ORDER BY a.created_at DESC, a.rowid DESC LIMIT 1
                """,
                (signal.cluster_id, signal.fingerprint),
            ).fetchone()
            result = self._ingest_in(conn, signal, now, webhook_request_id, trusted_ingress,
                                     existing_signal, None, None)
            if not result["accepted"]:
                conn.rollback()
                return result
            conn.commit()
        project = result.pop("_project_after_commit", None)
        if project is not None:
            result["incident"] = self._incident(project)
        return result

    def _resource_in(self, conn, signal):
        return self._catalog.resolve_alert_resource_in(
            conn, cluster_id=signal.cluster_id, namespace=signal.namespace,
            workload_kind=signal.workload_kind, workload_name=signal.workload_name,
            service_hint=signal.service_hint,
        )

    def _ingest_in(self, conn, signal, now, webhook_request_id, trusted_ingress,
                   existing_signal, resource, correlation_key, source_id=None):
        if not self._connector_identity.is_cluster_registered_in(conn, signal.cluster_id):
            raise IncidentError("cluster_not_registered", "Alert Signal requires a registered Cluster")
        if existing_signal is not None:
            if str(existing_signal["alertname"]) != signal.alertname:
                raise IncidentError("fingerprint_conflict", "Alertmanager fingerprint is already used by another Alert Signal")
            if existing_signal["incident_status"] == "active" or signal.status == "recovered":
                result = self._update_signal(
                    conn, existing_signal, signal, now, webhook_request_id
                )
                return result
            resolved_at = float(existing_signal["resolved_at"])
            if now <= resolved_at + self._reopen_seconds:
                self._reopen_incident(conn, str(existing_signal["incident_id"]), now)
                result = self._update_signal(
                    conn, existing_signal, signal, now, webhook_request_id
                )
                return result
        if signal.status == "recovered":
            return {"accepted": False, "reason": "unknown_fingerprint"}

        if source_id is None:
            resource = self._resource_in(conn, signal)
            correlation_key = _correlation_key(signal, resource)
        incident = conn.execute(
            """
            SELECT * FROM incidents
            WHERE correlation_key = ?
              AND (status = 'active' OR (status = 'resolved' AND resolved_at >= ?))
            ORDER BY CASE status WHEN 'active' THEN 0 ELSE 1 END, resolved_at DESC
            LIMIT 1
            """,
            (correlation_key, now - self._reopen_seconds),
        ).fetchone()
        created = incident is None
        if created:
            incident_id = self._id_factory("incident")
            binding_status = "bound" if resource else "unbound"
            conn.execute(
                """
                INSERT INTO incidents (
                    id, title, severity, status, created_at, updated_at,
                    cluster_id, namespace, alertname, binding_status, correlation_key,
                    deployment_target_id, resource_binding_id, binding_revision,
                    service_id, team_id, workload_kind, workload_name, revision
                ) VALUES (?, ?, ?, 'active', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                """,
                (
                    incident_id,
                    _title(signal, resource),
                    signal.severity,
                    now,
                    now,
                    signal.cluster_id,
                    signal.namespace,
                    signal.alertname,
                    binding_status,
                    correlation_key,
                    resource.get("deployment_target_id") if resource else None,
                    resource.get("resource_binding_id") if resource else None,
                    resource.get("binding_revision") if resource else None,
                    resource.get("service_id") if resource else None,
                    resource.get("team_id") if resource else None,
                    resource.get("workload_kind") if resource else signal.workload_kind,
                    resource.get("workload_name") if resource else signal.workload_name,
                ),
            )
            investigation_id = self._id_factory("investigation")
            conn.execute(
                "INSERT INTO investigations (id, incident_id, sequence, status, created_at, updated_at) VALUES (?, ?, 1, 'queued', ?, ?)",
                (investigation_id, incident_id, now, now),
            )
            append_event(
                conn,
                investigation_id=investigation_id,
                event_type="investigation.lifecycle",
                idempotency_key="lifecycle:queued",
                payload={"from": None, "to": "queued", "reason": "alert_signal"},
                created_at=now,
            )
            self._persist_alert_request(
                conn,
                request_id=self._id_factory("diagnosis-request"),
                investigation_id=investigation_id,
                now=now,
                ttl_seconds=self._diagnosis_request_ttl_seconds,
                trusted_ingress=trusted_ingress,
            )
        else:
            incident_id = str(incident["id"])
            if incident["status"] == "resolved":
                self._reopen_incident(conn, incident_id, now)
            self._update_incident_severity(conn, incident_id, str(incident["severity"]), signal.severity, now)
        conn.execute(
            """
            INSERT INTO alert_signals (
                id, incident_id, cluster_id, fingerprint, alertname, status,
                severity, summary, workload_kind, workload_name, started_at, created_at,
                updated_at, firing_webhook_request_id, recovered_webhook_request_id, source_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                self._id_factory("signal"),
                incident_id,
                signal.cluster_id,
                signal.fingerprint,
                signal.alertname,
                signal.status,
                signal.severity,
                signal.summary,
                signal.workload_kind,
                signal.workload_name,
                signal.started_at,
                now,
                now,
                webhook_request_id,
                None,
                source_id,
            ),
        )
        if not created:
            cancel_recovery(conn, incident_id, now)
        if created:
            request = incident_notification_request(conn, event_type="incident.opened", incident_id=incident_id, now=now)
            persist_notification_request_in(conn, request, now=now)
        return {"accepted": True, "created": created, "_project_after_commit": incident_id}

    def ingest_source(self, signals, *, verified_ingress, request_id):
        """Accept an exact authenticated batch; all reception/business writes share one transaction."""
        if self._sources is None:
            raise AlertSourceError("source_unavailable", "Source receiver is not configured")
        batch_digest = normalized_digest(signals)
        with self._database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            proof = self._sources.proof_in(conn, verified_ingress, normalized_digest=batch_digest)
            if request_id != proof["request_id"]:
                raise AlertSourceError("untrusted_ingress", "Request association mismatch")
            receipts = [self._source_signal_in(conn, signal, proof) for signal in signals]
        return {"ok": True, "request_id": request_id, "receipts": receipts}

    def _source_signal_in(self, conn, normalized, proof):
        source_id = proof["source_id"]
        event_id = digest({"source_id": source_id, "signal": normalized.document()})
        previous = self._sources.receipt_in(conn, event_id)
        if previous is not None:
            return previous
        values = normalized.document()
        values.pop("ends_at")
        signal = _validated(AlertSignal(**values))
        resource = self._resource_in(conn, signal)
        self._sources.validate_signal_scope_in(conn, proof["config"], signal, resource)
        identity = canonical({"alertname": signal.alertname, "cluster": signal.cluster_id,
                              "namespace": signal.namespace, "kind": signal.workload_kind,
                              "name": signal.workload_name,
                              "target": resource["deployment_target_id"] if resource else None}).decode()
        head = conn.execute("SELECT * FROM alert_signal_heads WHERE source_id=? AND fingerprint=?",
                            (source_id, signal.fingerprint)).fetchone()
        disposition = "accepted"
        incident_id = None
        created = False
        if head is not None:
            if head["identity_json"] != identity:
                raise AlertSourceError("fingerprint_conflict", "Source signal identity changed")
            if signal.started_at < head["started_at"]:
                disposition = "stale"
            elif signal.started_at == head["started_at"] and head["status"] == "recovered":
                disposition = "terminal"
        if disposition == "accepted":
            now = self._clock()
            existing = conn.execute(
                """SELECT a.*, i.status AS incident_status,i.resolved_at FROM alert_signals a
                   JOIN incidents i ON i.id=a.incident_id WHERE a.id=?""",
                (head["signal_id"],),
            ).fetchone() if head is not None and head["signal_id"] is not None else None
            # Preserve unknown resolved high water without inventing an Incident.
            if existing is None and signal.status == "recovered":
                disposition, signal_id = "unknown_recovered", None
            else:
                resolve_due_recoveries(conn, now)
                # Refresh lifecycle after stabilization before deciding whether to reopen.
                if existing is not None:
                    existing = conn.execute(
                        "SELECT a.*,i.status AS incident_status,i.resolved_at FROM alert_signals a "
                        "JOIN incidents i ON i.id=a.incident_id WHERE a.id=?", (existing["id"],),
                    ).fetchone()
                key = _correlation_key(signal, resource)
                if resource is None:
                    key = f"source:{source_id}|{key}"
                result = self._ingest_in(conn, signal, now, proof["request_id"], None,
                                         existing, resource, key, source_id)
                created = result.get("created", False)
                incident_id = result.pop("_project_after_commit", None) or result["incident"]["id"]
                signal_id = conn.execute(
                    "SELECT id FROM alert_signals WHERE source_id=? AND fingerprint=? ORDER BY rowid DESC LIMIT 1",
                    (source_id, signal.fingerprint),
                ).fetchone()[0]
            conn.execute(
                """INSERT INTO alert_signal_heads VALUES (?,?,?,?,?,?)
                   ON CONFLICT(source_id,fingerprint) DO UPDATE SET
                   started_at=excluded.started_at,status=excluded.status,signal_id=excluded.signal_id""",
                (source_id, signal.fingerprint, identity, signal.started_at, signal.status, signal_id),
            )
        receipt = {"event_id": event_id, "source_id": source_id, "auth_revision": proof["auth_revision"],
                   "proof_ref": proof["proof_ref"], "request_id": proof["request_id"],
                   "disposition": disposition, "incident_id": incident_id}
        self._sources.record_receipt_in(conn, proof, receipt)
        if created and self._persist_alert_request is not None:
            from .investigation_routing import bind_alert_trigger_in
            investigation = conn.execute("SELECT id FROM investigations WHERE incident_id=? AND sequence=1",
                                         (incident_id,)).fetchone()
            bind_alert_trigger_in(conn, investigation[0], event_id=event_id, proof=proof, signal=normalized)
        return receipt

    def _update_signal(
        self, conn: sqlite3.Connection, existing: sqlite3.Row, signal: AlertSignal,
        now: float, webhook_request_id: str | None,
    ) -> dict[str, object]:
        incident_id = str(existing["incident_id"])
        previous_status = str(existing["status"])
        firing_request_id = webhook_request_id if signal.status == "firing" else existing["firing_webhook_request_id"]
        recovered_request_id = webhook_request_id if signal.status == "recovered" else existing["recovered_webhook_request_id"]
        conn.execute(
            """
            UPDATE alert_signals
            SET status = ?, severity = ?, summary = ?, workload_kind = ?, workload_name = ?,
                started_at = ?, updated_at = ?, firing_webhook_request_id = ?,
                recovered_webhook_request_id = ?
            WHERE id = ?
            """,
            (
                signal.status,
                signal.severity,
                signal.summary,
                signal.workload_kind,
                signal.workload_name,
                signal.started_at,
                now,
                firing_request_id,
                recovered_request_id,
                existing["id"],
            ),
        )
        incident = conn.execute("SELECT severity FROM incidents WHERE id = ?", (incident_id,)).fetchone()
        previous_severity = str(incident["severity"])
        self._update_incident_severity(conn, incident_id, previous_severity, signal.severity, now)
        if previous_status == "recovered" and signal.status == "firing":
            cancel_recovery(conn, incident_id, now)
        elif previous_status == "firing" and signal.status == "recovered":
            start_recovery_if_ready(
                conn,
                incident_id,
                now,
                stabilization_seconds=self._stabilization_seconds,
                id_factory=self._id_factory,
                resolved_webhook_request_id=recovered_request_id,
            )
        return {"accepted": True, "created": False, "incident": incident_in(conn, incident_id)}

    def _update_incident_severity(
        self, conn: sqlite3.Connection, incident_id: str, previous_severity: str, signal_severity: str, now: float
    ) -> None:
        severity = _max_severity(previous_severity, signal_severity)
        conn.execute(
            "UPDATE incidents SET severity = ?, updated_at = ?, revision = revision + 1 WHERE id = ?",
            (severity, now, incident_id),
        )
        if severity != previous_severity:
            request = incident_notification_request(
                conn, event_type="incident.severity_changed", incident_id=incident_id,
                now=now, previous_severity=previous_severity,
            )
            persist_notification_request_in(conn, request, now=now)

    def _reopen_incident(self, conn: sqlite3.Connection, incident_id: str, now: float) -> None:
        changed = conn.execute(
            "UPDATE incidents SET status = 'active', lifecycle_state = 'reopened', resolved_at = NULL, reopened_at = ?, updated_at = ?, revision = revision + 1, cycle_id=COALESCE(cycle_id,0)+1 WHERE id = ? AND status='resolved'",
            (now, now, incident_id),
        ).rowcount
        if not changed:
            return
        request = incident_notification_request(
            conn, event_type="incident.reopened", incident_id=incident_id, now=now,
        )
        persist_notification_request_in(conn, request, now=now)

    def _incident(self, incident_id: str) -> dict[str, object]:
        with self._database.connect() as conn:
            return incident_in(conn, incident_id)


def list_signals_in(conn: sqlite3.Connection, incident_id: str) -> list[sqlite3.Row]:
    signals = conn.execute(
        """
        SELECT fingerprint, alertname, status, severity, summary,
               workload_kind, workload_name, started_at, created_at, updated_at,
               firing_webhook_request_id, recovered_webhook_request_id
        FROM alert_signals WHERE incident_id = ?
        ORDER BY created_at, id LIMIT 100
        """,
        (incident_id,),
    ).fetchall()
    return signals

def incident_in(conn: sqlite3.Connection, incident_id: str) -> dict[str, object]:
    row = visible_rows_in(conn, team_ids=None, incident_id=incident_id)[0]
    diagnosis_status = project_latest_diagnosis_statuses(conn, [incident_id]).get(incident_id)
    return incident_row(row, diagnosis_status)

def visible_rows_in(
    conn: sqlite3.Connection,
    *,
    team_ids: set[str] | None,
    incident_id: str | None = None,
) -> list[sqlite3.Row]:
    clauses: list[str] = []
    params: list[object] = []
    if incident_id is not None:
        clauses.append("i.id = ?")
        params.append(incident_id)
    if team_ids is not None:
        if team_ids:
            placeholders = ",".join("?" for _ in team_ids)
            clauses.append(f"(COALESCE(rb.team_id, i.team_id) IS NULL OR COALESCE(rb.team_id, i.team_id) IN ({placeholders}))")
            params.extend(sorted(team_ids))
        else:
            clauses.append("COALESCE(rb.team_id, i.team_id) IS NULL")
    where = "WHERE " + " AND ".join(clauses) if clauses else ""
    return conn.execute(
        f"""
        SELECT i.*, c.display_name AS cluster_name, c.environment, c.runtime_status,
               COALESCE(rb.service_id, i.service_id) AS current_service_id,
               COALESCE(rb.team_id, i.team_id) AS current_team_id,
               COALESCE(rb.revision, i.binding_revision) AS current_binding_revision,
               s.name AS service_name, t.name AS team_name,
               (SELECT COUNT(*) FROM alert_signals a WHERE a.incident_id = i.id) AS signal_count
        FROM incidents i
        JOIN clusters c ON c.cluster_id = i.cluster_id
        LEFT JOIN resource_bindings rb ON rb.id = i.resource_binding_id
        LEFT JOIN services s ON s.id = COALESCE(rb.service_id, i.service_id)
        LEFT JOIN teams t ON t.id = COALESCE(rb.team_id, i.team_id)
        {where}
        ORDER BY CASE i.status WHEN 'active' THEN 0 ELSE 1 END, i.updated_at DESC, i.id
        """,
        params,
    ).fetchall()

def _validated(signal: AlertSignal) -> AlertSignal:
    values = {
        "fingerprint": _text(signal.fingerprint, "fingerprint", 256),
        "alertname": _text(signal.alertname, "alertname", 200),
        "cluster_id": _text(signal.cluster_id, "cluster_id", 200),
        "namespace": _text(signal.namespace, "namespace", 253),
        "summary": _optional(signal.summary, 2000) or "",
        "workload_kind": _optional(signal.workload_kind, 100),
        "workload_name": _optional(signal.workload_name, 253),
        "service_hint": _optional(signal.service_hint, 253),
        "started_at": _optional(signal.started_at, 100),
    }
    if signal.status not in {"firing", "recovered"}:
        raise IncidentError("invalid_alert_signal", "status must be firing or recovered")
    if signal.severity not in _SEVERITY_RANK:
        raise IncidentError("invalid_alert_signal", "severity is invalid")
    return AlertSignal(status=signal.status, severity=signal.severity, **values)


def _text(value: str, field: str, limit: int) -> str:
    normalized = value.strip() if isinstance(value, str) else ""
    if not normalized or len(normalized) > limit:
        raise IncidentError("invalid_alert_signal", f"{field} is required and must not exceed {limit} characters")
    return normalized


def _optional(value: str | None, limit: int) -> str | None:
    normalized = value.strip() if isinstance(value, str) else ""
    if len(normalized) > limit or (normalized and not normalized.isprintable()):
        raise IncidentError("invalid_alert_signal", f"Alert Signal field must not exceed {limit} characters")
    return normalized or None


def _correlation_key(signal: AlertSignal, resource: dict[str, object] | None) -> str:
    if resource:
        identity = f"target:{resource['deployment_target_id']}"
    elif signal.workload_name:
        identity = f"workload:{signal.cluster_id}:{signal.namespace}:{signal.workload_kind or 'Workload'}:{signal.workload_name}"
    else:
        identity = f"fingerprint:{signal.cluster_id}:{signal.fingerprint}"
    return f"{identity}|alert:{signal.alertname}"


def _title(signal: AlertSignal, resource: dict[str, object] | None) -> str:
    target = resource.get("service_name") if resource else signal.workload_name
    return f"{signal.alertname} - {target}" if target else signal.alertname


def _max_severity(left: str, right: str) -> str:
    return left if _SEVERITY_RANK[left] >= _SEVERITY_RANK[right] else right

def incident_row(
    row: sqlite3.Row,
    diagnosis_status: dict[str, object] | None = None,
) -> dict[str, object]:
    diagnosis_status = diagnosis_status or {}
    return {
        "id": str(row["id"]),
        "title": str(row["title"]),
        "severity": str(row["severity"]),
        "status": str(row["status"]),
        "lifecycle_state": str(row["lifecycle_state"]),
        "binding_status": str(row["binding_status"]),
        "origin": str(row["origin"]),
        "revision": int(row['revision']),
        "manual_resolution_id": row['manual_resolution_id'],
        "resolution_revision": row['resolution_revision'],
        "cluster_id": str(row["cluster_id"]),
        "cluster_name": str(row["cluster_name"]),
        "environment": str(row["environment"]),
        "namespace": str(row["namespace"]),
        "alertname": str(row["alertname"]),
        "workload_name": row["workload_name"],
        "service_name": row["service_name"],
        "team_name": row["team_name"],
        "signal_count": int(row["signal_count"]),
        "diagnosis_outcome": diagnosis_status.get("diagnosis_outcome"),
        "evidence_gate_status": diagnosis_status.get("evidence_gate_status"),
        "evidence_revision": int(row["evidence_revision"]),
        "resolved_at": float(row["resolved_at"]) if row["resolved_at"] is not None else None,
        "reopened_at": float(row["reopened_at"]) if row["reopened_at"] is not None else None,
        "created_at": float(row["created_at"]),
        "updated_at": float(row["updated_at"]),
    }
