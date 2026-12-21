"""Private Chat metadata HTTP boundary and explicit management."""

import json
import threading
import urllib.error
import urllib.request
from contextlib import contextmanager
from http.server import ThreadingHTTPServer

import jsonschema

from apps.aiops_k8s_gateway import main as gateway_main
from apps.aiops_k8s_gateway.chat_sessions import ChatSessions
from chat_history_fixtures import seed_legacy_session, seed_legacy_branch_history
from test_gateway_v1_dsh_chat_contract import (
    call,
    login,
    setup_gateway,
    validate_response,
)


@contextmanager
def http_gateway():
    server = ThreadingHTTPServer(("0.0.0.0", 0), gateway_main.GatewayHandler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        worker.join(5)


def _request(
    url: str,
    *,
    body: dict[str, object] | None = None,
    cookie: str | None = None,
    authorization: str | None = None,
    csrf: str | None = None,
    method: str | None = None,
) -> tuple[int, dict[str, object], str | None]:
    headers = {"Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if cookie:
        headers["Cookie"] = cookie
    if authorization:
        headers["Authorization"] = authorization
    if csrf:
        headers["X-CSRF-Token"] = csrf
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode() if body is not None else None,
        headers=headers,
        method=method or ("POST" if body is not None else "GET"),
    )
    try:
        with urllib.request.urlopen(request, timeout=3) as response:
            return (
                response.status,
                json.loads(response.read()),
                response.headers.get("Set-Cookie"),
            )
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read()), exc.headers.get("Set-Cookie")


def _validate(
    spec: dict[str, object], schema_name: str, payload: dict[str, object]
) -> None:
    resolver = jsonschema.RefResolver.from_schema(spec)
    schema = spec["components"]["schemas"][schema_name]  # type: ignore[index]
    jsonschema.Draft202012Validator(schema, resolver=resolver).validate(payload)


def test_private_metadata_management_uses_real_identity_and_strict_contract(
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
    seed_legacy_branch_history(
        state.database,
        chats=chats,
        owner_id=state.users["alice"],
        session_id=old["id"],
        case="original",
        outcome="unknown",
    )
    with http_gateway() as base:
        alice, csrf = login(base, "alice")
        bob, _ = login(base, "bob")
        root = "/api/v1/chat/sessions/" + old["id"]
        assert call(base, root)[0] == 401
        assert call(base, root, cookie=bob)[0] == 404
        status, body, _ = call(base, root, cookie=alice)
        assert status == 200 and body["chat_session"]["message_count"] == 2
        assert set(body["chat_session"]) == set(old)
        validate_response("ChatSessionResponse", body)
        for query in ("旧问题", "原部分输出"):
            assert (
                call(
                    base,
                    "/api/v1/chat/sessions?query=" + urllib.parse.quote(query),
                    cookie=alice,
                )[1]["chat_sessions"]
                == []
            )
        patch = {"title": "私有标题", "pinned": True, "idempotency_key": "patch"}
        assert call(base, root, cookie=alice, body=patch, method="PATCH")[0] == 403
        status, changed, _ = call(
            base, root, cookie=alice, csrf=csrf, body=patch, method="PATCH"
        )
        assert status == 200 and changed["chat_session"]["title"] == "私有标题"
        validate_response("ChatSessionResponse", changed)
        assert (
            call(base, root, cookie=alice, csrf=csrf, body=patch, method="PATCH")[1][
                "chat_session"
            ]
            == changed["chat_session"]
        )
        assert (
            call(
                base,
                root,
                cookie=alice,
                csrf=csrf,
                body={"idempotency_key": "delete"},
                method="DELETE",
            )[0]
            == 200
        )
        assert call(base, root, cookie=alice)[0] == 404
