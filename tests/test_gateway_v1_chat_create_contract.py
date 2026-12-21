"""New Chat admission and persisted legacy compatibility through real HTTP."""

import json
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import jsonschema

from apps.aiops_k8s_gateway import main as gateway_main
from apps.aiops_k8s_gateway.chat_sessions import ChatSessions
from test_gateway_dsh_chat import module
from chat_history_fixtures import seed_legacy_session
from test_gateway_v1_dsh_chat_contract import call, login, setup_gateway, validate_response


def test_public_create_is_dsh_only_without_execution_or_legacy_mutation(tmp_path, monkeypatch):
    state = setup_gateway(tmp_path, monkeypatch)
    core, chats, runtime = module(state)
    legacy = seed_legacy_session(state.database, chats=chats, owner_id=state.users["alice"], idempotency_key="old-create")
    monkeypatch.setattr(gateway_main, "_dsh_chat", lambda: core)
    diagnosis_calls = []

    def reject_execution(*args, **kwargs):
        diagnosis_calls.append((args, kwargs))
        raise AssertionError("Chat creation must not execute Diagnosis")

    for method in ("send", "retry", "edit", "reload", "_finish", "_model_request"):
        assert not hasattr(ChatSessions, method)
    monkeypatch.setattr(runtime, "submit", reject_execution)
    spec = json.loads(Path("api/openapi/gateway-v1.json").read_text())
    create_schema = jsonschema.Draft202012Validator(spec["components"]["schemas"]["ChatSessionCreateRequest"])

    def counts():
        with state.database.connect() as conn:
            return {table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                    for table in ("chat_sessions", "chat_messages", "chat_events", "dsh_chat_links",
                                  "dsh_chat_inputs", "connector_commands", "diagnosis_requests")}

    server = ThreadingHTTPServer(("0.0.0.0", 0), gateway_main.GatewayHandler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    base = f"http://127.0.0.1:{server.server_port}"
    path = "/api/v1/chat/sessions"
    try:
        alice, csrf = login(base, "alice")
        bob, _ = login(base, "bob")
        initial = counts()
        body = {"idempotency_key": "unauthorized", "engine": "dsh"}
        assert call(base, path, body=body)[0] == 401
        assert call(base, path, cookie=alice, body=body)[0] == 403

        for engine in ("diagnosis", "unknown", None, False, ["dsh"], {"engine": "dsh"}):
            rejected = {"idempotency_key": "rejected", "engine": engine}
            assert not create_schema.is_valid(rejected)
            status, error, _ = call(base, path, cookie=alice, csrf=csrf, body=rejected)
            assert status == 400 and error["error"]["code"] == "invalid_request"
            validate_response("ErrorResponse", error)
        assert counts() == initial

        # Old keys cannot switch engines or bypass the public diagnosis refusal.
        for extra, expected_status, expected_code in (
            ({"engine": "diagnosis"}, 400, "invalid_request"),
            ({}, 409, "idempotency_conflict"),
            ({"engine": "dsh"}, 409, "idempotency_conflict"),
        ):
            status, error, _ = call(base, path, cookie=alice, csrf=csrf,
                                    body={"idempotency_key": "old-create", **extra})
            assert status == expected_status and error["error"]["code"] == expected_code
        assert counts() == initial
        status, fetched, _ = call(base, path + "/" + legacy["id"], cookie=alice)
        assert status == 200 and fetched["chat_session"] == legacy
        validate_response("ChatSessionResponse", fetched)
        assert call(base, path + "/" + legacy["id"], cookie=bob)[0] == 404

        new_ids = []
        # Reusing a rejected key is valid; rejection does not reserve a receipt.
        for key, extra in (("rejected", {}), ("explicit", {"engine": "dsh"})):
            accepted = {"idempotency_key": key, **extra}
            create_schema.validate(accepted)
            status, created, _ = call(base, path, cookie=alice, csrf=csrf, body=accepted)
            assert status == 201 and created["chat_session"]["engine"] == "dsh"
            validate_response("ChatSessionResponse", created)
            new_ids.append(created["chat_session"]["id"])
            after_create = counts()
            # Omitted and explicit dsh are the same idempotent request.
            for replay_extra in ({}, {"engine": "dsh"}):
                status, replayed, _ = call(base, path, cookie=alice, csrf=csrf,
                                          body={"idempotency_key": key, **replay_extra})
                assert status == 201 and replayed["chat_session"] == created["chat_session"]
            assert counts() == after_create

        status, listing, _ = call(base, path, cookie=alice)
        assert status == 200
        assert {item["id"]: item["engine"] for item in listing["chat_sessions"]} == {
            legacy["id"]: "diagnosis", **{session_id: "dsh" for session_id in new_ids},
        }
        validate_response("ChatSessionListResponse", listing)
        assert counts() == {**initial, "chat_sessions": initial["chat_sessions"] + 2,
                            "chat_events": initial["chat_events"] + 2}
        assert runtime.calls == runtime.reads == diagnosis_calls == []
    finally:
        server.shutdown()
        server.server_close()
        worker.join(2)
