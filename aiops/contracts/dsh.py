"""Versioned DTOs, cursors and signing bytes for the dsh boundary.

SCHEMAS is also the source of the Gateway OpenAPI dsh schemas. No user or
Connector credential is part of this protocol. Validation is deliberately
limited to the JSON Schema vocabulary used by this contract.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import re
from datetime import datetime
from typing import Any

from aiops.k8s.tool_contract import SCHEMAS as K8S_TOOL_SCHEMAS, validate_payload_semantics

from .dsh_display import SCHEMAS as DISPLAY_SCHEMAS, MAX_DISPLAY_BYTES
from .dsh_tool_provider import SCHEMAS as PROVIDER_SCHEMAS, MAX_TOOL_FACT_BYTES
from .dsh_model_provider import SCHEMAS as MODEL_PROVIDER_SCHEMAS
from .dsh_investigation import SCHEMAS as INVESTIGATION_SCHEMAS
from .dsh_tool_proxy import (
    SCHEMAS as TOOL_PROXY_SCHEMAS, MAX_TOOL_REQUEST_BYTES, MAX_TOOL_DESCRIPTION_BYTES,
    MAX_SKILL_DESCRIPTION_BYTES, MAX_SKILL_CONTENT_BYTES,
    RFC3339_TIME, validate_observability_semantics,
)
from .dsh_change_planning import (
    SCHEMAS as PLANNING_SCHEMAS, MAX_PLANNING_INPUT_BYTES, MAX_PLANNING_SNAPSHOT_BYTES, planning_digest,
)


QUERY_TYPE = "k8s.deployment_status.v1"
MAX_INPUT_BYTES = 64 * 1024
MAX_MESSAGE_INPUT_BYTES = 8 * 1024 * 1024
MAX_FACT_BYTES = 32 * 1024
MAX_ANALYSIS_CONTENT_BYTES = 52 * 1024
# JSON control characters can encode one UTF-8 byte as six bytes (\\u0001).
# Reserve one maximum Gateway fact plus bounded DTO metadata as well.
MAX_INVESTIGATION_INPUT_BYTES = 6 * MAX_ANALYSIS_CONTENT_BYTES + MAX_FACT_BYTES + 8 * 1024
EXECUTIONS = ["not_started", "running", "completed", "interrupted", "failed", "unknown"]
EVENT_TYPES = ["input", "tool_call", "tool_result", "answer", "status"]


def _text(maximum: int = 200, *, nullable: bool = False) -> dict[str, Any]:
    return {"type": ["string", "null"] if nullable else "string", "minLength": 1, "maxLength": maximum}


def _ref(name: str) -> dict[str, str]:
    return {"$ref": f"#/components/schemas/{name}"}


def _object(properties: dict[str, Any], optional: tuple[str, ...] = ()) -> dict[str, Any]:
    return {"type": "object", "additionalProperties": False,
            "required": [key for key in properties if key not in optional], "properties": properties}


def _array(items: dict[str, Any], maximum: int) -> dict[str, Any]:
    return {"type": "array", "items": items, "maxItems": maximum}


_DIGEST = {**_text(64), "pattern": "^[0-9a-f]{64}$"}
_CURSOR = _text(1024)
_COUNT = {"type": ["integer", "null"], "minimum": 0}
_TIME = {**_text(64), "format": "date-time"}
_CONDITION = _object({
    "type": _text(256), "status": {"enum": ["True", "False", "Unknown"]},
    "reason": {"type": "string", "maxLength": 256},
    "message": {"type": "string", "maxLength": 256},
    "last_transition_time": {**_TIME, "type": ["string", "null"]},
})
_INPUT_BASE = {"idempotency_key": _text(), "content": _text(4000)}
_RESULT = _object({"text": _text(16000), "fact_refs": _array(_text(), 100)})
_DISPLAY = _object({
    "summary": _text(512), "text": _text(8000), "tool_name": _text(),
    "fact_refs": _array(_text(), 100), "input_id": _text(),
}, ("text", "tool_name", "fact_refs", "input_id"))

SCHEMAS: dict[str, dict[str, Any]] = {
    "DshWebChatLink": _object({"chat_session_id": _text()}),
    "DshPendingInput": _object({
        "request_id": _text(), "content": _text(4000, nullable=True),
        "created_at": {"type": "number", "minimum": 0}, "state": {"const": "uncertain"},
    }),
    "DshPendingInputs": _object({"items": _array(_ref("DshPendingInput"), 100)}),
    "DshHandoffSelection": _object({
        "input_id": _text(), "seq": {"type": "integer", "minimum": 0, "maximum": 9007199254740991},
        "role": {"enum": ["user", "assistant"]},
    }),
    "DshHandoffProof": _object({
        "input_id": _text(), "model_revision": _text(),
        "input_seq": {"type": "integer", "minimum": 0},
        "turn_start_seq": {"type": "integer", "minimum": 0},
        "turn_end_seq": {"type": "integer", "minimum": 0},
    }),
    "DshReadTarget": _object({
        "deployment_target_id": _text(), "service_id": _text(), "cluster_id": _text(),
        "namespace": _text(), "workload_kind": {"const": "Deployment"}, "workload_name": _text(253),
    }),
    "DshResourceTarget": _object({
        "target_id": _text(), "resource_type": _text(),
        "identity": {"type": "object", "additionalProperties": {"type": "string", "minLength": 1}},
        "environment": {"enum": ["prod", "staging", "dev", "test"]},
        "service_id": _text(), "team_id": _text(),
        "context": _object({
            "team_name": {"type": "string"}, "service_name": {"type": "string"},
            "cluster_name": {"type": "string"},
        }, ("cluster_name",)),
    }),
    "DshResourceTypeView": _object({
        "type_revision": _text(), "location": {"enum": ["cluster", "provider"]},
        "identity_key": {**_array(_text(), 20), "minItems": 1, "uniqueItems": True},
        "display": DISPLAY_SCHEMAS["DshResourceDisplay"],
    }),
    "DshStartInput": _object({**_INPUT_BASE, "action": {"const": "start"},
        "deployment_target_id": _text(), "query_type": {"const": QUERY_TYPE}}, ("query_type",)),
    "DshContinueInput": _object({**_INPUT_BASE, "action": {"const": "continue"},
        "expected_cursor": _CURSOR}),
    "DshConfirmQueryInput": _object({**_INPUT_BASE, "action": {"const": "confirm_query"},
        "query_type": {"const": QUERY_TYPE}, "expected_cursor": _CURSOR}),
    "DshMessageInput": _object({**_INPUT_BASE, "action": {"const": "message"},
        "expected_cursor": _text(1024, nullable=True), "attachment_ids": _array(_text(), 5)}, ("attachment_ids",)),
    "DshInput": {"oneOf": [_ref("DshStartInput"), _ref("DshContinueInput"), _ref("DshConfirmQueryInput"), _ref("DshMessageInput")]},
    "DshDeploymentStatus": _object({
        "uid": _text(256), "resource_version": _text(256), "generation": _COUNT,
        "observed_generation": _COUNT, "replicas": _COUNT, "updated_replicas": _COUNT,
        "ready_replicas": _COUNT, "available_replicas": _COUNT, "unavailable_replicas": _COUNT,
        "conditions": _array(_CONDITION, 10),
        "created_at": RFC3339_TIME,
    }, ("created_at",)),
    "DshReadFact": _object({
        "fact_id": _text(), "query_type": {"const": QUERY_TYPE}, "deployment_target_id": _text(),
        "observed_at": _TIME, "binding_fingerprint": _DIGEST, "command_ref": _text(),
        "data": _ref("DshDeploymentStatus"),
    }),
    "DshSubmission": _object({
        "input_id": _text(), "chat_session_id": _text(), "model_revision": _text(nullable=True),
        "action": {"enum": ["start", "continue", "confirm_query", "message"]},
        "admission": {"enum": ["reserved", "submitted", "rejected", "uncertain"]},
        "error_code": _text(),
        "image_delivery": _ref("DshImageDelivery"), "client_request_id": _text(),
    }, ("error_code", "image_delivery", "client_request_id")),
    "DshImageDelivery": _object({
        "state": {"enum": ["pending", "complete", "failed", "unknown"]},
        "error_code": _text(nullable=True),
    }),
    "DshImageDeliveryResponse": _object({
        "input_id": _text(), "image_delivery": _ref("DshImageDelivery"),
    }),
    "DshRuntimeImageDelivery": _object({
        "state": {"enum": ["pending", "complete", "failed", "unknown"]}, "error_code": _text(nullable=True),
        "operation_id": _text(nullable=True), "native_id": _text(), "model_revision": _text(nullable=True),
        "runtime_epoch": _text(), "turn_end_seq": {"type": "integer", "minimum": -1},
    }),
    "DshAnalysisView": _object({
        "chat_session_id": _text(), "engine": {"const": "dsh"}, "model_revision": _text(nullable=True),
        "resource_target": {"oneOf": [_ref("DshResourceTarget"), {"type": "null"}]},
        "latest_submission": _ref("DshSubmission"), "execution": {"enum": EXECUTIONS},
        "cursor": _text(1024, nullable=True), "result": _object({
            **_RESULT["properties"], "fact_context": _ref("DshFactContext"),
        }),
        "profile_digest": {**_DIGEST, "type": ["string", "null"]},
        "evidence_budget": {"oneOf": [_object({
            "state": {"enum": ["available", "budget_exhausted", "grant_expired", "session_budget_exhausted"]},
            "calls_used": {"type": "integer", "minimum": 0}, "max_calls": {"type": "integer", "minimum": 1},
        }), {"type": "null"}]},
        "incomplete_reason": {"enum": [None, "model_request_timeout", "native_timeout", "step_budget_exhausted", "turn_budget_exhausted", "session_budget_exhausted", "grant_expired", "budget_exhausted",
                                         "turn_blocked", "context_window_exceeded", "max_tokens"]},
    }, ("latest_submission", "result")),
    "DshDisplayEvent": _object({
        "seq": {"type": "integer", "minimum": 0}, "type": {"enum": EVENT_TYPES},
        "time": _TIME, "display": _DISPLAY, "handoff": _ref("DshHandoffSelection"),
        "fact_context": _ref("DshFactContext"),
    }, ("handoff", "fact_context")),
    "DshRuntimeDisplayEvent": _object({
        "seq": {"type": "integer", "minimum": 0}, "type": {"enum": EVENT_TYPES},
        "time": _TIME, "display": _DISPLAY, "handoff_proof": _ref("DshHandoffProof"),
    }, ("handoff_proof",)),
    "DshTraceNode": _object({
        "seq": {"type": "integer", "minimum": 0},
        "parent_seq": {"type": ["integer", "null"], "minimum": 0},
        "kind": {"enum": EVENT_TYPES}, "summary": _text(512), "tool_name": _text(),
    }, ("tool_name",)),
    "DshHistoryPage": _object({
        "chat_session_id": _text(), "events": _array(_ref("DshDisplayEvent"), 100),
        "next_cursor": _text(1024, nullable=True), "has_more": {"type": "boolean"},
    }),
    "DshTraceView": _object({
        "chat_session_id": _text(), "has_more": {"type": "boolean"},
        "nodes": _array(_ref("DshTraceNode"), 100),
    }),
    "DshRuntimeHealth": _object({
        "ready": {"type": "boolean"}, "runtime_epoch": _text(), "profile_digest": _DIGEST,
        "tool_proxy": {"enum": ["alive", "stopped", "disabled"]},
    }),
    "DshRuntimeAnalysisInput": _object({
        "capacity_class": {"const": "interactive"},
        "operation_id": _text(), "model_revision": _text(), "action": {"enum": ["start", "continue"]},
        "content": _text(4000), "facts": _array(_ref("DshReadFact"), 1),
        "expected_cursor": _text(1024, nullable=True), "runtime_epoch": _text(), "profile_digest": _DIGEST,
    }),
    "DshRuntimeTextAttachment": _object({
        "kind": {"const": "text"}, "attachment_id": _text(), "filename": _text(120),
        "content_type": {"enum": ["application/pdf", "text/plain", "text/markdown", "application/json",
            "application/yaml", "text/yaml", "application/x-yaml", "text/x-yaml", "text/csv"]},
        "sha256": _DIGEST, "text": {"type": "string", "maxLength": 1024 * 1024},
    }),
    "DshRuntimeImageAttachment": _object({
        "kind": {"const": "image"}, "attachment_id": _text(), "filename": _text(120),
        "content_type": {"enum": ["image/png", "image/jpeg", "image/webp"]},
        "sha256": _DIGEST, "data": _text(MAX_MESSAGE_INPUT_BYTES),
    }),
    "DshRuntimeMessageInput": _object({
        "capacity_class": {"const": "interactive"},
        "purpose": {"const": "chat"}, "operation_id": _text(), "model_revision": _text(),
        "client_request_id": _text(),
        "action": {"enum": ["start", "continue"]}, "content": _text(4000),
        "facts": _array(_ref("DshReadFact"), 0),
        "attachments": _array({"oneOf": [_ref("DshRuntimeTextAttachment"), _ref("DshRuntimeImageAttachment")]}, 5),
        "expected_cursor": _text(1024, nullable=True), "runtime_epoch": _text(), "profile_digest": _DIGEST,
    }, ("client_request_id",)),
    "DshRuntimeInvestigationInput": _object({
        "capacity_class": {"enum": ["interactive", "alert"]},
        "purpose": {"const": "investigation"}, "operation_id": _text(), "model_revision": _text(),
        "action": {"enum": ["start", "continue"]}, "content": _text(MAX_ANALYSIS_CONTENT_BYTES),
        "facts": _array(_ref("DshReadFact"), 1), "expected_cursor": _text(1024, nullable=True),
        "runtime_epoch": _text(), "profile_digest": _DIGEST,
    }),
    "DshRuntimeInput": {"oneOf": [_ref("DshRuntimeAnalysisInput"), _ref("DshRuntimeMessageInput"),
                                  _ref("DshRuntimeInvestigationInput"), _ref("DshRuntimeChangePlanInput")]},
    "DshRuntimeReceipt": _object({
        "capacity_class": {"enum": ["interactive", "alert"]},
        "operation_id": _text(), "native_id": _text(), "runtime_epoch": _text(),
        "accepted": {"const": True}, "model_revision": _text(nullable=True), "message_id": _text(),
    }, ("message_id",)),
    "DshRuntimeCancel": _object({"cancelId": _text(), "runtime_epoch": _text(),
        "turn": {"type": "integer", "minimum": 0, "maximum": 2**53-1}}),
    "DshCancelResult": {"oneOf": [_object({"cancelled": {"const": True}}),
        _object({"cancelled": {"const": False}, "reason": {"enum": ["idle", "stale"]}})]},
    "DshRuntimeView": _object({
        "client_request_id": _text(nullable=True), "message_id": _text(nullable=True),
        "capacity_class": {"enum": ["interactive", "alert", None]},
        "input_runtime_epoch": _text(nullable=True),
        "input_profile_digest": {**_DIGEST, "type": ["string", "null"]},
        "native_id": _text(), "runtime_epoch": _text(), "profile_digest": _DIGEST,
        "model_revision": _text(nullable=True), "input_operation_id": _text(nullable=True),
        "input_seq": {"type": "integer", "minimum": -1},
        "turn_start_seq": {"type": "integer", "minimum": -1},
        "turn_end_seq": {"type": "integer", "minimum": -1},
        "execution": {"enum": EXECUTIONS}, "cursor": _CURSOR, "result": _RESULT,
        "stop_reason": {"enum": [None, "blocked", "context_window_exceeded", "max_tokens", "model_request_timeout", "native_timeout", "step_budget_exhausted", "turn_budget_exhausted", "budget_exhausted", "session_budget_exhausted", "grant_expired"]},
        "image_delivery": _ref("DshRuntimeImageDelivery"),
    }, ("result", "input_operation_id", "input_seq", "turn_start_seq", "turn_end_seq", "image_delivery", "client_request_id", "message_id")),
    "DshRuntimeHistory": _object({
        "native_id": _text(), "events": _array(_ref("DshRuntimeDisplayEvent"), 100),
        "next_cursor": _text(1024, nullable=True), "has_more": {"type": "boolean"},
    }),
    "DshRuntimeTrace": _object({
        "native_id": _text(), "has_more": {"type": "boolean"}, "nodes": _array(_ref("DshTraceNode"), 100),
    }),
    "DshCursor": _object({
        "native_id": _text(), "runtime_epoch": _text(), "seq": {"type": "integer", "minimum": -1},
    }),
    "DshAdmissionRejection": _object({
        "operation_id": _text(), "native_id": _text(), "runtime_epoch": _text(),
        "model_revision": _text(), "profile_digest": _DIGEST,
        "capacity_class": {"enum": ["interactive", "alert"]},
        "dispatch_state": {"const": "not_dispatched"},
    }),
    "DshRuntimeError": _object({
        "error": _object({"code": _text(), "message": _text(500)}), "operation_id": _text(),
        "admission": _ref("DshAdmissionRejection"),
    }, ("operation_id", "admission")),
    "DshErrorResponse": _object({
        "request_id": _text(), "status": {"const": "failed"}, "service": _text(),
        "error": _object({"code": _text(), "message": _text(500)}),
        "submission": _ref("DshSubmission"),
    }, ("service", "submission")),
}
SCHEMAS.update(MODEL_PROVIDER_SCHEMAS)
SCHEMAS.update(INVESTIGATION_SCHEMAS)
SCHEMAS.update(PLANNING_SCHEMAS)
SCHEMAS.update(TOOL_PROXY_SCHEMAS)
SCHEMAS.update(DISPLAY_SCHEMAS)
SCHEMAS.update(PROVIDER_SCHEMAS)
SCHEMAS.update(K8S_TOOL_SCHEMAS)
SCHEMAS["DshDisplayEvent"].update({
    "if": {"properties": {"display": {"required": ["fact_refs"]}}},
    "then": {"required": ["fact_context"]},
    "else": {"not": {"required": ["fact_context"]}},
})

for _name, _field, _schema in (
    ("DshSubmissionResponse", "submission", "DshSubmission"),
    ("DshAnalysisResponse", "analysis", "DshAnalysisView"),
    ("DshHistoryResponse", "history", "DshHistoryPage"),
    ("DshTraceResponse", "trace", "DshTraceView"),
):
    SCHEMAS[_name] = _object({"request_id": _text(), _field: _ref(_schema)})


class DshContractError(ValueError):
    """A malformed boundary value; messages never include input contents."""


def canonical_json(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def signature_payload(
    method: str, path: str, timestamp: str, nonce: str, runtime_epoch: str, body: bytes,
) -> bytes:
    """Exact Ed25519 message, including raw path/query and without final newline."""
    fields = (method, path, timestamp, nonce, runtime_epoch)
    if any(not isinstance(value, str) or not value or "\n" in value or "\r" in value for value in fields):
        raise DshContractError("Invalid signing metadata")
    return "\n".join((*fields, hashlib.sha256(body).hexdigest())).encode("utf-8")


def validate(name: str, value: object) -> dict[str, Any]:
    """Strict validation of one named dsh DTO; returns the validated object."""
    try:
        _validate(SCHEMAS[name], value)
        encoded = canonical_json(value)
        return _validate_semantics(name, value, encoded)
    except (KeyError, TypeError, ValueError, OverflowError, RecursionError) as exc:
        raise DshContractError(f"Invalid {name}") from exc


def _validate_semantics(name: str, value: dict[str, Any], encoded: bytes) -> dict[str, Any]:
    if name == "DshFactContext":
        ids = [ref["fact_id"] for ref in value["references"]]
        if len(set(ids)) != len(ids):
            raise DshContractError("Duplicate fact provenance")
        for ref in value["references"]:
            origin, target = ref["origin_input_id"], value["input_operation_id"]
            relation = ("unknown" if origin is None or target is None else
                        "same_input" if origin == target else "historical")
            if ref["relation"] != relation:
                raise DshContractError("Invalid fact provenance relation")
    if name == "DshAnalysisView" and "result" in value:
        _check_fact_context(value["result"]["fact_context"], value["result"]["fact_refs"])
    if name == "DshDisplayEvent":
        has_refs = "fact_refs" in value["display"]
        if has_refs != ("fact_context" in value):
            raise DshContractError("Fact references require Gateway provenance")
        if has_refs:
            _check_fact_context(value["fact_context"], value["display"]["fact_refs"])
    if name == "DshHistoryPage":
        for event in value["events"]:
            validate("DshDisplayEvent", event)
    for response, field, child in (("DshAnalysisResponse", "analysis", "DshAnalysisView"),
                                   ("DshHistoryResponse", "history", "DshHistoryPage")):
        if name == response:
            validate(child, value[field])
    if name in K8S_TOOL_SCHEMAS:
        validate_payload_semantics(name, value)
    if name == "DshReadFact" and len(encoded) > MAX_FACT_BYTES:
        raise DshContractError("ReadFact exceeds size limit")
    if name == "DshToolFact" and len(encoded) > MAX_TOOL_FACT_BYTES:
        raise DshContractError("Tool fact exceeds size limit")
    if name == "DshObservabilityToolFact":
        validate_observability_semantics(value, encoded)
    if name in DISPLAY_SCHEMAS and len(encoded) > MAX_DISPLAY_BYTES:
        raise DshContractError("Display exceeds size limit")
    if name == "DshResourceTypeView":
        validate("DshResourceDisplay", value["display"])
    if name == "DshAcceptedFact":
        validate("DshToolFact", value["fact"])
        if value["tool_revision"] != value["fact"]["tool_revision"]:
            raise DshContractError("Accepted tool revision differs from its fact")
        validate("DshFactDisplay", value["display"])
    if name == "DshAcceptedObservabilityFact":
        validate("DshObservabilityToolFact", value["fact"])
        validate("DshFactDisplay", value["display"])
    if name == "DshFactsResponse":
        _check_fact_context(value["fact_context"], [item["fact"]["fact_id"] for item in value["facts"]])
        for item in value["facts"]:
            validate("DshAcceptedObservabilityFact" if "query_type" in item["fact"] else "DshAcceptedFact", item)
    if name == "DshToolCallRequest" and len(encoded) > MAX_TOOL_REQUEST_BYTES:
        raise DshContractError("Tool request exceeds size limit")
    if name == "DshToolGrant":
        tools = [(item["name"], item["version"]) for item in value["tools"]]
        if len(set(tools)) != len(tools):
            raise DshContractError("Duplicate tool revisions")
        skills = [item["name"] for item in value["skills"]]
        if len(set(skills)) != len(skills):
            raise DshContractError("Duplicate skills")
        for item in value["tools"]:
            if len(item["description"].encode("utf-8")) > MAX_TOOL_DESCRIPTION_BYTES:
                raise DshContractError("Tool description exceeds size limit")
        for item in value["skills"]:
            if (len(item["description"].encode("utf-8")) > MAX_SKILL_DESCRIPTION_BYTES
                    or len(item["content"].encode("utf-8")) > MAX_SKILL_CONTENT_BYTES):
                raise DshContractError("Skill text exceeds size limit")
    if name == "DshToolResultPackage" or (name == "DshToolCallResult" and value.get("status") == "fetched"):
        validate("DshObservabilityToolFact" if "query_type" in value["fact"] else "DshToolFact", value["fact"])
        if name == "DshToolResultPackage" and value["fact_id"] != value["fact"]["fact_id"]:
            raise DshContractError("Tool result fact mismatch")
    if name == "DshRuntimeInput":
        if value.get("purpose") == "change_plan":
            if (len(encoded) > MAX_PLANNING_INPUT_BYTES
                    or len(canonical_json(value["planning"])) > MAX_PLANNING_SNAPSHOT_BYTES):
                raise DshContractError("Planning input exceeds size limit")
            if planning_digest(value["planning"]) != value["input_digest"]:
                raise DshContractError("Planning input digest mismatch")
            return value
        message = value.get("purpose") == "chat"
        investigation = value.get("purpose") == "investigation"
        if investigation and len(value["content"].encode("utf-8")) > MAX_ANALYSIS_CONTENT_BYTES:
            raise DshContractError("Runtime analysis content exceeds size limit")
        if len(encoded) > (MAX_MESSAGE_INPUT_BYTES if message else MAX_INVESTIGATION_INPUT_BYTES if investigation else MAX_INPUT_BYTES):
            raise DshContractError("Runtime input exceeds size limit")
        for fact in value["facts"]:
            validate("DshReadFact", fact)
        if value["action"] == "start" and value["expected_cursor"] is not None:
            raise DshContractError("Start requires no cursor")
        if value["action"] == "continue" and value["expected_cursor"] is None:
            raise DshContractError("Continue requires a cursor")
    if name in {"DshInput", "DshMessageInput"} and value.get("action") == "message":
        ids = value.get("attachment_ids", [])
        if len(set(ids)) != len(ids):
            raise DshContractError("Duplicate attachments")
    return value


def _check_fact_context(context, ids):
    validate("DshFactContext", context)
    if ids != [ref["fact_id"] for ref in context["references"]]:
        raise DshContractError("Fact provenance must match references")


def validate_json_value(schema: dict[str, Any], value: object) -> object:
    """Validate JSON numeric semantics; named DTOs retain integer representation."""
    try:
        _validate(schema, value, json_numbers=True)
        canonical_json(value)
        return value
    except (KeyError, TypeError, ValueError, OverflowError, RecursionError) as exc:
        raise DshContractError("Invalid JSON value") from exc


def _json_equal(left: object, right: object, *, json_numbers: bool = False) -> bool:
    if json_numbers and type(left) in (int, float) and type(right) in (int, float):
        return (type(left) is int or math.isfinite(left)) and (type(right) is int or math.isfinite(right)) and left == right
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(_json_equal(left[key], right[key], json_numbers=json_numbers) for key in left)
    if isinstance(left, list):
        return len(left) == len(right) and all(_json_equal(a, b, json_numbers=json_numbers) for a, b in zip(left, right))
    return left == right


def _validate(schema: dict[str, Any], value: object, *, json_numbers: bool = False) -> None:
    if not schema:
        return
    if "$ref" in schema:
        return _validate(SCHEMAS[schema["$ref"].rsplit("/", 1)[-1]], value, json_numbers=json_numbers)
    if "oneOf" in schema:
        matches = 0
        for choice in schema["oneOf"]:
            try:
                _validate(choice, value, json_numbers=json_numbers)
                matches += 1
            except (ValueError, TypeError):
                pass
        if matches != 1:
            raise DshContractError("Expected exactly one input shape")
        return _validate({key: rule for key, rule in schema.items() if key != "oneOf"}, value, json_numbers=json_numbers)
    if "const" in schema and not _json_equal(value, schema["const"], json_numbers=json_numbers):
        raise DshContractError("Invalid constant")
    if "enum" in schema and not any(_json_equal(value, item, json_numbers=json_numbers) for item in schema["enum"]):
        raise DshContractError("Invalid enumeration")
    kind = schema.get("type")
    types = kind if isinstance(kind, list) else [kind]
    actual = {dict: "object", list: "array", str: "string", int: "integer", float: "number", bool: "boolean", type(None): "null"}.get(type(value))
    if json_numbers and type(value) is float and math.isfinite(value) and value.is_integer():
        actual = "integer"
    if kind is not None and actual not in types and not (actual == "integer" and "number" in types):
        raise DshContractError("Invalid value type")
    if value is None:
        return
    if isinstance(value, dict) and any(key in schema for key in ("type", "properties", "required", "additionalProperties")):
        fields = schema.get("properties", {})
        extra = schema.get("additionalProperties", False)
        if (not extra and set(value) - set(fields)) or set(schema.get("required", [])) - set(value):
            raise DshContractError("Invalid object fields")
        for key, item in value.items():
            _validate(fields.get(key, extra if isinstance(extra, dict) else {}), item, json_numbers=json_numbers)
    elif isinstance(value, list):
        if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", len(value)):
            raise DshContractError("Invalid item count")
        if schema.get("uniqueItems"):
            duplicate = (any(_json_equal(item, previous, json_numbers=True) for index, item in enumerate(value)
                             for previous in value[:index]) if json_numbers else
                         len({canonical_json(item) for item in value}) != len(value))
            if duplicate:
                raise DshContractError("Duplicate array items")
        for item in value:
            _validate(schema.get("items", {}), item, json_numbers=json_numbers)
    elif isinstance(value, str):
        if not schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", len(value)):
            raise DshContractError("Invalid text length")
        if "pattern" in schema and re.fullmatch(schema["pattern"], value) is None:
            raise DshContractError("Invalid text pattern")
        if schema.get("format") == "date-time":
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.utcoffset() is None or (not schema.get("x-dsh-allow-offset") and parsed.utcoffset().total_seconds() != 0):
                raise DshContractError("Expected UTC timestamp")
    elif type(value) in {int, float} and not schema.get("minimum", value) <= value <= schema.get("maximum", value):
        raise DshContractError("Invalid numeric range")


def encode_cursor(native_id: str, runtime_epoch: str, seq: int) -> str:
    value = validate("DshCursor", {"native_id": native_id, "runtime_epoch": runtime_epoch, "seq": seq})
    return base64.urlsafe_b64encode(canonical_json(value)).rstrip(b"=").decode("ascii")


def decode_cursor(cursor: str, *, native_id: str | None = None, runtime_epoch: str | None = None) -> dict[str, Any]:
    try:
        if not isinstance(cursor, str) or not 1 <= len(cursor) <= 1024:
            raise ValueError("length")
        raw = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        value = validate("DshCursor", json.loads(raw))
        if native_id is not None and value["native_id"] != native_id:
            raise ValueError("session")
        if runtime_epoch is not None and value["runtime_epoch"] != runtime_epoch:
            raise ValueError("epoch")
        return value
    except (ValueError, TypeError, UnicodeError) as exc:
        raise DshContractError("Invalid cursor") from exc
