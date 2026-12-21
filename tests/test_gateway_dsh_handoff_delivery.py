"""Native Handoff 注释链保留为材料，不改变历史请求或启动运行。"""


import pytest

from chat_history_fixtures import seed_legacy_branch_history, seed_legacy_session, seed_committed_handoff
from apps.aiops_k8s_gateway.incident import AlertSignal
from apps.aiops_k8s_gateway.investigation_events import InvestigationEvents
from dsh_handoff_fixtures import handoff_state, transfer
from dsh_investigation_fixtures import query_count


@pytest.mark.parametrize("attempted", [False, True])
def test_native_handoff_revision_chain_never_changes_historical_request_or_starts_runtime(tmp_path, attempted):
    env = handoff_state(tmp_path, answer="NATIVE_EXPLICIT_ONLY_MATERIAL")
    state, _, dsh, runtime, _, chats, _, _, session, _, _, refs = env
    from legacy_investigation_fixtures import load_legacy_investigation

    saved = load_legacy_investigation(
        state.database, signal=AlertSignal(
            fingerprint="legacy-queued", alertname="DeploymentUnavailable", status="firing", severity="high",
            cluster_id="cluster-test", namespace="shop", workload_kind="Deployment", workload_name="checkout",
        ), target_id=state.target_id, attempted=attempted,
    )
    incident, investigation_id = saved.incident, saved.investigation["id"]
    events = InvestigationEvents(state.database, clock=lambda: state.now[0])
    ordinary = events.submit_human_input(investigation_id, kind="assertion", content="普通人工材料仍沿原自动任务",
        actor_id=session.actor.actor_id, idempotency_key="ordinary")
    old_chat_id = seed_legacy_session(state.database, chats=chats, owner_id=session.actor.actor_id, idempotency_key="legacy-chat")["id"]
    old_chat = seed_legacy_branch_history(state.database, chats=chats, owner_id=session.actor.actor_id, session_id=old_chat_id, case="original", key='legacy-message', contents={"u0": '旧消息交接仍按原合同', "a0": '旧回答'}).current
    old_handoff = seed_committed_handoff(state.database,
        actor_id=session.actor.actor_id, session_id=old_chat_id, message_ids=[old_chat["messages"][0]["id"]],
        idempotency_key="legacy-handoff", team_ids=None, target_incident_id=incident["id"])
    old_material = next(event for event in events.list(investigation_id)["events"]
        if event["type"] == "human_input.assertion" and event["payload"].get("handoff_id") == old_handoff["id"])
    ordinary_correction = events.submit_human_input(investigation_id, kind="correction", content="普通材料纠正仍可派发",
        actor_id=session.actor.actor_id, idempotency_key="ordinary-correction", target_event_id=ordinary["id"])
    ordinary_retraction = events.submit_human_input(investigation_id, kind="retraction", content="普通材料撤回仍可派发",
        actor_id=session.actor.actor_id, idempotency_key="ordinary-retraction", target_event_id=ordinary_correction["id"])
    eligible = [ordinary["id"], old_material["id"], ordinary_correction["id"], ordinary_retraction["id"]]
    with state.database.connect() as conn:
        original_request = dict(conn.execute("SELECT * FROM diagnosis_requests").fetchone())
    accepted = transfer(env, refs=refs, target_incident_id=incident["id"])
    assert accepted["investigation_id"] == investigation_id
    native_roots = [event for event in events.list(investigation_id)["events"]
        if event["type"] == "human_input.assertion" and event["payload"].get("handoff_id") == accepted["id"]]
    assert len(native_roots) == 2
    correction = events.submit_human_input(investigation_id, kind="correction", content="NATIVE_CORRECTION_MUST_NOT_LEAK",
        actor_id=session.actor.actor_id, idempotency_key="native-correction", target_event_id=native_roots[0]["id"])
    retraction = events.submit_human_input(investigation_id, kind="retraction", content="NATIVE_RETRACTION_MUST_NOT_LEAK",
        actor_id=session.actor.actor_id, idempotency_key="native-retraction", target_event_id=correction["id"])
    events.submit_human_input(investigation_id, kind="correction", content="NATIVE_DESCENDANT_MUST_NOT_LEAK",
        actor_id=session.actor.actor_id, idempotency_key="native-descendant", target_event_id=retraction["id"])
    events.submit_human_input(investigation_id, kind="correction", content="NATIVE_BRANCH_MUST_NOT_LEAK",
        actor_id=session.actor.actor_id, idempotency_key="native-branch", target_event_id=native_roots[0]["id"])
    with state.database.connect() as conn:
        assert dict(conn.execute("SELECT * FROM diagnosis_requests").fetchone()) == original_request
        assert conn.execute("SELECT status FROM investigations WHERE id=?", (investigation_id,)).fetchone()[0] == "queued"
        assert conn.execute("SELECT count(*) FROM investigations WHERE incident_id=?", (incident["id"],)).fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM dsh_investigations WHERE investigation_id=?", (investigation_id,)).fetchone()[0] == 0
        assert conn.execute("SELECT native_selection_json FROM chat_handoffs WHERE id=?", (accepted["id"],)).fetchone()[0] is not None
    assert dsh.reconcile_due() == 0
    assert runtime.inputs == [] and query_count(state) == 0
    persisted = events.list(investigation_id)["events"]
    assert all(any(event["id"] == event_id for event in persisted) for event_id in eligible)
