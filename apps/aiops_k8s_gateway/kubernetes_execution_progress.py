"""Result classification, rollback construction, and projection for Kubernetes Plans."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from typing import Any

from . import secure_input_execution
from .change_plan_phases import ChangePlanPhases
from .connector_commands import ConnectorCommands
from .kubernetes_execution_codec import canonical_digest as _digest_json, canonical_json as _json
from .kubernetes_inverse_changes import KubernetesInverseChangeError, bind_inverse_change
from .secure_inputs import SecureInputs


def result_outcome(result: dict[str, object]) -> tuple[str, str | None]:
    error_code = str(result["error_code"]) if result.get("error_code") else None
    outcome = (
        "succeeded" if result.get("status") == "succeeded"
        else "unknown_outcome" if error_code == "execution_outcome_unknown"
        else "stale" if error_code == "stale_change"
        else "post_check_failed" if error_code == "post_check_failed"
        else "failed"
    )
    return outcome, error_code


def validate_declared_execution_result(change_json: str, result: dict[str, object]) -> None:
    execution = result.get("execution")
    if execution is None:
        return
    change = json.loads(change_json)
    if not isinstance(execution, dict) or not isinstance(change, dict):
        raise ValueError("typed execution result is invalid")
    declared = change.get("post_checks")
    actual = execution.get("post_checks")
    if (
        execution.get("operation") != change.get("operation")
        or not isinstance(declared, list)
        or not isinstance(actual, list)
        or [item.get("type") for item in actual if isinstance(item, dict)]
        != [item.get("type") for item in declared if isinstance(item, dict)]
        or len(actual) != len(declared)
    ):
        raise ValueError("typed execution result does not match declared post-checks")


def create_rollback_steps_in(
    conn: sqlite3.Connection,
    *,
    execution_id: str,
    failed_step_id: str,
    failed_outcome: str,
    now: float,
    id_factory: Callable[[str], str],
) -> int:
    candidates = conn.execute(
        """
        SELECT * FROM kubernetes_change_execution_steps
        WHERE execution_id = ? AND direction = 'forward'
          AND (status = 'succeeded' OR (id = ? AND ? = 'post_check_failed'))
        ORDER BY ordinal DESC
        """,
        (execution_id, failed_step_id, failed_outcome),
    ).fetchall()
    for rollback_ordinal, source in enumerate(candidates, 1):
        inverse = json.loads(str(source["inverse_change_json"])) if source["inverse_change_json"] else None
        result = json.loads(str(source["result_json"])) if source["result_json"] else None
        execution = _execution_detail(result)
        try:
            bound = bind_inverse_change(inverse, execution)
        except KubernetesInverseChangeError as exc:
            raise KubernetesInverseChangeError(
                f"forward step {source['ordinal']} cannot bind its frozen inverse: {exc}",
            ) from exc
        command_id = id_factory("command")
        conn.execute(
            """
            INSERT INTO kubernetes_change_execution_steps (
                id, execution_id, ordinal, direction, source_step_id, command_id,
                change_hash, change_json, status, created_at
            ) VALUES (?, ?, ?, 'rollback', ?, ?, ?, ?, 'pending', ?)
            """,
            (
                f"{execution_id}:rollback:{rollback_ordinal}", execution_id, rollback_ordinal,
                source["id"], command_id, _digest_json(bound), _json(bound), now,
            ),
        )
    return len(candidates)


def project_steps_in(conn: sqlite3.Connection, execution_id: str) -> list[dict[str, object]]:
    rows = conn.execute(
        """
        SELECT step.*, source.ordinal AS source_ordinal
        FROM kubernetes_change_execution_steps step
        LEFT JOIN kubernetes_change_execution_steps source ON source.id = step.source_step_id
        WHERE step.execution_id = ?
        ORDER BY CASE step.direction WHEN 'forward' THEN 0 ELSE 1 END, step.ordinal
        """,
        (execution_id,),
    ).fetchall()
    grants = {
        str(row["step_id"]): row
        for row in conn.execute(
            "SELECT * FROM kubernetes_execution_grants WHERE execution_id = ?", (execution_id,),
        ).fetchall()
    }
    return [_project_step(row, grants.get(str(row["id"]))) for row in rows]


def execution_inventory_counts_in(
    conn: sqlite3.Connection, execution_id: str, commands: ConnectorCommands,
) -> dict[str, int]:
    grant_ids = [
        str(row["id"])
        for row in conn.execute(
            "SELECT id FROM kubernetes_execution_grants WHERE execution_id = ?",
            (execution_id,),
        ).fetchall()
    ]
    return {
        "grant_count": len(grant_ids),
        "command_count": commands.count_by_grant_ids_in(conn, grant_ids),
    }


def active_step(steps: list[dict[str, object]]) -> dict[str, object]:
    active = next(
        (step for step in steps if step["status"] in {"queued", "dispatched", "started"}),
        None,
    )
    if active is not None:
        return active
    pending = next((step for step in steps if step["status"] == "pending"), None)
    return pending or steps[-1]


def _execution_detail(result: object) -> dict[str, object] | None:
    value = result.get("execution") if isinstance(result, dict) else None
    return value if isinstance(value, dict) else None


def _project_step(row: Any, grant: Any) -> dict[str, object]:
    return {
        "id": str(row["id"]), "ordinal": int(row["ordinal"]),
        "direction": str(row["direction"]),
        "source_ordinal": int(row["source_ordinal"]) if row["source_ordinal"] is not None else None,
        "command_id": str(row["command_id"]), "status": str(row["status"]),
        "change": json.loads(str(row["change_json"])),
        "started_at": float(row["started_at"]) if row["started_at"] is not None else None,
        "completed_at": float(row["completed_at"]) if row["completed_at"] is not None else None,
        "result": json.loads(str(row["result_json"])) if row["result_json"] else None,
        "grant": {
            "id": str(grant["id"]), "issued_at": float(grant["issued_at"]),
            "expires_at": float(grant["expires_at"]),
            "consumed_at": float(grant["consumed_at"]) if grant["consumed_at"] is not None else None,
            "revoked_at": float(grant["revoked_at"]) if grant["revoked_at"] is not None else None,
        } if grant is not None else None,
    }


def finish_result_in(
    conn: sqlite3.Connection, row: Any, result: dict[str, object],
    outcome: str, error_code: str | None, command_id: str, now: float,
    *, phases: ChangePlanPhases, secure_inputs: SecureInputs | None,
    id_factory: Callable[[str], str],
) -> None:
    """Advance a recorded step result within the caller's transaction."""
    if row["status"] == "cancel_requested":
        _finish_cancel_requested_in(
            conn, row, result, outcome, error_code, command_id, now,
            phases=phases, secure_inputs=secure_inputs,
        )
    elif row["direction"] == "rollback":
        _finish_rollback_step_in(
            conn, row, result, outcome, error_code, now,
            phases=phases, secure_inputs=secure_inputs,
        )
    elif outcome == "succeeded":
        pending = conn.execute(
            "SELECT 1 FROM kubernetes_change_execution_steps "
            "WHERE execution_id = ? AND direction = 'forward' AND status = 'pending'",
            (row["id"],),
        ).fetchone()
        if pending is not None:
            conn.execute(
                "UPDATE kubernetes_change_executions SET status = 'started', result_json = ? "
                "WHERE id = ?", (_json(result), row["id"]),
            )
        else:
            _finish_plan_in(
                conn, row, result, "succeeded", error_code, command_id, now,
                phases=phases, secure_inputs=secure_inputs,
            )
    else:
        if outcome != "unknown_outcome":
            conn.execute(
                "UPDATE kubernetes_change_execution_steps SET status = 'cancelled', completed_at = ? "
                "WHERE execution_id = ? AND direction = 'forward' AND status = 'pending'",
                (now, row["id"]),
            )
        rollback_count = 0
        rollback_error: str | None = None
        if row["rollback_policy"] == "rollback_completed" and outcome != "unknown_outcome":
            try:
                rollback_count = create_rollback_steps_in(
                    conn, execution_id=str(row["id"]), failed_step_id=str(row["step_id"]),
                    failed_outcome=outcome, now=now, id_factory=id_factory,
                )
            except KubernetesInverseChangeError as exc:
                rollback_error = str(exc)
        if rollback_error is not None:
            rollback_result = {**result, "rollback_error": rollback_error}
            conn.execute(
                "UPDATE kubernetes_change_executions SET status = 'rollback_failed', "
                "result_json = ?, completed_at = ? WHERE id = ?",
                (_json(rollback_result), now, row["id"]),
            )
            phases.record_rollback_finished_in(
                conn, change_request_id=str(row["change_request_id"]),
                phase_id=str(row["phase_id"]), execution_id=str(row["id"]),
                outcome="rollback_failed", error_code="rollback_binding_failed", now=now,
            )
            schedule_terminal_cleanup_in(conn, row, secure_inputs=secure_inputs, now=now)
        elif rollback_count:
            conn.execute(
                "UPDATE kubernetes_change_executions SET status = 'rolling_back', "
                "result_json = ?, completed_at = NULL WHERE id = ?",
                (_json(result), row["id"]),
            )
            phases.record_rollback_started_in(
                conn, change_request_id=str(row["change_request_id"]),
                phase_id=str(row["phase_id"]), execution_id=str(row["id"]),
                failed_step_id=str(row["step_id"]), step_count=rollback_count, now=now,
            )
        else:
            _finish_plan_in(
                conn, row, result, outcome, error_code, command_id, now,
                phases=phases, secure_inputs=secure_inputs,
            )


