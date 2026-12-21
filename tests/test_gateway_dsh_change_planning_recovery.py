"""Crash gaps, current authority, Secure Input, and competing native publication."""
import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from apps.aiops_k8s_gateway.change_requests import ChangeRequestError
from apps.aiops_k8s_gateway.dsh_change_planning import ChangePlanningDispatchError
from change_planning_fixtures import command_count, draft, seed_change, setup


def test_lost_receipt_restart_and_duplicate_keys_never_redispatch(tmp_path, monkeypatch):
    scene = setup(tmp_path, monkeypatch)
    scene.runtime.lose_receipt = True
    scene.runtime.result = draft()
    with pytest.raises(ChangePlanningDispatchError) as lost:
        scene.submit()
    request_id = lost.value.change_request_id
    assert lost.value.code == "dispatch_uncertain" and scene.item(request_id)["planning"]["allowed_actions"] == []
    scene.restart()
    assert scene.submit()[2] == lost.value.submission
    with pytest.raises(ChangeRequestError) as blocked:
        scene.core.submit(scene.session, "retry", {"idempotency_key":"after-restart"}, change_request_id=request_id, request_id="retry")
    assert blocked.value.code == "planning_unknown"
    scene.runtime.epoch = "runtime-after-restart"
    for view in scene.runtime.views.values():
        view["runtime_epoch"] = scene.runtime.epoch
    scene.core.reconcile_due()
    assert scene.item(request_id)["status"] == "validating"
    assert len(scene.runtime.calls) == 1 and command_count(scene) == 1


def test_reservation_crash_has_a_readable_unknown_receipt_and_zero_replay(tmp_path, monkeypatch):
    scene = setup(tmp_path, monkeypatch)
    health = scene.runtime.health
    scene.runtime.health = lambda **_: (_ for _ in ()).throw(SystemExit("controlled crash before model IO"))
    with pytest.raises(SystemExit):
        scene.submit()
    request_id = scene.changes.list_for_incident(scene.incident_id)[0]["id"]
    scene.runtime.health = health
    scene.restart().reconcile_due()
    item = scene.item(request_id)
    assert item["planning"]["execution"] == "unknown" and item["planning"]["allowed_actions"] == []
    assert scene.submit()[2]["admission"] == "uncertain"
    assert not scene.runtime.calls and command_count(scene) == 0


def mutate(scene, kind):
    state = scene.state
    if kind == "session":
        state.sessions.revoke(scene.session.token)
    elif kind in {"user", "membership", "role"}:
        collection, target, payload = {
            "user": ("users",state.users["alice"],{"disabled":True}),
            "membership": ("team-memberships",state.membership_id,{"active":False}),
            "role": ("role-bindings",state.role_id,{"active":False}),
        }[kind]
        state.identities.mutate(collection=collection,target_id=target,payload=payload,actor_id="setup",reason="revoked",action="update",request_id="revoke")
    elif kind == "authority":
        with state.database.connect() as conn:
            authority_id = conn.execute("SELECT id FROM kubernetes_change_authorities").fetchone()[0]
        scene.authorities.update(authority_id,active=False,actor_id="setup",reason="revoked",request_id="revoke")
    elif kind == "binding":
        service = state.catalog.create_service(team_id=state.team_id,name="Replacement service",description="",actor_id="setup",reason="rebind",request_id="rebind")
        state.catalog.correct_binding(binding_id=state.binding_id,service_id=service["id"],actor_id="setup",reason="rebind",request_id="rebind")
    elif kind == "environment":
        state.enrollments.update_cluster("cluster-test",payload={"environment":"test"},actor_id="setup",reason="environment changed",request_id="environment")
    elif kind == "evidence":
        # Synthetic owner state transition unavailable through this test's ingress: bump the evidence version.
        with state.database.connect() as conn:
            conn.execute("UPDATE incidents SET evidence_revision=evidence_revision+1 WHERE id=?",(scene.incident_id,))
    elif kind == "inputs":
        with state.database.connect() as conn:
            conn.execute("INSERT INTO change_request_inputs(id,change_request_id,actor_id,question,content,idempotency_key,created_at) VALUES('unexpected',?,?,'question','late answer','unexpected',?)",
                         (scene.changes.list_for_incident(scene.incident_id)[0]["id"],scene.session.actor.actor_id,state.now[0]))


