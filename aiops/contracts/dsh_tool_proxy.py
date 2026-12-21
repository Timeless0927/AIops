"""Shared wire shapes and bounds for session-scoped, read-only dsh tools."""
from __future__ import annotations

TOOL_K8S_DEPLOYMENT_STATUS = "k8s_deployment_status"
TOOL_K8S_DEPLOYMENT_STATUS_REVISION = TOOL_K8S_DEPLOYMENT_STATUS + "@1"
TOOL_RESULT_MARKER = "aiops_tool_result_v1"
TOOL_CALLBACK_PATH = "/internal/v1/dsh-tools/calls"
GRANT_TTL_SECONDS = 15 * 60
MAX_GRANT_CALLS = 24
MAX_TOOL_RESULT_BYTES = 32 * 1024
MAX_GRANT_RESULT_BYTES = 96 * 1024
MAX_TOOL_REQUEST_BYTES = 16 * 1024
MAX_GLOBAL_IN_FLIGHT = 4
MAX_GRANT_IN_FLIGHT = 2
MAX_CALLBACK_CONNECTIONS = 8
RUNTIME_HEALTH_TIMEOUT_SECONDS = 2
GATEWAY_HANDLER_TIMEOUT_SECONDS = 20
CALLBACK_TIMEOUT_SECONDS = 25
PLUGIN_WAIT_SECONDS = 30
MAX_GRANT_TOOLS = 16
MAX_GRANT_SKILLS = 8
MAX_TOOL_DESCRIPTION_BYTES = 512
MAX_SKILL_DESCRIPTION_BYTES = 200
MAX_SKILL_CONTENT_BYTES = 16 * 1024

# Fixed text is safe to return at the trust boundary; never echo input values.
ERRORS = {
    "invalid_request": (400, "Invalid tool request"),
    "unauthorized": (401, "Invalid tool callback signature"),
    "forbidden_service_role": (403, "Service role is not permitted"),
    "nonce_replayed": (409, "Tool callback nonce has already been used"),
    "request_replayed": (409, "Tool request has already been used"),
    "stale_epoch": (409, "Runtime epoch changed"),
    "runtime_state_unknown": (503, "Runtime state cannot be confirmed"),
    "capability_denied": (403, "Tool capability is unavailable"),
    "context_inactive": (403, "Tool context is inactive"),
    "principal_revoked": (403, "Tool principal is no longer authorized"),
    "scope_changed": (403, "Tool resource binding changed"),
    "admission_revoked": (403, "Tool profile is no longer admitted"),
    "tool_not_allowed": (403, "Tool is not allowed"),
    "budget_exhausted": (429, "Tool budget is exhausted"),
    "grant_expired": (403, "Tool grant has expired"),
    "session_budget_exhausted": (429, "Session tool budget is exhausted"),
    "tool_busy": (429, "Tool capacity is full"),
    "cluster_not_ready": (503, "Connector is unavailable or not read-verified"),
    "connector_read_failed": (502, "Connector read failed"),
    "result_withheld": (410, "Tool result was withheld"),
    "audit_unavailable": (503, "Tool audit is unavailable"),
    "tool_proxy_disabled": (503, "Tool proxy is disabled"),
    "resource_type_unsupported": (400, "Resource type is unsupported"),
    "integration_changed": (403, "Provider Integration changed"),
    "integration_unavailable": (503, "Provider Integration is unavailable"),
    "verification_changed": (403, "Provider verification changed"),
    "anchor_invalid": (502, "Provider instance anchor is invalid"),
    "scope_unverifiable": (502, "Provider scope cannot be verified"),
    "tool_set_too_large": (400, "Tool set exceeds size limit"),
    "scope_not_legacy_representable": (400, "Resource scope cannot be represented by legacy contract"),
    "query_too_large": (400, "Rendered query exceeds size limit"),
}


TOOL_ERROR_GAPS = (
    "selector_unsupported", "service_unresolved", "service_selector_mismatch",
    "pod_not_in_scope", "deployment_absent", "too_many_objects", "subread_failed",
    "output_truncated", "invalid_response",
    "owner_snapshot_invalid", "owner_unresolved", "owner_snapshot_incomplete", "owner_coverage_limited",
    "deployment_identity_unverified", "deployment_recreated", "name_reused",
    "result_out_of_scope", "integration_scope_unverified", "ambiguous_capability_owner",
    "logs_truncated", "topology_unavailable", "peers_withheld",
)


