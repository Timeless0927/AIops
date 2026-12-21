"""Existing facts route through real DshChat/ToolAccess, without a listener or Runtime."""
from types import SimpleNamespace

import pytest

from aiops.contracts.dsh import validate
from apps.aiops_k8s_gateway.dsh_chat import DshChat
from apps.aiops_k8s_gateway.dsh_chat_http import DshChatHTTPAdapter
from test_gateway_tool_facts_observability import KINDS, fact_state, generic, observed, persist
from tool_access_fixtures import change, rows


def facts_api(f):
    class NoRuntime:
        def __getattr__(self, name):
            raise AssertionError("History must not access Runtime: " + name)
    def no_profile():
        raise AssertionError("History must not load a deployment profile")
    service = DshChat(f.state.database, f.chats, f.state.reads, NoRuntime(), no_profile,
        authorization=f.state.authorization, process_epoch="fixture", tool_access=f.core,
        clock=lambda: f.state.now[0])
    with f.state.database.connect() as conn:
        conn.execute("""INSERT INTO dsh_chat_links
            (chat_id,native_id,deployment_target_id,binding_fingerprint,profile_digest,created_at)
            VALUES ('chat-1','native-1',?,?,?,?)""",
            (f.scope.deployment_target_id, f.scope.binding_fingerprint, "a" * 64, f.state.now[0]))
    return DshChatHTTPAdapter(service, lambda _: (f.session, "cookie"), lambda *_: False,
        lambda _: "facts-request", lambda code, message, request: {
            "request_id": request, "error": {"code": code, "message": message}})


def get(adapter, ids, *, chat_id="chat-1"):
    route = f"/api/v1/chat/sessions/{chat_id}/analysis/facts"
    response = []
    handler = SimpleNamespace(command="GET", path=route + "?view=history&ids=" + ",".join(ids),
        write_json=lambda status, body: response.append((status, body)))
    assert adapter.dispatch(handler, route)
    return response[0]


def test_same_facts_api_returns_mixed_original_history_without_effects(tmp_path):
    f = fact_state(tmp_path)
    facts = [generic(f), *[observed(f, kind) for kind in KINDS]]
    persist(f, facts[0], revision=facts[0]["tool_revision"])
    for fact in facts[1:]:
        persist(f, fact)
    adapter = facts_api(f)
    tables = ("tool_sessions", "tool_grants", "tool_calls", "tool_fact_payloads",
              "tool_session_anchors", "connector_commands", "admin_audit", "dsh_chat_inputs")
    before = {table: rows(f, table) for table in tables}
    ids = [fact["fact_id"] for fact in facts]
    status, body = get(adapter, [*ids, "unknown", ids[0]])
    assert status == 200
    assert [item["fact"] for item in validate("DshFactsResponse", body)["facts"]] == facts
    assert [item["tool_revision"] for item in body["facts"]] == [
        row["tool_revision"] for row in before["tool_fact_payloads"]]
    assert all(body['facts'][i]['fact']['scope']['owner_scrape_interval_seconds']==15 for i in (1,2))
    assert [item["display"]["title"] for item in body["facts"]] == ["Deployment status"] + [
        "Original observation display"] * 3
    assert {table: rows(f, table) for table in tables} == before


@pytest.mark.parametrize("event,status", [("login", 401), ("foreign", 404),
    ("permission", 200), ("expired", 404), ("deleted", 404), ("unlinked", 200)])
def test_same_facts_api_rechecks_current_viewer_and_chat(tmp_path, event, status):
    f = fact_state(tmp_path)
    fact = observed(f)
    persist(f, fact)
    adapter = facts_api(f)
    assert get(adapter, [fact["fact_id"]])[1]["facts"][0]["fact"] == fact
    chat_id = "chat-1"
    if event == "login":
        f.state.sessions.revoke(f.session.token)
    elif event == "foreign":
        f.session = f.state.session("bob")
    elif event == "permission":
        change(f, "UPDATE role_bindings SET active=0 WHERE role='sre'")
    elif event == "expired":
        f.state.now[0] = rows(f, "tool_fact_payloads")[0]["chat_expires_at"]
        f.session = f.state.session()
    elif event == "deleted":
        f.chats.delete(f.principal.actor_id, "chat-1", idempotency_key="delete")
    else:
        chat_id = f.chats.create(f.principal.actor_id, idempotency_key="unlinked", engine="dsh")["id"]
    actual_status, body = get(adapter, [fact["fact_id"]], chat_id=chat_id)
    assert actual_status == status
    assert body.get("facts", []) == []
