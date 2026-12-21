"""Legacy message selection is gone; owner/CSRF checks remain on native Handoff."""

from apps.aiops_k8s_gateway.chat_sessions import ChatSessions
from chat_history_fixtures import seed_legacy_session
from test_gateway_chat_receipts import snapshot
from test_gateway_v1_chat_contract import http_gateway
from test_gateway_v1_dsh_chat_contract import (
    call,
    login,
    setup_gateway,
    validate_response,
)


def test_handoff_refuses_legacy_engine_and_message_ids_without_business_writes(
    tmp_path, monkeypatch
):
    state = setup_gateway(tmp_path, monkeypatch)
    chats = ChatSessions(state.database, clock=lambda: state.now[0])
    old = seed_legacy_session(
        state.database,
        chats=chats,
        owner_id=state.users["alice"],
        idempotency_key="old",
    )
    native = chats.create(state.users["alice"], idempotency_key="native")
    with http_gateway() as base:
        alice, csrf = login(base, "alice")
        bob, bcsrf = login(base, "bob")
        body = {
            "message_ids": ["saved-message"],
            "idempotency_key": "handoff",
            "target": {"type": "existing_incident", "incident_id": "hidden"},
        }
        for source, expected, code in [
            (old, 409, "engine_mismatch"),
            (native, 400, "invalid_request"),
        ]:
            path = "/api/v1/chat/sessions/" + source["id"] + "/handoffs"
            before = snapshot(state.database)
            assert call(base, path, body=body)[0] == 401
            assert call(base, path, cookie=alice, body=body)[0] == 403
            assert call(base, path, cookie=bob, csrf=bcsrf, body=body)[0] == 404
            status, error, _ = call(base, path, cookie=alice, csrf=csrf, body=body)
            assert status == expected and error["error"]["code"] == code
            validate_response("ErrorResponse", error)
            assert snapshot(state.database) == before
