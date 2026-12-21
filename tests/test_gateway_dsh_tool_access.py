"""Chat producer and context owner with real SQLite, Registry and Command owners."""
import copy
from dataclasses import FrozenInstanceError
import itertools
import json
import sqlite3
from types import SimpleNamespace

import pytest

from aiops.contracts.dsh_tool_proxy import TOOL_K8S_DEPLOYMENT_STATUS_REVISION
from apps.aiops_k8s_gateway.chat_sessions import ChatSessions
from apps.aiops_k8s_gateway.mcp_registry import MCPRegistry
from apps.aiops_k8s_gateway.dsh_chat import DshChat, DshChatError
from apps.aiops_k8s_gateway.dsh_profile import DshProfileAdmission
from apps.aiops_k8s_gateway.dsh_runtime_client import DshRuntimeError
from apps.aiops_k8s_gateway.gateway_db import token_hash
from apps.aiops_k8s_gateway.incident import IncidentService  # noqa: F401 - register payload FK parent
from apps.aiops_k8s_gateway.resource_catalog import DiscoveryObservation
from apps.aiops_k8s_gateway.resource_reads import ResourceReads
from apps.aiops_k8s_gateway.tool_access import ToolAccess, ToolAccessError, ToolLimits, ToolPrincipal
from dsh_gateway_fixtures import gateway_state
from test_dsh_plugin_registry import _approved_registry
from test_gateway_dsh_chat import Runtime, query_count, start
from test_gateway_dsh_messages import message


class GrantRuntime(Runtime):
    def __init__(self):
        super().__init__()
        self.grants, self.native_ids, self.pages = [], [], {}
        self.before_dispatch = self.failure = None
        self.bad_receipt = False

    def submit(self, native_id, payload, *, tool_grant=None):
        if self.before_dispatch:
            self.before_dispatch(native_id, payload, tool_grant)
        self.grants.append(copy.deepcopy(tool_grant))
        self.native_ids.append(native_id)
        if self.failure:
            raise self.failure
        receipt = super().submit(native_id, payload)
        return {**receipt, "model_revision": "unexpected-revision"} if self.bad_receipt else receipt

    def history(self, native_id, **kwargs):
        return copy.deepcopy(self.pages[native_id]) if native_id in self.pages else super().history(native_id, **kwargs)


