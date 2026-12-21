"""Explicit dsh inputs through Gateway domain interfaces; no model/network."""

import copy
import json
import threading

import pytest

from aiops.contracts.dsh import encode_cursor, validate
from apps.aiops_k8s_gateway.chat_sessions import ChatSessions
from apps.aiops_k8s_gateway.dsh_chat import DshChat, DshChatError
from apps.aiops_k8s_gateway.dsh_runtime_client import DshRuntimeError
from apps.aiops_k8s_gateway.resource_authorization import ResourceReadError
from apps.aiops_k8s_gateway.resource_reads import ResourceReads
from dsh_gateway_fixtures import gateway_state


class Runtime:
    def __init__(self):
        self.calls, self.reads, self.states = [], [], {}
        self.model_revision = "model:one"
        self.epoch, self.digest, self.lose_receipt = "runtime-epoch-1", "a" * 64, False

    def health(self, *, require_ready=True):
        return {"tool_proxy": "disabled", "ready": True, "runtime_epoch": self.epoch, "profile_digest": self.digest}

    def submit(self, native_id, payload):
        validate("DshRuntimeInput", payload)
        self.calls.append(copy.deepcopy(payload))
        previous = self.states.get(native_id, {"seq": -1})
        refs = [fact["fact_id"] for fact in payload["facts"]]
        self.states[native_id] = {"seq": previous["seq"] + 2, "execution": "completed", "fact_refs": refs,
            "input_runtime_epoch": payload["runtime_epoch"], "input_profile_digest": payload["profile_digest"],
            "capacity_class": payload["capacity_class"]}
        if self.lose_receipt:
            raise DshRuntimeError("dispatch_uncertain", "Lost response", uncertain=True)
        return {"capacity_class": payload["capacity_class"], "operation_id": payload["operation_id"], "native_id": native_id, "runtime_epoch": self.epoch, "accepted": True, "model_revision": payload["model_revision"]}

    def view(self, native_id, *, runtime_epoch):
        self.reads.append("view")
        state = self.states.get(native_id, {"seq": -1, "execution": "not_started", "fact_refs": []})
        return {"native_id": native_id, "runtime_epoch": self.epoch, "profile_digest": self.digest,
                **{key: state.get(key) for key in ("input_runtime_epoch", "input_profile_digest", "capacity_class")},
                "stop_reason": state.get("stop_reason"),
                "model_revision": self.calls[-1]["model_revision"] if self.calls else None, "execution": state["execution"], "cursor": encode_cursor(native_id, self.epoch, state["seq"]),
                "input_operation_id": self.calls[-1]["operation_id"] if self.calls else None,
                "input_seq": state["seq"] - 1, "turn_start_seq": state["seq"] - 1, "turn_end_seq": state["seq"],
                "result": {"text": "Deployment has one unavailable replica", "fact_refs": state["fact_refs"] + ["foreign-fact"]}}

    def history(self, native_id, *, runtime_epoch, after=None, limit=50):
        self.reads.append("history")
        return {"native_id": native_id, "events": [{"seq": 0, "type": "answer", "time": "2026-10-26T00:00:00Z",
                    "display": {"summary": "Read-only analysis", "fact_refs": ["foreign-fact"]}}], "next_cursor": None, "has_more": False}

    def trace(self, native_id, *, runtime_epoch, event_seq=None):
        self.reads.append("trace")
        return {"native_id": native_id, "nodes": [{"seq": 1, "parent_seq": 9999, "kind": "answer", "summary": "Current session"}], "has_more": True}


def module(state, runtime=None, *, epoch="gateway-epoch-1", admit=None, reads=None):
    chats = ChatSessions(state.database, clock=lambda: state.now[0])
    runtime = runtime or Runtime()
    core = DshChat(state.database, chats, reads or state.reads, runtime, admit or (lambda: runtime.digest),
                   authorization=state.authorization, process_epoch=epoch, model_status=lambda _request: {"readiness": "ready", "context_window_tokens": 65536, "configuration_revision": runtime.model_revision, "runtime": {"state": "ready", "active_model_revision": runtime.model_revision, "runtime_epoch": runtime.epoch}}, clock=lambda: state.now[0])
    return core, chats, runtime


