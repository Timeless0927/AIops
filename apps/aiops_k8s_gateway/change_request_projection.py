"""Read projection for one persisted Change Request aggregate."""

from __future__ import annotations

import json
import sqlite3
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .kubernetes_change_validation import KubernetesChangeValidation


class ChangeRequestProjectionError(ValueError):
    pass


def planning_submission(row):
    return {key: row[key] for key in (
        "input_id", "change_request_id", "action", "admission", "model_revision", "error_code")}


def latest_planning_in(conn, request_id):
    row = conn.execute(
        "SELECT * FROM dsh_change_planning_inputs WHERE change_request_id=? ORDER BY generation DESC LIMIT 1",
        (request_id,),
    ).fetchone()
    return dict(row) if row else None


def planning_view(row, phase, latest):
    legacy = row["planning_engine"] == "legacy_v1"
    pending = latest and not latest["settled"] and latest["admission"] in {"reserved", "submitted"}
    return {
        "engine": "diagnosis" if legacy else "dsh",
        "execution": None if legacy else latest["execution"] if latest else "not_started",
        "latest_submission": planning_submission(latest) if latest else None,
        "result_projected": None if legacy else bool(latest and latest["projected"]),
        "error_code": ("legacy_planning_read_only" if phase["status"] in {"planning", "needs_input"}
                       or phase["approval_status"] == "expired" else None) if legacy else latest["error_code"] if latest else None,
        "allowed_actions": [], "poll_after_ms": 1000 if pending else None,
    }


def project_change_request_in(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    validation: KubernetesChangeValidation | None,
) -> dict[str, object]:
    phase = conn.execute(
        "SELECT * FROM change_plan_phases WHERE change_request_id = ? ORDER BY sequence DESC LIMIT 1",
        (row["id"],),
    ).fetchone()
    if phase is None:
        raise ChangeRequestProjectionError("Change Request has no active Phase")
    revisions = conn.execute(
        "SELECT * FROM change_plan_revisions WHERE change_request_id = ? ORDER BY revision",
        (row["id"],),
    ).fetchall()
    events = conn.execute(
        "SELECT * FROM change_request_events WHERE change_request_id = ? ORDER BY event_id",
        (row["id"],),
    ).fetchall()
    projected_revisions = [_revision(conn, item, validation) for item in revisions]
    active = next(
        (item for item in reversed(projected_revisions) if item["status"] != "superseded"),
        None,
    )
    phase_status = str(
        phase["availability_status"] or phase["reconciliation_status"]
        or phase["orchestration_status"]
        or phase["execution_status"] or phase["approval_status"] or phase["status"]
    )
    return {
        "id": str(row["id"]),
        "incident_id": str(row["incident_id"]),
        "submitted_by": str(row["actor_id"]),
        "desired_outcome": str(row["desired_outcome"]),
        "context": str(row["context"]),
        "planning": planning_view(row, phase, latest_planning_in(conn, row["id"])),
        "status": phase_status,
        "active_phase": {
            "id": str(phase["id"]),
            "sequence": int(phase["sequence"]),
            "status": phase_status,
            "created_at": float(phase["created_at"]),
            "updated_at": float(phase["updated_at"]),
        },
        "active_revision": active,
        "revisions": projected_revisions,
        "events": [
            {
                "id": int(event["event_id"]),
                "type": str(event["type"]),
                "actor_id": event["actor_id"],
                "payload": json.loads(str(event["payload_json"])),
                "created_at": float(event["created_at"]),
            }
            for event in events
        ],
        "created_at": float(row["created_at"]),
        "updated_at": float(row["updated_at"]),
    }


def _revision(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    validation: KubernetesChangeValidation | None,
) -> dict[str, object]:
    return {
        "id": str(row["id"]),
        "number": int(row["revision"]),
        "status": str(row["status"]),
        "question": row["question"],
        "plan": json.loads(str(row["plan_json"])) if row["plan_json"] is not None else None,
        "validation": validation.projection_in(conn, str(row["id"])) if validation else None,
        "created_at": float(row["created_at"]),
        "superseded_at": float(row["superseded_at"]) if row["superseded_at"] is not None else None,
    }
