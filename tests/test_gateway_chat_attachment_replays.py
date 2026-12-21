"""Public attachment replays keep current privacy and native binding boundaries."""

from types import SimpleNamespace

import pytest

from apps.aiops_k8s_gateway.chat_attachments import ChatAttachmentError, ChatAttachments
from apps.aiops_k8s_gateway.chat_http import ChatHTTPAdapter
from dsh_gateway_fixtures import gateway_state
from test_gateway_dsh_messages import core, message


def prepared(state, *, retry=False):
    service, chats, _files, runtime = core(state)
    actor = state.session("bob")
    owner = actor.actor.actor_id
    chat = chats.create(owner, engine="dsh", idempotency_key="chat")["id"]
    scans = []

    def scan(raw):
        scans.append(raw)
        if retry and len(scans) == 1:
            raise TimeoutError()
        return True

    files = ChatAttachments(state.database, scanner=scan, scanning_enabled=True, clock=lambda: state.now[0])
    raw = b"request timed out\n"
    item = files.reserve(owner, chat, filename="request.log", content_type="text/plain",
                         declared_size=len(raw), idempotency_key="reserve")
    uploaded = files.upload(owner, chat, item["id"], raw, idempotency_key="upload")
    if retry:
        assert uploaded["status"] == "failed"
        uploaded = files.retry(owner, chat, item["id"], idempotency_key="retry")
    assert uploaded["status"] == "ready"
    return service, chats, files, runtime, actor, chat, item["id"], raw, scans


@pytest.mark.parametrize("operation", ["upload", "retry"])
def test_replay_after_native_binding_returns_current_view_without_work(tmp_path, operation):
    state = gateway_state(tmp_path)
    service, _chats, files, runtime, actor, chat, attachment, raw, scans = prepared(
        state, retry=operation == "retry")
    receipt, created = service.submit_input(actor, chat, message(attachments=[attachment]), request_id="send")
    assert created and receipt["admission"] == "submitted"
    before_scans = len(scans)
    reopened = ChatAttachments(state.database, scanner=lambda _raw: pytest.fail("replay must not scan"),
                               scanning_enabled=True, clock=lambda: state.now[0])
    if operation == "upload":
        replay = reopened.upload(actor.actor.actor_id, chat, attachment, raw, idempotency_key="upload")
    else:
        replay = reopened.retry(actor.actor.actor_id, chat, attachment, idempotency_key="retry")
    current = files.get(actor.actor.actor_id, chat, attachment)
    assert replay == current
    assert replay["input_id"] == receipt["input_id"] and replay["model_use_status"] == "included"
    assert replay["message_id"] is None and len(runtime.inputs) == 1 and len(scans) == before_scans


@pytest.mark.parametrize("boundary", ["cross_chat", "expired", "deleted", "other_owner"])
def test_retry_http_replay_preserves_current_read_boundary(tmp_path, boundary):
    state = gateway_state(tmp_path)
    _service, chats, files, runtime, actor, chat, attachment, _raw, scans = prepared(state, retry=True)
    owner, path_chat = actor.actor.actor_id, chat
    if boundary == "cross_chat":
        path_chat = chats.create(owner, engine="dsh", idempotency_key="chat-b")["id"]
    elif boundary == "expired":
        with state.database.connect() as conn:
            conn.execute("UPDATE chat_sessions SET expires_at=created_at+1 WHERE id=?", (chat,))
        state.now[0] += 2
    elif boundary == "deleted":
        files.delete(owner, chat, attachment, idempotency_key="delete")
    else:
        actor = state.session("alice")
        owner = actor.actor.actor_id
    with pytest.raises(ChatAttachmentError) as read:
        files.get(owner, path_chat, attachment)
    assert read.value.code == "attachment_not_found"
    before_scans = len(scans)
    response = []
    handler = SimpleNamespace(command="POST", read_json_body=lambda: {"idempotency_key": "retry"},
                              write_json=lambda status, body: response.append((int(status), body)))
    adapter = ChatHTTPAdapter(chats, files, None, None, None, None, None,
                              lambda _handler: (actor, "cookie"), lambda *_args: True,
                              lambda _handler: "replay", lambda code, text, rid: {
                                  "error": {"code": code, "message": text}, "request_id": rid})
    assert adapter.dispatch(handler, f"/api/v1/chat/sessions/{path_chat}/attachments/{attachment}/retry")
    assert response[0][0] == 404 and response[0][1]["error"]["code"] == "attachment_not_found"
    assert len(scans) == before_scans and runtime.inputs == []


@pytest.mark.parametrize("other_chat", [False, True])
def test_upload_key_cannot_return_a_different_attachment(tmp_path, other_chat):
    state = gateway_state(tmp_path)
    _service, chats, files, runtime, actor, chat, attachment, raw, scans = prepared(state)
    owner = actor.actor.actor_id
    target_chat = chats.create(owner, engine="dsh", idempotency_key="other")["id"] if other_chat else chat
    second = files.reserve(owner, target_chat, filename="other.log", content_type="text/plain",
                           declared_size=len(raw), idempotency_key="other-reserve")
    before_scans = len(scans)
    with pytest.raises(ChatAttachmentError) as conflict:
        files.upload(owner, target_chat, second["id"], raw, idempotency_key="upload")
    assert conflict.value.code == "idempotency_conflict"
    assert files.get(owner, chat, attachment)["status"] == "ready"
    assert files.get(owner, target_chat, second["id"])["status"] == "pending"
    assert len(scans) == before_scans and runtime.inputs == []