def start(target_id, key="start-1"):
    return {"action": "start", "content": "分析此 Deployment", "idempotency_key": key,
            "deployment_target_id": target_id, "query_type": "k8s.deployment_status.v1"}


def query_count(state):
    with state.database.connect() as conn:
        return conn.execute("SELECT count(*) FROM connector_commands WHERE json_extract(parameters_json,'$.resource_kind')='deployments'").fetchone()[0]


def test_empty_view_does_not_call_runtime_and_engine_is_immutable(tmp_path):
    state = gateway_state(tmp_path)
    core, chats, runtime = module(state)
    session = state.session()
    chat = chats.create(session.actor.actor_id, idempotency_key="chat", engine="dsh")
    empty = core.analysis(session, chat["id"], request_id="empty")
    assert empty == {"chat_session_id": chat["id"], "engine": "dsh", "execution": "not_started", "cursor": None, "profile_digest": None, "resource_target": None, "model_revision": None, "evidence_budget": None, "incomplete_reason": None}
    assert runtime.calls == runtime.reads == [] and query_count(state) == 0
    assert chats.list(session.actor.actor_id)[0]["engine"] == "dsh"
    with pytest.raises(Exception, match="immutable Chat engine"):
        with state.database.connect() as conn:
            conn.execute("UPDATE chat_sessions SET engine='diagnosis' WHERE id=?", (chat["id"],))


def test_start_read_history_continue_and_confirm_have_distinct_side_effects(tmp_path):
    state = gateway_state(tmp_path)
    core, chats, runtime = module(state)
    session = state.session()
    chat_id = chats.create(session.actor.actor_id, idempotency_key="chat", engine="dsh")["id"]
    receipt, created = core.submit_input(session, chat_id, start(state.target_id), request_id="input")
    assert created and receipt["admission"] == "submitted"
    assert core.submit_input(session, chat_id, start(state.target_id), request_id="repeat") == (receipt, False)
    assert query_count(state) == len(runtime.calls) == 1
    analysis = core.analysis(session, chat_id, request_id="view")
    assert "target" not in analysis
    assert analysis["resource_target"]["target_id"] == state.target_id and analysis["resource_target"]["identity"]["workload_name"] == "checkout"
    assert analysis["result"]["fact_refs"] == [runtime.calls[0]["facts"][0]["fact_id"]]
    expected = state.catalog.list_for_actor(team_ids={state.team_id}, connector_status={})
    assert analysis["resource_target"] in expected["resource_targets"]
    assert analysis["resource_target"]["identity"] == {"cluster_id": "cluster-test", "namespace": "shop",
        "workload_kind": "Deployment", "workload_name": "checkout"}
    assert core.history(session, chat_id, request_id="history")["events"][0]["display"]["fact_refs"] == []
    assert core.trace(session, chat_id, request_id="trace")["nodes"][0]["parent_seq"] is None
    assert query_count(state) == len(runtime.calls) == 1
    core.submit_input(session, chat_id, {"action": "continue", "content": "继续", "idempotency_key": "continue",
                                       "expected_cursor": analysis["cursor"]}, request_id="continue")
    assert len(runtime.calls) == 2 and runtime.calls[-1]["facts"] == [] and query_count(state) == 1
    cursor = core.analysis(session, chat_id, request_id="view")["cursor"]
    core.submit_input(session, chat_id, {"action": "confirm_query", "content": "再次读取此 Deployment 状态并继续",
                                       "idempotency_key": "confirm", "query_type": "k8s.deployment_status.v1",
                                       "expected_cursor": cursor}, request_id="confirm")
    assert len(runtime.calls) == 3 and len(runtime.calls[-1]["facts"]) == 1 and query_count(state) == 2
    encoded = json.dumps(runtime.calls)
    assert session.token not in encoded and "connector-test-secret" not in encoded
    with state.database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM connector_commands WHERE action='execute_kubernetes_change'").fetchone()[0] == 0


