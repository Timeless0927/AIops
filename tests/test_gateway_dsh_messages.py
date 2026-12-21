"""Native Chat public behavior with real identity, SQLite and private attachment files."""

import copy
import hashlib

import pytest

from aiops.contracts.dsh import encode_cursor, validate
from apps.aiops_k8s_gateway.chat_attachments import ChatAttachmentError, ChatAttachments
from apps.aiops_k8s_gateway.chat_sessions import ChatSessions
from apps.aiops_k8s_gateway.dsh_chat import DshChat, DshChatError
from apps.aiops_k8s_gateway.dsh_runtime_client import DshRuntimeError
from dsh_gateway_fixtures import gateway_state
from test_gateway_dsh_chat import query_count, start


class NativeTransport:
    """Controlled external transport; ownership and persistence stay real."""

    digest, epoch, revision = "a" * 64, "native-epoch", "model-revision"

    def __init__(self):
        self.inputs, self.states = [], {}
        self.ambiguous = False

    def health(self, *, require_ready=True):
        return {"tool_proxy": "disabled", "ready": True, "runtime_epoch": self.epoch, "profile_digest": self.digest}

    def submit(self, native_id, payload):
        validate("DshRuntimeInput", payload)
        self.inputs.append((native_id, copy.deepcopy(payload)))
        if self.ambiguous:
            raise DshRuntimeError("dispatch_uncertain", "Lost native acknowledgement", uncertain=True)
        seq = self.states.get(native_id, {}).get("turn_end_seq", -1) + 1
        self.states[native_id] = {
            "input_operation_id": payload["operation_id"], "input_seq": seq,
            "capacity_class": payload["capacity_class"], "input_runtime_epoch": payload["runtime_epoch"],
            "input_profile_digest": payload["profile_digest"],
            "turn_start_seq": seq + 1, "turn_end_seq": seq + 2, "execution": "completed",
            "result": {"text": "Advice from supplied context", "fact_refs": []},
        }
        return {"native_id": native_id, "runtime_epoch": self.epoch, "accepted": True, "capacity_class": payload["capacity_class"],
                "operation_id": payload["operation_id"], "model_revision": self.revision}

    def view(self, native_id, *, runtime_epoch):
        state = copy.deepcopy(self.states.get(native_id, {"execution": "not_started", "turn_end_seq": -1}))
        return {"native_id": native_id, "runtime_epoch": self.epoch, "profile_digest": self.digest,
                "stop_reason": state.get("stop_reason"), "model_revision": self.revision, "cursor": encode_cursor(native_id, self.epoch, state["turn_end_seq"]), **state}

    def history(self, native_id, **_kwargs):
        events = []
        for index, (identifier, value) in enumerate(self.inputs):
            if identifier == native_id:
                events.append({"seq": index, "type": "input", "time": "2026-10-27T00:00:00Z",
                               "display": {"summary": "User message", "text": value["content"], "input_id": value["operation_id"]}})
        return {"events": events, "next_cursor": None, "has_more": False}

    def trace(self, native_id, **_kwargs):
        return {"nodes": [], "has_more": False}


def core(state, runtime=None, *, epoch="gateway-one", scanning_enabled=False, scanner=None):
    runtime = runtime or NativeTransport()
    chats = ChatSessions(state.database, clock=lambda: state.now[0])
    attachments = ChatAttachments(state.database, clock=lambda: state.now[0],
                                  scanning_enabled=scanning_enabled, scanner=scanner or (lambda _raw: True))
    service = DshChat(state.database, chats, state.reads, runtime, lambda: runtime.digest,
                      authorization=state.authorization, attachments=attachments, process_epoch=epoch, clock=lambda: state.now[0],
                      model_status=lambda _id: {"readiness": "ready", "context_window_tokens": 65536, "configuration_revision": runtime.revision,
                          "runtime": {"state": "ready", "active_model_revision": runtime.revision, "runtime_epoch": runtime.epoch}})
    return service, chats, attachments, runtime


def message(key="first", *, cursor=None, attachments=None, content="解释所附的错误日志"):
    return {"action": "message", "content": content, "idempotency_key": key,
            "expected_cursor": cursor, "attachment_ids": attachments or []}


def upload(store, owner, chat_id, text=b"upstream timed out\n", *, key="log"):
    item = store.reserve(owner, chat_id, filename="request.log", content_type="text/plain",
                         declared_size=len(text), idempotency_key=key)
    ready = store.upload(owner, chat_id, item["id"], text, idempotency_key=key + "-upload")
    assert ready["status"] == "ready"
    return ready


