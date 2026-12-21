"""Trusted revision, private native image input and durable per-input delivery facts."""

import base64
import copy
import hashlib
from io import BytesIO

from PIL import Image
import pytest

from apps.aiops_k8s_gateway.dsh_chat import DshChatError
from dsh_gateway_fixtures import gateway_state
from test_gateway_dsh_messages import core, message


def setup(tmp_path):
    state = gateway_state(tmp_path)
    service, chats, files, runtime = core(state)
    actor = state.session("bob")
    owner = actor.actor.actor_id
    chat = chats.create(owner, engine="dsh", idempotency_key="chat")["id"]
    status = {"readiness": "ready", "context_window_tokens": 65536, "configuration_revision": runtime.revision, "image_input_supported": True,
              "runtime": {"state": "ready", "active_model_revision": runtime.revision, "runtime_epoch": runtime.epoch}}
    service._model_status = lambda _id: copy.deepcopy(status)
    return state, service, chats, files, runtime, actor, chat, status


def picture(files, actor, chat, kind="PNG"):
    buffer = BytesIO()
    Image.new("RGB", (4, 4), (12, 90, 36)).save(buffer, format=kind)
    raw = buffer.getvalue()
    suffix, mime = {"PNG": ("png", "png"), "JPEG": ("jpg", "jpeg"), "WEBP": ("webp", "webp")}[kind]
    item = files.reserve(actor.actor.actor_id, chat, filename="screen." + suffix, content_type="image/" + mime,
                         declared_size=len(raw), idempotency_key="image")
    return files.upload(actor.actor.actor_id, chat, item["id"], raw, idempotency_key="image-upload"), raw


def observe(runtime, *, state="complete", error=None):
    original = runtime.view

    def view(native_id, **kwargs):
        native = original(native_id, **kwargs)
        native["image_delivery"] = {"state": state, "error_code": error,
            "operation_id": native.get("input_operation_id"), "native_id": native_id,
            "model_revision": runtime.revision, "runtime_epoch": runtime.epoch,
            "turn_end_seq": native["turn_end_seq"]}
        return native

    runtime.view = view


@pytest.mark.parametrize("kind", ["PNG", "JPEG", "WEBP"])
def test_existing_image_allowlist_enters_same_native_and_receipt_is_durable(tmp_path, kind):
    state, service, _chats, files, runtime, actor, chat, _status = setup(tmp_path)
    item, raw = picture(files, actor, chat, kind)
    receipt, _ = service.submit_input(actor, chat, message(attachments=[item["id"]]), request_id="image")
    assert receipt["image_delivery"] == {"state": "pending", "error_code": None}
    native_id, wire = runtime.inputs[0]
    image = wire["attachments"][0]
    assert image["kind"] == "image" and base64.b64decode(image["data"], validate=True) == raw
    assert image["sha256"] == hashlib.sha256(raw).hexdigest() and not {"path", "ref", "url"} & image.keys()
    assert files.get(actor.actor.actor_id, chat, item["id"])["input_id"] == receipt["input_id"]
    observe(runtime)
    complete = service.analysis(actor, chat, request_id="complete")
    assert complete["latest_submission"]["image_delivery"]["state"] == "complete"
    with state.database.connect() as conn:
        row = conn.execute("SELECT image_delivery_state,image_delivery_seq FROM dsh_chat_inputs WHERE input_id=?", (receipt["input_id"],)).fetchone()
        assert tuple(row) == ("complete", runtime.states[native_id]["turn_end_seq"])
    runtime.view = lambda identifier, **_kw: {**copy.deepcopy(complete), "runtime_epoch": runtime.epoch,
        "profile_digest": runtime.digest, "model_revision": runtime.revision,
        "input_operation_id": receipt["input_id"], "input_seq": 0, "turn_start_seq": 1, "turn_end_seq": 2}
    restarted, _, _, _ = core(state, runtime, epoch="gateway-restarted")
    cold = restarted.analysis(actor, chat, request_id="cold")
    assert cold["execution"] == "completed" and cold["latest_submission"]["image_delivery"]["state"] == "complete"
    assert len(runtime.inputs) == 1


@pytest.mark.parametrize("change", ["new_image_text_only", "history_text_only", "lost_before_ledger", "failed_delivery"])
def test_image_admission_and_cold_failure_never_claim_native_completed_means_delivery(tmp_path, change):
    state, service, _chats, files, runtime, actor, chat, status = setup(tmp_path)
    item, _raw = picture(files, actor, chat)
    if change == "new_image_text_only":
        status["image_input_supported"] = False
        with pytest.raises(DshChatError) as denied:
            service.submit_input(actor, chat, message(attachments=[item["id"]]), request_id="denied")
        assert denied.value.code == "image_input_unsupported" and runtime.inputs == []
        assert files.get(actor.actor.actor_id, chat, item["id"])["input_id"] is None
        return
    receipt, _ = service.submit_input(actor, chat, message(attachments=[item["id"]]), request_id="image")
    if change == "history_text_only":
        status["image_input_supported"] = False
        cursor = runtime.view(runtime.inputs[0][0], runtime_epoch=runtime.epoch)["cursor"]
        with pytest.raises(DshChatError) as denied:
            service.submit_input(actor, chat, message("text-next", cursor=cursor), request_id="text-only")
        assert denied.value.code == "image_input_unsupported"
    elif change == "lost_before_ledger":
        runtime.epoch = "restarted-runtime"
        restarted, _, _, _ = core(state, runtime)
        view = restarted.analysis(actor, chat, request_id="lost")
        assert view["execution"] == "unknown" and "result" not in view
        assert view["latest_submission"]["image_delivery"]["state"] == "unknown"
    else:
        observe(runtime, state="failed", error="image_delivery_incomplete")
        failed = service.analysis(actor, chat, request_id="failed")
        assert failed["execution"] == "failed" and "未完成图片分析" in failed["result"]["text"]
        assert failed["latest_submission"]["image_delivery"]["error_code"] == "image_delivery_incomplete"
        observe(runtime)
        assert service.analysis(actor, chat, request_id="cannot-overwrite")["execution"] == "failed"
    assert len(runtime.inputs) == 1