def scene(tmp_path, *, enabled=True):
    state = gateway_state(tmp_path)
    _, registry, _, _ = _approved_registry(tmp_path)
    plugin = registry.list_plugins()[0]
    snapshot = registry.resolve_admission([{"plugin_id": plugin["id"], "version": "1.2.0",
                                           "expected_revision": plugin["versions"][0]["revision_hash"]}])
    manifest = tmp_path / "chat-tool-profile.json"
    manifest.write_text(json.dumps({"profile_digest": "a" * 64, "admission_snapshot": snapshot}))
    admission = DshProfileAdmission(str(manifest), registry)
    fixture = SimpleNamespace(state=state, runtime=GrantRuntime(), manifest=manifest, admission=admission,
                              before_result=None, tool_health_failure=False, tool_state="alive", read_result=None, pending=False, contexts=[])
    fixture.session = state.session()
    fixture.chats = ChatSessions(state.database, clock=lambda: state.now[0])
    ids = itertools.count(1)
    fact_ids = itertools.count(1)
    def wait(command_id):
        if fixture.pending:
            return state.commands.get(command_id)
        result = state.finish_read(command_id, result=fixture.read_result)
        if fixture.before_result:
            fixture.before_result()
        return result
    def tool_health(**budget):
        if fixture.tool_health_failure:
            raise OSError("transient health failure")
        return {**fixture.runtime.health(), "tool_proxy": fixture.tool_state}
    def check_context(conn, context):
        fixture.contexts.append(context)
        DshChat.check_tool_context_in(conn, context, chats=fixture.chats)
    reads = ResourceReads(state.database, state.authorization, state.commands,
                          clock=lambda: state.now[0], wait_for_result=wait, fact_id=lambda: f"fact-tool-{next(fact_ids)}")
    fixture.tools = ToolAccess(state.database, reads, registry, admission.read_manifest, tool_health,
        {"chat": check_context}, authorization=state.authorization, chats=fixture.chats, mcp=MCPRegistry(state.database), clock=lambda: state.now[0],
        handle_factory=lambda: f"cap-{next(ids):039d}", id_factory=lambda: f"tool-{next(ids)}", limits=ToolLimits())
    fixture.core = DshChat(state.database, fixture.chats, state.reads, fixture.runtime, admission,
        authorization=state.authorization, process_epoch="gateway-one", clock=lambda: state.now[0], tool_access=fixture.tools if enabled else None,
        model_status=lambda _id: {"readiness": "ready", "context_window_tokens": 65536, "configuration_revision": fixture.runtime.model_revision,
            "runtime": {"state": "ready", "active_model_revision": fixture.runtime.model_revision,
                        "runtime_epoch": fixture.runtime.epoch}})
    fixture.new_chat = lambda key: fixture.chats.create(fixture.session.actor.actor_id, engine="dsh", idempotency_key=key)["id"]
    fixture.chat_id = fixture.new_chat("chat")
    fixture.submit = lambda value, chat_id=None: fixture.core.submit_input(
        fixture.session, chat_id or fixture.chat_id, value, request_id="chat-input")
    request_ids = itertools.count(1)
    def invoke(*, grant=None, native_id=None):
        from tool_access_fixtures import issuing_input
        call = {"capability": (grant or fixture.runtime.grants[-1])["capability"],
            "input_operation_id": issuing_input(fixture, grant or fixture.runtime.grants[-1]),
            "native_id": native_id or fixture.runtime.native_ids[-1], "request_id": f"{next(request_ids):032x}",
            "tool_call_id": "call_1", "tool": "k8s_deployment_status", "tool_version": 1, "arguments": {}}
        return fixture.tools.invoke(call, transport_key_id="callback-key", transport_epoch=fixture.runtime.epoch,
                                    http_request_id="callback-http")
    fixture.invoke = invoke
    return fixture


def rows(fixture, table):
    with fixture.state.database.connect() as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM " + table + " ORDER BY rowid")]


def continuation(fixture, key, *, chat_id=None, action="continue"):
    cursor = fixture.core.analysis(fixture.session, chat_id or fixture.chat_id, request_id="cursor")["cursor"]
    return {"action": action, "content": "继续分析", "idempotency_key": key, "expected_cursor": cursor,
            **({"query_type": "k8s.deployment_status.v1"} if action == "confirm_query" else {}),
            **({"attachment_ids": []} if action == "message" else {})}


