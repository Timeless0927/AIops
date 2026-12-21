"""Command Module 内部的 mutation 编码、DTO、deadline 与终态纯约束。"""

from __future__ import annotations

import json
import math
from typing import Any

from aiops.contracts.governed_action import action_hash as governed_action_hash
from aiops.contracts.governed_action import validate_frozen_action

READ_ACTIONS = {
    "get_resource", "validate_kubernetes_change", "reconcile_kubernetes_change",
}
MUTATION_GRANT_COLUMNS = {
    "execute_kubernetes_change": "kubernetes_execution_grant_id",
    "execute_governed_action": "governed_grant_id",
}
MUTATION_ACTIONS = frozenset(MUTATION_GRANT_COLUMNS)
_TERMINAL = {"succeeded", "failed", "rejected"}


class ConnectorCommandResultError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def mutation_lease_record(
    *, command_id: str, connector_id: str, cluster_id: str, namespace: str,
    parameters: object, grant_id: str, grant_expires_at: float, action_hash: str,
    lease_id: str, lease_seconds: float, now: float, action: str = "execute_kubernetes_change",
) -> dict[str, object]:
    if action not in MUTATION_ACTIONS:
        raise ConnectorCommandResultError("invalid_mutation_action", "unsupported mutation action")
    if action == "execute_governed_action":
        validate_governed_parameters(parameters, cluster_id, namespace, grant_id, action_hash)
        if not is_valid_execution_deadline(grant_expires_at, now=now):
            raise ConnectorCommandResultError("invalid_mutation_command", "governed grant has expired")
    lease_expires_at = min(now + lease_seconds, grant_expires_at)
    return {
        "id": command_id, "connector_id": connector_id, "cluster_id": cluster_id,
        "namespace": namespace, "parameters_json": canonical_json(parameters),
        "action": action,
        "kubernetes_execution_grant_id": grant_id if action == "execute_kubernetes_change" else None,
        "governed_grant_id": grant_id if action == "execute_governed_action" else None,
        "execution_grant_expires_at": grant_expires_at, "action_hash": action_hash,
        "lease_id": lease_id, "lease_expires_at": lease_expires_at,
        "created_at": now, "updated_at": now,
    }


def is_valid_execution_deadline(
    execution_expires_at: object, *, now: float, action: str = "execute_kubernetes_change",
    parameters: object = None,
) -> bool:
    return not (
        isinstance(execution_expires_at, bool)
        or not isinstance(execution_expires_at, (int, float))
        or not math.isfinite(execution_expires_at)
        or execution_expires_at <= now
        or (action == "execute_governed_action" and (
            not isinstance(parameters, dict) or not isinstance(parameters.get("action"), dict)
            or execution_expires_at != now + parameters["action"]["execution_timeout_seconds"]
        ))
    )


def command_record(row: Any) -> dict[str, object]:
    parameters = json.loads(str(row["parameters_json"]))
    return {
        "id": str(row["id"]),
        "cluster_id": str(row["cluster_id"]),
        "namespace": str(row["namespace"]),
        "action": str(row["action"]),
        "parameters": parameters,
        "execution_grant_id": row["governed_grant_id"]
        if row["action"] == "execute_governed_action" else (
            str(row["kubernetes_execution_grant_id"])
            if "kubernetes_execution_grant_id" in row.keys() and row["kubernetes_execution_grant_id"]
            else None
        ),
        "execution_grant_expires_at": float(row["execution_grant_expires_at"]) if row["execution_grant_expires_at"] else None,
        "action_hash": str(row["action_hash"]) if row["action_hash"] else None,
        "status": str(row["status"]),
        "attempt_count": int(row["attempt_count"]),
        "lease_id": str(row["lease_id"]) if row["lease_id"] else None,
        "lease_expires_at": float(row["lease_expires_at"]) if row["lease_expires_at"] else None,
        "created_at": float(row["created_at"]),
        "result": json.loads(str(row["result_json"])) if row["result_json"] else None,
    }


def validate_result(result: object, *, action: str, parameters: object = None) -> dict[str, object]:
    base = {"status", "stdout", "stderr", "exit_code", "truncated", "error_code", "error_message"}
    allowed = {frozenset(base)}
    if action in MUTATION_ACTIONS:
        allowed.add(frozenset(base | {"execution"}))
    if not isinstance(result, dict) or frozenset(result) not in allowed or result.get("status") not in _TERMINAL:
        raise ConnectorCommandResultError("invalid_command_result", "invalid terminal result")
    if not isinstance(result["stdout"], str) or not isinstance(result["stderr"], str):
        raise ConnectorCommandResultError("invalid_command_result", "stdout and stderr must be strings")
    if len(result["stdout"].encode()) > 1024 * 1024 or len(result["stderr"].encode()) > 1024 * 1024:
        raise ConnectorCommandResultError("invalid_command_result", "result exceeds output limit")
    if result["exit_code"] is not None and not isinstance(result["exit_code"], int):
        raise ConnectorCommandResultError(
            "invalid_command_result", "exit_code must be an integer or null",
        )
    if not isinstance(result["truncated"], bool):
        raise ConnectorCommandResultError("invalid_command_result", "truncated must be boolean")
    for field in ("error_code", "error_message"):
        if result[field] is not None and not isinstance(result[field], str):
            raise ConnectorCommandResultError(
                "invalid_command_result", f"{field} must be a string or null",
            )
    execution = result.get("execution")
    if action in MUTATION_ACTIONS and result["status"] == "succeeded" and execution is None:
        raise ConnectorCommandResultError("invalid_command_result", "successful Kubernetes execution requires typed execution facts")
    if execution is not None:
        _validate_execution(execution)
    if action == "execute_governed_action":
        _validate_governed_result(result, parameters)
    return dict(result)