@pytest.mark.parametrize("field,value", [("operation_id", "other-input"), ("native_id", "other-native"),
    ("model_revision", "other-revision"), ("runtime_epoch", "other-epoch"), ("turn_end_seq", 99)])
def test_delivery_cannot_be_written_to_another_input_or_revision(tmp_path, field, value):
    state, service, _chats, files, runtime, actor, chat, _status = setup(tmp_path)
    item, _raw = picture(files, actor, chat)
    receipt, _ = service.submit_input(actor, chat, message(attachments=[item["id"]]), request_id="image")
    observe(runtime)
    original = runtime.view

    def forged(identifier, **kwargs):
        view = original(identifier, **kwargs)
        view["image_delivery"][field] = value
        return view

    runtime.view = forged
    view = service.analysis(actor, chat, request_id="wrong-association")
    assert view["execution"] == "unknown" and "result" not in view
    with state.database.connect() as conn:
        row = conn.execute("SELECT image_delivery_state,image_delivery_seq FROM dsh_chat_inputs WHERE input_id=?", (receipt["input_id"],)).fetchone()
        assert tuple(row) == ("unknown", None)
    assert len(runtime.inputs) == 1


@pytest.mark.parametrize("state", ["failed", "unknown"])
def test_history_suppresses_unverified_image_answer_by_gateway_receipt(tmp_path, state):
    state_db, service, _chats, files, runtime, actor, chat, _status = setup(tmp_path)
    item, _raw = picture(files, actor, chat)
    receipt, _ = service.submit_input(actor, chat, message(attachments=[item["id"]]), request_id="image")
    observe(runtime, state=state, error="image_delivery_incomplete" if state == "failed" else None)
    service.analysis(actor, chat, request_id="record")

    runtime.history = lambda _native_id, **_kwargs: {
        "events": [{"seq": 2, "type": "answer", "time": "2026-10-27T00:00:00Z",
                    "display": {"input_id": receipt["input_id"], "text": "unverified answer"}}],
        "next_cursor": None, "has_more": False,
    }
    page = service.history(actor, chat, request_id="history")
    event = page["events"][0]
    assert event["type"] == "status" and "text" not in event["display"]
    assert event["display"]["input_id"] == receipt["input_id"]
    assert event["display"]["summary"] == "图片投递未获完整确认，本轮没有可用分析答案"


def test_image_delivery_read_returns_only_the_requested_persisted_input(tmp_path):
    state, service, _chats, files, runtime, actor, chat, _status = setup(tmp_path)
    item, _ = picture(files, actor, chat)
    first, _ = service.submit_input(actor, chat, message(attachments=[item['id']]), request_id='A')
    observe(runtime)
    cursor = service.analysis(actor, chat, request_id='finish-A')['cursor']
    second, _ = service.submit_input(actor, chat, message('B', cursor=cursor), request_id='B')
    cursor = service.analysis(actor, chat, request_id='finish-B')['cursor']
    third, _ = service.submit_input(actor, chat, message('C', cursor=cursor), request_id='C')
    with state.database.connect() as conn:
        conn.execute("UPDATE dsh_chat_inputs SET image_delivery_state='unknown',image_delivery_seq=NULL WHERE input_id=?", (first['input_id'],))
    with pytest.raises(DshChatError) as denied:
        service.readable_native(actor, chat, request_id='native-denied')
    assert denied.value.code == 'delivery_withheld'
    # The existing native read reconciles its latest receipt. Establish the
    # unreconciled snapshot only afterwards; the new GET must leave it intact.
    with state.database.connect() as conn:
        conn.execute("UPDATE dsh_chat_inputs SET admission='reserved',process_epoch='old-gateway',"
                     "image_delivery_state='pending',image_delivery_seq=NULL,error_code=NULL WHERE input_id=?", (third['input_id'],))

    def snapshot():
        with state.database.connect() as conn:
            return {table: [tuple(row) for row in conn.execute('SELECT * FROM ' + table + ' ORDER BY rowid')]
                    for table in ('dsh_chat_inputs', 'dsh_chat_links', 'chat_attachments', 'connector_commands', 'admin_audit')}

    before, inputs, native = snapshot(), copy.deepcopy(runtime.inputs), copy.deepcopy(runtime.states)
    # Any external Runtime access fails, including health, native reads and ACK reconciliation.
    class NoRuntime:
        def __getattr__(self, name):
            pytest.fail('Snapshot GET touched Runtime: ' + name)
    service._runtime = NoRuntime()
    for _ in range(2):
        for receipt, expected in ((first, 'unknown'), (second, 'complete'), (third, 'pending')):
            assert service.image_delivery(actor, chat, receipt['input_id'], request_id='snapshot') == {
                'input_id': receipt['input_id'], 'image_delivery': {'state': expected, 'error_code': None}}
    assert snapshot() == before
    assert runtime.inputs == inputs and runtime.states == native and len(inputs) == 3
