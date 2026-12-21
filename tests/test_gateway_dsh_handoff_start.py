"""Waiting dsh ownership, explicit context consumption and no automatic Handoff input."""

import json

import pytest

from apps.aiops_k8s_gateway.dsh_investigations import DshInvestigations, DshInvestigationError
from apps.aiops_k8s_gateway.investigation_events import InvestigationEvents, append_event
from apps.aiops_k8s_gateway.investigation_routing import is_dsh_investigation_in
from dsh_handoff_fixtures import handoff_state, transfer, counts
from dsh_investigation_fixtures import ingest, query_count
from test_gateway_dsh_messages import message


def first_query(key="first"):
    return {"action": "confirm_query", "content": "查询资源并分析人工上下文", "idempotency_key": key, "expected_cursor": None}


def test_waiting_survives_reconcile_restart_then_explicit_query_consumes_long_material(tmp_path):
    answer = "回答" * 4000
    env = handoff_state(tmp_path, answer=answer)
    state, incidents, core, runtime, _, _, _, native, session, _, _, _ = env
    accepted = transfer(env)
    investigation_id = accepted["investigation_id"]
    for _ in range(2):
        view = core.analysis(session, investigation_id, request_id="waiting")
        assert view["start_policy"] == "explicit" and view["execution"] == "not_started"
        assert view["latest_submission"] is None and view["allowed_actions"] == ["confirm_query"] and view["cursor"] is None
        assert core.reconcile_due() == 0
        core = DshInvestigations(state.database, state.reads, runtime, lambda: runtime.digest,
                                 authorization=state.authorization, process_epoch="restart", model_status=core.model_status, clock=lambda: state.now[0])
    assert runtime.inputs == [] and query_count(state) == 0
    with pytest.raises(DshInvestigationError) as system:
        core._submit(investigation_id, None, {**first_query(), "action": "start"}, request_id="system")
    assert system.value.code == "dsh_operation_not_supported"
    with pytest.raises(DshInvestigationError):
        core.submit_input(session, investigation_id, {**first_query("invalid-continue"), "action": "continue"}, request_id="continue")
    # Invalid continue reserves a rejected receipt but never reads a resource.
    assert runtime.inputs == [] and query_count(state) == 0
    receipt, created = core.submit_input(session, investigation_id, first_query(), request_id="explicit")
    assert created and receipt["admission"] == "submitted"
    assert len(runtime.inputs) == query_count(state) == 1
    assert answer in runtime.inputs[0]["content"] and "发布后异常" in runtime.inputs[0]["content"]
    assert runtime.inputs[0]["purpose"] == "investigation" and answer not in json.dumps(runtime.inputs[0]["facts"])
    assert core.submit_input(session, investigation_id, first_query(), request_id="repeat") == (receipt, False)
    complete = core.analysis(session, investigation_id, request_id="result")
    assert complete["result_projected"] and complete["execution"] == "completed"
    workbench = incidents.workbench(accepted["incident_id"], team_ids=None, actor_capabilities=["view_incident"])
    assert workbench["investigation"]["status"] == "completed"
    assert workbench["incident"]["diagnosis_outcome"] == "partial"
    with state.database.connect() as conn:
        assert is_dsh_investigation_in(conn, investigation_id)
        assert conn.execute("SELECT count(*) FROM diagnosis_requests").fetchone()[0] == 0
    assert len(runtime.inputs) == query_count(state) == 1


@pytest.mark.parametrize("change", ["offline", "binding", "admin_only"])
def test_waiting_policy_stays_explicit_when_actions_unavailable(tmp_path, change):
    env = handoff_state(tmp_path)
    state, _, core, runtime, _, _, _, _, session, _, _, _ = env
    accepted = transfer(env)
    with state.database.connect() as conn:
        if change == "offline": conn.execute("UPDATE connector_enrollments SET active=0")
        elif change == "binding": conn.execute("UPDATE resource_bindings SET revision=revision+1")
        else: session = state.session("admin")
    view = core.analysis(session, accepted["investigation_id"], request_id="waiting-denied")
    assert view["start_policy"] == "explicit" and view["execution"] == "not_started"
    assert view["allowed_actions"] == [] and view["error_code"] in {"cluster_not_ready", "scope_changed", "not_found"}
    assert view["latest_submission"] is None and query_count(state) == len(runtime.inputs) == 0