def _validate_execution(value: object) -> None:
    if not isinstance(value, dict) or set(value) != {"operation", "target", "post_checks"}:
        raise ConnectorCommandResultError("invalid_command_result", "typed execution facts are invalid")
    target, checks = value.get("target"), value.get("post_checks")
    if value.get("operation") not in {"create", "patch", "delete"}:
        raise ConnectorCommandResultError("invalid_command_result", "typed execution operation is invalid")
    if (
        not isinstance(target, dict)
        or set(target) != {"exists", "uid", "resource_version"}
        or not isinstance(target.get("exists"), bool)
        or any(item is not None and not isinstance(item, str) for item in (target.get("uid"), target.get("resource_version")))
        or any(isinstance(item, str) and len(item) > 512 for item in (target.get("uid"), target.get("resource_version")))
    ):
        raise ConnectorCommandResultError("invalid_command_result", "typed execution target is invalid")
    if not isinstance(checks, list) or not checks or len(checks) > 100 or any(
        not isinstance(item, dict)
        or set(item) != {"type", "status"}
        or not isinstance(item.get("type"), str)
        or not item["type"]
        or len(item["type"]) > 100
        or item.get("status") not in {"succeeded", "failed"}
        for item in checks
    ):
        raise ConnectorCommandResultError("invalid_command_result", "typed execution post-checks are invalid")


def journal_recorded_at(
    command_id: str,
    result_sha256: str,
    evidence: object,
    *,
    required: bool,
) -> float | None:
    if evidence is None and not required:
        return None
    if (
        not isinstance(evidence, dict)
        or set(evidence) != {"state", "command_id", "result_sha256", "recorded_at"}
        or evidence.get("state") != "terminal"
        or evidence.get("command_id") != command_id
        or evidence.get("result_sha256") != result_sha256
        or isinstance(evidence.get("recorded_at"), bool)
        or not isinstance(evidence.get("recorded_at"), (int, float))
        or not math.isfinite(float(evidence["recorded_at"]))
        or not 0 < float(evidence["recorded_at"])
    ):
        raise ConnectorCommandResultError(
            "untrusted_terminal_result",
            "mutation result requires matching durable Connector journal evidence",
        )
    return float(evidence["recorded_at"])


def canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def validate_governed_parameters(parameters, cluster_id, namespace, grant_id, action_hash):
    try:
        if not isinstance(parameters, dict) or set(parameters) != {"action", "grant"}:
            raise ValueError("invalid governed command envelope")
        frozen = validate_frozen_action(parameters["action"])
        grant = parameters["grant"]
        if (not isinstance(grant, dict) or set(grant) != {"id", "execution_id", "action_hash"}
                or grant != {"id": grant_id, "execution_id": frozen["execution_id"], "action_hash": action_hash}
                or governed_action_hash(frozen) != action_hash
                or frozen["target"]["identity"]["cluster_id"] != cluster_id
                or frozen["target"]["identity"]["namespace"] != namespace):
            raise ValueError("governed command identity mismatch")
    except (ValueError, KeyError, TypeError) as exc:
        raise ConnectorCommandResultError("invalid_mutation_command", "invalid governed command") from exc


def _validate_governed_result(result, parameters):
    execution = result.get("execution")
    invalid = (
        (execution is not None and execution["operation"] != "patch")
        or (result["error_code"] == "post_check_failed" and result["status"] != "failed")
    )
    if result["status"] == "succeeded":
        frozen = parameters["action"]
        invalid = invalid or (
            not execution["target"]["exists"]
            or execution["target"]["uid"] != frozen["preconditions"]["uid"]
            or not execution["target"]["resource_version"]
            or not any(c == {"type": "annotation_and_rollout", "status": "succeeded"}
                       for c in execution["post_checks"])
            or any(c["status"] != "succeeded" for c in execution["post_checks"])
            or result["error_code"] is not None
        )
    if invalid:
        raise ConnectorCommandResultError("invalid_command_result", "invalid governed execution facts")