def _finish_cancel_requested_in(
    conn: sqlite3.Connection, row: Any, result: dict[str, object],
    outcome: str, error_code: str | None, command_id: str, now: float,
    *, phases: ChangePlanPhases, secure_inputs: SecureInputs | None,
) -> None:
    if outcome == "unknown_outcome":
        conn.execute(
            "UPDATE kubernetes_change_executions SET status = 'unknown_outcome', "
            "result_json = ?, completed_at = ? WHERE id = ?",
            (_json(result), now, row["id"]),
        )
        phases.record_execution_finished_in(
            conn, change_request_id=str(row["change_request_id"]),
            phase_id=str(row["phase_id"]), execution_id=str(row["id"]),
            command_id=command_id, outcome=outcome, error_code=error_code, now=now,
        )
        return
    conn.execute(
        "UPDATE kubernetes_change_executions SET status = 'cancelled', result_json = ?, "
        "cancelled_at = ?, completed_at = ? WHERE id = ?",
        (_json(result), now, now, row["id"]),
    )
    cancellation = conn.execute(
        "SELECT * FROM kubernetes_execution_cancellations WHERE execution_id = ?", (row["id"],),
    ).fetchone()
    phases.record_cancel_in(
        conn, change_request_id=str(row["change_request_id"]), phase_id=str(row["phase_id"]),
        execution_id=str(row["id"]), actor_id=str(cancellation["actor_id"]),
        reason=str(cancellation["reason"]), status="cancelled",
        request_id=str(cancellation["request_id"]), now=now,
    )
    schedule_terminal_cleanup_in(conn, row, secure_inputs=secure_inputs, now=now)