def test_context_corrections_retractions_and_cumulative_limit_before_connector(tmp_path):
    env = handoff_state(tmp_path, answer="withdrawn-chat-material " * 330)
    state, _, core, runtime, _, _, _, _, session, _, _, _ = env
    accepted = transfer(env)
    investigation_id = accepted["investigation_id"]
    events = InvestigationEvents(state.database, clock=lambda: state.now[0])
    assertions = [event for event in events.list(investigation_id)["events"] if event["type"] == "human_input.assertion"]
    corrected = events.submit_human_input(investigation_id, kind="correction", content="修正为网络抖动", actor_id=session.actor.actor_id,
                                         idempotency_key="correct", target_event_id=assertions[1]["id"])
    events.submit_human_input(investigation_id, kind="retraction", content="撤回源问题", actor_id=session.actor.actor_id,
                             idempotency_key="retract", target_event_id=assertions[0]["id"])
    added = []
    for index in range(9):
        added.append(events.submit_human_input(investigation_id, kind="assertion", content="x" * 4000,
                      actor_id=session.actor.actor_id, idempotency_key=f"extra-{index}"))
    before = counts(state)
    with pytest.raises(DshInvestigationError) as error:
        core.submit_input(session, investigation_id, first_query(), request_id="over-budget")
    assert error.value.code == "human_input_context_too_large"
    assert counts(state) == before and query_count(state) == len(runtime.inputs) == 0
    for index, item in enumerate(added):
        events.submit_human_input(investigation_id, kind="retraction", content="撤回额外材料", actor_id=session.actor.actor_id,
                                 idempotency_key=f"withdraw-{index}", target_event_id=item["id"])
    core.submit_input(session, investigation_id, first_query(), request_id="within-budget")
    content = runtime.inputs[0]["content"]
    assert "修正为网络抖动" in content and "withdrawn-chat-material" not in content and "发布后异常" not in content
    assert "x" * 4000 not in content
    with state.database.connect() as conn:
        frozen = json.loads(conn.execute("SELECT input_json FROM dsh_investigation_inputs").fetchone()[0])
    assert [item["event_id"] for item in frozen["human_input"]["items"]] == [corrected["id"]]


def test_queued_alert_automatic_start_ignores_handoff_then_explicit_query_consumes_it(tmp_path, monkeypatch):
    env = handoff_state(tmp_path, answer="人工交接材料必须显式消费")
    state, incidents, core, runtime, _, _, _, _, session, _, _, refs = env
    incident_id, investigation_id = ingest(incidents, monkeypatch)
    transfer(env, target_incident_id=incident_id, refs=refs[1:])
    view = core.analysis(session, investigation_id, request_id="queued")
    assert view["start_policy"] == "automatic_alert"
    assert runtime.inputs == [] and query_count(state) == 0
    core.reconcile_due()
    assert "人工交接材料必须显式消费" not in runtime.inputs[0]["content"]
    assert "purpose" not in runtime.inputs[0]
    complete = core.analysis(session, investigation_id, request_id="first-result")
    core.submit_input(session, investigation_id, {**first_query("explicit"), "expected_cursor": complete["cursor"]}, request_id="explicit")
    assert "人工交接材料必须显式消费" in runtime.inputs[1]["content"]
    assert len(runtime.inputs) == query_count(state) == 2


def test_auto_alert_context_is_not_blocked_by_large_human_input(tmp_path, monkeypatch):
    env = handoff_state(tmp_path)
    state, incidents, core, runtime, _, _, _, _, session, _, _, _ = env
    _, investigation_id = ingest(incidents, monkeypatch)
    with state.database.connect() as conn:
        for index in range(10):
            append_event(conn, investigation_id=investigation_id, event_type="human_input.assertion", actor_id=session.actor.actor_id,
                         idempotency_key=f"large-{index}", payload={"content": "x" * 4000}, created_at=state.now[0])
    assert core.reconcile_due() == 1
    assert len(runtime.inputs) == query_count(state) == 1 and "x" * 4000 not in runtime.inputs[0]["content"]