@pytest.mark.parametrize("kind", ["session","user","membership","role","authority","binding","environment","evidence","inputs"])
def test_publish_rechecks_original_actor_and_current_owner_state(tmp_path, monkeypatch, kind):
    scene = setup(tmp_path, monkeypatch)
    scene.runtime.running = True
    _, request_id, _ = scene.submit()
    scene.runtime.finish(scene.runtime.calls[0][0],draft())
    mutate(scene,kind)
    # A different valid reader cannot lend its authority to a completed attempt.
    scene.state.session("admin")
    assert not scene.changes.get(request_id)["revisions"]
    scene.restart().reconcile_due()
    saved = scene.changes.get(request_id)
    assert not saved["revisions"] and saved["planning"]["error_code"]
    assert command_count(scene) == 0


def test_competing_workers_publish_only_one_revision_and_validation(tmp_path, monkeypatch):
    scene = setup(tmp_path, monkeypatch)
    scene.runtime.running = True
    _, request_id, receipt = scene.submit()
    scene.runtime.finish(scene.runtime.calls[0][0],draft())
    barrier = threading.Barrier(2)
    scene.runtime.before_result = lambda: barrier.wait(timeout=5)
    with ThreadPoolExecutor(max_workers=2) as executor:
        list(executor.map(scene.core.reconcile,[receipt["input_id"]]*2))
    assert len(scene.item(request_id)["revisions"]) == 1 and command_count(scene) == 1


def test_old_result_cannot_publish_after_explicit_new_generation(tmp_path, monkeypatch):
    scene = setup(tmp_path,monkeypatch)
    scene.runtime.result = 'not JSON'
    _,request_id,original = scene.submit()
    scene.runtime.running = True
    _,_,new = scene.core.submit(scene.session,"retry",{"idempotency_key":"retry-1"},change_request_id=request_id,request_id="retry")
    scene.runtime.finish(scene.runtime.calls[0][0],draft())
    scene.core.reconcile(original["input_id"])
    assert not scene.item(request_id)["revisions"]
    scene.runtime.finish(scene.runtime.calls[-1][0],draft())
    scene.core.reconcile(new["input_id"])
    assert len(scene.item(request_id)["revisions"]) == 1 and command_count(scene) == 1


def secure(scene,key):
    return scene.secure.create(actor_id=scene.session.actor.actor_id,key_name="integration.value",value="NEVER-IN-NATIVE-PLAINTEXT",
                              generated_bytes=None,idempotency_key=key,request_id="secure")["placeholder"]


def collaborator(scene):
    state = scene.state
    for collection,payload in [
        ("team-memberships",{"user_id":state.users["bob"],"team_id":state.team_id}),
        ("role-bindings",{"user_id":state.users["bob"],"role":"sre","scope_type":"team","scope_id":state.team_id}),
    ]:
        state.identities.mutate(collection=collection,target_id=None,payload=payload,actor_id="setup",reason="collaborate",action="create",request_id="collaborate")
    scene.authorities.create(user_id=state.users["bob"],environment="prod",scope_type="cluster",scope={"cluster_id":"cluster-test"},actor_id="setup",reason="collaborate",request_id="collaborate")
    return state.session("bob")


def test_entire_snapshot_secure_gate_and_output_subset(tmp_path,monkeypatch):
    scene = setup(tmp_path,monkeypatch)
    token,other = secure(scene,"secure-1"),secure(scene,"secure-2")
    _,request_id,_ = scene.submit(context="Use integration " + token + " after approval")
    question = scene.item(request_id)["active_revision"]
    body = {"content":"release-42","idempotency_key":"answer-1","expected_revision_id":question["id"]}
    bob = collaborator(scene)
    with pytest.raises(ChangeRequestError) as forbidden:
        scene.core.submit(bob,"input",body,change_request_id=request_id,request_id="bob-answer")
    assert forbidden.value.code == "proposal_forbidden" and len(scene.runtime.calls) == 1
    # Even a token owned by Alice is forbidden unless supplied in this exact attempt.
    scene.runtime.result = {"status":"needs_input","question":"Use reference " + other + "?"}
    scene.core.submit(scene.session,"input",body,change_request_id=request_id,request_id="alice-answer")
    assert scene.item(request_id)["planning"]["error_code"] == "invalid_plan"
    native = json.dumps(scene.runtime.calls)
    assert token in native and other not in native and "NEVER-IN-NATIVE-PLAINTEXT" not in native
    assert "ciphertext" not in native and "nonce" not in native


