from __future__ import annotations

import io
import json
import secrets
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import jsonschema
import pytest

from aiops.domain.identity import IdentityConfig, IdentityProvider
from apps.aiops_k8s_gateway.gateway_db import GatewayDatabase
from apps.aiops_k8s_gateway.gateway_sessions import GatewaySessions
from apps.aiops_k8s_gateway.gateway_audit import GatewayAudit
from apps.aiops_k8s_gateway.identity_administration import IdentityAdministration
from apps.aiops_k8s_gateway.identity_http import IdentityHTTPAdapter
from apps.aiops_k8s_gateway import model_provider_http
from apps.aiops_dsh_runtime.model_provider_http import ModelProviderHTTPAdapter
from apps.aiops_dsh_runtime.model_provider_targets import ApprovedModelTargets
from test_runtime_model_provider_http import Runtime
from apps.aiops_dsh_runtime.model_provider import VerificationResult
from tests.model_provider_support import build_test_model_provider


def _request(
    url: str,
    *,
    method: str = "GET",
    body: dict | None = None,
    cookie: str | None = None,
    csrf: str | None = None,
    request_id: str | None = None,
) -> tuple[int, dict, str | None]:
    headers = {"Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if cookie:
        headers["Cookie"] = cookie
    if csrf:
        headers["X-CSRF-Token"] = csrf
    if request_id:
        headers["X-Request-ID"] = request_id
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode() if body is not None else None,
        headers=headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=3) as response:
            return response.status, json.loads(response.read()), response.headers.get("Set-Cookie")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read()), exc.headers.get("Set-Cookie")


def _login(base_url: str) -> tuple[str, str]:
    status, _, set_cookie = _request(
        f"{base_url}/auth/login",
        method="POST",
        body={"username": "admin", "password": "admin-pass", "session_mode": "cookie"},
    )
    assert status == 200 and set_cookie
    cookie = set_cookie.split(";", 1)[0]
    status, payload, _ = _request(f"{base_url}/auth/csrf", cookie=cookie)
    assert status == 200
    return cookie, payload["csrf_token"]


def test_model_status_rejects_oversized_owner_response(monkeypatch) -> None:
    class Response(io.BytesIO):
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.close()

    payload = json.dumps({"model": {}, "padding": "x" * (64 * 1024)}).encode()
    class Opener:
        def open(self, *_args, **_kwargs):
            return Response(payload)
    from aiops.model_provider_client import ModelProviderClient
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    client = ModelProviderClient("https://runtime.test", "gateway", Ed25519PrivateKey.generate(), opener=Opener())
    monkeypatch.setattr(model_provider_http.ModelProviderClient, "from_config", lambda **_: client)

    with pytest.raises(OSError, match="unavailable"):
        model_provider_http.read_status("model-status:oversized")


