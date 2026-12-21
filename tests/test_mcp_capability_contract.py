"""Fixed MCP descriptions and their public, offline consumers."""

from __future__ import annotations

import io
import json
from email.message import Message

import pytest

from aiops.contracts.mcp_capabilities import approved_capabilities, approved_capability
from apps.observability_http import make_handler

EXPECTED = {
    "query_metrics": {
        "name": "query_metrics", "version": "prometheus-query-v1",
        "read_only": True, "mutation": False, "path": "/query_metrics",
    },
    "query_logs": {
        "name": "query_logs", "version": "loki-query-v1",
        "read_only": True, "mutation": False, "path": "/query_logs",
    },
    "get_service_topology": {
        "name": "get_service_topology", "version": "topology-query-v1",
        "read_only": True, "mutation": False, "path": "/get_service_topology",
    },
}


def test_fixed_descriptions_are_independent_values() -> None:
    assert approved_capabilities() == EXPECTED
    for name, expected in EXPECTED.items():
        actual = approved_capability(name)
        assert actual == expected
        assert actual is not None
        actual["version"] = "changed"
        assert approved_capability(name) == expected
    changed = approved_capabilities()
    changed["query_metrics"]["mutation"] = True
    changed.pop("query_logs")
    assert approved_capabilities() == EXPECTED
    for name in ("unknown", "delete_pod", "run_k8s_read"):
        assert approved_capability(name) is None


@pytest.mark.parametrize("name", [*EXPECTED, "unknown", "delete_pod"])
def test_public_health_handler_preserves_json_without_network(name: str) -> None:
    async def forbidden_query(_payload):
        raise AssertionError("health must not execute a query")

    query_path = f"/{name}"
    handler_type = make_handler(
        service_name="contract-provider", tool_name=name,
        query_path=query_path, query_handler=forbidden_query,
    )
    handler = object.__new__(handler_type)
    handler.command, handler.path = "GET", "/healthz"
    handler.request_version = "HTTP/1.1"
    handler.requestline = "GET /healthz HTTP/1.1"
    handler.headers = Message()
    handler.headers["X-Request-ID"] = "capability-contract"
    handler.headers["X-Correlation-ID"] = "capability-contract"
    handler.rfile, handler.wfile = io.BytesIO(), io.BytesIO()
    handler.do_GET()

    head, body = handler.wfile.getvalue().split(b"\r\n\r\n", 1)
    assert head.split(b" ", 2)[1] == b"200"
    headers = Message()
    for line in head.split(b"\r\n")[1:]:
        key, value = line.decode().split(": ", 1)
        headers[key] = value
    assert headers.get_content_type() == "application/json"
    assert int(headers["Content-Length"]) == len(body)
    expected = {
        "service": "contract-provider", "status": "ok", "tool_name": name,
        "query_path": query_path,
        "capabilities": [EXPECTED[name]] if name in EXPECTED else [],
    }
    assert body == json.dumps(expected, sort_keys=True, separators=(",", ":")).encode()