def test_enabling_checks_retained_native_context_without_rewriting_receipts(tmp_path):
    state = gateway_state(tmp_path)
    off, chats, files, runtime = core(state)
    session = state.session("bob")
    owner = session.actor.actor_id
    chat_id = chats.create(owner, idempotency_key="chat")["id"]
    item = upload(files, owner, chat_id)
    value = message(attachments=[item["id"]])
    receipt, _ = off.submit_input(session, chat_id, value, request_id="off-send")
    scans = []
    on, _, scanned, _ = core(state, runtime, scanning_enabled=True, scanner=lambda raw: scans.append(raw) or True)
    assert on.submit_input(session, chat_id, value, request_id="on-replay") == (receipt, False)
    on.history(session, chat_id, request_id="on-read")
    cursor = on.analysis(session, chat_id, request_id="current")["cursor"]
    with pytest.raises(ChatAttachmentError) as blocked:
        on.submit_input(session, chat_id, message("empty-ids", cursor=cursor), request_id="continue")
    assert blocked.value.code == "attachment_not_ready" and scans == [] and len(runtime.inputs) == 1
    missing_owner = DshChat(state.database, chats, state.reads, runtime, lambda: runtime.digest,
                            authorization=state.authorization, process_epoch="missing-attachment-owner", clock=lambda: state.now[0])
    with pytest.raises(ChatAttachmentError) as unavailable:
        missing_owner.submit_input(session, chat_id, message("no-owner", cursor=cursor), request_id="no-owner")
    assert unavailable.value.code == "attachment_unavailable" and len(runtime.inputs) == 1
    before = scanned.get(owner, chat_id, item["id"])
    assert before["status"] == "failed" and before["model_use_status"] == "included"
    retried = scanned.retry(owner, chat_id, item["id"], idempotency_key="scan-retained")
    assert retried["status"] == "ready" and retried["input_id"] == receipt["input_id"]
    assert retried["model_use_status"] == "included" and retried["message_id"] is None
    assert scans == [b"upstream timed out\n"] and len(runtime.inputs) == 1
    with pytest.raises(ChatAttachmentError) as bound:
        on.submit_input(session, chat_id, message("rebind", cursor=cursor, attachments=[item["id"]]), request_id="rebind")
    assert bound.value.code == "attachment_bound"
    accepted, _ = on.submit_input(session, chat_id, message("continue-clean", cursor=cursor), request_id="continue-clean")
    assert accepted["admission"] == "submitted" and len(runtime.inputs) == 2
    assert on.submit_input(session, chat_id, value, request_id="original") == (receipt, False)
    assert len(scans) == 1


def test_bound_retry_rejects_corrupted_blob_before_scanner_or_rebinding(tmp_path):
    state = gateway_state(tmp_path)
    off, chats, files, runtime = core(state)
    session = state.session("bob")
    owner = session.actor.actor_id
    chat_id = chats.create(owner, idempotency_key="chat")["id"]
    item = upload(files, owner, chat_id)
    receipt, _ = off.submit_input(session, chat_id, message(attachments=[item["id"]]), request_id="send")
    scanned = ChatAttachments(state.database, scanning_enabled=True, scanner=lambda _: pytest.fail("corrupt bytes must not scan"), clock=lambda: state.now[0])
    blob = state.database.db_path.parent / "chat-attachments" / "blobs" / item["sha256"]
    blob.write_bytes(b"different bytes")
    with pytest.raises(ChatAttachmentError) as blocked:
        scanned.retry(owner, chat_id, item["id"], idempotency_key="scan")
    assert blocked.value.code == "attachment_unavailable"
    current = scanned.get(owner, chat_id, item["id"])
    assert current["input_id"] == receipt["input_id"] and current["model_use_status"] == "included"
    assert len(runtime.inputs) == 1


