"""Pure Provider envelope, output and instance-anchor validation for Tool Access."""
from datetime import datetime, timezone

from aiops.contracts.dsh import canonical_json, validate, validate_json_value
from .resource_authorization import ResourceReadError


def provider_request(call, scope, registration, *, anchor, now):
    target = {"target_id": scope.deployment_target_id, "resource_type": scope.resource_type_revision,
              "identity": dict(scope.identity)}
    if anchor is not None:
        target["anchor"] = anchor
    return validate("DshProviderRequest", {**{key: call[key] for key in (
        "request_id", "tool", "tool_version", "arguments")}, "target": target,
        "limits": {"max_result_bytes": registration["max_result_bytes"],
                   "deadline": datetime.fromtimestamp(now + registration["timeout_seconds"], timezone.utc)
                   .isoformat().replace("+00:00", "Z")}})


def provider_source(registration, binding=None):
    ref = registration["provider_ref"]
    if registration["provider_kind"] == "builtin":
        return {"provider_kind": "builtin", "ref": f"{ref['adapter']}@{ref['adapter_version']}"}
    return {"provider_kind": "mcp", "ref": binding["integration_id"], **{key: binding[key] for key in (
        "integration_revision", "verification_id", "verification_digest")}}


def accepted_result(registration, scope, raw, *, source, anchor_path, fact_id):
    """Validate untrusted results before opening the delivery transaction."""
    try:
        if not isinstance(raw, dict):
            raise ValueError("Expected Provider result object")
        if len(canonical_json(raw)) > registration["max_result_bytes"]:
            raise _size_error(registration)
        anchor = normalized_anchor(raw.get("anchor"), anchor_path)
        validate("DshProviderResult", raw)
        if raw["target_id"] != scope.deployment_target_id:
            raise ValueError("Wrong result target")
        validate_json_value(registration["output_schema"], raw["data"])
        creation = {}
        if (source.get("provider_kind") == "builtin"
                and scope.resource_type_revision == "k8s.deployment@1"
                and anchor_path == "metadata.uid"
                and "creationTimestamp" in raw["anchor"]["metadata"]):
            creation["deployment_created_at"] = raw["anchor"]["metadata"]["creationTimestamp"]
        fact = validate("DshToolFact", {
            "fact_id": fact_id, "tool_revision": registration["tool_revision"],
            "resource_type": scope.resource_type_revision, "target_id": scope.deployment_target_id,
            "binding_fingerprint": scope.binding_fingerprint, "observed_at": raw["observed_at"],
            "source": source, "gaps": raw["gaps"], "data": raw["data"], **creation,
        })
        payload = canonical_json(fact)
        if len(payload) > min(65536, registration["max_result_bytes"]):
            raise _size_error(registration)
        return fact, payload, anchor
    except (ValueError, TypeError, KeyError, RecursionError) as exc:
        if isinstance(exc, ResourceReadError):
            raise
        raise ResourceReadError("scope_unverifiable", "Invalid Provider result") from None


def normalized_anchor(anchor, path):
    if path is None:
        return None
    value = anchor
    try:
        for key in path.split("."):
            value = value[key]
        if (not isinstance(value, str) or not value.strip() or len(value.encode()) > 4096
                or any(ord(char) < 32 or ord(char) == 127 for char in value)):
            raise ValueError("Invalid anchor")
    except (KeyError, TypeError, ValueError, UnicodeError):
        raise ResourceReadError("anchor_invalid", "Invalid Provider instance anchor") from None
    for key in reversed(path.split(".")):
        value = {key: value}
    return value


def _size_error(registration):
    if registration.get("provider_kind") == "builtin":
        error = ResourceReadError("connector_read_failed", "Builtin result exceeds limit")
        error.gap = "output_truncated"
        return error
    return ResourceReadError("budget_exhausted", "Provider result exceeds limit")