@pytest.fixture
def gateway_http(tmp_path, monkeypatch):
    monkeypatch.setenv("AIOPS_BOOTSTRAP_ADMIN_PASSWORD", "admin-pass")
    monkeypatch.setenv("AIOPS_BOOTSTRAP_ADMIN_USERNAME", "admin")
    database = GatewayDatabase(tmp_path / "gateway.db")
    provider = IdentityProvider(IdentityConfig(store_path=str(database.db_path)))
    now = [1_700_000_000.0]
    sessions = GatewaySessions(database, clock=lambda: now[0], token_factory=lambda: secrets.token_hex(32),
                               active_actor_lookup=provider.store.get_actor)
    audit = GatewayAudit(database, clock=lambda: now[0])
    identities = IdentityAdministration(database, clock=lambda: now[0])
    def request_id(handler):
        return handler.headers.get("X-Request-ID") or secrets.token_hex(16)
    def error_payload(code, message, request_id):
        return {"error": {"code": code, "message": message}, "request_id": request_id}
    identity = IdentityHTTPAdapter(sessions, identities, audit, provider.login, request_id, error_payload)
    model = model_provider_http.ModelProviderHTTPAdapter(audit.record, identity.authorize_admin,
        identity.require_fresh_auth, identity.request_session, request_id, error_payload)

    class Handler(BaseHTTPRequestHandler):
        def read_json_body(self):
            payload = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
            if not isinstance(payload, dict):
                raise TypeError("JSON object required")
            return payload

        def write_json(self, status, payload, headers=None):
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def dispatch(self):
            if not identity.dispatch(self, self.path) and not model.dispatch(self, self.path):
                self.write_json(404, error_payload("not_found", "Unknown route", request_id(self)))

        do_GET = do_POST = do_PUT = do_DELETE = dispatch

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("0.0.0.0", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", now
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        provider.store.close()
        assert not thread.is_alive()


def test_model_provider_management_and_safe_status_through_gateway(tmp_path: Path, monkeypatch, gateway_http) -> None:
    key = tmp_path / "model-key"
    key.write_bytes(b"k" * 32)
    owner = build_test_model_provider(tmp_path / "diagnosis.db", key, clock=lambda: 1_700_000_000.0)
    runtime = Runtime()
    adapter = ModelProviderHTTPAdapter(owner, management_guard=runtime.guard,
        probe=runtime.probe, activate=runtime.activate, deactivate=runtime.deactivate,
        runtime_state=runtime.state, start_management_task=runtime.start_task,
        approved_targets=ApprovedModelTargets([{"endpoint": "https://models.example.test/v1",
            "endpoint_scope": "external", "protocol": "openai-completions"}]))
    class Client:
        def call(self, method, path, payload):
            return adapter.dispatch(method, path, payload, role="gateway")
    monkeypatch.setattr(model_provider_http.ModelProviderClient, "from_config", lambda **_: Client())
    base_url, now = gateway_http
    cookie, csrf = _login(base_url)
    status, actor, _ = _request(f"{base_url}/api/v1/actor", cookie=cookie)
    assert status == 200 and actor["actor"]["roles"] == ["platform_administrator"]
    # Exercise the real cookie CSRF and fresh-auth paths before any owner mutation.
    deletion = {"expected_revision": None, "reason": "verify management authorization"}
    status, denied, _ = _request(f"{base_url}/api/v1/admin/model-provider", method="DELETE",
                                  body=deletion, cookie=cookie)
    assert status == 403 and denied["error"]["code"] == "csrf_required"
    now[0] += 301
    status, denied, _ = _request(f"{base_url}/api/v1/admin/model-provider", method="DELETE",
                                  body=deletion, cookie=cookie, csrf=csrf)
    assert status == 403 and denied["error"]["code"] == "fresh_auth_required"
    status, _, _ = _request(f"{base_url}/auth/reauth", method="POST", body={"password": "wrong"}, cookie=cookie, csrf=csrf)
    assert status == 401
    status, _, _ = _request(f"{base_url}/auth/reauth", method="POST", body={"password": "admin-pass"}, cookie=cookie, csrf=csrf)
    assert status == 200
    initial_status, initial, _ = _request(f"{base_url}/api/v1/model-provider/status", cookie=cookie)
    save_status, saved, _ = _request(
        f"{base_url}/api/v1/admin/model-provider",
        method="PUT",
        body={
            "endpoint": "https://models.example.test/v1",
            "endpoint_scope": "external",
            "model": "ops-model",
            "timeout_seconds": 30,
            "api_key": "secret-provider-key",
            "image_input_supported": True,
            "context_window_tokens": 1048576,
            "max_output_tokens": 8192,
            "expected_revision": None,
            "reason": "configure diagnosis model",
        },
        cookie=cookie,
        csrf=csrf,
        request_id="configure-model-1",
    )
    assert save_status == 200, saved
    revision = saved["model_provider"]["configuration_revision"]
    replay_status, replayed, _ = _request(
        f"{base_url}/api/v1/admin/model-provider",
        method="PUT",
        body={
            "endpoint": "https://models.example.test/v1",
            "endpoint_scope": "external",
            "model": "ops-model",
            "timeout_seconds": 30,
            "api_key": "secret-provider-key",
            "image_input_supported": True,
            "context_window_tokens": 1048576,
            "max_output_tokens": 8192,
            "expected_revision": None,
            "reason": "configure diagnosis model",
        },
        cookie=cookie,
        csrf=csrf,
        request_id="configure-model-1",
    )
    test_status, started, _ = _request(
        f"{base_url}/api/v1/admin/model-provider/test",
        method="POST",
        body={"expected_revision": revision, "reason": "verify model tool use"},
        cookie=cookie,
        csrf=csrf,
        request_id="verify-model-1",
    )

    assert initial_status == save_status == replay_status == 200
    assert replayed["model_provider"]["configuration_revision"] == revision
    assert initial["model"]["configuration"] == "absent"
    assert saved["model_provider"]["configuration"]["credential_configured"] is True
    assert "secret-provider-key" not in json.dumps(saved)
    assert test_status == 202
    assert started["verification"] == {
        "operation_id": "model-verification:verify-model-1",
        "revision": revision,
        "state": "verifying",
    }

    runtime.result = VerificationResult.succeeded(latency_ms=42,
        provider_summary="tool_use_and_structured_json_verified", image_input_supported=True)
    runtime.complete()
    detail_status, detail, _ = _request(
        f"{base_url}/api/v1/admin/model-provider",
        cookie=cookie,
    )
    public_status, public, _ = _request(f"{base_url}/api/v1/model-provider/status", cookie=cookie)
    conflict_status, conflict, _ = _request(
        f"{base_url}/api/v1/admin/model-provider/test",
        method="POST",
        body={"expected_revision": revision + ":stale", "reason": "stale browser"},
        cookie=cookie,
        csrf=csrf,
    )
    extra_status, extra, _ = _request(
        f"{base_url}/api/v1/admin/model-provider/test",
        method="POST",
        body={
            "expected_revision": revision,
            "reason": "reject ambiguous request",
            "unexpected": True,
        },
        cookie=cookie,
        csrf=csrf,
    )
    internal_extra_status, internal_extra = adapter.dispatch("POST", "/internal/v1/model-provider/test",
        {"actor_id": "user:admin", "operation_id": "verify:extra-field", "expected_revision": revision,
         "unexpected": True}, role="gateway")

    assert detail_status == public_status == 200
    assert detail["model_provider"]["readiness"] == "ready"
    assert public["model"]["readiness"] == "ready"
    assert detail["model_provider"]["configuration"]["image_input_supported"] is True
    assert public["model"]["image_input_supported"] is True
    assert public["model"]["context_window_tokens"] == 1048576
    assert detail["model_provider"]["configuration"]["context_window_tokens"] == 1048576
    assert detail["model_provider"]["configuration"]["max_output_tokens"] == 8192
    assert "endpoint" not in json.dumps(public)
    assert conflict_status == 404
    assert conflict["error"]["code"] == "revision_not_found"
    assert extra_status == internal_extra_status == 400
    assert extra["error"]["code"] == "invalid_request"
    assert internal_extra["error"]["code"] == "invalid_request"

    delete_status, deleted, _ = _request(
        f"{base_url}/api/v1/admin/model-provider",
        method="DELETE",
        body={"expected_revision": revision, "reason": "remove model configuration"},
        cookie=cookie,
        csrf=csrf,
        request_id="delete-model-1",
    )
    replay_delete_status, replay_deleted, _ = _request(
        f"{base_url}/api/v1/admin/model-provider",
        method="DELETE",
        body={"expected_revision": revision, "reason": "remove model configuration"},
        cookie=cookie,
        csrf=csrf,
        request_id="delete-model-1",
    )
    assert delete_status == replay_delete_status == 200
    assert deleted["model_provider"]["configuration"] is None
    assert replay_deleted["model_provider"]["configuration"] is None

    spec = json.loads(Path("api/openapi/gateway-v1.json").read_text())
    resolver = jsonschema.RefResolver.from_schema(spec)
    for schema_name, payload in (
        ("ModelProviderStatusResponse", public),
        ("ModelProviderDetailResponse", detail),
        ("ModelProviderVerificationResponse", started),
    ):
        jsonschema.Draft202012Validator(
            spec["components"]["schemas"][schema_name],
            resolver=resolver,
        ).validate(payload)
    _, audit, _ = _request(f"{base_url}/api/v1/admin/audit", cookie=cookie)
    assert "secret-provider-key" not in json.dumps(audit)
    assert {item["action"] for item in audit["audit"]} >= {
        "model_provider_update",
        "model_provider_test",
        "model_provider_delete",
    }
