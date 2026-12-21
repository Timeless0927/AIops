"""Pure MCP configuration normalization and exact capability observation policy."""

from __future__ import annotations

from urllib.parse import urlparse

JSON = dict[str, object]


class MCPRegistryError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def normalize_configuration(
    name: object, endpoint: object, capabilities: object, enabled: object,
) -> JSON:
    if not isinstance(enabled, bool):
        raise MCPRegistryError("invalid_request", "enabled must be boolean")
    normalized_endpoint = _endpoint(endpoint)
    normalized_capabilities = _policy(capabilities)
    return {
        "name": _text(name, "name", 200), "endpoint": normalized_endpoint,
        "capabilities": normalized_capabilities,
        "enabled": enabled,
    }


def _endpoint(value: object) -> str:
    endpoint = _text(value, "endpoint", 2_000).rstrip("/")
    parsed = urlparse(endpoint)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise MCPRegistryError("invalid_integration", "MCP endpoint is invalid")
    return endpoint


def _policy(value: object) -> list[JSON]:
    if not isinstance(value, list) or not value:
        raise MCPRegistryError("invalid_integration", "At least one capability policy is required")
    normalized: list[JSON] = []
    names: set[str] = set()
    for item in value:
        if not isinstance(item, dict) or set(item) not in ({"name", "version", "read_only"}, {"name", "version", "read_only", "mutation"}):
            raise MCPRegistryError("invalid_integration", "Capability policy fields are invalid")
        name = _text(item["name"], "capability name", 200)
        version = _text(item["version"], "capability version", 200)
        if (name in names or not isinstance(item["read_only"], bool)
                or ("mutation" in item and not isinstance(item["mutation"], bool))):
            raise MCPRegistryError("invalid_integration", "Capability policy is invalid")
        names.add(name)
        normalized.append({"name": name, "version": version, "read_only": item["read_only"],
                           **({"mutation": item["mutation"]} if "mutation" in item else {})})
    return sorted(normalized, key=lambda item: str(item["name"]))


def observe_health(value: object) -> tuple[str, str | None, list[JSON] | None]:
    if not isinstance(value, dict) or value.get("status") != "ok":
        return "unavailable", "health_unavailable", None
    raw = value.get("capabilities")
    if not isinstance(raw, list) and value.get("tool_name") is not None:
        raw = [{
            "name": value.get("tool_name"), "version": value.get("version"),
            "read_only": value.get("read_only"), "mutation": value.get("mutation"),
            "path": value.get("query_path"),
        }]
    if not isinstance(raw, list) or not raw:
        return "ok", None, []
    snapshot: list[JSON] = []
    for item in raw:
        if not isinstance(item, dict) or set(item) != {"name", "version", "read_only", "mutation", "path"}:
            return "ok", None, []
        try:
            snapshot.append({
                "name": _text(item["name"], "capability name", 200),
                "version": _text(item["version"], "capability version", 200),
                "read_only": item["read_only"], "mutation": item["mutation"],
                "path": _path(item["path"]),
            })
        except MCPRegistryError:
            return "ok", None, []
    return "ok", None, sorted(snapshot, key=lambda item: str(item["name"]))


def capability_denial(policy: list[JSON], observed: list[JSON] | None) -> str | None:
    if observed is None or len(policy) != len(observed):
        return "capability_snapshot_changed"
    if len({item["name"] for item in observed}) != len(observed):
        return "capability_snapshot_changed"
    for configured, actual in zip(policy, observed, strict=True):
        if (configured["name"] != actual["name"] or configured["version"] != actual["version"]
                or configured.get("read_only") is not True or actual.get("read_only") is not True
                or configured.get("mutation", False) is not False or actual.get("mutation") is not False):
            return "capability_snapshot_changed"
    return None


def _path(value: object) -> str:
    path = _text(value, "capability path", 500)
    if not path.startswith("/") or "?" in path or "#" in path:
        raise MCPRegistryError("invalid_integration", "Capability path is invalid")
    return path


def _text(value: object, field: str, maximum: int) -> str:
    normalized = value.strip() if isinstance(value, str) else ""
    if not normalized or len(normalized) > maximum:
        raise MCPRegistryError("invalid_request", f"{field} is required")
    return normalized