def test_without_secure_input_current_collaborator_can_answer(tmp_path,monkeypatch):
    scene = setup(tmp_path,monkeypatch)
    _,request_id,_ = scene.submit()
    bob = collaborator(scene)
    scene.runtime.result = draft()
    scene.core.submit(bob,"input",{"content":"release-42","idempotency_key":"bob-answer","expected_revision_id":scene.item(request_id)["active_revision"]["id"]},
                      change_request_id=request_id,request_id="bob")
    assert scene.item(request_id)["status"] == "validating" and command_count(scene) == 1


def test_secure_input_expiry_at_publish_rolls_back_plan_and_validation(tmp_path,monkeypatch):
    scene = setup(tmp_path,monkeypatch)
    token = secure(scene,"secure-1")
    scene.runtime.running = True
    _,request_id,_ = scene.submit(context="Use " + token)
    scene.runtime.finish(scene.runtime.calls[0][0],draft())
    scene.secure.cleanup_expired(now=scene.state.now[0] + 24*3600*31)
    scene.core.reconcile_due()
    assert not scene.changes.get(request_id)["revisions"] and command_count(scene) == 0
    assert scene.item(request_id)["planning"]["error_code"] == "secure_input_unavailable"


def test_legacy_old_keys_are_read_only_and_keep_null_submission(tmp_path,monkeypatch):
    scene = setup(tmp_path,monkeypatch)
    _,item = seed_change(scene.changes,scene.state.database,incident_id=scene.incident_id,actor_id=scene.session.actor.actor_id,
        desired_outcome="Restore checkout availability",context="",idempotency_key="legacy-create",
        result={"status":"needs_input","question":"Which revision?"})
    with scene.state.database.connect() as conn:
        conn.execute("INSERT INTO change_request_inputs(id,change_request_id,actor_id,question,content,idempotency_key,created_at) VALUES('legacy-answer',?,?,'Which revision?','release-42','legacy-input',1)",
                     (item["id"],scene.session.actor.actor_id))
    assert scene.submit("legacy-create")[2] is None
    assert scene.core.submit(scene.session,"input",{"content":"release-42","idempotency_key":"legacy-input"},change_request_id=item["id"],request_id="replay")[2] is None
    for action,body in [("input",{"content":"new answer","idempotency_key":"new"}),("retry",{"idempotency_key":"new"})]:
        with pytest.raises(ChangeRequestError) as readonly:
            scene.core.submit(scene.session,action,body,change_request_id=item["id"],request_id="legacy-new")
        assert readonly.value.code == "legacy_planning_read_only"
    assert scene.item(item["id"])["planning"]["engine"] == "diagnosis" and not scene.runtime.calls


def test_unknown_batch_is_fair_and_never_resubmits(tmp_path,monkeypatch):
    scene = setup(tmp_path,monkeypatch)
    scene.runtime.running = True
    for index in range(23):
        scene.submit(f"create-{index}")
    for view in scene.runtime.views.values():
        view["execution"] = "unknown"
    last_native,payload = scene.runtime.calls[-1]
    request_id = payload["planning"]["change_request_id"]
    scene.runtime.finish(last_native,draft())
    scene.core.reconcile_due(limit=20)
    scene.core.reconcile_due(limit=20)
    assert scene.item(request_id)["status"] == "validating"
    assert len(scene.runtime.calls) == 23 and command_count(scene) == 1


def test_oversized_snapshot_keeps_answer_and_receipt_without_futile_retry(tmp_path,monkeypatch):
    scene=setup(tmp_path,monkeypatch)
    scene.runtime.result={"status":"needs_input","question":"Which stable revision?"+"q"*1970}
    _,request_id,_=scene.submit()
    for index in range(40):
        question=scene.item(request_id)["active_revision"]
        body={"content":"r"*4000,"expected_revision_id":question["id"],"idempotency_key":f"answer-{index}"}
        try:
            scene.core.submit(scene.session,"input",body,change_request_id=request_id,request_id="answer")
        except ChangePlanningDispatchError as rejected:
            assert rejected.code=="planning_input_too_large"
            receipt=rejected.submission
            break
    else:
        pytest.fail("snapshot budget must reject a complete oversized history")
    item=scene.item(request_id)
    assert item["planning"]["allowed_actions"]==[] and item["planning"]["latest_submission"]==receipt
    assert scene.core.submit(scene.session,"input",body,change_request_id=request_id,request_id="replay")[2]==receipt
    with scene.state.database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM change_request_inputs WHERE change_request_id=?",(request_id,)).fetchone()[0]==index+1
    assert len(scene.runtime.calls)==index+1 and command_count(scene)==0
    scene.core.reconcile_due()
    assert len(scene.runtime.calls)==index+1