def _text(maximum=200, **extra):
    return {"type": "string", "minLength": 1, "maxLength": maximum, **extra}


def _obj(properties, optional=()):
    return {"type": "object", "additionalProperties": False,
            "required": [key for key in properties if key not in optional], "properties": properties}


def _ref(name):
    return {"$ref": "#/components/schemas/" + name}


# DTO declarations only: these do not register, enable or issue any tool.
METRICS = (
    "pod_ready", "pod_restarts", "container_waiting", "container_last_terminated",
    "deployment_available_replicas", "http_request_rate", "http_5xx_rate", "http_latency_p95",
)
RFC3339_TIME = _text(64, format="date-time", **{
    "pattern": r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9](?:\.[0-9]+)?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])(?![\s\S])",
    "x-dsh-allow-offset": True,
})
_DNS_LABEL = r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?"
_POD = _text(253, pattern=rf"^{_DNS_LABEL}(?:\.{_DNS_LABEL})*(?![\s\S])")
_CONTAINER_NAME = _text(63, pattern=rf"^{_DNS_LABEL}(?![\s\S])")
_FILTER = {"type": "array", "maxItems": 3,
           "items": _text(128, pattern=r"^[^\x00-\x1f\x7f]*(?![\s\S])")}
_QUERY_INPUT = {"end": RFC3339_TIME, "pod_name": _POD}
_COUNT = {"type": "integer", "minimum": 0}
_DIGEST = _text(64, pattern="^[0-9a-f]{64}$")
_WINDOW = _obj({"start": RFC3339_TIME, "end": RFC3339_TIME,
                "step_seconds": {"type": "number", "minimum": 15}})
_LOG_WINDOW = _obj({"start": RFC3339_TIME, "end": RFC3339_TIME})
_POINT = {"type": "array", "minItems": 2, "maxItems": 2, "items": {"type": "number"}}
_SERIES_VALUES = {"first": _POINT, "last": _POINT, "sample_count": _COUNT}
_SERIES = {"oneOf": [
    _obj({"pod": _POD, "container": _CONTAINER_NAME, "reason": _text(256), **_SERIES_VALUES},
         ("container", "reason")),
    _obj({"deployment": _POD, **_SERIES_VALUES}),
]}
_OBSERVABILITY_BASE = {
    "fact_id": _text(), "deployment_target_id": _text(), "binding_fingerprint": _DIGEST,
    "observed_at": RFC3339_TIME,
    "source": _obj({"integration_id": _text(), "integration_revision": _text(), "capability_version": _text()}),
    "scope": _obj({"cluster_id": _text(), "namespace": _text(63), "deployment": _POD,
                   "pods_digest": _DIGEST, "pod_count": {**_COUNT, "maximum": 50},
                   "owner_scrape_interval_seconds": {"type": "integer", "const": 15}},
                  ("pods_digest", "pod_count", "owner_scrape_interval_seconds")),
    "query": _obj({"rendered_digest": _DIGEST, "rendered": _text(1024),
                   "start": RFC3339_TIME, "end": RFC3339_TIME,
                   "step_seconds": {"type": "number", "minimum": 15}}, ("rendered", "step_seconds")),
    "gaps": {"type": "array", "maxItems": 100, "items": {"enum": list(TOOL_ERROR_GAPS)}},
}
_FACT = {"oneOf": [_ref("DshToolFact"), _ref("DshObservabilityToolFact")]}


_CAPABILITY = _text(43, pattern="^[A-Za-z0-9_-]{43}$")
_REQUEST_ID = _text(32, pattern="^[0-9a-f]{32}$")
_TOOL = _obj({"name": _text(64, pattern="^[a-z][a-z0-9_]{0,63}$"),
              "version": {"type": "integer", "minimum": 1}})
_BUDGET = _obj({"calls_remaining": {"type": "integer", "minimum": 0},
                "result_bytes_remaining": {"type": "integer", "minimum": 0}})
_RESULT_IDS = {"request_id": _REQUEST_ID, "tool_call_id": _text()}

