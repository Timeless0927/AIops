"""Native Handoff source trust, atomic governance and retained attachment behavior."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import threading

import pytest

from apps.aiops_k8s_gateway.chat_handoffs import ChatHandoffs, ChatHandoffError
from apps.aiops_k8s_gateway.chat_attachments import ChatAttachments, ChatAttachmentError
from apps.aiops_k8s_gateway.dsh_chat import DshChatError
from apps.aiops_k8s_gateway.investigation_events import InvestigationEvents
from dsh_handoff_fixtures import handoff_state, transfer, new_target, counts
from test_gateway_dsh_messages import message, upload


def test_new_handoff_requires_current_scan_but_committed_replay_stays_read_only(tmp_path):
    env = handoff_state(tmp_path)
    state, _, _, _, chat, _, files, native, session, chat_id, _, _ = env
    owner = session.actor.actor_id
    item = upload(files, owner, chat_id)
    cursor = chat.analysis(session, chat_id, request_id="cursor")["cursor"]
    chat.submit_input(session, chat_id, message("file", cursor=cursor, attachments=[item["id"]]), request_id="send")
    refs = [event["handoff"] for event in chat.history(session, chat_id, request_id="preview")["events"][-2:]]
    scans = []
    scanned = ChatAttachments(state.database, scanning_enabled=True, scanner=lambda raw: scans.append(raw) or True, clock=lambda: state.now[0])
    handoffs = ChatHandoffs(state.database, native_chat=chat, attachments=scanned, clock=lambda: state.now[0])
    request = dict(session=session, session_id=chat_id, native_selection=refs, idempotency_key="current-scan", request_id="handoff", **new_target(state))
    before = counts(state)
    with pytest.raises(ChatAttachmentError) as blocked:
        handoffs.execute_native(**request)
    assert blocked.value.code == "attachment_not_ready" and counts(state) == before and scans == []
    scanned.retry(owner, chat_id, item["id"], idempotency_key="scan")
    accepted = handoffs.execute_native(**request)
    assert scans == [b"upstream timed out\n"] and counts(state)["chat_handoff_attachments"] == 1
    native.fail_history = True
    invalid = ChatAttachments(state.database, scanning_enabled=None, clock=lambda: state.now[0])
    replay = ChatHandoffs(state.database, native_chat=chat, attachments=invalid, clock=lambda: state.now[0]).execute_native(**request)
    assert replay == {**accepted, "idempotent": True} and len(scans) == 1


def test_new_and_existing_are_human_input_only_and_replay_without_history(tmp_path):
    env = handoff_state(tmp_path)
    state, incidents, core, runtime, chat, chats, files, native, session, chat_id, handoffs, refs = env
    first = transfer(env)
    assert first["execution_policy"] == "human_input_only" and first["selected_message_ids"] == []
    assert first["selected_native_selection"] == refs
    with state.database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM diagnosis_requests").fetchone()[0] == 0
        link = conn.execute("SELECT * FROM dsh_investigations").fetchone()
        assert link["request_id"] is None and link["start_policy"] == "explicit"
        assert conn.execute("SELECT status FROM investigations").fetchone()[0] == "queued"
    events = InvestigationEvents(state.database).list(first["investigation_id"])["events"]
    assertions = [item for item in events if item["type"] == "human_input.assertion"]
    assert [item["payload"]["content"] for item in assertions] == ["发布后异常", "待核实的回答"]
    assert [item["payload"]["chat_role"] for item in assertions] == ["user", "assistant"]
    assert all(item["payload"]["source"] == "chat_handoff" for item in assertions)
    native.fail_history = True
    before = counts(state)
    assert transfer(env) == {**first, "idempotent": True}
    restarted = ChatHandoffs(state.database, clock=lambda: state.now[0], native_chat=chat)
    assert restarted.execute_native(session=session, session_id=chat_id, native_selection=refs,
        idempotency_key="handoff", request_id="restart", **new_target(state))["id"] == first["id"]
    assert counts(state) == before
    native.fail_history = False
    second = transfer(env, key="existing", target_incident_id=first["incident_id"], refs=refs[1:])
    assert second["investigation_id"] == first["investigation_id"]
    assert counts(state)["incidents"] == 1
    assert core.reconcile_due() == 0 and runtime.inputs == []
    assert counts(state)["dsh_investigation_inputs"] == 0
    with state.database.connect() as conn:
        conn.execute("UPDATE investigations SET status='completed'")
    assert transfer(env)["idempotent"]
    with pytest.raises(ChatHandoffError, match="does not accept"):
        transfer(env, key="terminal", target_incident_id=first["incident_id"])


@pytest.mark.parametrize("change", ["receipt_model", "receipt_epoch", "receipt_image", "admission", "revoke", "expiry", "delete", "binding", "target_terminal", "attachment"])
def test_read_then_state_change_rejects_without_any_handoff_write(tmp_path, change):
    env = handoff_state(tmp_path, source_target=change == "binding")
    state, _, _, _, chat, chats, files, native, session, chat_id, handoffs, refs = env
    target = new_target(state)
    if change == "target_terminal":
        accepted = transfer(env)
        target = {"target_incident_id": accepted["incident_id"]}
    if change == "attachment":
        file = upload(files, session.actor.actor_id, chat_id)
        chat.submit_input(session, chat_id, message("with-file", cursor=chat.analysis(session, chat_id, request_id="cursor")["cursor"],
                          attachments=[file["id"]]), request_id="with-file")
        refs = [item["handoff"] for item in chat.history(session, chat_id, request_id="preview")["events"][-2:]]

    def mutate():
        with state.database.connect() as conn:
            if change.startswith("receipt_"):
                column, value = {"receipt_model": ("model_revision", "changed"), "receipt_epoch": ("runtime_epoch", "changed"),
                                 "receipt_image": ("image_delivery_state", "unknown")}[change]
                conn.execute(f"UPDATE dsh_chat_inputs SET {column}=? WHERE input_id=?", (value, refs[0]["input_id"]))
            elif change == "admission":
                conn.execute("UPDATE dsh_chat_inputs SET admission='uncertain'")
            elif change == "revoke":
                conn.execute("UPDATE role_bindings SET active=0 WHERE id=?", (state.role_id,))
            elif change == "expiry":
                conn.execute("UPDATE chat_sessions SET expires_at=created_at+1")
                state.now[0] += 2
            elif change == "delete":
                conn.execute("DELETE FROM chat_sessions WHERE id=?", (chat_id,))
            elif change == "binding":
                conn.execute("UPDATE resource_bindings SET revision=revision+1")
            elif change == "target_terminal":
                conn.execute("UPDATE investigations SET status='completed'")
            else:
                conn.execute("UPDATE chat_attachments SET status='rejected'")
    native.after_read = mutate
    before = counts(state)
    with pytest.raises((ChatHandoffError, DshChatError, ValueError)):
        transfer(env, key="changed", refs=refs, **target)
    after = counts(state)
    for table in ("chat_handoffs", "chat_handoff_attachments", "incidents", "investigations", "investigation_events", "diagnosis_requests", "dsh_investigation_inputs"):
        assert after[table] == before[table]


@pytest.mark.parametrize("tamper", ["role", "seq", "input", "proof_missing", "model", "cross_user", "duplicate", "extra_text"])
def test_forged_or_unproved_selection_rejected(tmp_path, tamper):
    env = handoff_state(tmp_path)
    state, _, _, _, _, _, _, native, session, chat_id, handoffs, refs = env
    selected = [dict(refs[1])]
    if tamper == "role": selected[0]["role"] = "user"
    elif tamper == "seq": selected[0]["seq"] = 22
    elif tamper == "input": selected[0]["input_id"] = "other-input"
    elif tamper == "proof_missing": native.events[1].pop("handoff_proof")
    elif tamper == "model": native.events[1]["handoff_proof"]["model_revision"] = "other-model"
    elif tamper == "duplicate": selected *= 2
    elif tamper == "extra_text": selected[0]["text"] = "forged"
    else: session = state.session("bob")
    before = counts(state)
    with pytest.raises((ChatHandoffError, DshChatError)):
        handoffs.execute_native(session=session, session_id=chat_id, native_selection=selected,
            idempotency_key="bad", request_id="bad", **new_target(state))
    assert counts(state) == before


@pytest.mark.parametrize("state_value", ["pending", "failed", "unknown"])
def test_both_roles_require_gateway_image_complete(tmp_path, state_value):
    env = handoff_state(tmp_path)
    state, _, _, _, chat, _, _, native, session, chat_id, _, refs = env
    with state.database.connect() as conn:
        conn.execute("UPDATE dsh_chat_inputs SET image_delivery_state=?", (state_value,))
    page = chat.history(session, chat_id, request_id="image-proof")
    assert all("handoff" not in event for event in page["events"])
    with pytest.raises(DshChatError): transfer(env)
    assert counts(state)["chat_handoffs"] == 0


def test_selected_user_input_pins_blob_after_chat_delete_but_answer_only_does_not(tmp_path):
    env = handoff_state(tmp_path)
    state, _, _, _, chat, chats, files, native, session, chat_id, _, refs = env
    ready = upload(files, session.actor.actor_id, chat_id)
    cursor = chat.analysis(session, chat_id, request_id="cursor")["cursor"]
    receipt, _ = chat.submit_input(session, chat_id, message("file-input", cursor=cursor, attachments=[ready["id"]]), request_id="file")
    selected = [event["handoff"] for event in chat.history(session, chat_id, request_id="file-history")["events"][-2:]]
    answer = transfer(env, key="answer", refs=selected[1:])
    assert counts(state)["chat_handoff_attachments"] == 0
    user = transfer(env, key="user", refs=selected, target_incident_id=answer["incident_id"])
    with state.database.connect() as conn:
        row = conn.execute("SELECT * FROM chat_handoff_attachments").fetchone()
        assert row["source_message_id"] is None and row["source_input_id"] == receipt["input_id"]
        assert row["sha256"] == ready["sha256"]
    expected = files.download(session.actor.actor_id, chat_id, ready["id"])[0]
    chats.delete(session.actor.actor_id, chat_id, idempotency_key="delete")
    files.collect_garbage()
    blob = state.database.db_path.parent / "chat-attachments" / "blobs" / ready["sha256"]
    assert blob.read_bytes() == expected
    assert hashlib.sha256(blob.read_bytes()).hexdigest() == ready["sha256"]
    payloads = [event["payload"] for event in InvestigationEvents(state.database).list(user["investigation_id"])["events"]
                if event["type"] == "human_input.assertion"]
    assert any(item["attachments"] and item["attachments"][0]["retained_reference_id"].startswith("handoff:") for item in payloads)


def test_utf8_budget_exact_boundary_and_concurrent_same_key(tmp_path):
    env = handoff_state(tmp_path, answer="界" * 2666)
    state, _, _, _, chat, _, _, native, session, chat_id, handoffs, _ = env
    # 4 completed answer events totaling exactly 32KiB; later addition must fail atomically.
    for index, text in enumerate(["x" * 8000, "x" * 8000, "x" * 8000, "x" * 8000, "x" * 768]):
        if index:
            chat.submit_input(session, chat_id, message(f"turn-{index}", cursor=chat.analysis(session, chat_id, request_id="cursor")["cursor"]), request_id="send")
        native.events[-1]["display"]["text"] = text
    refs = [event["handoff"] for event in chat.history(session, chat_id, request_id="history")["events"] if event["type"] == "answer"]
    barrier = threading.Barrier(2)
    def run():
        barrier.wait(timeout=5)
        return transfer(env, refs=refs)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: run(), range(2)))
    assert results[0]["id"] == results[1]["id"] and sum(not item["idempotent"] for item in results) == 1
    before = counts(state)
    with pytest.raises(ChatHandoffError) as conflict:
        transfer(env, refs=refs[:-1])
    assert conflict.value.code == "idempotency_conflict"
    native.events[-1]["display"]["text"] += "界"
    with pytest.raises(DshChatError) as too_large:
        transfer(env, key="oversize", refs=refs)
    assert too_large.value.code == "handoff_too_large" and counts(state) == before


@pytest.mark.parametrize("entry", ["source", "user_target", "existing_target", "existing_replay"])
def test_non_k8s_handoff_unsupported_before_history_or_business_writes(tmp_path, monkeypatch, entry):
    from dsh_resource_target_fixtures import register_target, business_rows, trace_business_writes
    from test_gateway_dsh_chat import start

    env = list(handoff_state(tmp_path))
    state, _, _, _, chat, chats, _, native, session, _, handoffs, refs = env
    target = register_target(state)
    destination = new_target(state)
    if entry == "source":
        chat_id = chats.create(session.actor.actor_id, engine="dsh", idempotency_key="device")["id"]
        payload = start(target["target_id"])
        payload.pop("query_type")
        chat.submit_input(session, chat_id, payload, request_id="device-start")
        refs = [event["handoff"] for event in chat.history(session, chat_id, request_id="refs")["events"]
                if "handoff" in event][-2:]
        env[9], env[11] = chat_id, refs
    elif entry in {"existing_target", "existing_replay"}:
        accepted = transfer(env)
        with state.database.connect() as conn:
            conn.execute("UPDATE incidents SET deployment_target_id=? WHERE id=?",
                         (target["target_id"], accepted["incident_id"]))
        if entry == "existing_target":
            destination = {"target_incident_id": accepted["incident_id"]}
    else:
        destination["frozen_scope"]["resources"][0]["deployment_target_id"] = target["target_id"]
    native.fail_history = True
    before = business_rows(state)
    writes = trace_business_writes(state, monkeypatch)
    with pytest.raises((ChatHandoffError, DshChatError)) as error:
        transfer(env, key="handoff" if entry == "existing_replay" else "unsupported", refs=refs, **destination)
    assert error.value.code == "resource_type_unsupported"
    assert writes == [] and business_rows(state) == before