def test_cross_user_revocation_and_stale_cursor_reject_without_new_work(tmp_path):
    state = gateway_state(tmp_path)
    core, chats, runtime = module(state)
    alice, bob = state.session(), state.session("bob")
    chat_id = chats.create(alice.actor.actor_id, idempotency_key="chat", engine="dsh")["id"]
    core.submit_input(alice, chat_id, start(state.target_id), request_id="start")
    for method in (core.analysis, core.history, core.trace):
        with pytest.raises(DshChatError) as denied:
            method(bob, chat_id, request_id="other-user")
        assert denied.value.code == "not_found"
    with pytest.raises(DshChatError) as stale:
        core.submit_input(alice, chat_id, {"action": "continue", "content": "继续", "idempotency_key": "stale",
                                         "expected_cursor": encode_cursor("other-session", runtime.epoch, 1)}, request_id="stale")
    assert stale.value.code == "stale_cursor"
    with state.database.connect() as conn:
        conn.execute("UPDATE role_bindings SET active=0 WHERE id=?", (state.role_id,))
    for method in (core.analysis, core.history, core.trace):
        with pytest.raises(ResourceReadError) as revoked:
            method(alice, chat_id, request_id="revoked")
        assert revoked.value.code == "not_found"
    with pytest.raises(ResourceReadError):
        core.submit_input(alice, chat_id, start(state.target_id), request_id="replay-after-revocation")
    assert query_count(state) == len(runtime.calls) == 1


def test_uncertain_receipt_and_process_restart_never_replay_input(tmp_path):
    state = gateway_state(tmp_path)
    core, chats, runtime = module(state)
    runtime.lose_receipt = True
    session = state.session()
    chat_id = chats.create(session.actor.actor_id, idempotency_key="chat", engine="dsh")["id"]
    with pytest.raises(DshChatError) as uncertain:
        core.submit_input(session, chat_id, start(state.target_id), request_id="timeout")
    assert uncertain.value.code == "dispatch_uncertain" and uncertain.value.submission["admission"] == "uncertain"
    restarted, _, _ = module(state, runtime, epoch="gateway-epoch-2")
    replay, fresh = restarted.submit_input(session, chat_id, start(state.target_id), request_id="retry")
    assert not fresh and replay["admission"] == "uncertain"
    view = restarted.analysis(session, chat_id, request_id="history-only")
    assert query_count(state) == len(runtime.calls) == 1
    runtime.lose_receipt = False
    restarted.submit_input(session, chat_id, {"action": "continue", "content": "显式继续", "idempotency_key": "new-input",
                                             "expected_cursor": view["cursor"]}, request_id="manual-continue")
    assert len(runtime.calls) == 2 and query_count(state) == 1


def test_connector_offline_preserves_history_and_continue_but_rejects_new_query(tmp_path):
    state = gateway_state(tmp_path)
    core, chats, runtime = module(state)
    session = state.session()
    chat_id = chats.create(session.actor.actor_id, idempotency_key="chat", engine="dsh")["id"]
    core.submit_input(session, chat_id, start(state.target_id), request_id="start")
    with state.database.connect() as conn:
        conn.execute("UPDATE clusters SET last_heartbeat=0")
    view = core.analysis(session, chat_id, request_id="offline-view")
    core.history(session, chat_id, request_id="offline-history")
    core.trace(session, chat_id, request_id="offline-trace")
    core.submit_input(session, chat_id, {"action": "continue", "content": "继续分析已有事实", "idempotency_key": "offline-continue",
                                       "expected_cursor": view["cursor"]}, request_id="offline-continue")
    cursor = core.analysis(session, chat_id, request_id="view")["cursor"]
    with pytest.raises(DshChatError) as rejected:
        core.submit_input(session, chat_id, {"action": "confirm_query", "content": "重新查询", "idempotency_key": "offline-query",
                                           "query_type": "k8s.deployment_status.v1", "expected_cursor": cursor}, request_id="offline-query")
    assert rejected.value.code == "cluster_not_ready"
    assert query_count(state) == 1 and len(runtime.calls) == 2


