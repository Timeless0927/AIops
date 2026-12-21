"""Accepted fact HTTP projection with real auth, persisted payloads and no Runtime reads."""
from contextlib import contextmanager
import threading
from http.server import ThreadingHTTPServer

import pytest

from apps.aiops_k8s_gateway import main as gateway_main
from apps.aiops_k8s_gateway.dsh_chat_http import DshChatHTTPAdapter
from test_gateway_dsh_tool_access import scene, rows
from test_gateway_dsh_chat import start
from test_gateway_v1_dsh_chat_contract import call, validate_response


@contextmanager
def facts_api(tmp_path, monkeypatch):
    f = scene(tmp_path)
    f.submit(start(f.state.target_id))
    f.fact = f.invoke()["fact"]
    f.other_chat = f.new_chat("linked-other")
    f.submit(start(f.state.target_id), chat_id=f.other_chat)
    f.root = f"/api/v1/chat/sessions/{f.chat_id}/analysis/facts"
    monkeypatch.setattr(gateway_main, "_DATABASE", f.state.database)
    monkeypatch.setattr(gateway_main, "_gateway_sessions", lambda: f.state.sessions)
    monkeypatch.setattr(gateway_main, "_CONNECTOR_ENROLLMENTS", f.state.enrollments)
    monkeypatch.setattr(gateway_main, "_CONNECTOR_COMMANDS", f.state.commands)
    monkeypatch.setattr(gateway_main, "_dsh_chat_http", lambda: DshChatHTTPAdapter(f.core,
        gateway_main._identity_http().request_session, gateway_main._identity_http().csrf_valid,
        gateway_main._request_id, gateway_main._error_payload))
    def forbidden(*_, **__):
        raise AssertionError("Fact GET must not query Runtime or Provider")
    f.runtime.health = f.runtime.view = f.runtime.history = f.runtime.trace = f.runtime.submit = forbidden
    server = ThreadingHTTPServer(("0.0.0.0", 0), gateway_main.GatewayHandler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    f.base = f"http://127.0.0.1:{server.server_address[1]}"
    f.cookie = "aiops_session=" + f.session.token
    try:
        yield f
    finally:
        server.shutdown()
        worker.join(timeout=3)
        server.server_close()


def persisted(f):
    return {name: rows(f, name) for name in ("dsh_chat_inputs", "tool_sessions", "tool_grants",
        "tool_calls", "tool_fact_payloads", "connector_commands")}


def test_facts_http_only_persisted_fetched_payload_and_original_display_no_side_effects(tmp_path, monkeypatch):
    with facts_api(tmp_path, monkeypatch) as f:
        path = f.root + "?view=history&ids=" + f.fact["fact_id"] + ",foreign-fact," + f.fact["fact_id"]
        before = persisted(f)
        status, body, _ = call(f.base, path, cookie=f.cookie)
        assert status == 200 and len(body["facts"]) == 1
        validate_response("DshFactsResponse", body)
        assert body["facts"][0]["fact"] == f.fact
        assert body["facts"][0]["display"]["title"] == "Deployment status"
        assert persisted(f) == before
        # Grant expiry does not erase historical accepted facts.
        f.state.now[0] += 901
        assert call(f.base, path, cookie=f.cookie)[1]["facts"][0]["fact"] == f.fact
        with f.state.database.connect() as conn:
            conn.execute("DELETE FROM tool_fact_payloads")
        assert call(f.base, path, cookie=f.cookie)[1]["facts"] == []


@pytest.mark.parametrize("change,expected", [("anonymous", 401), ("other_user", 404),
    ("revoked_login", 401), ("resource_permission", 200), ("expired", 404), ("deleted", 404),
    ("cross_session", 200)])
def test_facts_http_rechecks_login_owner_resource_expiry_and_session(tmp_path, monkeypatch, change, expected):
    with facts_api(tmp_path, monkeypatch) as f:
        cookie, root = f.cookie, f.root
        if change == "anonymous":
            cookie = None
        elif change == "other_user":
            cookie = f.cookie.split("=", 1)[0] + "=" + f.state.session("bob").token
        elif change == "revoked_login":
            f.state.sessions.revoke(f.session.token)
        elif change == "resource_permission":
            with f.state.database.connect() as conn:
                conn.execute("UPDATE role_bindings SET active=0 WHERE id=?", (f.state.role_id,))
        elif change == "expired":
            with f.state.database.connect() as conn:
                expiry = conn.execute("SELECT expires_at FROM chat_sessions WHERE id=?", (f.chat_id,)).fetchone()[0]
            f.state.now[0] = expiry
            # A current login is still required at the later time.
            cookie = f.cookie.split("=", 1)[0] + "=" + f.state.session().token
        elif change == "deleted":
            f.chats.delete(f.session.actor.actor_id, f.chat_id, idempotency_key="delete")
        else:
            root = f"/api/v1/chat/sessions/{f.other_chat}/analysis/facts"
        before = persisted(f)
        status, body, _ = call(f.base, root + "?view=history&ids=" + f.fact["fact_id"], cookie=cookie)
        assert status == expected, body
        assert body.get("facts", []) == []
        assert persisted(f) == before


@pytest.mark.parametrize("suffix", ["", "?view=history&ids=", "?view=history&ids=x,", "?view=history&ids=x&ids=y", "?view=history&ids=x&extra=y",
    "?view=history&ids=" + "x" * 201, "?view=history&ids=" + ",".join(["x"] * 101)])
def test_facts_http_rejects_invalid_queries_before_read(tmp_path, monkeypatch, suffix):
    with facts_api(tmp_path, monkeypatch) as f:
        before = persisted(f)
        assert call(f.base, f.root + suffix, cookie=f.cookie)[0] == 400
        assert persisted(f) == before