def test_publication_failure_rolls_back_revision_supersede_and_validation(tmp_path,monkeypatch):
    scene=setup(tmp_path,monkeypatch)
    _,request_id,_=scene.submit()
    before=scene.item(request_id)["active_revision"]
    validation=scene.validation
    begin=validation.begin_in
    def fail_after_enqueue(*args,**kwargs):
        begin(*args,**kwargs)
        raise RuntimeError("controlled transaction failure")
    monkeypatch.setattr(validation,"begin_in",fail_after_enqueue)
    scene.runtime.result=draft()
    scene.core.submit(scene.session,"input",{"content":"release-42","expected_revision_id":before["id"],"idempotency_key":"answer"},
                      change_request_id=request_id,request_id="answer")
    item=scene.item(request_id)
    assert item["active_revision"]==before and len(item["revisions"])==1
    assert item["planning"]["error_code"]=="invalid_plan" and command_count(scene)==0


def test_secure_key_loss_is_rejected_by_metadata_without_ciphertext_materialization(tmp_path,monkeypatch):
    scene=setup(tmp_path,monkeypatch)
    token=secure(scene,"before-key-loss")
    (tmp_path/"secure.key").unlink()
    from apps.aiops_k8s_gateway.secure_inputs import SecureInputError
    with pytest.raises(SecureInputError) as lost:
        scene.submit(context="Use " + token)
    assert lost.value.code=="secure_input_unavailable"
    assert not scene.runtime.calls and not scene.changes.list_for_incident(scene.incident_id)


def test_mismatched_runtime_receipt_is_503_uncertain_and_never_a_settled_plan_error(tmp_path,monkeypatch):
    scene=setup(tmp_path,monkeypatch)
    send=scene.runtime.submit
    def mismatched(native,payload):
        return {**send(native,payload),"operation_id":"wrong-operation"}
    monkeypatch.setattr(scene.runtime,"submit",mismatched)
    with pytest.raises(ChangePlanningDispatchError) as uncertain:
        scene.submit()
    assert uncertain.value.code=="dispatch_uncertain" and uncertain.value.submission["admission"]=="uncertain"
    assert scene.item(uncertain.value.change_request_id)["planning"]["allowed_actions"]==[]
    scene.core.reconcile_due()
    assert scene.item(uncertain.value.change_request_id)["status"]=="needs_input" and len(scene.runtime.calls)==1


def test_repeated_unknown_and_read_failures_do_not_grow_history_then_terminal_publishes(tmp_path,monkeypatch):
    scene=setup(tmp_path,monkeypatch)
    scene.runtime.running=True
    _,request_id,receipt=scene.submit()
    native_id=scene.runtime.calls[0][0]
    scene.runtime.views[native_id]["execution"]="unknown"
    scene.core.reconcile(receipt["input_id"])
    first=scene.changes.get(request_id)
    failed=[event for event in first["events"] if event["type"]=="change_request.planning_failed"]
    assert len(failed)==1 and first["planning"]["execution"]=="unknown"
    for _ in range(4):
        scene.core.reconcile_due()
        assert scene.changes.get(request_id)["events"]==first["events"]
    read=scene.runtime.change_plan_result
    from apps.aiops_k8s_gateway.dsh_runtime_client import DshRuntimeError
    def unavailable(*args,**kwargs):
        raise DshRuntimeError("history_unavailable","controlled transient read failure")
    monkeypatch.setattr(scene.runtime,"change_plan_result",unavailable)
    for _ in range(4):
        scene.core.reconcile_due()
        saved=scene.changes.get(request_id)
        assert saved["events"]==first["events"] and saved["updated_at"]==first["updated_at"]
    monkeypatch.setattr(scene.runtime,"change_plan_result",read)
    scene.runtime.finish(native_id,draft())
    scene.core.reconcile_due()
    complete=scene.item(request_id)
    assert complete["planning"]["result_projected"] and complete["status"]=="validating"
    assert len([event for event in complete["events"] if event["type"]=="change_request.planning_failed"])==1
    assert len(scene.runtime.calls)==1 and command_count(scene)==1