def test_chat_explicit_actions_rotate_grants_with_the_reserved_input_and_login_hash(tmp_path):
    fixture = scene(tmp_path)
    def observe(native_id, payload, grant):
        with fixture.state.database.connect() as conn:
            row = conn.execute("SELECT admission FROM dsh_chat_inputs WHERE input_id=?", (payload["operation_id"],)).fetchone()
            issued = conn.execute("SELECT issuing_input_id FROM tool_grants WHERE state='active'").fetchone()
            assert row[0] == "reserved" and issued[0] == payload["operation_id"]
        assert grant and "tool_grant" not in payload
    fixture.runtime.before_dispatch = observe
    first = start(fixture.state.target_id)
    receipt, _ = fixture.submit(first)
    assert fixture.submit(first) == (receipt, False)
    original_token = fixture.session.token
    fixture.session = fixture.state.session()
    for action in ("continue", "confirm_query", "message"):
        assert fixture.submit(continuation(fixture, action, action=action))[0]["admission"] == "submitted"
    grants, sessions = rows(fixture, "tool_grants"), rows(fixture, "tool_sessions")
    assert len(sessions) == 1 and len(grants) == len(fixture.runtime.calls) == 4
    assert [row["state"] for row in grants] == ["revoked"] * 3 + ["active"]
    assert all(row["revoke_reason"] == "superseded" for row in grants[:-1])
    assert grants[0]["session_hash"] == token_hash(original_token)
    assert all(row["session_hash"] == token_hash(fixture.session.token) for row in grants[1:])
    assert sessions[0]["actor_id"] == fixture.session.actor.actor_id
    context = fixture.contexts[-1]
    assert (context.actor_id, context.deployment_target_id, context.binding_fingerprint) == (
        sessions[0]["actor_id"], sessions[0]["deployment_target_id"], sessions[0]["binding_fingerprint"])
    with pytest.raises(FrozenInstanceError):
        context.actor_id = fixture.state.users["bob"]
    assert query_count(fixture.state) == 2
    encoded = json.dumps({name: rows(fixture, name) for name in (
        "tool_sessions", "tool_grants", "tool_calls", "dsh_chat_inputs", "admin_audit")})
    assert original_token not in encoded and fixture.session.token not in encoded
    assert all(grant["capability"] not in encoded for grant in fixture.runtime.grants)