def test_concurrent_duplicate_only_reserves_one_query_and_one_prompt(tmp_path):
    state = gateway_state(tmp_path)
    entered, release = threading.Event(), threading.Event()

    def wait(command_id):
        entered.set()
        assert release.wait(5)
        return state.finish_read(command_id)

    reads = ResourceReads(state.database, state.authorization, state.commands,
                          clock=lambda: state.now[0], wait_for_result=wait)
    core, chats, runtime = module(state, reads=reads)
    session = state.session()
    chat_id = chats.create(session.actor.actor_id, idempotency_key="chat", engine="dsh")["id"]
    results = []
    worker = threading.Thread(target=lambda: results.append(core.submit_input(session, chat_id, start(state.target_id), request_id="first")))
    worker.start()
    assert entered.wait(5)
    try:
        receipt, created = core.submit_input(session, chat_id, start(state.target_id), request_id="duplicate")
        assert not created and receipt["admission"] == "reserved"
    finally:
        release.set()
        worker.join(5)
    assert len(results) == 1 and len(runtime.calls) == query_count(state) == 1


def test_model_revision_receipt_survives_restart_and_late_key_replay(tmp_path):
    state = gateway_state(tmp_path)
    core, chats, runtime = module(state)
    session = state.session()
    chat_id = chats.create(session.actor.actor_id, idempotency_key="revision-chat", engine="dsh")["id"]
    original, _ = core.submit_input(session, chat_id, start(state.target_id), request_id="first")
    assert original["model_revision"] == "model:one"
    runtime.model_revision = "model:two"
    restarted, _, _ = module(state, runtime, epoch="gateway-restarted")
    duplicate, created = restarted.submit_input(session, chat_id, start(state.target_id), request_id="replay")
    assert not created and duplicate == original and len(runtime.calls) == 1
    view = restarted.analysis(session, chat_id, request_id="view")
    assert view["model_revision"] == "model:one"
    second, _ = restarted.submit_input(session, chat_id, {"action": "continue", "content": "continue",
        "expected_cursor": view["cursor"], "idempotency_key": "new-revision"}, request_id="second")
    assert second["model_revision"] == "model:two"
    assert restarted.submit_input(session, chat_id, start(state.target_id), request_id="old-replay")[0] == original


def test_model_not_ready_fails_before_any_connector_read_and_history_stays_readable(tmp_path):
    state = gateway_state(tmp_path)
    core, chats, runtime = module(state)
    session = state.session()
    chat_id = chats.create(session.actor.actor_id, idempotency_key="model-unavailable", engine="dsh")["id"]
    core._model_status = lambda _: {"readiness": "not_ready", "configuration_revision": None,
        "runtime": {"state": "unconfigured", "active_model_revision": None, "runtime_epoch": runtime.epoch}}
    with pytest.raises(DshChatError) as denied:
        core.submit_input(session, chat_id, start(state.target_id), request_id="denied")
    assert denied.value.code == "provider_not_ready" and query_count(state) == 0
    core, _, runtime = module(state, runtime)
    core.submit_input(session, chat_id, start(state.target_id), request_id="start")
    core._model_status = lambda _: (_ for _ in ()).throw(OSError("Owner unavailable"))
    assert core.analysis(session, chat_id, request_id="history")["model_revision"] == "model:one"
    core.history(session, chat_id, request_id="history")
    core.trace(session, chat_id, request_id="trace")
    assert len(runtime.calls) == query_count(state) == 1


@pytest.mark.parametrize("missing_fact", [None, [], {}])
def test_k8s_start_without_valid_prefetch_is_rejected_before_runtime(tmp_path, monkeypatch, missing_fact):
    state = gateway_state(tmp_path)
    core, chats, runtime = module(state)
    session = state.session()
    chat_id = chats.create(session.actor.actor_id, idempotency_key="chat", engine="dsh")["id"]
    monkeypatch.setattr(state.reads, "read_deployment_status", lambda *_args, **_kwargs: missing_fact)
    value = start(state.target_id)
    value.pop("query_type")
    with pytest.raises(DshChatError) as error:
        core.submit_input(session, chat_id, value, request_id="missing-prefetch")
    assert error.value.code == "invalid_output"
    assert error.value.submission["admission"] == "rejected"
    assert runtime.calls == [] and query_count(state) == 0
    with state.database.connect() as conn:
        row = conn.execute("SELECT admission,error_code,fact_id FROM dsh_chat_inputs").fetchone()
        assert tuple(row) == ("rejected", "invalid_output", None)