SCHEMAS = {
    "DshQueryMetricsInput": _obj({
        "metric": {"enum": list(METRICS)},
        "window": {"enum": ["15m", "30m", "1h", "3h", "6h"], "default": "1h"}, **_QUERY_INPUT,
    }, ("window", "end", "pod_name")),
    "DshQueryLogsInput": _obj({
        "window": {"enum": ["5m", "15m", "30m", "1h"], "default": "15m"}, **_QUERY_INPUT,
        "container": _CONTAINER_NAME, "contains": _FILTER, "exclude": _FILTER,
        "errors_only": {"type": "boolean", "default": False},
        "limit": {"type": "integer", "minimum": 1, "maximum": 30, "default": 20},
    }, ("window", "end", "pod_name", "container", "contains", "exclude", "errors_only", "limit")),
    "DshMetricsData": _obj({
        "metric": {"enum": list(METRICS)}, "unit": _text(32), "window": _WINDOW,
        "series": {"type": "array", "maxItems": 30, "items": _SERIES},
        "series_count": _COUNT, "omitted_series": _COUNT,
    }),
    "DshLogsData": _obj({
        "window": _LOG_WINDOW, "lines": {"type": "array", "maxItems": 30, "items": _obj({
            "ts": RFC3339_TIME, "pod": _POD, "container": _CONTAINER_NAME,
            "line": {"type": "string", "maxLength": 1024},
        })}, "effective_limit": {"type": "integer", "minimum": 1, "maximum": 30},
        "returned_by_backend": _COUNT, "limit_reached": {"type": "boolean"},
        "backend_truncated": {"type": "boolean"}, "omitted_lines": _COUNT,
        "truncated_lines": _COUNT, "redacted_lines": _COUNT,
    }),
    "DshObservabilityToolFact": {"oneOf": [
        _obj({**_OBSERVABILITY_BASE, "query_type": {"const": query_type}, "data": data})
        for query_type, data in (
            ("prometheus.metric.v1", _ref("DshMetricsData")),
            ("loki.logs.v1", _ref("DshLogsData")),
            # Reserved DTO support; no Topology input, manifest or registration.
            ("topology.service.v1", {"type": "object", "additionalProperties": True}),
        )
    ]},
    "DshToolGrant": _obj({
        "capability": _CAPABILITY, "expires_at": _text(64, format="date-time"),
        "tools": {"type": "array", "items": _obj({
            **_TOOL["properties"], "description": _text(MAX_TOOL_DESCRIPTION_BYTES),
            "input_schema": {"type": "object", "additionalProperties": True},
        }), "minItems": 1, "maxItems": MAX_GRANT_TOOLS},
        "skills": {"type": "array", "maxItems": MAX_GRANT_SKILLS, "items": _obj({
            "name": _text(100, pattern="^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$"),
            "description": _text(MAX_SKILL_DESCRIPTION_BYTES), "when_to_use": _text(2000),
            "content": _text(MAX_SKILL_CONTENT_BYTES),
        }, ("when_to_use",))},
        "max_calls": {"type": "integer", "minimum": 1},
        "max_result_bytes": {"type": "integer", "minimum": 1},
    }),
    "DshToolCallRequest": _obj({
        "capability": _CAPABILITY, "native_id": _text(), "input_operation_id": _text(), **_RESULT_IDS,
        "tool": _TOOL["properties"]["name"], "tool_version": _TOOL["properties"]["version"],
        "arguments": {"type": "object", "additionalProperties": True},
    }),
    "DshToolCallResult": {"oneOf": [
        _obj({"status": {"const": "fetched"}, **_RESULT_IDS, "fact": _FACT, "budget": _BUDGET}),
        _obj({"status": {"const": "pending"}, **_RESULT_IDS, "command_ref": _text(), "budget": _BUDGET}),
        _obj({"error": _obj({"code": {"enum": list(ERRORS)}, "message": _text(500),
                              "gap": {"enum": list(TOOL_ERROR_GAPS)}}, ("gap",)),
              "request_id": _REQUEST_ID}, ("request_id",)),
    ]},
    "DshToolResultPackage": _obj({TOOL_RESULT_MARKER: {"const": True},
                                  "fact_id": _text(), "fact": _FACT}),
}


def validate_observability_semantics(value, encoded):
    """Enforce UTF-8 wire bounds; admission and query execution live elsewhere."""
    maximum = {"prometheus.metric.v1": 12, "loki.logs.v1": 24, "topology.service.v1": 8}
    if len(encoded) > maximum[value["query_type"]] * 1024:
        raise ValueError("Observability fact exceeds size limit")
    if len(value["query"].get("rendered", "").encode("utf-8")) > 1024:
        raise ValueError("Rendered query exceeds display limit")
    if value["query_type"] == "loki.logs.v1" and any(
            len(row["line"].encode("utf-8")) > 1024 for row in value["data"]["lines"]):
        raise ValueError("Log line exceeds size limit")
