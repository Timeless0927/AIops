"""Explicit native Change Planning through real Gateway authority and validation owners."""

import pytest

from apps.aiops_k8s_gateway.change_center import ChangeCenter
from apps.aiops_k8s_gateway.change_requests import ChangeRequestError
from apps.aiops_k8s_gateway.dsh_change_planning import ChangePlanningDispatchError
from change_planning_fixtures import command_count, draft, setup


def test_question_answer_freezes_history_and_uses_independent_attempts(tmp_path, monkeypatch):
    scene = setup(tmp_path, monkeypatch)
    created, request_id, original = scene.submit()
    assert created
    question = scene.item(request_id)
    assert question["planning"]["allowed_actions"] == ["input"]
    assert question["active_revision"]["question"]
    assert command_count(scene) == 0
    body = {"content": "Use stable revision release-42", "idempotency_key": "answer-1",
            "expected_revision_id": question["active_revision"]["id"]}
    scene.runtime.running = True
    _, _, answer = scene.core.submit(scene.session, "input", body, change_request_id=request_id, request_id="answer")
    assert answer["input_id"] != original["input_id"]
    assert len({native for native, _ in scene.runtime.calls}) == 2
    assert scene.runtime.calls[-1][1]["planning"]["inputs"] == [{"question": question["active_revision"]["question"], "content": body["content"]}]
    assert scene.item(request_id)["planning"]["allowed_actions"] == []
    assert scene.item(request_id)["active_revision"] == question["active_revision"]
    scene.runtime.finish(scene.runtime.calls[-1][0], draft())
    scene.core.reconcile_due()
    item = scene.item(request_id)
    assert item["status"] == "validating" and item["active_revision"]["number"] == 2
    assert item["revisions"][0]["status"] == "superseded"
    assert command_count(scene) == 1
    assert scene.core.submit(scene.session, "input", body, change_request_id=request_id, request_id="replay")[2] == answer
    assert scene.submit()[2] == original
    assert len(scene.runtime.calls) == 2 and command_count(scene) == 1
    with pytest.raises(ChangeRequestError) as conflict:
        scene.core.submit(scene.session, "input", {**body, "expected_revision_id": "different"}, change_request_id=request_id, request_id="replay-changed")
    assert conflict.value.code == "idempotency_conflict"


def test_stale_question_cannot_answer_later_question(tmp_path, monkeypatch):
    scene = setup(tmp_path, monkeypatch)
    _, request_id, _ = scene.submit()
    first = scene.item(request_id)["active_revision"]["id"]
    scene.runtime.result = {"status": "needs_input", "question": "Which target instance should use this revision?"}
    scene.core.submit(scene.session, "input", {"content": "release-42", "idempotency_key": "answer-1", "expected_revision_id": first},
                      change_request_id=request_id, request_id="answer")
    with pytest.raises(ChangeRequestError) as stale:
        scene.core.submit(scene.session, "input", {"content": "late answer", "idempotency_key": "answer-late", "expected_revision_id": first},
                          change_request_id=request_id, request_id="late")
    assert stale.value.code == "planning_conflict" and len(scene.runtime.calls) == 2
    with scene.state.database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM change_request_inputs").fetchone()[0] == 1


def test_busy_is_durable_and_only_explicit_retry_dispatches(tmp_path, monkeypatch):
    scene = setup(tmp_path, monkeypatch)
    scene.runtime.busy = True
    with pytest.raises(ChangePlanningDispatchError) as busy:
        scene.submit()
    assert busy.value.code == "runtime_busy" and busy.value.submission["admission"] == "rejected"
    request_id = busy.value.change_request_id
    assert scene.item(request_id)["planning"]["allowed_actions"] == ["retry"]
    scene.runtime.busy = False
    assert scene.submit()[2] == busy.value.submission
    assert scene.core.reconcile_due() == 0
    assert not scene.runtime.calls
    scene.core.submit(scene.session, "retry", {"idempotency_key": "explicit-retry"}, change_request_id=request_id, request_id="retry")
    assert len(scene.runtime.calls) == 1


def test_read_projections_do_not_publish_or_enqueue_validation(tmp_path, monkeypatch):
    scene = setup(tmp_path, monkeypatch)
    scene.runtime.running = True
    _, request_id, _ = scene.submit()
    scene.runtime.finish(scene.runtime.calls[0][0], draft())
    incidents = scene.incidents.list_incidents(team_ids=None)
    center = ChangeCenter(scene.changes)
    for _ in range(3):
        assert scene.item(request_id)["active_revision"] is None
        assert scene.changes.list_for_incident(scene.incident_id)[0]["status"] == "planning"
        assert center.list_for_actor(incidents, actor_id=scene.session.actor.actor_id, can_manage=True,
                                     phase_access=scene.approvals.access_for_projection)["pending_count"] == 0
    assert command_count(scene) == 0 and len(scene.runtime.calls) == 1
    scene.core.reconcile_due()
    assert command_count(scene) == 1 and scene.item(request_id)["planning"]["result_projected"]