@pytest.mark.parametrize("generic", [True, False])
def test_resource_target_start_uses_real_submit_and_preserves_k8s_fact(tmp_path, generic):
    from dsh_resource_target_fixtures import register_target, runtime_client
    from apps.aiops_k8s_gateway.gateway_audit import GatewayAudit

    state = gateway_state(tmp_path)
    target_id = register_target(state)["target_id"] if generic else state.target_id
    native = Runtime()
    client, opener = runtime_client(native)
    core, chats, _ = module(state, client)
    session = state.session()
    chat_id = chats.create(session.actor.actor_id, engine="dsh", idempotency_key="generic")["id"]
    payload = start(target_id)
    payload.pop("query_type")
    receipt, created = core.submit_input(session, chat_id, payload, request_id="resource-target-start")
    assert created and receipt["admission"] == "submitted"
    assert core.submit_input(session, chat_id, payload, request_id="replay") == (receipt, False)
    assert len(native.calls) == 1 and len(native.calls[0]["facts"]) == (0 if generic else 1)
    assert query_count(state) == (0 if generic else 1)
    posts = [req for req in opener.calls if req.method == "POST"]
    assert len(posts) == 1 and json.loads(posts[0].data) == native.calls[0]
    assert posts[0].get_header("X-aiops-signature")
    view = core.analysis(session, chat_id, request_id="view")
    assert "target" not in view
    assert view["resource_target"]["target_id"] == target_id
    assert view["resource_target"] in state.catalog.list_for_actor(
        team_ids={state.team_id}, connector_status={})["resource_targets"]
    if generic:
        core.history(session, chat_id, request_id="history")
        core.trace(session, chat_id, request_id="trace")
        core.submit_input(session, chat_id, {"action": "continue", "content": "继续只读问答",
            "expected_cursor": view["cursor"], "idempotency_key": "continue"}, request_id="continue")
        assert native.calls[-1]["facts"] == [] and query_count(state) == 0
    audits = [row for row in GatewayAudit(state.database).recent() if row["request_id"] == "resource-target-start"
              and row["action"] == "dsh_input"]
    assert {row["result"] for row in audits} == {"reserved", "dispatch_authorized", "submitted"}
    assert all(row["after"]["query_type"] == (None if generic else "k8s.deployment_status.v1") for row in audits)
    authorized = [row for row in GatewayAudit(state.database).recent()
                  if row["request_id"] == "resource-target-start" and row["action"] == "resource_read_authorize"]
    assert authorized and all(row["after"]["query_type"] == (None if generic else "k8s.deployment_status.v1") for row in authorized)
    assert all(row["reason"] == ("resource_read" if generic else "k8s.deployment_status.v1") for row in authorized)


@pytest.mark.parametrize("action", ["start", "confirm_query"])
def test_resource_target_query_rejected_before_runtime_or_input_reservation(tmp_path, monkeypatch, action):
    from dsh_resource_target_fixtures import register_target, runtime_client, business_rows, expired_candidate, trace_business_writes
    from apps.aiops_k8s_gateway.gateway_audit import GatewayAudit

    state = gateway_state(tmp_path)
    target = register_target(state)
    native = Runtime()
    client, opener = runtime_client(native)
    core, chats, _ = module(state, client)
    session = state.session()
    chat_id = chats.create(session.actor.actor_id, engine="dsh", idempotency_key="source")["id"]
    payload = start(target["target_id"])
    if action == "confirm_query":
        initial = dict(payload)
        initial.pop("query_type")
        core.submit_input(session, chat_id, initial, request_id="start")
        cursor = core.analysis(session, chat_id, request_id="cursor")["cursor"]
        payload = {"action": action, "content": "重新查询", "idempotency_key": "query",
                   "query_type": "k8s.deployment_status.v1", "expected_cursor": cursor}
    expired_candidate(state)
    before, calls = business_rows(state), len(opener.calls)
    maintenance = []
    writes = trace_business_writes(state, monkeypatch, reserved_maintenance=maintenance)
    with pytest.raises(DshChatError) as error:
        core.submit_input(session, chat_id, payload, request_id="invalid-query")
    assert error.value.code == "invalid_request" and error.value.submission is None
    assert business_rows(state) == before and writes == [] and len(opener.calls) == calls and query_count(state) == 0
    assert maintenance  # Existing old-epoch reserved maintenance remains separate.
    denied = [row for row in GatewayAudit(state.database).recent() if row["request_id"] == "invalid-query"
              and row["action"] == "resource_read_denied"]
    assert len(denied) == 1 and denied[0]["after"]["query_type"] is None and denied[0]["reason"] == "resource_read"