@pytest.mark.parametrize("pattern", ["safe material ", "\x01"])
def test_full_32k_material_and_maximum_question_reach_native_runtime(tmp_path, pattern):
    from apps.aiops_dsh_runtime.service import RuntimeService
    from test_dsh_runtime_service import Adapter

    env = handoff_state(tmp_path)
    state, _, core, runtime, chat, _, _, native, session, chat_id, _, _ = env
    materials = [(pattern * (size // len(pattern) + 1))[:size] for size in [8000, 8000, 8000, 8000, 768]]
    for index, material in enumerate(materials):
        if index:
            cursor = chat.analysis(session, chat_id, request_id="cursor")["cursor"]
            chat.submit_input(session, chat_id, message(f"material-{index}", cursor=cursor), request_id="material")
        native.events[-1]["display"]["text"] = material
    selected = [event["handoff"] for event in chat.history(session, chat_id, request_id="select")["events"]
                if event["type"] == "answer"]
    accepted = transfer(env, refs=selected)
    question = "查" * 3000
    receipt, created = core.submit_input(session, accepted["investigation_id"],
        {**first_query(), "content": question}, request_id="maximum-context")
    assert created and receipt["admission"] == "submitted" and query_count(state) == len(runtime.inputs) == 1
    outbound = runtime.inputs[0]
    assert question in outbound["content"] and all(material in outbound["content"] for material in materials)
    assert all(material not in json.dumps(outbound["facts"]) for material in materials)
    adapter = Adapter()
    service = RuntimeService(adapter, verify_profile=lambda: runtime.digest)
    try:
        assert service.submit("bounded-native", {**outbound, "runtime_epoch": service.runtime_epoch})[0] == 202
        prompt = json.loads(adapter.dispatched[0][1])
        assert prompt["content"] == outbound["content"] and prompt["facts"] == outbound["facts"]
    finally:
        service.close()


@pytest.mark.parametrize("change,during_read", [
    ("retraction", False), ("correction", False), ("ancestor_retraction", False),
    ("retraction", True), ("correction", True),
])
def test_changed_frozen_human_input_rejects_inflight_result_without_replay(tmp_path, change, during_read):
    env = handoff_state(tmp_path)
    state, incidents, core, runtime, _, _, _, _, session, _, _, _ = env
    accepted = transfer(env)
    investigation_id = accepted["investigation_id"]
    events = InvestigationEvents(state.database, clock=lambda: state.now[0])
    source = next(event for event in events.list(investigation_id)["events"]
                  if event["type"] == "human_input.assertion")
    if change == "ancestor_retraction":
        events.submit_human_input(investigation_id, kind="correction", content="提交前已修正的材料",
            actor_id=session.actor.actor_id, idempotency_key="before-submit", target_event_id=source["id"])
    receipt, _ = core.submit_input(session, investigation_id, first_query(), request_id="freeze")
    with state.database.connect() as conn:
        frozen = dict(conn.execute("SELECT * FROM dsh_investigation_inputs WHERE input_id=?", (receipt["input_id"],)).fetchone())
    native_result = json.dumps(runtime.views, sort_keys=True)

    def change_material():
        runtime.before_view = None
        events.submit_human_input(investigation_id, kind="correction" if change == "correction" else "retraction",
            content="结果发布前纠正或撤回", actor_id=session.actor.actor_id,
            idempotency_key="change-inflight", target_event_id=source["id"])

    if during_read:
        runtime.before_view = change_material
    else:
        change_material()
    view = core.analysis(session, investigation_id, request_id="publish")
    assert view["execution"] == "failed" and view["error_code"] == "human_input_changed"
    assert not view["result_projected"] and view["latest_submission"]["admission"] == "submitted"
    assert view["latest_submission"]["input_id"] == receipt["input_id"]
    assert view["latest_submission"]["error_code"] == "human_input_changed"
    with state.database.connect() as conn:
        retained = dict(conn.execute("SELECT * FROM dsh_investigation_inputs WHERE input_id=?", (receipt["input_id"],)).fetchone())
        for field in ("input_json", "fact_json", "command_ref", "model_revision", "runtime_epoch", "request_hash"):
            assert retained[field] == frozen[field]
        assert conn.execute("SELECT count(*) FROM investigation_judgments WHERE investigation_id=? AND valid=1", (investigation_id,)).fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM recommended_actions WHERE investigation_id=? AND stale=0", (investigation_id,)).fetchone()[0] == 0
    history = events.list(investigation_id)["events"]
    rejected = [event for event in history if event["type"] == "diagnosis.execution"
                and event["payload"].get("error_code") == "human_input_changed"]
    assert len(rejected) == 1 and rejected[0]["payload"]["input_id"] == receipt["input_id"]
    assert all(event["type"] != "diagnosis.output" for event in history)
    snapshot = incidents.workbench(accepted["incident_id"], team_ids=None, actor_capabilities=["view_incident"])
    assert snapshot["judgment"] is None and snapshot["recommended_actions"] == []
    assert snapshot["investigation"]["status"] == "failed"
    before = counts(state)
    for _ in range(2):
        core = DshInvestigations(state.database, state.reads, runtime, lambda: runtime.digest,
            authorization=state.authorization, process_epoch="restart-rejected", model_status=core.model_status, clock=lambda: state.now[0])
        assert core.analysis(session, investigation_id, request_id="refresh")["error_code"] == "human_input_changed"
        assert core.reconcile_due() == 0
    repeated, created = core.submit_input(session, investigation_id, first_query(), request_id="same-input")
    assert not created and repeated == view["latest_submission"]
    assert counts(state) == before and query_count(state) == len(runtime.inputs) == 1
    assert json.dumps(runtime.views, sort_keys=True) == native_result


def test_unconsumed_later_material_does_not_rewrite_or_invalidate_frozen_result(tmp_path):
    env = handoff_state(tmp_path)
    state, _, core, runtime, _, _, _, _, session, _, _, _ = env
    investigation_id = transfer(env)["investigation_id"]
    core.submit_input(session, investigation_id, first_query(), request_id="freeze")
    with state.database.connect() as conn:
        frozen = conn.execute("SELECT input_json FROM dsh_investigation_inputs").fetchone()[0]
    events = InvestigationEvents(state.database, clock=lambda: state.now[0])
    # New assertions exceed the next input's budget; they were not consumed by this result.
    for index in range(9):
        extra = events.submit_human_input(investigation_id, kind="assertion", content="新增材料 " * 800,
            actor_id=session.actor.actor_id, idempotency_key=f"new-{index}")
    events.submit_human_input(investigation_id, kind="correction", content="只纠正未消费的新材料",
        actor_id=session.actor.actor_id, idempotency_key="correct-new", target_event_id=extra["id"])
    view = core.analysis(session, investigation_id, request_id="publish")
    assert view["result_projected"] and view["execution"] == "completed" and view["error_code"] is None
    with state.database.connect() as conn:
        assert conn.execute("SELECT input_json FROM dsh_investigation_inputs").fetchone()[0] == frozen
        assert conn.execute("SELECT valid FROM investigation_judgments WHERE investigation_id=?", (investigation_id,)).fetchone()[0] == 1
        assert [row[0] for row in conn.execute("SELECT stale FROM recommended_actions WHERE investigation_id=?", (investigation_id,))] == [0]
    output = next(event for event in events.list(investigation_id)["events"] if event["type"] == "diagnosis.output")
    assert output["payload"]["diagnosis"]["human_input_event_ids"] == [item["event_id"] for item in json.loads(frozen)["human_input"]["items"]]
    assert core.reconcile_due() == 0 and query_count(state) == len(runtime.inputs) == 1


@pytest.mark.parametrize("kind", ["retraction", "correction"])
def test_published_correction_is_invalidated_when_its_ancestor_changes(tmp_path, kind):
    env = handoff_state(tmp_path)
    state, incidents, core, runtime, _, _, _, _, session, _, _, _ = env
    accepted = transfer(env)
    investigation_id = accepted["investigation_id"]
    events = InvestigationEvents(state.database, clock=lambda: state.now[0])
    source = next(event for event in events.list(investigation_id)["events"]
                  if event["type"] == "human_input.assertion")
    correction = events.submit_human_input(investigation_id, kind="correction", content="修正后的唯一有效材料B",
        actor_id=session.actor.actor_id, idempotency_key="correction-b", target_event_id=source["id"])
    core.submit_input(session, investigation_id, first_query(), request_id="consume-b")
    assert core.analysis(session, investigation_id, request_id="publish-b")["result_projected"]
    before = incidents.workbench(accepted["incident_id"], team_ids=None, actor_capabilities=["view_incident"])
    assert before["judgment"]["valid"] and all(not item["stale"] for item in before["recommended_actions"])
    output = next(event for event in events.list(investigation_id)["events"] if event["type"] == "diagnosis.output")
    dependencies = output["payload"]["diagnosis"]["human_input_event_ids"]
    assert correction["id"] in dependencies and source["id"] not in dependencies
    trigger = events.submit_human_input(investigation_id, kind=kind, content="撤回或再次修正祖先A",
        actor_id=session.actor.actor_id, idempotency_key="change-ancestor-a", target_event_id=source["id"])
    history = events.list(investigation_id)["events"]
    assert [event for event in history if event["type"] == "diagnosis.output"] == [output]
    invalidations = [event for event in history if event["type"] == "judgment.invalidated"]
    assert len(invalidations) == 1 and invalidations[0]["payload"] == {
        "diagnosis_event_id": output["id"], "triggered_by_event_id": trigger["id"]}
    assert {event["payload"]["recommended_action_id"] for event in history if event["type"] == "recommended_action.stale"} == {
        action["id"] for action in before["recommended_actions"]}
    after = incidents.workbench(accepted["incident_id"], team_ids=None, actor_capabilities=["view_incident"])
    assert not after["judgment"]["valid"] and all(item["stale"] for item in after["recommended_actions"])
    assert after["investigation"]["status"] == "completed"
    assert after["evidence_steps"] == before["evidence_steps"]
    persisted = counts(state)
    for _ in range(2):
        assert core.analysis(session, investigation_id, request_id="refresh-invalid")["result_projected"]
        assert core.reconcile_due() == 0
    assert counts(state) == persisted and query_count(state) == len(runtime.inputs) == 1
