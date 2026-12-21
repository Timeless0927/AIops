"""Gateway-owned durable Investigation request persistence and pending state metrics."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Callable

from . import dsh_investigation_schema  # noqa: F401
from .gateway_db import GatewayDatabase, register_migrations
from .investigation_dispatch_schema import _SCHEMA, _SCHEMA_VERSION
from .investigation_retirement_schema import MIGRATIONS as _RETIREMENT_MIGRATIONS


register_migrations(((_SCHEMA_VERSION, _SCHEMA),))
register_migrations(_RETIREMENT_MIGRATIONS)


def persist_diagnosis_request(
    conn: sqlite3.Connection,
    *,
    request_id: str,
    investigation_id: str,
    now: float,
    ttl_seconds: float,
    routing_version: str = "legacy_v1",
) -> None:
    """Persist the request in the transaction that creates its Investigation."""
    conn.execute(
        """
        INSERT INTO diagnosis_requests (
            id, investigation_id, status, next_attempt_at, deadline_at, created_at, updated_at, routing_version
        ) VALUES (?, ?, 'pending', ?, ?, ?, ?, ?)
        """,
        (request_id, investigation_id, now, now + ttl_seconds, now, now, routing_version),
    )


class InvestigationDispatch:
    """Report pending request metrics across Investigation routes."""

    def __init__(
        self,
        database: GatewayDatabase | Path | str,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._database = database if isinstance(database, GatewayDatabase) else GatewayDatabase(database)
        self._clock = clock

    def metrics(self) -> str:
        now = self._clock()
        with self._database.connect() as conn:
            pending, oldest = conn.execute(
                "SELECT COUNT(*), MIN(created_at) FROM diagnosis_requests WHERE status = 'pending'"
            ).fetchone()
        return (
            "# HELP aiops_gateway_diagnosis_requests Current pending Diagnosis Requests\n"
            "# TYPE aiops_gateway_diagnosis_requests gauge\n"
            f"aiops_gateway_diagnosis_requests {int(pending)}\n"
            "# HELP aiops_gateway_diagnosis_request_oldest_age_seconds Age of the oldest pending Diagnosis Request\n"
            "# TYPE aiops_gateway_diagnosis_request_oldest_age_seconds gauge\n"
            f"aiops_gateway_diagnosis_request_oldest_age_seconds {max(0.0, now - float(oldest)) if oldest else 0.0:.1f}\n"
        )


def store_dsh_result_in(conn: sqlite3.Connection, *, request_id, outcome, result_json, result_hash, now):
    """Store a projected dsh result without legacy acceptance/error changes."""
    conn.execute("UPDATE diagnosis_requests SET status='accepted',outcome=?,result_json=?,result_hash=?,updated_at=? WHERE id=?",
                 (outcome, result_json, result_hash, now, request_id))


def has_unknown_request_in(conn: sqlite3.Connection, incident_id: str) -> bool:
    """An unresolved dispatch in any round blocks the Incident's next round."""
    return conn.execute(
        """SELECT 1 FROM diagnosis_requests r JOIN investigations i ON i.id=r.investigation_id
           WHERE i.incident_id=? AND COALESCE(r.outcome,'') NOT IN
               ('diagnosed','partial','needs_human','completed','failed') AND (
               r.status='accepted' OR (r.attempt_count>0 AND
                   (r.status!='rejected' OR r.attempt_count>1))) LIMIT 1""",
        (incident_id,),
    ).fetchone() is not None


def has_unknown_legacy_request_in(conn: sqlite3.Connection, incident_id: str) -> bool:
    """Legacy-only guard; dsh input terminals belong to their own receipt owner."""
    return conn.execute("""SELECT 1 FROM diagnosis_requests r JOIN investigations i ON i.id=r.investigation_id
        WHERE i.incident_id=? AND r.routing_version='legacy_v1' AND COALESCE(r.outcome,'') NOT IN
        ('diagnosed','partial','needs_human','completed','failed') AND (r.status='accepted' OR
        (r.attempt_count>0 AND (r.status!='rejected' OR r.attempt_count>1))) LIMIT 1""",
        (incident_id,)).fetchone() is not None


def latest_investigation_in(conn: sqlite3.Connection, incident_id: str) -> sqlite3.Row | None:
    """Keep missing/NULL accepted results and SQLite's malformed-JSON errors."""
    return conn.execute(
        """
        SELECT i.id, i.sequence, i.status, i.created_at, i.updated_at,
               json_extract(request.result_json, '$.provider_revision') AS model_revision
        FROM investigations i
        LEFT JOIN diagnosis_requests request
          ON request.investigation_id = i.id
         AND request.status = 'accepted' AND request.result_json IS NOT NULL
        WHERE i.incident_id = ? ORDER BY i.sequence DESC LIMIT 1
        """,
        (incident_id,),
    ).fetchone()


def latest_request_states_in(conn: sqlite3.Connection, incident_ids: list[str]) -> list[sqlite3.Row]:
    """Read one atomic latest-round request projection; caller owns its public shape."""
    ids = sorted(set(incident_ids))
    if not ids:
        return []
    placeholders = ",".join("?" for _ in ids)
    return conn.execute(
        f"""
        SELECT investigation.incident_id,
               EXISTS (SELECT 1 FROM dsh_investigations d WHERE d.investigation_id=investigation.id) AS is_dsh,
               CASE WHEN EXISTS (SELECT 1 FROM dsh_investigations d WHERE d.investigation_id=investigation.id)
                    THEN (SELECT json_extract(e.payload_json,'$.status') FROM investigation_events e
                          WHERE e.investigation_id=investigation.id AND e.event_type='diagnosis.output'
                          ORDER BY e.event_id DESC LIMIT 1)
                    ELSE request.outcome END AS diagnosis_outcome,
               judgment.evidence_gate_status
        FROM investigations investigation
        LEFT JOIN diagnosis_requests request
          ON request.investigation_id = investigation.id AND request.status = 'accepted'
        LEFT JOIN investigation_judgments judgment ON judgment.investigation_id = investigation.id
        WHERE investigation.incident_id IN ({placeholders})
          AND investigation.sequence = (
              SELECT MAX(latest.sequence) FROM investigations latest
              WHERE latest.incident_id = investigation.incident_id
          )
        """,
        ids,
    ).fetchall()


def has_dsh_request_in(conn: sqlite3.Connection, *, investigation_id=None, incident_id=None) -> bool:
    """Read persisted dsh routing, including request-free explicit Handoff links."""
    if (investigation_id is None) == (incident_id is None):
        raise ValueError("Specify exactly one Investigation or Incident")
    if investigation_id is not None:
        return conn.execute(
            """SELECT 1 FROM dsh_investigations WHERE investigation_id=?
               UNION ALL SELECT 1 FROM diagnosis_requests
               WHERE investigation_id=? AND routing_version='dsh_alert_v1' LIMIT 1""",
            (investigation_id, investigation_id),
        ).fetchone() is not None
    return conn.execute(
        """SELECT 1 FROM investigations i WHERE i.incident_id=? AND (
           EXISTS (SELECT 1 FROM dsh_investigations d WHERE d.investigation_id=i.id)
           OR EXISTS (SELECT 1 FROM diagnosis_requests r WHERE r.investigation_id=i.id
                      AND r.routing_version='dsh_alert_v1')) LIMIT 1""", (incident_id,),
    ).fetchone() is not None
