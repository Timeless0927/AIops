"""Isolated real Gateway HTTP fixture for the two registry scope contracts."""
from __future__ import annotations

from contextlib import contextmanager
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import threading

import jsonschema

from apps.aiops_k8s_gateway import main as gateway_main
from apps.aiops_k8s_gateway.connector_commands import ConnectorCommands
from apps.aiops_k8s_gateway.connector_enrollments import ConnectorEnrollments
from apps.aiops_k8s_gateway.gateway_db import GatewayDatabase
from apps.aiops_k8s_gateway.resource_types import ResourceTypes
from test_gateway_resource_type_registration import enable
from test_gateway_v1_mcp_registry_contract import _request, _login

CANONICAL = [{"resource_type": "synthetic.netdevice@1", "match": {"device": None, "site": "east"}}]
LEGACY = [{"cluster_id": "cluster-a", "namespace": None}]


@contextmanager
def registry_http(tmp_path, monkeypatch):
    monkeypatch.setenv("AIOPS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AIOPS_BOOTSTRAP_ADMIN_PASSWORD", "admin-pass")
    monkeypatch.delenv("AIOPS_IDENTITY_CONFIG", raising=False)
    database = GatewayDatabase(tmp_path / "gateway.db")
    enable(ResourceTypes(database))
    enrollments = ConnectorEnrollments(database)
    monkeypatch.setattr(gateway_main, "_DATABASE", database)
    monkeypatch.setattr(gateway_main, "_CONNECTOR_ENROLLMENTS", enrollments)
    monkeypatch.setattr(gateway_main, "_CONNECTOR_COMMANDS", ConnectorCommands(
        database, available_connector_in=enrollments.require_available_connector_in,
        lease_identity_matches_in=enrollments.lease_identity_matches_in))
    server = ThreadingHTTPServer(("0.0.0.0", 0), gateway_main.GatewayHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        cookie, csrf = _login(base)
        def call(path, *, method="GET", body=None, request_id="registry-scope-http", **auth):
            return _request(base + path, method=method, body=body, request_id=request_id,
                            cookie=auth.get("cookie", cookie), csrf=auth.get("csrf", csrf))[:2]
        yield database, call
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def validate(schema_name, payload):
    spec = json.loads(Path("api/openapi/gateway-v1.json").read_text())
    jsonschema.Draft202012Validator(spec["components"]["schemas"][schema_name],
        resolver=jsonschema.RefResolver.from_schema(spec)).validate(payload)