def test_resource_target_does_not_issue_k8s_grant_when_tool_proxy_enabled(tmp_path):
    from dsh_resource_target_fixtures import register_target, runtime_client
    from test_gateway_dsh_tool_access import scene, rows

    fixture = scene(tmp_path)
    target = register_target(fixture.state)
    client, opener = runtime_client(fixture.runtime)
    core = DshChat(fixture.state.database, fixture.chats, fixture.state.reads, client, fixture.admission,
        authorization=fixture.state.authorization, tool_access=fixture.tools, process_epoch="enabled-proxy",
        clock=lambda: fixture.state.now[0], model_status=lambda _: {"readiness": "ready",
            "context_window_tokens": 65536, "configuration_revision": client.model_revision, "runtime": {"state": "ready",
                "active_model_revision": client.model_revision, "runtime_epoch": client.epoch}})
    payload = start(target["target_id"])
    payload.pop("query_type")
    assert core.submit_input(fixture.session, fixture.chat_id, payload, request_id="no-k8s-grant")[0]["admission"] == "submitted"
    assert rows(fixture, "tool_sessions") == rows(fixture, "tool_grants") == []
    assert fixture.runtime.grants == [None] and query_count(fixture.state) == 0
    assert "tool_grant" not in json.loads(next(req.data for req in opener.calls if req.method == "POST"))


@pytest.mark.parametrize("change", ["revoke", "disable", "rebind", "retire"])
def test_resource_target_current_authority_rechecked_before_idempotent_replay(tmp_path, change):
    from dsh_resource_target_fixtures import register_target, runtime_client, business_rows
    from apps.aiops_k8s_gateway.resource_targets import ResourceTargets
    from apps.aiops_k8s_gateway.resource_types import ResourceTypes

    state = gateway_state(tmp_path)
    target = register_target(state)
    native = Runtime()
    client, opener = runtime_client(native)
    core, chats, _ = module(state, client)
    session = state.session()
    chat_id = chats.create(session.actor.actor_id, engine="dsh", idempotency_key="device")["id"]
    payload = start(target["target_id"])
    payload.pop("query_type")
    core.submit_input(session, chat_id, payload, request_id="first")
    if change == "revoke":
        with state.database.connect() as conn:
            conn.execute("UPDATE role_bindings SET active=0 WHERE id=?", (state.role_id,))
    elif change == "rebind":
        state.catalog.correct_binding(binding_id=target["binding_id"], service_id=state.service_id,
            actor_id=state.users["admin"], reason="reconfirm", request_id="rebind")
    elif change == "disable":
        ResourceTypes(state.database).transition("synthetic.netdevice@1", state="disabled", expected_seq=3,
            actor_id=state.users["admin"], fresh_auth_ref="fresh", reason="disable", request_id="disable")
    else:
        ResourceTargets(state.database, state.catalog).retire(target["target_id"], actor_id=state.users["admin"],
            fresh_auth_ref="fresh", reason="retire", request_id="retire")
    before, calls = business_rows(state), len(opener.calls)
    with pytest.raises((ResourceReadError, DshChatError)) as error:
        core.submit_input(session, chat_id, payload, request_id="replay")
    assert error.value.code in {"not_found", "scope_changed"}
    assert business_rows(state) == before and len(opener.calls) == calls and len(native.calls) == 1
