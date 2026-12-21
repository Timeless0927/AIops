"""Native Change Plan transport and public Gateway planning projections."""

import hashlib
import json

MAX_PLANNING_SNAPSHOT_BYTES = 128 * 1024
MAX_PLANNING_INPUT_BYTES = 160 * 1024
MAX_PLANNING_OUTPUT_BYTES = 256 * 1024
MAX_PLANNING_RESULT_BYTES = 6 * MAX_PLANNING_OUTPUT_BYTES + 16 * 1024
PLANNING_QUERY_KIND = "change_plan"


def planning_digest(planning):
    return hashlib.sha256(json.dumps(planning, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def text(maximum=200, nullable=False, empty=False):
    return {"type": ["string", "null"] if nullable else "string", "minLength": 0 if empty else 1,
            "maxLength": maximum}


def obj(properties):
    return {"type": "object", "additionalProperties": False, "required": list(properties), "properties": properties}


def ref(name):
    return {"$ref": f"#/components/schemas/{name}"}


def nullable(schema):
    return {"oneOf": [schema, {"type": "null"}]}


DIGEST = {**text(64), "pattern": "^[0-9a-f]{64}$"}
JSON_OBJECT = {"type": "object", "additionalProperties": True}
SCHEMAS = {
    "ChangePlanningSnapshot": obj({
        "change_request_id": text(), "incident_id": text(), "desired_outcome": text(2000),
        "context": text(4000, empty=True),
        "facts": obj({"incident": JSON_OBJECT, "resource": JSON_OBJECT,
                      "evidence_steps": {"type": "array", "items": JSON_OBJECT, "maxItems": 1000},
                      "change_intent": {"enum": ["generic", "controlled_restart"]}}),
        "inputs": {"type": "array", "maxItems": 100,
                   "items": obj({"question": text(2000), "content": text(4000)})},
    }),
    "DshRuntimeChangePlanInput": obj({
        "capacity_class": {"const": "interactive"},
        "purpose": {"const": "change_plan"}, "operation_id": text(), "action": {"const": "start"},
        "model_revision": text(), "runtime_epoch": text(), "profile_digest": DIGEST,
        "input_digest": DIGEST, "planning": ref("ChangePlanningSnapshot"),
    }),
    "DshRuntimeChangePlanView": obj({
        "capacity_class": {"enum": ["interactive", "alert", None]},
        "native_id": text(), "runtime_epoch": text(),
        "input_operation_id": text(nullable=True), "model_revision": text(nullable=True),
        "input_runtime_epoch": text(nullable=True), "input_profile_digest": nullable(DIGEST),
        "input_digest": nullable(DIGEST),
        "input_seq": {"type": "integer", "minimum": -1},
        "turn_start_seq": {"type": "integer", "minimum": -1},
        "turn_end_seq": {"type": "integer", "minimum": -1},
        "execution": {"enum": ["not_started", "running", "completed", "interrupted", "failed", "unknown"]},
        "tool_activity": {"enum": ["none", "present", "unknown"]},
        "output": nullable(obj({"text": text(MAX_PLANNING_OUTPUT_BYTES), "sha256": DIGEST,
                                "utf8_bytes": {"type": "integer", "minimum": 1, "maximum": MAX_PLANNING_OUTPUT_BYTES}})),
        "error_code": text(nullable=True),
    }),
    "ChangePlanningSubmission": obj({
        "input_id": text(), "change_request_id": text(), "action": {"enum": ["submit", "input", "retry"]},
        "admission": {"enum": ["reserved", "submitted", "rejected", "uncertain"]},
        "model_revision": text(nullable=True), "error_code": text(nullable=True),
    }),
    "ChangeRequestPlanning": obj({
        "engine": {"enum": ["dsh", "diagnosis"]},
        "execution": {"enum": ["not_started", "running", "completed", "interrupted", "failed", "unknown", None]},
        "latest_submission": nullable(ref("ChangePlanningSubmission")),
        "result_projected": {"type": ["boolean", "null"]}, "error_code": text(nullable=True),
        "allowed_actions": {"type": "array", "items": {"enum": ["input", "retry"]}, "maxItems": 2},
        "poll_after_ms": {"enum": [1000, None]},
    }),
}
