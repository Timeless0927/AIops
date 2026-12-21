"""Incident Report eligibility and immutable source-fact snapshots."""

from __future__ import annotations

import json

from .change_history import snapshot_change_history

JSON = dict[str, object]
_TERMINAL_INVESTIGATIONS = {"completed", "failed", "terminated"}


def eligibility_in(conn: object, incident: object) -> tuple[list[object], str | None]:
    """Read all Report eligibility facts and preserve the public not-ready reason."""
    investigations = conn.execute(  # type: ignore[attr-defined]
        "SELECT * FROM investigations WHERE incident_id = ? ORDER BY sequence", (incident["id"],)  # type: ignore[index]
    ).fetchall()
    recovery = resolution_basis_in(conn, incident)
    if not _draft_eligible(incident, investigations, recovery):
        reason = (
            "Incident must be resolved"
            if incident["status"] != "resolved"  # type: ignore[index]
            else "All Investigations must be terminal"
            if not investigations or any(
                row["status"] not in _TERMINAL_INVESTIGATIONS for row in investigations
            )
            else "Incident requires stable Signal recovery or an exact manual confirmation"
        )
        return investigations, reason
    return investigations, None


def freeze_in(conn: object, incident: object, investigations: list[object]) -> JSON:
    incident_id = str(incident["id"])  # type: ignore[index]
    investigation_ids = [str(row["id"]) for row in investigations]  # type: ignore[index]
    placeholders = ",".join("?" for _ in investigation_ids)
    steps = conn.execute(  # type: ignore[attr-defined]
        f"SELECT * FROM evidence_steps WHERE investigation_id IN ({placeholders}) ORDER BY investigation_id, sequence",
        investigation_ids,
    ).fetchall()
    judgments = conn.execute(  # type: ignore[attr-defined]
        f"SELECT * FROM investigation_judgments WHERE investigation_id IN ({placeholders}) ORDER BY investigation_id",
        investigation_ids,
    ).fetchall()
    actions = conn.execute(  # type: ignore[attr-defined]
        f"SELECT * FROM recommended_actions WHERE investigation_id IN ({placeholders}) ORDER BY investigation_id, version, id",
        investigation_ids,
    ).fetchall()
    facts = {
        "incident": _columns(incident, (
            "id", "title", "severity", "status", "lifecycle_state", "cluster_id", "namespace", "alertname",
            "binding_status", "deployment_target_id", "resource_binding_id", "binding_revision", "service_id",
            "team_id", "workload_kind", "workload_name", "created_at", "updated_at", "resolved_at",
        )),
        "alert_signals": [_columns(row, (
            "fingerprint", "alertname", "status", "severity", "summary", "workload_kind", "workload_name",
            "started_at", "firing_webhook_request_id", "recovered_webhook_request_id",
            "created_at", "updated_at",
        )) for row in conn.execute("SELECT * FROM alert_signals WHERE incident_id = ? ORDER BY created_at, id", (incident_id,))],  # type: ignore[attr-defined]
        "investigations": [_columns(row, ("id", "sequence", "status", "created_at", "updated_at")) for row in investigations],
        "recovery_observations": [_columns(row, (
            "id", "evidence_revision", "observed_at", "stabilizes_at", "cancelled_at", "resolved_at",
            "resolved_webhook_request_id",
        )) for row in conn.execute("SELECT * FROM recovery_observations WHERE incident_id = ? ORDER BY observed_at, id", (incident_id,))],  # type: ignore[attr-defined]
        "evidence_steps": [_columns(row, (
            "id", "investigation_id", "sequence", "purpose", "source", "scope_json", "state", "result",
            "impact", "observed_at", "expires_at",
        ), json_fields={"scope_json": "scope"}) for row in steps],
    }
    basis = resolution_basis_in(conn, incident)
    if basis and basis['type'] == 'manual_confirmation':
        facts['manual_confirmation'] = basis
    facts['ai_conclusion'] = ('AI 调查未产出有效结论' if all(row['status'] == 'failed' for row in investigations)
                              else '参见各 Investigation 的有效结论与限制')
    history: JSON = {
        "judgments": [_columns(row, (
            "investigation_id", "summary", "valid", "evidence_gate_status", "next_evidence_guidance_json",
        ), json_fields={"next_evidence_guidance_json": "next_evidence_guidance"}) for row in judgments],
        "recommended_actions": [_columns(row, (
            "id", "investigation_id", "version", "summary", "target_json",
            "evidence_step_ids_json", "safeguards_json", "gate_status", "gate_reasons_json",
            "action_hash", "stale", "created_at",
        ), json_fields={
            "target_json": "target", "evidence_step_ids_json": "evidence_step_ids",
            "safeguards_json": "safeguards", "gate_reasons_json": "gate_reasons",
        }) for row in actions],
        "change_requests": snapshot_change_history(conn, incident_id),
    }
    references = sorted({
        str(reference)
        for row in steps
        for reference in json.loads(str(row["evidence_references_json"]))  # type: ignore[index]
    })
    return {
        "resolution_basis": resolution_basis_in(conn, incident),
        "included_investigation_ids": investigation_ids,
        "facts": facts,
        "decision_action_history": history,
        "evidence_references": references,
    }