def test_unscoped_user_sends_attachment_once_and_reads_same_native_after_restart(tmp_path):
    state = gateway_state(tmp_path)
    service, chats, files, runtime = core(state)
    bob = state.session("bob")  # No Team membership or SRE role.
    owner = bob.actor.actor_id
    chat_id = chats.create(owner, engine="dsh", idempotency_key="chat")["id"]
    file = upload(files, owner, chat_id)
    assert file["input_id"] is None and runtime.inputs == []
    value = message(attachments=[file["id"]])
    receipt, created = service.submit_input(bob, chat_id, value, request_id="send")
    assert created and receipt["action"] == "message" and receipt["admission"] == "submitted"
    assert service.submit_input(bob, chat_id, value, request_id="duplicate") == (receipt, False)
    bound = files.list(owner, chat_id)[0]
    assert bound["input_id"] == receipt["input_id"] and bound["message_id"] is None
    assert bound["model_use_status"] == "included"
    native_id, wire = runtime.inputs[0]
    assert wire["purpose"] == "chat" and wire["facts"] == []
    assert wire["attachments"] == [{"kind": "text", "attachment_id": file["id"], "filename": "request.log",
        "content_type": "text/plain", "sha256": hashlib.sha256(b"upstream timed out\n").hexdigest(),
        "text": "upstream timed out\n"}]
    restarted, _, _, _ = core(state, runtime, epoch="gateway-two")
    view = restarted.analysis(bob, chat_id, request_id="refresh")
    assert "target" not in view
    assert view["resource_target"] is None and view["execution"] == "completed"
    assert restarted.history(bob, chat_id, request_id="history")["events"][0]["display"]["input_id"] == receipt["input_id"]
    assert restarted.trace(bob, chat_id, request_id="trace")["nodes"] == []
    assert len(runtime.inputs) == 1 and query_count(state) == 0
    restarted.submit_input(bob, chat_id, message("next", cursor=view["cursor"]), request_id="explicit")
    assert len(runtime.inputs) == 2 and runtime.inputs[-1][0] == native_id and query_count(state) == 0
    assert not {"messages", "current_branch_head_id", "event_cursor"} & chats.get(owner, chat_id).keys()  # Native history owns messages.
    with pytest.raises(ChatAttachmentError, match="已发送"):
        files.delete(owner, chat_id, file["id"], idempotency_key="delete-bound")
    with pytest.raises(ChatAttachmentError) as reused:
        restarted.submit_input(bob, chat_id, message("reuse", cursor=restarted.analysis(bob, chat_id, request_id="cursor")["cursor"],
                                                   attachments=[file["id"]]), request_id="reuse")
    assert reused.value.code == "attachment_bound" and len(runtime.inputs) == 2


def test_cross_user_cross_chat_expired_and_revoked_cannot_deliver_files(tmp_path):
    state = gateway_state(tmp_path)
    service, chats, files, runtime = core(state)
    alice, bob = state.session(), state.session("bob")
    owner = alice.actor.actor_id
    chat_id = chats.create(owner, engine="dsh", idempotency_key="alice")["id"]
    file = upload(files, owner, chat_id)
    bob_chat = chats.create(bob.actor.actor_id, engine="dsh", idempotency_key="bob")["id"]
    with pytest.raises(DshChatError) as foreign:
        service.submit_input(bob, chat_id, message(attachments=[file["id"]]), request_id="foreign")
    assert foreign.value.code == "not_found"
    with pytest.raises(ChatAttachmentError) as foreign_file:
        service.submit_input(bob, bob_chat, message(attachments=[file["id"]]), request_id="foreign-file")
    assert foreign_file.value.code == "attachment_not_found"
    with state.database.connect() as conn:
        conn.execute("UPDATE chat_sessions SET expires_at=created_at+1 WHERE id=?", (chat_id,))
    state.now[0] += 2
    with pytest.raises(ChatAttachmentError):
        files.download(owner, chat_id, file["id"])
    with pytest.raises(DshChatError):
        service.submit_input(alice, chat_id, message(attachments=[file["id"]]), request_id="expired")
    with state.database.connect() as conn:
        conn.execute("UPDATE users SET disabled=1 WHERE id=?", (bob.actor.actor_id,))
    with pytest.raises(DshChatError) as revoked:
        service.submit_input(bob, bob_chat, message(), request_id="revoked")
    assert revoked.value.code == "unauthorized" and runtime.inputs == [] and query_count(state) == 0


