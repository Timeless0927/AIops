"""dsh attachment HTTP lifecycle stays private; diagnosis attachment paths close."""

import json
from urllib import request

import pytest

from apps.aiops_k8s_gateway import main as gateway_main
from apps.aiops_k8s_gateway.chat_sessions import ChatSessions
from chat_history_fixtures import seed_legacy_session
from test_gateway_v1_chat_contract import http_gateway
from test_gateway_v1_dsh_chat_contract import (
    call,
    login,
    setup_gateway,
    validate_response,
)
from test_gateway_dsh_messages import core, message


@pytest.mark.parametrize("mode,expected", [("true", "scanner_unavailable"), ("invalid", "scanner_error")])
def test_scanner_failure_is_attachment_local_with_real_auth_and_core_routes(tmp_path, monkeypatch, mode, expected):
    state = setup_gateway(tmp_path, monkeypatch)
    monkeypatch.setenv("AIOPS_CHAT_SCANNER_ENABLED", mode)
    monkeypatch.setenv("AIOPS_CHAT_SCANNER_HOST", "scanner.internal")
    calls = []

    def unavailable(raw, **_endpoint):
        calls.append(raw)
        raise TimeoutError()

    monkeypatch.setattr("apps.aiops_k8s_gateway.chat_attachments.scan_with_clamav", unavailable)
    service, _, _, runtime = core(state, scanning_enabled=True if mode == "true" else None, scanner=unavailable)
    monkeypatch.setattr(gateway_main, "_dsh_chat", lambda: service)
    with http_gateway() as base:
        cookie, csrf = login(base, "bob")
        status, created, _ = call(base, "/api/v1/chat/sessions", cookie=cookie, csrf=csrf, body={"idempotency_key": "chat"})
        assert status == 201
        root = "/api/v1/chat/sessions/" + created["chat_session"]["id"]
        status, reserved, _ = call(base, root + "/attachments", cookie=cookie, csrf=csrf,
                                   body={"filename": "request.txt", "content_type": "text/plain", "size": 3, "idempotency_key": "reserve"})
        assert status == 201
        attachment = reserved["attachment"]["id"]
        upload = request.Request(base + root + "/attachments/" + attachment + "/content", data=b"ok\n", method="PUT",
                                 headers={"Cookie": cookie, "X-CSRF-Token": csrf, "X-Idempotency-Key": "upload", "Content-Type": "application/octet-stream"})
        with request.urlopen(upload, timeout=5) as response:
            failed = json.loads(response.read())
        validate_response("ChatAttachmentResponse", failed)
        assert failed["attachment"]["status"] == "failed" and failed["attachment"]["rejection_code"] == expected
        assert calls == ([b"ok\n"] if mode == "true" else [])
        # Failed draft attachments do not prevent unrelated text input, Auth or administration.
        assert call(base, root + "/analysis/inputs", cookie=cookie, csrf=csrf, body=message())[0] == 202
        assert len(runtime.inputs) == 1 and runtime.inputs[0][1]["attachments"] == []
        admin, _ = login(base, "admin")
        status, management, _ = call(base, "/api/v1/admin/users", cookie=admin)
        assert status == 200
        validate_response("AdminStateResponse", management)
        for path in ("/healthz", "/readyz"):
            assert call(base, path)[0] == 200


def test_native_attachment_lifecycle_and_legacy_refusal(tmp_path, monkeypatch):
    state = setup_gateway(tmp_path, monkeypatch)
    chats = ChatSessions(state.database, clock=lambda: state.now[0])
    old = seed_legacy_session(
        state.database,
        chats=chats,
        owner_id=state.users["alice"],
        idempotency_key="old",
    )
    with http_gateway() as base:
        alice, csrf = login(base, "alice")
        bob, _bcsrf = login(base, "bob")
        status, created, _ = call(
            base,
            "/api/v1/chat/sessions",
            cookie=alice,
            csrf=csrf,
            body={"idempotency_key": "native"},
        )
        assert status == 201
        native = "/api/v1/chat/sessions/" + created["chat_session"]["id"]
        legacy = "/api/v1/chat/sessions/" + old["id"]
        reserve = {
            "filename": "context.log",
            "content_type": "text/plain",
            "size": 4,
            "idempotency_key": "reserve",
        }
        assert (
            call(base, legacy + "/attachments", cookie=alice, csrf=csrf, body=reserve)[
                0
            ]
            == 404
        )
        assert call(base, legacy + "/attachments", cookie=alice)[0] == 404
        assert call(base, native + "/attachments", body=reserve)[0] == 401
        assert call(base, native + "/attachments", cookie=alice, body=reserve)[0] == 403
        status, body, _ = call(
            base, native + "/attachments", cookie=alice, csrf=csrf, body=reserve
        )
        assert status == 201
        validate_response("ChatAttachmentResponse", body)
        aid = body["attachment"]["id"]
        assert call(base, native + "/attachments/" + aid, cookie=bob)[0] == 404
        status, listing, _ = call(base, native + "/attachments", cookie=alice)
        assert status == 200
        validate_response("ChatAttachmentListResponse", listing)
        assert (
            call(
                base,
                native + "/attachments/" + aid,
                cookie=alice,
                csrf=csrf,
                body={"idempotency_key": "delete"},
                method="DELETE",
            )[0]
            == 200
        )