def test_chat_reservation_and_tool_grant_roll_back_together_on_audit_failure(tmp_path):
    fixture = scene(tmp_path)
    with fixture.state.database.connect() as conn:
        conn.execute("""CREATE TRIGGER deny_grant_audit BEFORE INSERT ON admin_audit
            WHEN NEW.action='tool_grant_issue' BEGIN SELECT RAISE(ABORT, 'audit unavailable'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="audit unavailable"):
        fixture.submit(start(fixture.state.target_id))
    assert all(rows(fixture, name) == [] for name in ("dsh_chat_links", "dsh_chat_inputs", "tool_sessions", "tool_grants"))
    assert fixture.runtime.calls == [] and query_count(fixture.state) == 0


def test_disabled_and_general_chat_create_no_tool_session_or_grant(tmp_path):
    fixture = scene(tmp_path, enabled=False)
    fixture.submit(start(fixture.state.target_id))
    assert fixture.runtime.grants == [None] and rows(fixture, "tool_sessions") == rows(fixture, "tool_grants") == []
    fixture = scene(tmp_path / "general")
    fixture.submit(message())
    fixture.submit(message("next", cursor=fixture.core.analysis(fixture.session, fixture.chat_id, request_id="view")["cursor"]))
    assert fixture.runtime.grants == [None, None] and rows(fixture, "tool_sessions") == rows(fixture, "tool_grants") == []
    assert query_count(fixture.state) == 0


def test_unknown_tool_stage_keeps_original_chat_submission_without_issuing_grant(tmp_path):
    fixture = scene(tmp_path)
    fixture.submit(start(fixture.state.target_id))
    value = continuation(fixture, "next")
    # The normal submit health remains valid; only the tool's independent stage
    # health is unavailable. Keep the Registry and all persistence real.
    fixture.tool_health_failure = True
    assert fixture.submit(value)[0]["admission"] == "submitted"
    assert fixture.runtime.grants[-1] is None and len(rows(fixture, "tool_grants")) == 1
    assert rows(fixture, "tool_sessions")[0]["state"] == "active"


@pytest.mark.parametrize("tool_state", ["stopped", "disabled"])
def test_unavailable_tool_health_refuses_issue_and_call_without_revocation(tmp_path, tool_state):
    fixture = scene(tmp_path)
    fixture.submit(start(fixture.state.target_id))
    fixture.tool_state = tool_state
    assert fixture.tools.stage_snapshot().runtime_ready is False
    assert fixture.submit(continuation(fixture, "no-tools"))[0]["admission"] == "submitted"
    assert fixture.runtime.grants[-1] is None and len(rows(fixture, "tool_grants")) == 1
    with pytest.raises(ToolAccessError) as unknown:
        fixture.invoke(grant=fixture.runtime.grants[0])
    assert unknown.value.code == "runtime_state_unknown"
    assert rows(fixture, "tool_grants")[0]["state"] == rows(fixture, "tool_sessions")[0]["state"] == "active"
    fixture.tool_state = "alive"
    fixture.submit(continuation(fixture, "recovered"))
    assert fixture.invoke()["status"] == "fetched"


@pytest.mark.parametrize("failure,expected", [
    (DshRuntimeError("runtime_busy", "Busy"), "revoked"),
    (DshRuntimeError("dispatch_uncertain", "Lost receipt", uncertain=True), "active"),
    (RuntimeError("Unknown transport outcome"), "active"),
])
def test_chat_dispatch_rejection_revokes_only_when_the_outcome_is_definite(tmp_path, failure, expected):
    fixture = scene(tmp_path)
    fixture.runtime.failure = failure
    with pytest.raises(DshChatError) as error:
        fixture.submit(start(fixture.state.target_id))
    grant = rows(fixture, "tool_grants")[0]
    assert grant["state"] == expected
    assert grant["revoke_reason"] == ("dispatch_rejected" if expected == "revoked" else None)
    assert error.value.submission["admission"] == ("rejected" if expected == "revoked" else "uncertain")
    assert rows(fixture, "tool_sessions")[0]["state"] == "active"


def test_invalid_accepted_receipt_keeps_grant_because_dispatch_is_uncertain(tmp_path):
    fixture = scene(tmp_path)
    fixture.runtime.bad_receipt = True
    with pytest.raises(DshChatError) as uncertain:
        fixture.submit(start(fixture.state.target_id))
    assert uncertain.value.code == "dispatch_uncertain" and uncertain.value.submission["admission"] == "uncertain"
    assert rows(fixture, "tool_grants")[0]["state"] == "active"


def test_rejected_prefetch_revokes_grant_before_any_runtime_dispatch(tmp_path):
    fixture = scene(tmp_path)
    def fail_read(command_id):
        return fixture.state.finish_read(command_id, result={"status": "failed", "stdout": "", "stderr": "unavailable",
            "exit_code": 1, "truncated": False, "error_code": None, "error_message": None})
    reads = ResourceReads(fixture.state.database, fixture.state.authorization, fixture.state.commands,
        clock=lambda: fixture.state.now[0], wait_for_result=fail_read)
    core = DshChat(fixture.state.database, fixture.chats, reads, fixture.runtime, fixture.admission,
        authorization=fixture.state.authorization, process_epoch="gateway-one", clock=lambda: fixture.state.now[0], tool_access=fixture.tools,
        model_status=lambda _id: {"readiness": "ready", "context_window_tokens": 65536, "configuration_revision": fixture.runtime.model_revision,
            "runtime": {"state": "ready", "active_model_revision": fixture.runtime.model_revision,
                        "runtime_epoch": fixture.runtime.epoch}})
    with pytest.raises(DshChatError) as denied:
        core.submit_input(fixture.session, fixture.chat_id, start(fixture.state.target_id), request_id="prefetch")
    assert denied.value.code == "resource_read_failed" and fixture.runtime.calls == fixture.runtime.grants == []
    assert rows(fixture, "tool_grants")[0]["revoke_reason"] == "dispatch_rejected"


def test_reject_dispatch_is_idempotent_and_does_not_touch_new_or_other_chat_grants(tmp_path):
    fixture = scene(tmp_path)
    fixture.submit(start(fixture.state.target_id))
    old = fixture.runtime.grants[-1]
    fixture.submit(continuation(fixture, "next"))
    current = fixture.runtime.grants[-1]
    other_id = fixture.new_chat("other")
    fixture.submit(start(fixture.state.target_id, "other-start"), other_id)
    other = fixture.runtime.grants[-1]
    with fixture.state.database.connect() as conn:
        fixture.tools.reject_dispatch_in(conn, capability=old["capability"])
        fixture.tools.reject_dispatch_in(conn, capability="unknown" * 7)
        fixture.tools.reject_dispatch_in(conn, capability=current["capability"])
        fixture.tools.reject_dispatch_in(conn, capability=current["capability"])
    grants = rows(fixture, "tool_grants")
    assert [row["revoke_reason"] for row in grants] == ["superseded", "dispatch_rejected", None]
    assert all(row["state"] == "active" for row in rows(fixture, "tool_sessions"))
    assert len([row for row in rows(fixture, "admin_audit") if row["result"] == "dispatch_rejected"]) == 1
    assert fixture.invoke(grant=other)["status"] == "fetched"


@pytest.mark.parametrize("event", ["deleted", "expired", "owner", "native", "target", "binding", "link_deleted"])
@pytest.mark.parametrize("stage", ["admission", "delivery"])
def test_chat_owner_rejects_durable_context_drift_and_revokes_session(tmp_path, event, stage):
    fixture = scene(tmp_path)
    if event == "target":
        candidates = fixture.state.catalog.refresh_discovery("cluster-test", [
            DiscoveryObservation(namespace="shop", workload_kind="Deployment", workload_name=name)
            for name in ("checkout", "other")])
        candidate = next(item for item in candidates if item["workload_name"] == "other")
        other_target = fixture.state.catalog.confirm_binding(candidate_id=candidate["id"], service_id=fixture.state.service_id,
            actor_id="setup", reason="other target", request_id="other-target")["deployment_target_id"]
    fixture.submit(start(fixture.state.target_id))
    count = query_count(fixture.state)
    def drift():
        with fixture.state.database.connect() as conn:
            if event == "deleted":
                conn.execute("DELETE FROM chat_sessions WHERE id=?", (fixture.chat_id,))
            elif event == "expired":
                conn.execute("UPDATE chat_sessions SET expires_at=? WHERE id=?", (fixture.state.now[0] + 1, fixture.chat_id))
                fixture.state.now[0] += 2
            elif event == "owner":
                conn.execute("UPDATE chat_sessions SET owner_id=? WHERE id=?", (fixture.state.users["bob"], fixture.chat_id))
            elif event == "link_deleted":
                conn.execute("DELETE FROM dsh_chat_links WHERE chat_id=?", (fixture.chat_id,))
            else:
                column, value = (("deployment_target_id", other_target) if event == "target" else
                                 {"native": ("native_id", "other-native"), "binding": ("binding_fingerprint", "b" * 64)}[event])
                conn.execute(f"UPDATE dsh_chat_links SET {column}=? WHERE chat_id=?", (value, fixture.chat_id))
    if stage == "admission":
        drift()
    else:
        fixture.before_result = drift
    with pytest.raises(ToolAccessError) as denied:
        fixture.invoke()
    assert denied.value.code == ("context_inactive" if stage == "admission" else "result_withheld")
    assert rows(fixture, "tool_sessions")[0]["revoke_reason"] == "context_ended"
    assert rows(fixture, "tool_grants")[0]["revoke_reason"] == "session_revoked"
    assert rows(fixture, "tool_calls")[0]["state"] == ("failed" if stage == "admission" else "withheld")
    assert query_count(fixture.state) == count + (stage == "delivery")


def test_chat_context_query_failure_does_not_revoke_and_recovery_can_issue(tmp_path, monkeypatch):
    fixture = scene(tmp_path)
    fixture.submit(start(fixture.state.target_id))
    metadata = fixture.chats.metadata_in
    monkeypatch.setattr(fixture.chats, "metadata_in", lambda *args: (_ for _ in ()).throw(sqlite3.OperationalError("read failed")))
    with pytest.raises(ToolAccessError) as unknown:
        fixture.invoke()
    assert unknown.value.code == "runtime_state_unknown"
    assert rows(fixture, "tool_sessions")[0]["state"] == rows(fixture, "tool_grants")[0]["state"] == "active"
    monkeypatch.setattr(fixture.chats, "metadata_in", metadata)
    fixture.submit(continuation(fixture, "after-recovery"))
    assert len(rows(fixture, "tool_grants")) == 2 and fixture.invoke()["status"] == "fetched"


def test_first_issue_uses_verified_principal_scope_and_chat_owner(tmp_path):
    fixture = scene(tmp_path, enabled=False)
    fixture.submit(start(fixture.state.target_id))
    scope = fixture.state.authorization.authorize_resource_read(fixture.session, fixture.state.target_id, request_id="scope")
    context = {"scope": scope, "context_kind": "chat", "context_id": fixture.chat_id,
               "native_id": fixture.runtime.native_ids[-1], "issuing_input_id": "new-input",
               "tools": (TOOL_K8S_DEPLOYMENT_STATUS_REVISION,)}
    stage = fixture.tools.prepare_phase('grant_issue', None, __import__("time").monotonic() + 12)
    with fixture.state.database.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE chat_sessions SET owner_id=? WHERE id=?", (fixture.state.users["bob"], fixture.chat_id))
        assert fixture.tools.issue_grant_in(conn, stage,
            principal=ToolPrincipal("user", fixture.session.actor.actor_id, token_hash(fixture.session.token)), **context) is None
    assert rows(fixture, "tool_sessions") == rows(fixture, "tool_grants") == []


def test_new_chat_owner_cannot_reuse_the_original_tool_principal(tmp_path):
    fixture = scene(tmp_path)
    fixture.submit(start(fixture.state.target_id))
    value = continuation(fixture, "owner-changed")
    for collection, payload in (
        ("team-memberships", {"user_id": fixture.state.users["bob"], "team_id": fixture.state.team_id}),
        ("role-bindings", {"user_id": fixture.state.users["bob"], "role": "sre", "scope_type": "team", "scope_id": fixture.state.team_id}),
    ):
        fixture.state.identities.mutate(collection=collection, target_id=None, payload=payload, actor_id="setup",
            reason="new owner authorized", action="create", request_id="new-owner")
    with fixture.state.database.connect() as conn:
        conn.execute("UPDATE chat_sessions SET owner_id=? WHERE id=?", (fixture.state.users["bob"], fixture.chat_id))
    fixture.session = fixture.state.session("bob")
    assert fixture.submit(value)[0]["admission"] == "submitted" and fixture.runtime.grants[-1] is None
    assert rows(fixture, "tool_sessions")[0]["revoke_reason"] == "principal_changed"
    assert rows(fixture, "tool_grants")[0]["revoke_reason"] == "session_revoked"


@pytest.mark.parametrize("outcome", ["failed", "pending", "withheld"])
def test_fact_refs_exclude_calls_that_never_fetched_a_tool_fact(tmp_path, outcome):
    fixture = scene(tmp_path)
    fixture.submit(start(fixture.state.target_id))
    native_id = fixture.runtime.native_ids[-1]
    prefetch = fixture.runtime.calls[-1]["facts"][0]["fact_id"]
    if outcome == "pending":
        fixture.pending = True
        assert fixture.invoke()["status"] == "pending"
    else:
        if outcome == "failed":
            fixture.read_result = {"status": "failed", "stdout": "", "stderr": "unavailable", "exit_code": 1,
                                   "truncated": False, "error_code": "connector_read_failed", "error_message": "Read failed"}
        else:
            def disable():
                with fixture.state.database.connect() as conn:
                    conn.execute("INSERT INTO tool_registration_events SELECT tool_revision,2,'disabled',"
                                 "'reviewer','fresh:disable','disable',created_at FROM tool_registrations")
            fixture.before_result = disable
        with pytest.raises(ToolAccessError):
            fixture.invoke()
    assert rows(fixture, "tool_calls")[0]["state"] == outcome
    fixture.runtime.states[native_id]["fact_refs"] = [prefetch, "fact-tool-1"]
    fixture.runtime.pages[native_id] = {"native_id": native_id, "events": [{"seq": 2, "type": "answer",
        "time": "2026-10-26T00:00:00Z", "display": {"summary": "Answer", "fact_refs": [prefetch, "fact-tool-1"]}}],
        "next_cursor": None, "has_more": False}
    assert fixture.core.analysis(fixture.session, fixture.chat_id, request_id="analysis")["result"]["fact_refs"] == [prefetch]
    assert fixture.core.history(fixture.session, fixture.chat_id, request_id="history")["events"][0]["display"]["fact_refs"] == [prefetch]


def test_gateway_default_assembly_never_constructs_tool_access_or_sends_grants(tmp_path, monkeypatch):
    from apps.aiops_k8s_gateway import main
    fixture = scene(tmp_path)
    monkeypatch.delenv("AIOPS_DSH_TOOL_PROXY_ENABLED", raising=False)
    monkeypatch.setattr(main, "_DATABASE", fixture.state.database)
    monkeypatch.setattr(main, "_CONNECTOR_COMMANDS", fixture.state.commands)
    monkeypatch.setattr(main, "_CONNECTOR_ENROLLMENTS", fixture.state.enrollments)
    monkeypatch.setattr(main, "_dsh_tool_access", lambda: pytest.fail("Default assembly built ToolAccess"))
    monkeypatch.setattr(main, "DshChat", lambda *args, **kwargs: DshChat(*args, **kwargs, clock=lambda: fixture.state.now[0]))
    monkeypatch.setattr(main, "ChatSessions", lambda _database: fixture.chats)
    monkeypatch.setattr(main, "ResourceAuthorization", lambda *args: fixture.state.authorization)
    monkeypatch.setattr(main, "ResourceReads", lambda *args: fixture.state.reads)
    monkeypatch.setattr(main.DshRuntimeClient, "from_config", lambda **kwargs: fixture.runtime)
    monkeypatch.setattr(main, "DshProfileAdmission", lambda *args: fixture.admission)
    monkeypatch.setattr(main.model_provider_http, "read_status", lambda _id: {"readiness": "ready",
        "context_window_tokens": 65536, "configuration_revision": fixture.runtime.model_revision, "runtime": {"state": "ready",
            "active_model_revision": fixture.runtime.model_revision, "runtime_epoch": fixture.runtime.epoch}})
    core = main._dsh_chat()
    core.submit_input(fixture.session, fixture.chat_id, start(fixture.state.target_id), request_id="default-off")
    assert fixture.runtime.grants[-1] is None and rows(fixture, "tool_sessions") == rows(fixture, "tool_grants") == []


def test_callback_singleton_assembly_checks_the_real_chat_owner_with_bounded_health(tmp_path, monkeypatch):
    from apps.aiops_k8s_gateway import main
    fixture = scene(tmp_path)
    fixture.submit(start(fixture.state.target_id))
    runtime_health = fixture.runtime.health
    health_budgets = []
    def passive_health(**kwargs):
        health_budgets.append(kwargs)
        return {**runtime_health(require_ready=kwargs.get("require_ready", True)), "tool_proxy": "alive"}
    monkeypatch.setattr(fixture.runtime, "health", passive_health)
    with fixture.state.database.connect() as conn:
        conn.execute("UPDATE dsh_chat_links SET native_id='drifted'")
    monkeypatch.setattr(main, "_DATABASE", fixture.state.database)
    monkeypatch.setattr(main, "_CONNECTOR_COMMANDS", fixture.state.commands)
    monkeypatch.setattr(main, "_CONNECTOR_ENROLLMENTS", fixture.state.enrollments)
    monkeypatch.setattr(main, "ChatSessions", lambda _database: fixture.chats)
    monkeypatch.setattr(main, "ResourceAuthorization", lambda *args: fixture.state.authorization)
    monkeypatch.setattr(main, "ResourceReads", lambda *args: fixture.state.reads)
    monkeypatch.setattr(main, "DshProfileAdmission", lambda *args: fixture.admission)
    monkeypatch.setattr(main.time, "time", lambda: fixture.state.now[0])
    configurations = []
    def runtime_config(**kwargs):
        configurations.append(kwargs)
        return fixture.runtime
    monkeypatch.setattr(main.DshRuntimeClient, "from_config", runtime_config)
    main._dsh_tool_access.cache_clear()
    try:
        tools = main._dsh_tool_access()
        assert main._dsh_tool_access() is tools
        assert configurations == []  # Retention assembly needs no Runtime credentials.
        with pytest.raises(ToolAccessError) as denied:
            tools.invoke({"capability": fixture.runtime.grants[-1]["capability"],
                "input_operation_id": fixture.runtime.calls[-1]["operation_id"],
                "native_id": fixture.runtime.native_ids[-1], "request_id": "f" * 32, "tool_call_id": "call_1",
                "tool": "k8s_deployment_status", "tool_version": 1, "arguments": {}},
                transport_key_id="callback-key", transport_epoch=fixture.runtime.epoch, http_request_id="callback")
        assert denied.value.code == "context_inactive"
        assert configurations == []  # Local context denial precedes external preparation.
        assert rows(fixture, "tool_sessions")[0]["state"] == "revoked"
        deadline = main.time.monotonic() + 0.5
        assert tools.stage_snapshot(deadline=deadline).runtime_ready
        assert configurations[-1]['timeout'] == 2
        assert configurations[-1]["deadline"] == health_budgets[-1]["deadline"] == deadline
        assert configurations[-1]["monotonic"] is health_budgets[-1]["monotonic"] is main.time.monotonic
    finally:
        main._dsh_tool_access.cache_clear()


def test_history_and_analysis_share_verified_tool_fact_refs_and_preserve_turn_candidates(tmp_path):
    fixture = scene(tmp_path)
    fixture.submit(start(fixture.state.target_id))
    native_id = fixture.runtime.native_ids[-1]
    initial = fixture.runtime.calls[-1]["facts"][0]["fact_id"]
    old_tool = fixture.invoke()["fact"]["fact_id"]
    fixture.submit(continuation(fixture, "new-turn"))
    new_tool = fixture.invoke()["fact"]["fact_id"]
    lost_response = fixture.invoke()["fact"]["fact_id"]
    other_id = fixture.new_chat("other")
    fixture.submit(start(fixture.state.target_id, "other-start"), other_id)
    foreign_tool = fixture.invoke()["fact"]["fact_id"]
    fixture.runtime.states[native_id]["fact_refs"] = [new_tool, foreign_tool, "not-fetched"]
    fixture.runtime.pages[native_id] = {"native_id": native_id, "events": [
        {"seq": 2, "type": "answer", "time": "2026-10-26T00:00:00Z",
         "display": {"summary": "Old answer", "fact_refs": [initial, old_tool]}},
        {"seq": 4, "type": "answer", "time": "2026-10-26T00:00:00Z",
         "display": {"summary": "New answer", "fact_refs": [new_tool, foreign_tool, "not-fetched"]}}],
        "next_cursor": None, "has_more": False}
    before = len(rows(fixture, "tool_grants")), len(fixture.runtime.calls), query_count(fixture.state)
    result = fixture.core.analysis(fixture.session, fixture.chat_id, request_id="analysis")["result"]["fact_refs"]
    history = fixture.core.history(fixture.session, fixture.chat_id, request_id="history")["events"]
    assert result == history[1]["display"]["fact_refs"] == [new_tool]
    assert history[0]["display"]["fact_refs"] == [initial, old_tool]
    assert lost_response not in result + sum([event["display"]["fact_refs"] for event in history], [])
    assert (len(rows(fixture, "tool_grants")), len(fixture.runtime.calls), query_count(fixture.state)) == before