def test_unknown_delivery_cannot_reuse_old_terminal_or_replay_after_restart(tmp_path):
    state = gateway_state(tmp_path)
    service, chats, files, runtime = core(state)
    session = state.session("bob")
    chat_id = chats.create(session.actor.actor_id, engine="dsh", idempotency_key="chat")["id"]
    service.submit_input(session, chat_id, message(), request_id="first")
    cursor = service.analysis(session, chat_id, request_id="cursor")["cursor"]
    file = upload(files, session.actor.actor_id, chat_id)
    uncertain = message("uncertain", cursor=cursor, attachments=[file["id"]])
    runtime.ambiguous = True
    with pytest.raises(DshChatError) as error:
        service.submit_input(session, chat_id, uncertain, request_id="uncertain")
    assert error.value.code == "dispatch_uncertain"
    restarted, _, _, _ = core(state, runtime, epoch="gateway-two")
    assert restarted.submit_input(session, chat_id, uncertain, request_id="same-key")[1] is False
    view = restarted.analysis(session, chat_id, request_id="get")
    assert view["execution"] == "unknown" and "result" not in view
    with pytest.raises(DshChatError) as blocked:
        restarted.submit_input(session, chat_id, message("new-key", cursor=view["cursor"]), request_id="bypass")
    assert blocked.value.code == "input_in_progress" and len(runtime.inputs) == 2
    assert files.list(session.actor.actor_id, chat_id)[0]["input_id"] == error.value.submission["input_id"]
    assert query_count(state) == 0


def test_encoded_body_limit_rolls_back_receipt_and_all_attachment_bindings(tmp_path, monkeypatch):
    state = gateway_state(tmp_path)
    service, chats, files, runtime = core(state)
    session = state.session("bob")
    owner = session.actor.actor_id
    chat_id = chats.create(owner, engine="dsh", idempotency_key="chat")["id"]
    first = upload(files, owner, chat_id, b"first file", key="first")
    second = upload(files, owner, chat_id, b"second file", key="second")
    monkeypatch.setattr("apps.aiops_k8s_gateway.dsh_chat.MAX_MESSAGE_INPUT_BYTES", 100)
    with pytest.raises(DshChatError) as rejected:
        service.submit_input(session, chat_id, message(attachments=[first["id"], second["id"]]), request_id="too-large")
    assert rejected.value.code == "native_input_too_large"
    assert all(item["input_id"] is None for item in files.list(owner, chat_id))
    assert service.analysis(session, chat_id, request_id="empty")["execution"] == "not_started"
    assert runtime.inputs == []


def test_ready_integrity_and_resource_scope_are_rechecked_without_implicit_query(tmp_path):
    state = gateway_state(tmp_path)
    service, chats, files, runtime = core(state)
    alice = state.session()
    owner = alice.actor.actor_id
    chat_id = chats.create(owner, engine="dsh", idempotency_key="chat")["id"]
    pending = files.reserve(owner, chat_id, filename="pending.txt", content_type="text/plain", declared_size=1, idempotency_key="pending")
    with pytest.raises(ChatAttachmentError) as not_ready:
        service.submit_input(alice, chat_id, message(attachments=[pending["id"]]), request_id="pending")
    assert not_ready.value.code == "attachment_not_ready"
    ready = upload(files, owner, chat_id)
    (tmp_path / "chat-attachments" / "blobs" / ready["sha256"]).write_bytes(b"tampered")
    with pytest.raises(ChatAttachmentError) as corrupt:
        service.submit_input(alice, chat_id, message(attachments=[ready["id"]]), request_id="corrupt")
    assert corrupt.value.code == "attachment_unavailable" and runtime.inputs == []
    service.submit_input(alice, chat_id, message(), request_id="general")
    with pytest.raises(DshChatError) as conversion:
        service.submit_input(alice, chat_id, start(state.target_id), request_id="cannot-convert")
    assert conversion.value.code == "scope_changed" and query_count(state) == 0


def test_text_only_model_explicitly_rejects_image_without_dispatch(tmp_path):
    from image_input_fixtures import PNG
    state = gateway_state(tmp_path)
    service, chats, files, runtime = core(state)
    session = state.session("bob")
    owner = session.actor.actor_id
    chat_id = chats.create(owner, engine="dsh", idempotency_key="chat")["id"]
    image = files.reserve(owner, chat_id, filename="screen.png", content_type="image/png",
                          declared_size=len(PNG), idempotency_key="image")
    files.upload(owner, chat_id, image["id"], PNG, idempotency_key="image-upload")
    with pytest.raises(DshChatError) as unsupported:
        service.submit_input(session, chat_id, message(attachments=[image["id"]]), request_id="image")
    assert unsupported.value.code == "image_input_unsupported" and runtime.inputs == []
    assert files.list(owner, chat_id)[0]["input_id"] is None and query_count(state) == 0
