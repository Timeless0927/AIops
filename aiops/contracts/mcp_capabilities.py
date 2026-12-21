"""Fixed descriptions shared by MCP providers and their consumers."""

from __future__ import annotations

_CAPABILITIES = {
    "query_metrics": ("prometheus-query-v1", "/query_metrics"),
    "query_logs": ("loki-query-v1", "/query_logs"),
    "get_service_topology": ("topology-query-v1", "/get_service_topology"),
}


def _description(name: str, version: str, path: str) -> dict[str, object]:
    return {
        "name": name, "version": version, "read_only": True,
        "mutation": False, "path": path,
    }


def approved_capability(name: str) -> dict[str, object] | None:
    """Return a fresh description, or None for a non-MCP capability."""
    configured = _CAPABILITIES.get(name)
    if configured is None:
        return None
    return _description(name, *configured)


def approved_capabilities() -> dict[str, dict[str, object]]:
    """Return independent descriptions for the fixed MCP capabilities."""
    return {
        name: _description(name, version, path)
        for name, (version, path) in _CAPABILITIES.items()
    }
