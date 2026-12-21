"""Module-internal terminal result implementation for ``ConnectorCommands``."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from typing import Any

from .connector_mutation_protocol import (
    READ_ACTIONS as _READ_ACTIONS,
)
from .connector_mutation_protocol import (
    ConnectorCommandResultError,
)
from .connector_mutation_protocol import (
    canonical_json as _json,
)
from .connector_mutation_protocol import (
    journal_recorded_at as _journal_recorded_at,
)
from .connector_mutation_protocol import (
    validate_result as _validate_result,
)
from .gateway_audit import insert_admin_audit
from .gateway_db import GatewayDatabase


def submit_result(
    database: GatewayDatabase,
    clock: Callable[[], float],
    command_id: str,
    connector_id: str,
    cluster_id: str,
    lease_id: str,
    result: object,
    *,
    journal_evidence: object,
    request_id: str,
    result_handler: Callable[[Any, str, dict[str, object], float], None] | None,
    governed_result_handler: Callable[[Any, str, dict[str, object], float], None] | None = None,
) -> dict[str, object]:
    now = clock()
    with database.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = _owned_command(conn, command_id, connector_id, cluster_id)
        if row["action"] == "execute_governed_action":
            if governed_result_handler is None:
                raise ConnectorCommandResultError("automation_unavailable", "Governed mutation owner is unavailable")
            result_handler = governed_result_handler
        normalized = _validate_result(
            result, action=str(row["action"]), parameters=json.loads(row["parameters_json"]),
        )
        encoded = _json(normalized)
        digest = hashlib.sha256(encoded.encode()).hexdigest()
        journal_recorded_at = _journal_recorded_at(
            command_id, digest, journal_evidence,
            required=row["action"] not in _READ_ACTIONS,
        )
        if row["result_hash"]:
            if row["result_hash"] == digest:
                conn.commit()
                return {"id": command_id, "status": row["status"], "idempotent": True, "late": True}
            insert_admin_audit(
                conn, actor_id=None, target_type="connector_commands", target_id=command_id,
                action="connector_command_result_conflict",
                reason="Connector submitted a different terminal result",
                before={"result_hash": row["result_hash"]}, after={"result_hash": digest},
                result="conflicting_result", request_id=request_id,
            )
            conn.commit()
            raise ConnectorCommandResultError(
                "conflicting_result", "terminal result conflicts with the accepted result",
            )
        lease = conn.execute(
            "SELECT * FROM command_leases WHERE lease_id = ? AND command_id = ? AND connector_id = ?",
            (lease_id, command_id, connector_id),
        ).fetchone()
        reconciled_without_lease = (
            lease is None and row["lease_id"] == lease_id
            and (
                row["status"] == "unknown_outcome"
                or (row["action"] in _READ_ACTIONS and row["status"] == "failed" and not row["result_hash"])
            )
        )
        if not reconciled_without_lease and (lease is None or lease["started_at"] is None):
            raise ConnectorCommandResultError(
                "command_not_started", "result requires an acknowledged start",
            )
        late = reconciled_without_lease or float(lease["expires_at"]) < now or row["lease_id"] != lease_id
        conn.execute(
            """
            UPDATE connector_commands
            SET status = ?, result_json = ?, result_hash = ?, result_received_at = ?,
                journal_recorded_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (normalized["status"], encoded, digest, now, journal_recorded_at, now, command_id),
        )
        if result_handler is not None:
            result_handler(conn, command_id, normalized, now)
        if late:
            insert_admin_audit(
                conn, actor_id=None, target_type="connector_commands", target_id=command_id,
                action="connector_command_late_result",
                reason="Result arrived after its Command Lease", before=None,
                after={"status": normalized["status"]}, result="reconciled",
                request_id=request_id,
            )
        conn.commit()
    return {"id": command_id, "status": normalized["status"], "idempotent": False, "late": late}


def _owned_command(conn: Any, command_id: str, connector_id: str, cluster_id: str) -> Any:
    row = conn.execute("SELECT * FROM connector_commands WHERE id = ?", (command_id,)).fetchone()
    if row is None:
        raise ConnectorCommandResultError("command_not_found", "Connector Command not found")
    if row["connector_id"] != connector_id or row["cluster_id"] != cluster_id:
        raise ConnectorCommandResultError(
            "identity_mismatch", "Connector Command belongs to another identity",
        )
    return row
