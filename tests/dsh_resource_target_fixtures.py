"""G1 resource target fixtures: real catalog, SQLite and signed Runtime client."""

import json
import re
from urllib.parse import unquote, urlsplit, parse_qs

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from aiops.contracts.dsh import canonical_json
from apps.aiops_k8s_gateway.dsh_runtime_client import DshRuntimeClient
from apps.aiops_k8s_gateway.resource_targets import ResourceTargets
from apps.aiops_k8s_gateway.resource_types import ResourceTypes
from test_gateway_dsh_runtime_client import Response
from test_gateway_resource_type_registration import enable


def register_target(state):
    enable(ResourceTypes(state.database, clock=lambda: state.now[0]))
    return ResourceTargets(state.database, state.catalog, clock=lambda: state.now[0]).register(
        resource_type="synthetic.netdevice@1", identity={"device": "设备-a", "site": "east"},
        environment="prod", service_id=state.service_id, actor_id=state.users["admin"],
        fresh_auth_ref="fresh:manual", reason="登记设备", request_id="generic-target")


class RuntimeOpener:
    def __init__(self, native):
        self.native, self.calls = native, []

    def open(self, request, *, timeout):
        self.calls.append(request)
        path = urlsplit(request.full_url).path
        if path == "/internal/v1/health":
            value = self.native.health()
        else:
            match = re.fullmatch(r"/internal/v1/sessions/([^/]+)(?:/(inputs|history|trace))?", path)
            assert match, path
            native_id, kind = unquote(match[1]), match[2]
            if kind == "inputs":
                assert request.method == "POST"
                value = self.native.submit(native_id, json.loads(request.data))
            else:
                params = parse_qs(urlsplit(request.full_url).query)
                kwargs = {"runtime_epoch": self.native.epoch}
                if kind == "history":
                    kwargs.update(after=params.get("after", [None])[0], limit=int(params["limit"][0]))
                value = getattr(self.native, kind or "view")(native_id, **kwargs)
        return Response(canonical_json(value))


def runtime_client(native):
    opener = RuntimeOpener(native)
    client = DshRuntimeClient("https://runtime.test", "gateway-test",
        Ed25519PrivateKey.from_private_bytes(b"x" * 32), opener=opener,
        clock=lambda: 123, nonce=lambda: "0" * 32)
    client.digest, client.epoch = native.digest, native.epoch
    client.model_revision = getattr(native, "model_revision", getattr(native, "revision", None))
    client.revision = client.model_revision
    return client, opener


def business_rows(state):
    """Compare every persisted business row, allowing only audit additions."""
    with state.database.connect() as conn:
        tables = [row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' "
            "AND name NOT IN ('admin_audit','schema_migrations') ORDER BY name")]
        return {table: [tuple(row) for row in conn.execute(f'SELECT * FROM "{table}" ORDER BY rowid')]
                for table in tables}


def expired_candidate(state):
    with state.database.connect() as conn:
        conn.execute("UPDATE connector_enrollments SET rotation_state='pending', "
                     "candidate_credential_hash=?,candidate_expires_at=?", ("e" * 64, state.now[0] - 1))


def trace_business_writes(state, monkeypatch, *, session_cleanup=None, reserved_maintenance=None):
    statements = []
    connect = state.database.connect

    def traced():
        conn = connect()
        def record(sql):
            if not re.match(r"\s*(INSERT|UPDATE|DELETE|REPLACE)\b", sql, re.I) or "admin_audit" in sql:
                return
            if session_cleanup is not None and re.match(r"\s*DELETE FROM sessions WHERE expires_at <=", sql, re.I):
                session_cleanup.append(sql)
            elif reserved_maintenance is not None and re.match(
                    r"\s*UPDATE dsh_chat_inputs SET admission='uncertain',error_code='dispatch_uncertain',updated_at=", sql, re.I):
                reserved_maintenance.append(sql)
            else:
                statements.append(sql)
        conn.set_trace_callback(record)
        return conn

    monkeypatch.setattr(state.database, "connect", traced)
    return statements