def _finish_rollback_step_in(
    conn: sqlite3.Connection, row: Any, result: dict[str, object],
    outcome: str, error_code: str | None, now: float,
    *, phases: ChangePlanPhases, secure_inputs: SecureInputs | None,
) -> None:
    if outcome == "unknown_outcome":
        conn.execute(
            "UPDATE kubernetes_change_execution_steps SET status = 'cancelled', completed_at = ? "
            "WHERE execution_id = ? AND direction = 'rollback' AND status = 'pending'",
            (now, row["id"]),
        )
        conn.execute(
            "UPDATE kubernetes_change_executions SET status = 'unknown_outcome', "
            "result_json = ?, completed_at = ? WHERE id = ?",
            (_json(result), now, row["id"]),
        )
        phases.record_execution_finished_in(
            conn, change_request_id=str(row["change_request_id"]),
            phase_id=str(row["phase_id"]), execution_id=str(row["id"]),
            command_id=str(row["step_command_id"]), outcome=outcome,
            error_code=error_code, now=now,
        )
        return
    if outcome == "succeeded":
        conn.execute(
            "UPDATE kubernetes_change_execution_steps SET status = 'rolled_back' "
            "WHERE id = ?", (row["source_step_id"],),
        )
        pending = conn.execute(
            "SELECT 1 FROM kubernetes_change_execution_steps "
            "WHERE execution_id = ? AND direction = 'rollback' AND status = 'pending'",
            (row["id"],),
        ).fetchone()
        if pending is not None:
            return
        status = "rolled_back"
    else:
        status = "rollback_failed"
        conn.execute(
            "UPDATE kubernetes_change_execution_steps SET status = 'cancelled', completed_at = ? "
            "WHERE execution_id = ? AND direction = 'rollback' AND status = 'pending'",
            (now, row["id"]),
        )
    conn.execute(
        "UPDATE kubernetes_change_executions SET status = ?, result_json = ?, completed_at = ? "
        "WHERE id = ?", (status, _json(result), now, row["id"]),
    )
    phases.record_rollback_finished_in(
        conn, change_request_id=str(row["change_request_id"]), phase_id=str(row["phase_id"]),
        execution_id=str(row["id"]), outcome=status, error_code=error_code, now=now,
    )
    schedule_terminal_cleanup_in(conn, row, secure_inputs=secure_inputs, now=now)


