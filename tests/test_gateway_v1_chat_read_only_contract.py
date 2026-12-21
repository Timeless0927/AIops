"""Removed legacy routes never dispatch or expose saved receipt payload."""

import json
from pathlib import Path

import pytest

from apps.aiops_k8s_gateway import chat_http
from apps.aiops_k8s_gateway.chat_sessions import ChatSessions
from apps.aiops_k8s_gateway.dsh_runtime_client import DshRuntimeClient
from chat_history_fixtures import seed_legacy_session, seed_legacy_branch_history
from test_gateway_chat_receipts import snapshot
from test_gateway_v1_chat_contract import http_gateway
from test_gateway_v1_dsh_chat_contract import call, login, setup_gateway


@pytest.mark.parametrize(
    "suffix,method",
    [
        ("/messages", "POST"),
        ("/messages/cancel", "POST"),
        ("/messages/source/retry", "POST"),
        ("/messages/source/edit", "POST"),
        ("/messages/source/reload", "POST"),
        ("/branches", "POST"),
        ("/events", "GET"),
        ("/events/stream", "GET"),
    ],
)
def test_removed_route_has_no_match_even_for_saved_keys(
    tmp_path, monkeypatch, suffix, method
):
    state = setup_gateway(tmp_path, monkeypatch)
    chats = ChatSessions(state.database, clock=lambda: state.now[0])
    old = seed_legacy_session(
        state.database,
        chats=chats,
        owner_id=state.users["alice"],
        idempotency_key="old",
    )
    saved = seed_legacy_branch_history(
        state.database,
        chats=chats,
        owner_id=state.users["alice"],
        session_id=old["id"],
        case="original",
        outcome="unknown",
    )
    path = "/api/v1/chat/sessions/" + old["id"] + suffix
    assert chat_http._route(path) is None

    def forbidden(*_args, **_kwargs):
        pytest.fail("removed route must not execute")

    monkeypatch.setattr(DshRuntimeClient, "submit", forbidden)
    with http_gateway() as base:
        alice, csrf = login(base, "alice")
        before = snapshot(state.database)
        for cookie, token in [(None, None), (alice, None), (alice, csrf)]:
            assert (
                call(
                    base,
                    path,
                    cookie=cookie,
                    csrf=token,
                    method=method,
                    body=saved.payload if method == "POST" else None,
                )[0]
                == 404
            )
        assert snapshot(state.database) == before


def test_formal_contract_has_only_metadata_native_attachments_and_handoff():
    spec = json.loads(Path("api/openapi/gateway-v1.json").read_text())
    for path in spec["paths"]:
        if path.startswith("/api/v1/chat/sessions/"):
            assert not any(
                part in {"messages", "events", "branches"} for part in path.split("/")
            )
    assert "LegacyChatHandoffRequest" not in spec["components"]["schemas"]