def _draft_eligible(
    incident: object, investigations: list[object], recovery: object | None,
) -> bool:
    return incident["status"] == "resolved" and recovery is not None and bool(investigations) and all(  # type: ignore[index]
        row["status"] in _TERMINAL_INVESTIGATIONS for row in investigations
    )


def resolution_basis_in(conn, incident):
    """Match exact saved resolution revision/cycle, independent of later findings revisions."""
    if incident['status'] != 'resolved':
        return None
    if incident['manual_resolution_id'] is not None:
        if incident['cycle_id'] is None or incident['origin'] != 'user' or conn.execute(
                'SELECT 1 FROM alert_signals WHERE incident_id=?', (incident['id'],)).fetchone():
            return None
        record = conn.execute('SELECT * FROM manual_resolutions WHERE id=? AND incident_id=? '
            'AND resolved_revision=? AND incident_cycle IS ? AND incident_cycle IS ?',
            (incident['manual_resolution_id'], incident['id'], incident['resolution_revision'],
             incident['resolution_cycle'], incident['cycle_id'])).fetchone()
        if record is None or record['created_at'] != incident['resolved_at']:
            return None
        return {'type': 'manual_confirmation', 'record_id': record['id'], 'actor_id': record['actor_id'],
                'reason': record['reason'], 'evidence_refs': json.loads(record['evidence_refs_json']),
                'source_revision': record['source_revision'], 'resolved_revision': record['resolved_revision'],
                'incident_cycle': record['incident_cycle'], 'created_at': record['created_at']}
    recovery = _resolved_recovery(conn, incident)
    if recovery is None:
        return None
    return {'type': 'signal_recovery', 'record_id': recovery['id'],
            'evidence_revision': recovery['evidence_revision'], 'resolved_at': recovery['resolved_at']}


def _resolved_recovery(conn: object, incident: object) -> object | None:
    resolved_at = incident["resolved_at"]  # type: ignore[index]
    if resolved_at is None:
        return None
    return conn.execute(  # type: ignore[attr-defined]
        """
        SELECT * FROM recovery_observations
        WHERE incident_id = ? AND cancelled_at IS NULL
          AND resolved_at = ? AND resolved_at = stabilizes_at
          AND stabilizes_at - observed_at >= 300
          AND resolved_webhook_request_id IS NOT NULL
        ORDER BY observed_at DESC, id DESC LIMIT 1
        """,
        (incident["id"], resolved_at),  # type: ignore[index]
    ).fetchone()


def _columns(row: object, names: tuple[str, ...], *, json_fields: dict[str, str] | None = None) -> JSON:
    json_fields = json_fields or {}
    result: JSON = {}
    for name in names:
        value = row[name]  # type: ignore[index]
        result[json_fields.get(name, name)] = json.loads(str(value)) if name in json_fields else value
    return result