def _finish_plan_in(
    conn: sqlite3.Connection, row: Any, result: dict[str, object],
    outcome: str, error_code: str | None, command_id: str, now: float,
    *, phases: ChangePlanPhases, secure_inputs: SecureInputs | None,
) -> None:
    conn.execute(
        "UPDATE kubernetes_change_executions SET status = ?, result_json = ?, completed_at = ? "
        "WHERE id = ?", (outcome, _json(result), now, row["id"]),
    )
    phases.record_execution_finished_in(
        conn, change_request_id=str(row["change_request_id"]), phase_id=str(row["phase_id"]),
        execution_id=str(row["id"]), command_id=command_id,
        outcome=outcome, error_code=error_code, now=now,
    )
    if outcome != "unknown_outcome":
        schedule_terminal_cleanup_in(conn, row, secure_inputs=secure_inputs, now=now)


def schedule_terminal_cleanup_in(
    conn: sqlite3.Connection, row: Any, *, secure_inputs: SecureInputs | None, now: float,
) -> None:
    if secure_inputs is None:
        return
    secure_input_execution.schedule_secure_input_cleanup_in(
        conn, secure_inputs, execution_id=str(row["id"]),
        revision_id=str(row["revision_id"]),
        released_at=now, delete_after=now + int(row["execution_timeout_seconds"]),
    )


def _verified_resolution_rollback_in(conn, execution, source, rollback):
    """Prove the exact frozen inverse completed; the forward result stays historical."""
    if (source is None or rollback is None
            or source['direction'] != 'forward' or source['status'] != 'rolled_back'
            or rollback['direction'] != 'rollback' or rollback['status'] != 'succeeded'
            or source['execution_id'] != execution['id'] or rollback['execution_id'] != execution['id']
            or rollback['source_step_id'] != source['id'] or rollback['completed_at'] is None
            or source['completed_at'] is None
            or execution['rollback_policy'] != 'rollback_completed'):
        return False
    try:
        forward_result = json.loads(source['result_json'])
        result = json.loads(rollback['result_json'])
        validate_declared_execution_result(source['change_json'], forward_result)
        validate_declared_execution_result(rollback['change_json'], result)
        inverse = bind_inverse_change(json.loads(source['inverse_change_json']), _execution_detail(forward_result))
        if (result_outcome(forward_result)[0] not in {'succeeded', 'post_check_failed'}
                or inverse != json.loads(rollback['change_json']) or _digest_json(inverse) != rollback['change_hash']
                or result.get('status') != 'succeeded' or not isinstance(result.get('execution'), dict)
                or any(check.get('status') != 'succeeded' for check in result['execution']['post_checks'])):
            return False
        command = conn.execute('''SELECT c.* FROM connector_commands c
            JOIN kubernetes_execution_grants g ON g.id=c.kubernetes_execution_grant_id
            WHERE c.id=? AND g.command_id=c.id AND g.step_id=? AND g.execution_id=?
              AND g.phase_id=? AND g.approval_id=? AND g.change_hash=?''',
            (rollback['command_id'], rollback['id'], execution['id'], execution['phase_id'],
             execution['approval_id'], rollback['change_hash'])).fetchone()
        source_command = conn.execute('SELECT result_json FROM connector_commands WHERE id=?',
                                      (source['command_id'],)).fetchone()
        return bool(command is not None and command['status'] == 'succeeded'
                    and command['action'] == 'execute_kubernetes_change'
                    and command['action_hash'] == rollback['change_hash']
                    and command['result_received_at'] is not None
                    and json.loads(command['result_json']) == result
                    and source_command is not None and json.loads(source_command['result_json']) == forward_result)
    except (ValueError, KeyError, TypeError, AttributeError):
        return False


