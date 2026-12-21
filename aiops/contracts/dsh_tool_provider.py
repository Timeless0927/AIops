"""Generic Provider envelopes and accepted facts, independent of dispatch."""

from .dsh_tool_proxy import RFC3339_TIME


def _text(maximum=200, **extra):
    return {"type": "string", "minLength": 1, "maxLength": maximum, **extra}


def _object(properties, optional=()):
    return {"type": "object", "additionalProperties": False,
            "required": [key for key in properties if key not in optional], "properties": properties}


def _array(items, maximum):
    return {"type": "array", "items": items, "maxItems": maximum}


def _ref(name):
    return {"$ref": "#/components/schemas/" + name}


MAX_TOOL_FACT_BYTES = 64 * 1024

_REVISION = _text(200, pattern=r"^[a-z][a-z0-9_.]*@[1-9][0-9]*$")
# ResourceTypes owns type_id (1..200 chars) and version (1..2147483647).
_RESOURCE_REVISION = _text(211, pattern=(
    r"^[A-Za-z][A-Za-z0-9_.-]{0,199}@"
    r"(?:[1-9][0-9]{0,8}|1[0-9]{9}|20[0-9]{8}|21[0-3][0-9]{7}|214[0-6][0-9]{6}|"
    r"2147[0-3][0-9]{5}|21474[0-7][0-9]{4}|214748[0-2][0-9]{3}|2147483[0-5][0-9]{2}|"
    r"21474836[0-3][0-9]|214748364[0-7])$"
))
_TIME = _text(64, format="date-time")
_DIGEST = _text(64, pattern="^[0-9a-f]{64}$")
_DATA = {"type": "object", "additionalProperties": True}
_GAPS = _array(_text(100, pattern="^[a-z][a-z0-9_]*$"), 100)

SCHEMAS = {
    "DshFactReference": _object({
        "fact_id": _text(), "origin_input_id": {**_text(), "type": ["string", "null"]},
        "observed_at": {**RFC3339_TIME, "type": ["string", "null"]},
        "relation": {"enum": ["same_input", "historical", "unknown"]},
    }),
    "DshFactContext": _object({
        "input_operation_id": {**_text(), "type": ["string", "null"]},
        "references": _array(_ref("DshFactReference"), 100),
    }),
    "DshProviderRequest": _object({
        "request_id": _text(32, pattern="^[0-9a-f]{32}$"),
        "tool": _text(64, pattern="^[a-z][a-z0-9_]{0,63}$"),
        "tool_version": {"type": "integer", "minimum": 1},
        "target": _object({
            "target_id": _text(), "resource_type": _RESOURCE_REVISION,
            "identity": {"type": "object", "additionalProperties": _text(4096)},
            "anchor": _DATA,
        }, ("anchor",)),
        "arguments": _DATA,
        "limits": _object({
            "max_result_bytes": {"type": "integer", "minimum": 1, "maximum": MAX_TOOL_FACT_BYTES},
            "deadline": _TIME,
        }),
    }),
    "DshProviderResult": _object({
        "target_id": _text(), "anchor": _DATA, "observed_at": _TIME, "data": _DATA, "gaps": _GAPS,
    }, ("anchor",)),
    "DshToolFact": _object({
        "fact_id": _text(), "tool_revision": _REVISION, "resource_type": _RESOURCE_REVISION,
        "target_id": _text(), "binding_fingerprint": _DIGEST, "observed_at": _TIME,
        "source": _object({
            "provider_kind": {"enum": ["builtin", "mcp"]}, "ref": _text(),
            "integration_revision": _text(), "verification_id": _text(), "verification_digest": _DIGEST,
        }, ("integration_revision", "verification_id", "verification_digest")),
        "gaps": _GAPS, "data": _DATA,
        "deployment_created_at": RFC3339_TIME,
    }, ("deployment_created_at",)),
    "DshAcceptedFact": _object({
        "tool_revision": _REVISION, "fact": _ref("DshToolFact"), "display": _ref("DshFactDisplay"),
    }),
    "DshAcceptedObservabilityFact": _object({
        "tool_revision": _REVISION, "fact": _ref("DshObservabilityToolFact"), "display": _ref("DshFactDisplay"),
    }),
    "DshFactsResponse": _object({
        "request_id": {"type": "string"},
        "facts": _array({"oneOf": [_ref("DshAcceptedFact"), _ref("DshAcceptedObservabilityFact")]}, 100),
        "fact_context": _ref("DshFactContext"),
    }),
}
