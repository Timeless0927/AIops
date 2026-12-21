"""Default native Chat, private attachments, real HTTP identity and strict contracts."""

import threading
from http.server import ThreadingHTTPServer

from apps.aiops_k8s_gateway import main as gateway_main
from apps.aiops_k8s_gateway.dsh_chat_http import DshChatHTTPAdapter
from test_gateway_dsh_messages import core, message
from chat_history_fixtures import seed_legacy_session
from test_gateway_v1_dsh_chat_contract import call, login, setup_gateway, validate_response


def test_default_native_message_file_binding_history_and_legacy_compatibility(tmp_path, monkeypatch):
    state = setup_gateway(tmp_path, monkeypatch)
    service, _chats, files, runtime = core(state)

    def adapter():
        identity = gateway_main._identity_http()
        return DshChatHTTPAdapter(service, identity.request_session, identity.csrf_valid,
                                  gateway_main._request_id, gateway_main._error_payload)

    monkeypatch.setattr(gateway_main, "_dsh_chat_http", adapter)
    server = ThreadingHTTPServer(("0.0.0.0", 0), gateway_main.GatewayHandler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        bob, csrf = login(base, "bob")  # A real active user without SRE access.
        alice, alice_csrf = login(base, "alice")
        status, created, _ = call(base, "/api/v1/chat/sessions", cookie=bob, csrf=csrf, body={"idempotency_key": "new"})
        assert status == 201 and created["chat_session"]["engine"] == "dsh"
        validate_response("ChatSessionResponse", created)
        chat_id = created["chat_session"]["id"]
        root = "/api/v1/chat/sessions/" + chat_id
        for extra in ({"actor_id": state.users["bob"]}, {"native_id": "other"}, {"path": "/etc/passwd"},
                      {"attachments": [{"type": "image", "attachment": {"attachmentId": "sha256:guess"}}]}):
            assert call(base, root + "/analysis/inputs", cookie=bob, csrf=csrf, body={**message(), **extra})[0] == 400
        status, attachment, _ = call(base, root + "/attachments", cookie=bob, csrf=csrf,
                                    body={"filename": "failure.log", "content_type": "text/plain", "size": 7, "idempotency_key": "reserve"})
        assert status == 201
        validate_response("ChatAttachmentResponse", attachment)
        item = files.upload(state.users["bob"], chat_id, attachment["attachment"]["id"], b"timeout", idempotency_key="content")
        value = message(attachments=[item["id"]])
        assert call(base, root + "/analysis/inputs", cookie=bob, body=value)[0] == 403
        assert call(base, root + "/analysis/inputs", cookie=alice, csrf=alice_csrf, body=value)[0] == 404
        status, accepted, _ = call(base, root + "/analysis/inputs", cookie=bob, csrf=csrf, body=value)
        assert status == 202
        validate_response("DshSubmissionResponse", accepted)
        assert call(base, root + "/analysis/inputs", cookie=bob, csrf=csrf, body=value)[0] == 200
        status, listed, _ = call(base, root + "/attachments", cookie=bob)
        assert status == 200 and listed["attachments"][0]["input_id"] == accepted["submission"]["input_id"]
        validate_response("ChatAttachmentListResponse", listed)
        for endpoint, schema in (("", "DshAnalysisResponse"), ("/history", "DshHistoryResponse"), ("/trace", "DshTraceResponse")):
            status, body, _ = call(base, root + "/analysis" + endpoint, cookie=bob)
            assert status == 200
            validate_response(schema, body)
        assert len(runtime.inputs) == 1
        assert call(base, root + "/messages", cookie=bob, csrf=csrf, body={"content": "no fallback", "idempotency_key": "old"})[0] == 404
        # Existing legacy Sessions stay readable alongside new native Sessions.
        legacy_id = seed_legacy_session(state.database, chats=_chats, owner_id=state.users["bob"], idempotency_key="legacy")["id"]
        status, legacy, _ = call(base, f"/api/v1/chat/sessions/{legacy_id}", cookie=bob)
        assert status == 200 and legacy["chat_session"]["engine"] == "diagnosis"
        validate_response("ChatSessionResponse", legacy)
    finally:
        server.shutdown()
        server.server_close()
        worker.join(2)