@pytest.mark.parametrize("change", [
    lambda v: v.update(input_digest="b" * 64),
    lambda v: v.update(input_operation_id="another-operation"),
    lambda v: v.update(input_runtime_epoch="another-epoch"),
    lambda v: v.update(model_revision="another-model"),
    lambda v: v.update(input_profile_digest="b" * 64),
    lambda v: v.update(turn_end_seq=-1),
])
def test_unproved_result_stays_unknown_without_retry(tmp_path, monkeypatch, change):
    scene = setup(tmp_path, monkeypatch)
    scene.runtime.running = True
    _, request_id, _ = scene.submit()
    native_id = scene.runtime.calls[0][0]
    scene.runtime.finish(native_id, draft())
    change(scene.runtime.views[native_id])
    scene.core.reconcile_due()
    item = scene.item(request_id)
    assert item["active_revision"] is None and item["planning"]["execution"] == "unknown"
    assert item["planning"]["allowed_actions"] == [] and item["planning"]["poll_after_ms"] is None
    with pytest.raises(ChangeRequestError) as blocked:
        scene.core.submit(scene.session, "retry", {"idempotency_key": "new-key"}, change_request_id=request_id, request_id="retry")
    assert blocked.value.code == "planning_unknown" and command_count(scene) == 0


@pytest.mark.parametrize("output", [
    '{"status":"needs_input","status":"validating","question":"Which revision?"}',
    '{"status":"needs_input","question":NaN}',
    pytest.param('[' * 1200 + '1' + ']' * 1200, id="deep-json"),
    '{"status":"needs_input","question":"Which revision?","approved":true}',
    '{"status":"needs_input","question":"Which revision?"} trailing',
])
def test_invalid_json_settles_and_does_not_block_next_result(tmp_path, monkeypatch, output):
    scene = setup(tmp_path, monkeypatch)
    scene.runtime.result = output
    _, first, _ = scene.submit()
    invalid = scene.item(first)
    assert invalid["planning"]["error_code"] == "invalid_plan" and invalid["planning"]["allowed_actions"] == ["retry"]
    assert not invalid["revisions"]
    scene.runtime.result = draft()
    _, second, _ = scene.submit("create-2")
    assert scene.item(second)["status"] == "validating" and command_count(scene) == 1


def test_tools_and_expanded_targets_never_create_validation(tmp_path, monkeypatch):
    scene = setup(tmp_path, monkeypatch)
    scene.runtime.running = True
    _, request_id, _ = scene.submit()
    native_id = scene.runtime.calls[0][0]
    scene.runtime.finish(native_id, draft())
    scene.runtime.views[native_id]["tool_activity"] = "present"
    scene.core.reconcile_due()
    assert scene.item(request_id)["planning"]["error_code"] == "invalid_plan" and command_count(scene) == 0
    # Real namespace authority below must cover every target, not only the Incident target.
    with scene.state.database.connect() as conn:
        conn.execute("UPDATE kubernetes_change_authorities SET active=0")
    scene.authorities.create(user_id=scene.session.actor.actor_id, environment="prod", scope_type="namespace", scope={"cluster_id":"cluster-test","namespace":"shop"},
                            actor_id="setup", reason="narrow scope", request_id="scope")
    scene.runtime.running = False
    expanded = draft()
    expanded["plan"]["changes"].append(draft(namespace="other")["plan"]["changes"][0])
    scene.runtime.result = expanded
    _, second, _ = scene.submit("expanded")
    assert scene.item(second)["planning"]["error_code"] == "proposal_forbidden" and command_count(scene) == 0


def test_large_exact_plan_and_oversize_terminal_failure(tmp_path, monkeypatch):
    scene = setup(tmp_path, monkeypatch)
    value = "/srv/aiops/native/private/path/" + "aB3+" * 5000
    result = draft(value=value)
    result["plan"]["changes"][0]["payload"][0]["path"] = "/metadata/annotations/example.com~1value"
    scene.runtime.result = result
    _, request_id, _ = scene.submit()
    assert scene.item(request_id)["active_revision"]["plan"]["changes"][0]["payload"][0]["value"] == value
    assert command_count(scene) == 1
    scene.runtime.running = True
    _, failed, _ = scene.submit("oversize")
    native = scene.runtime.calls[-1][0]
    scene.runtime.views[native].update(execution="completed", turn_end_seq=3, error_code="planning_result_too_large")
    scene.core.reconcile_due()
    assert scene.item(failed)["planning"]["error_code"] == "planning_result_too_large"
    assert scene.item(failed)["planning"]["allowed_actions"] == ["retry"]