def resolution_blockers_in(conn, incident_id):
    """Read every Phase/step/reconciliation under the caller's write transaction."""
    if not conn.in_transaction:
        raise ValueError('caller transaction required')
    blockers = []
    phases = conn.execute("""SELECT p.* FROM change_plan_phases p
        JOIN change_requests cr ON cr.id=p.change_request_id WHERE cr.incident_id=?""", (incident_id,)).fetchall()
    # Probe required tables even when there are no associated executions.
    conn.execute('SELECT id,status FROM kubernetes_change_executions LIMIT 0')
    conn.execute('SELECT id,state FROM kubernetes_change_reconciliations LIMIT 0')
    conn.execute('SELECT id,status,result_json FROM kubernetes_change_execution_steps LIMIT 0')
    conn.execute('SELECT id,status FROM connector_commands LIMIT 0')
    for phase in phases:
        executions = conn.execute('SELECT * FROM kubernetes_change_executions WHERE phase_id=?', (phase['id'],)).fetchall()
        # record_rollback_finished_in preserves the forward execution_status projection.
        rollback_terminal = (phase['orchestration_status'] == 'rolled_back' and len(executions) == 1
                             and executions[0]['status'] == 'rolled_back' and executions[0]['completed_at'] is not None
                             and executions[0]['change_request_id'] == phase['change_request_id'])
        for column, safe in (
            ('execution_status', {None, 'succeeded', 'failed'}),
            ('orchestration_status', {None, 'cancelled', 'rolled_back'}),
            ('reconciliation_status', {None, 'accepted', 'resolved'}),
        ):
            if phase[column] not in safe and not (column == 'execution_status'
                    and phase[column] == 'executing' and rollback_terminal):
                blockers.append({'owner': 'phase', 'id': phase['id'], 'reason': column+':'+str(phase[column])})
        if not executions and phase['execution_status'] is not None:
            blockers.append({'owner': 'phase', 'id': phase['id'], 'reason': 'execution_missing'})
        for execution in executions:
            eid = execution['id']
            if execution['status'] not in {'succeeded', 'failed', 'stale', 'cancelled', 'rolled_back'}:
                blockers.append({'owner': 'phase_execution', 'id': eid, 'reason': execution['status']})
            steps = conn.execute('SELECT * FROM kubernetes_change_execution_steps WHERE execution_id=?', (eid,)).fetchall()
            if not steps or execution['completed_at'] is None:
                blockers.append({'owner': 'phase_execution', 'id': eid, 'reason': 'unverified_terminal'})
            if execution['status'] == 'rolled_back' and (not any(step['direction'] == 'rollback' for step in steps)
                    or any(step['direction'] == 'rollback' and step['status'] != 'succeeded' for step in steps)
                    or any(step['direction'] == 'forward' and step['status'] == 'succeeded' for step in steps)):
                blockers.append({'owner': 'phase_execution', 'id': eid, 'reason': 'conditional_rollback_unfinished'})
            if (execution['rollback_policy'] == 'rollback_completed' and execution['status'] in {'failed', 'post_check_failed', 'cancelled'}
                    and any(step['direction'] == 'forward' and step['status'] in {'succeeded', 'rolled_back'} for step in steps)):
                blockers.append({'owner': 'phase_execution', 'id': eid, 'reason': 'conditional_rollback_unfinished'})
            for step in steps:
                reason = None
                if step['status'] not in {'succeeded', 'failed', 'stale', 'rolled_back', 'cancelled'}:
                    reason = step['direction']+':'+step['status']
                elif step['status'] == 'rolled_back' or (step['direction'] == 'rollback' and step['status'] == 'succeeded'):
                    source = step if step['direction'] == 'forward' else next(
                        (item for item in steps if item['id'] == step['source_step_id']), None)
                    rollback = step if step['direction'] == 'rollback' else next(
                        (item for item in steps if item['source_step_id'] == step['id'] and item['direction'] == 'rollback'), None)
                    if not _verified_resolution_rollback_in(conn, execution, source, rollback):
                        reason = 'rollback_unverified'
                elif step['status'] == 'succeeded':
                    result = json.loads(step['result_json']) if step['result_json'] else None
                    try:
                        if not isinstance(result, dict) or not isinstance(result.get('execution'), dict):
                            raise TypeError('missing post-check result')
                        validate_declared_execution_result(step['change_json'], result)
                        if any(check.get('status') != 'succeeded' for check in result['execution']['post_checks']):
                            raise ValueError('post-check incomplete')
                    except (ValueError, KeyError, TypeError):
                        reason = 'post_check_unverified'
                command = conn.execute('SELECT status FROM connector_commands WHERE id=?', (step['command_id'],)).fetchone()
                if command is None and step['status'] in {'succeeded', 'rolled_back'}:
                    reason = 'command_unverified'
                if command and command['status'] not in {'succeeded', 'failed', 'rejected'}:
                    reason = 'command:'+command['status']
                if reason:
                    blockers.append({'owner': 'phase_step', 'id': step['id'], 'reason': reason})
            for record in conn.execute('SELECT * FROM kubernetes_change_reconciliations WHERE execution_id=?', (eid,)):
                if record['state'] not in {'accepted', 'resolved'}:
                    blockers.append({'owner': 'phase_reconciliation', 'id': record['id'], 'reason': record['state']})
    return blockers
