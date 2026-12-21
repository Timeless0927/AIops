"""Publish validated Investigation business results in a Gateway transaction.

Shared by the migration-era delivery and dsh Investigation execution. This
module owns Evidence, judgment, recommendations and result/lifecycle events;
callers own request association, authorization and idempotency.
"""

from __future__ import annotations

import sqlite3

from .decision_trace import project_decision_trace, project_diagnosis_output
from .evidence_decisions import EvidenceDecisionError, record_diagnosis_facts
from .investigation_events import append_event, transition_investigation


def record_result_in(conn: sqlite3.Connection, payload: dict, *, created_at: float, supersede: bool = False,
                     gateway_step_ids: list[str] | None = None) -> dict:
    request_id = payload["request_id"]
    investigation_id = payload["investigation_id"]
    decisions = record_diagnosis_facts(
        conn, request_id=request_id, investigation_id=investigation_id,
        payload=payload, created_at=created_at, supersede=supersede, gateway_step_ids=gateway_step_ids,
    )
    action_ids = [str(action["id"]) for action in decisions["recommended_actions"]]
    trace = project_decision_trace(payload)
    output = project_diagnosis_output(payload, recommended_action_ids=action_ids)
    stored = {
        "request_id": request_id, "incident_id": payload["incident_id"],
        "investigation_id": investigation_id, "provider_revision": payload["provider_revision"],
        **output, "evidence_steps": decisions["evidence_steps"],
        "recommended_actions": decisions["recommended_actions"],
    }
    append_event(
        conn, investigation_id=investigation_id, event_type="diagnosis.output",
        idempotency_key=f"diagnosis-result:{request_id}", payload=output, created_at=created_at,
    )
    items = payload.get("tool_activity", [])
    if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
        raise EvidenceDecisionError("invalid_result", "tool_activity must be a list of objects")
    for index, item in enumerate(trace["tool_activity"] if gateway_step_ids is None else []):
        append_event(
            conn, investigation_id=investigation_id, event_type="tool.activity",
            idempotency_key=f"tool_activity:{request_id}:{index}", payload=item, created_at=created_at,
        )
    for index, item in enumerate(decisions["evidence_steps"] if gateway_step_ids is None else []):
        append_event(
            conn, investigation_id=investigation_id, event_type="evidence_step.changed",
            idempotency_key=f"evidence_steps:{request_id}:{index}", payload=item, created_at=created_at,
        )
    transition_investigation(
        conn, investigation_id=investigation_id,
        to_status="failed" if payload["status"] == "failed" else "completed",
        allowed_from={"queued", "running", "paused"} | ({"failed"} if supersede else set()), reason="diagnosis_result",
        idempotency_key=f"diagnosis-lifecycle:{request_id}", created_at=created_at,
    )
    return stored
