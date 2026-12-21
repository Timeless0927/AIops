"""Gateway receipts/authority with actual runtime safety DB and controlled native I/O."""
import copy

import pytest

from apps.aiops_k8s_gateway.dsh_chat import DshChatError
from dsh_gateway_fixtures import gateway_state
from test_dsh_image_recovery import build, native_data
from test_gateway_dsh_chat import query_count
from test_gateway_dsh_images import picture
from test_gateway_dsh_messages import core, message


class RuntimeBoundary:
    revision, digest = "revision-1", "a" * 64

    def __init__(self, service):
        self.service = service

    @property
    def epoch(self):
        return self.service.runtime_epoch

    def health(self, **_kwargs):
        return self.service.health()

    def view(self, native_id, **_kwargs):
        return self.service.view(native_id)

    def submit(self, native_id, value):
        return self.service.submit(native_id, value)[1]

    def history(self, native_id, *, runtime_epoch, **kwargs):
        return self.service.history(native_id, **kwargs)


def assemble(state, runtime, epoch):
    gateway, chats, files, _ = core(state, runtime, epoch=epoch)
    status = {"readiness": "ready", "configuration_revision": runtime.revision, "image_input_supported": True,
              "runtime": {"state": "ready", "active_model_revision": runtime.revision, "runtime_epoch": runtime.epoch}}
    gateway._model_status = lambda _id: copy.deepcopy(status)
    return gateway, chats, files, status


def test_gateway_and_runtime_rebuild_recover_unpolled_proof_and_continue_same_native(tmp_path):
    state = gateway_state(tmp_path)
    runtime = RuntimeBoundary(build(tmp_path))
    gateway, chats, files, _ = assemble(state, runtime, "gateway-before")
    actor = state.session("bob")
    chat = chats.create(actor.actor.actor_id, engine="dsh", idempotency_key="image-chat")["id"]
    item, _ = picture(files, actor, chat)
    value = message(attachments=[item["id"]])
    receipt, _ = gateway.submit_input(actor, chat, value, request_id="image-first")
    assert runtime.service.drain(1)
    with state.database.connect() as conn:
        native = conn.execute("SELECT native_id FROM dsh_chat_links WHERE chat_id=?", (chat,)).fetchone()[0]
        assert conn.execute("SELECT image_delivery_state FROM dsh_chat_inputs WHERE input_id=?", (receipt["input_id"],)).fetchone()[0] == "pending"
    old_view = runtime.service.view(native)
    old_epoch = runtime.epoch
    runtime.service.close()
    del gateway, runtime
    runtime = RuntimeBoundary(build(tmp_path))
    gateway, _chats, files, status = assemble(state, runtime, "gateway-after")
    try:
        # history before analysis also recovers a trusted original-epoch receipt.
        page = gateway.history(actor, chat, request_id="cold-history")
        assert page["events"][0]["type"] == "answer"
        cold = gateway.analysis(actor, chat, request_id="cold-analysis")
        assert cold["execution"] == "completed" and cold["result"]["text"] == "Official history answer"
        assert cold["latest_submission"]["image_delivery"]["state"] == "complete"
        assert runtime.epoch != old_epoch and cold["cursor"] != old_view["cursor"]
        with state.database.connect() as conn:
            assert conn.execute("SELECT runtime_epoch FROM dsh_chat_inputs WHERE input_id=?", (receipt["input_id"],)).fetchone()[0] == old_epoch
        assert files.get(actor.actor.actor_id, chat, item["id"])["input_id"] == receipt["input_id"]
        duplicate, created = gateway.submit_input(actor, chat, value, request_id="same-key")
        assert duplicate["input_id"] == receipt["input_id"] and not created
        with pytest.raises(DshChatError) as stale:
            gateway.submit_input(actor, chat, message("old-cursor", cursor=old_view["cursor"]), request_id="stale")
        assert stale.value.code == "stale_cursor"
        status["image_input_supported"] = False
        with pytest.raises(DshChatError) as text_only:
            gateway.submit_input(actor, chat, message("text-only", cursor=cold["cursor"]), request_id="text-only")
        assert text_only.value.code == "image_input_unsupported"
        status["image_input_supported"] = True
        for other_chat, other_actor in [(chat, state.session("alice")),
                (chats.create(actor.actor.actor_id, engine="dsh", idempotency_key="other-chat")["id"], actor)]:
            with pytest.raises(DshChatError) as denied:
                gateway.history(other_actor, other_chat, request_id="wrong-owner-or-chat")
            assert denied.value.code == "not_found"
        assert len(native_data(tmp_path)[native]["events"]) == 1
        next_value = message("explicit-new-key", cursor=cold["cursor"], content="Follow up on the same image")
        new_receipt, created = gateway.submit_input(actor, chat, next_value, request_id="explicit-next")
        assert created and new_receipt["input_id"] != receipt["input_id"]
        assert runtime.service.drain(1)
        assert gateway.analysis(actor, chat, request_id="new-complete")["execution"] == "completed"
        assert not gateway.submit_input(actor, chat, next_value, request_id="new-duplicate")[1]
        assert list(native_data(tmp_path)) == [native] and len(native_data(tmp_path)[native]["events"]) == 2
        assert query_count(state) == 0
    finally:
        runtime.service.close()


def test_current_model_offline_cannot_block_proven_history_or_enable_input(tmp_path):
    state = gateway_state(tmp_path)
    runtime = RuntimeBoundary(build(tmp_path))
    gateway, chats, files, status = assemble(state, runtime, "gateway")
    actor = state.session("bob")
    chat = chats.create(actor.actor.actor_id, engine="dsh", idempotency_key="offline-chat")["id"]
    item, _ = picture(files, actor, chat)
    gateway.submit_input(actor, chat, message(attachments=[item["id"]]), request_id="image")
    assert runtime.service.drain(1)
    runtime.service.model_provider.provider_for_new_job = lambda: (_ for _ in ()).throw(ValueError("Offline model"))
    status["readiness"] = "not_ready"
    try:
        view = gateway.analysis(actor, chat, request_id="offline-read")
        assert view["execution"] == "completed"
        assert gateway.history(actor, chat, request_id="offline-history")["events"][0]["type"] == "answer"
        with pytest.raises(DshChatError) as offline:
            gateway.submit_input(actor, chat, message("offline", cursor=view["cursor"]), request_id="offline-send")
        assert offline.value.code == "provider_not_ready"
        assert len(next(iter(native_data(tmp_path).values()))["events"]) == 1 and query_count(state) == 0
    finally:
        runtime.service.close()
