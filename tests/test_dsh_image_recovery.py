"""Real receipt persistence with a controlled native-history boundary, no SDK startup."""
import json

import pytest

from aiops.contracts.dsh import canonical_json

from apps.aiops_dsh_runtime.service import RuntimeErrorResponse
from apps.aiops_dsh_runtime.input_delivery import ImageDeliveryReceipts
from image_input_fixtures import image_attachment
from test_dsh_runtime_service import DIGEST


class NativeImages:
    """Persist only the external native seam so rebuilding loses all runtime memory."""
    active_model_revision = "revision-1"

    def __init__(self, path):
        self.path, self.alive = path, True
        self.delivery, self.reason, self.lose_ack = "complete", None, False

    def start(self):
        pass

    def close(self):
        self.alive = False

    def query(self, native_id, *, kind="view", **_kwargs):
        data = json.loads(self.path.read_text()) if self.path.exists() else {}
        state = data.get(native_id, {"native_id": native_id, "execution": "not_started", "last_seq": -1})
        if kind == "history":
            events = [e for e in state["events"] if e["seq"] > _kwargs.get("after_seq", -1)]
            limit = _kwargs.get("limit", 50)
            page = events[:limit]
            return {"native_id": native_id, "events": page, "has_more": len(events) > limit,
                    "next_seq": page[-1]["seq"] if len(events) > limit else None,
                    "image_count": state["image_count"], "turn_proofs": state["turns"]}
        return {key: value for key, value in state.items() if key not in {"events", "turns"}}

    def prepare_input(self, identity):
        self.identity = dict(identity)

    def parent_result(self, identity):
        return {'identity': self.identity, 'admitted': 1, 'settled': 1, 'pending': 0,
                'failed': int(self.reason is not None), 'reason_code': self.reason}

    def retire_input(self, identity):
        assert identity == self.identity
        return True

    def dispatch(self, native_id, content, *, action, images=(), required_images=0):
        data = json.loads(self.path.read_text()) if self.path.exists() else {}
        previous = data.get(native_id, {})
        start = previous.get("last_seq", -1) + 1
        envelope = json.loads(content)
        data[native_id] = {"native_id": native_id, "execution": "running", "last_seq": start + 1,
            "capacity_class": envelope.get("capacity_class"),
            "input_operation_id": envelope["operation_id"], "model_revision": envelope["model_revision"],
            "input_runtime_epoch": envelope.get("runtime_epoch"), "input_profile_digest": envelope.get("profile_digest"),
            "input_seq": start + 1, "turn_start_seq": start, "turn_end_seq": -1,
            "image_count": required_images, "events": previous.get("events", []), "turns": previous.get("turns", [])}
        self.path.write_text(json.dumps(data))
        if self.lose_ack:
            raise TimeoutError("Native admission acknowledgement lost")

    def wait(self, native_id):
        data = json.loads(self.path.read_text())
        current = data[native_id]
        current.update(execution="completed", turn_end_seq=current["last_seq"] + 2, last_seq=current["last_seq"] + 2,
                       result={"text": "Official history answer", "fact_refs": []})
        current["events"].append({"seq": current["turn_end_seq"] - 1, "type": "answer", "time": "2026-10-28T00:00:00Z",
            "display": {"input_id": current["input_operation_id"], "summary": "Analysis answer", "text": "Official history answer"}})
        current["turns"].append({key: value for key, value in current.items() if key not in {"events", "turns", "result"}})
        self.path.write_text(json.dumps(data))
        return self.reason

    def image_delivery(self):
        return {"state": self.delivery, "error_code": "model_request_too_large" if self.delivery == "failed" else None}


def build(tmp_path, *, digest=DIGEST, receipts_type=ImageDeliveryReceipts):
    adapter = NativeImages(tmp_path / "native.json")
    from test_dsh_input_delivery import admission_case
    return admission_case(tmp_path, adapter=adapter, digest=digest, store_type=receipts_type)[0]


def image_input(service, *, operation="image-first", cursor=None, images=True):
    return {"capacity_class": "interactive", "purpose": "chat", "operation_id": operation, "model_revision": "revision-1",
        "action": "start" if cursor is None else "continue", "expected_cursor": cursor,
        "runtime_epoch": service.runtime_epoch, "profile_digest": service.profile_digest,
        "content": "Describe the attached image", "facts": [], "attachments": [image_attachment()] if images else []}


def legacy_fact(service, *, complete):
    """Synthetic historical C1 fact via its accepted public legacy image API.

    This never passes a class-less input through current Admission. It supplies
    old owned native/storage fixtures so the protocol must retain their unknown
    class and original dispatch epoch without replay.
    """
    value = image_input(service)
    value.pop('capacity_class')
    service.image_receipts.reserve('native-1', value, -1, 1)
    service.adapter.dispatch('native-1', canonical_json({'aiops_input_v1': True, **value}).decode(),
                             action='start', images=[], required_images=1)
    if complete:
        service.adapter.wait('native-1')
        service.image_receipts.freeze('native-1', value['operation_id'], service.adapter.query('native-1'),
                                      {'state': 'complete', 'error_code': None})
    return value


@pytest.mark.parametrize('images', [False, True])
def test_new_input_parent_proof_and_cold_read_keep_exact_history_without_prompt(tmp_path, images):
    service = build(tmp_path)
    value = image_input(service, images=images)
    assert service.submit('native-1', value)[0] == 202
    assert service.drain(1)
    row = service.image_receipts.lookup_operation(value['operation_id'])
    assert row['provider_applied'] == row['quiesced'] == 1
    before = service.adapter.path.read_bytes()
    service.close()
    cold = build(tmp_path)
    try:
        for _ in range(2):
            assert cold.view('native-1')['execution'] == 'completed'
            assert cold.view('native-1')['result']['text'] == 'Official history answer'
            assert cold.history('native-1')['events'][0]['handoff_proof']['input_id'] == value['operation_id']
        assert cold.adapter.path.read_bytes() == before
        assert not hasattr(cold.adapter, 'identity')  # Cold reads never prepare a child.
    finally:
        cold.close()


def test_lost_ack_and_cold_native_terminal_without_parent_stay_unknown(tmp_path):
    service = build(tmp_path)
    service.adapter.lose_ack = True
    value = image_input(service, images=False)
    with pytest.raises(RuntimeErrorResponse) as uncertain:
        service.submit('native-1', value)
    assert uncertain.value.code == 'dispatch_uncertain'
    service.adapter.wait('native-1')
    before = service.adapter.path.read_bytes()
    service.close()
    cold = build(tmp_path)
    try:
        assert cold.view('native-1')['execution'] == 'unknown'
        assert all(event['type'] != 'answer' for event in cold.history('native-1')['events'])
        assert not cold.drain(.01)
        with pytest.raises(RuntimeErrorResponse), cold.management_guard():
            pytest.fail("cold unknown must hold management barrier")
        assert cold.adapter.path.read_bytes() == before
        assert not hasattr(cold.adapter, 'identity')
    finally:
        cold.close()


def test_legacy_complete_keeps_original_durable_fact_but_missing_class_stays_unknown(tmp_path):
    service = build(tmp_path)
    value = legacy_fact(service, complete=True)
    native_before = service.adapter.path.read_bytes()
    service.close()
    cold = build(tmp_path, digest='b' * 64)
    try:
        native = cold.adapter.query('native-1')
        stored = cold.image_receipts.project('native-1', native)
        for _ in range(2):
            view = cold.view('native-1')
            assert view['runtime_epoch'] != view['input_runtime_epoch'] == value['runtime_epoch']
            assert view['capacity_class'] is None and view['execution'] == 'unknown' and 'result' not in view
            assert view['image_delivery']['state'] == 'complete'
            assert cold.image_receipts.project('native-1', native) == stored
        assert stored['state'] == 'complete' and cold.adapter.path.read_bytes() == native_before
        assert cold.image_receipts.recover_pending() == []
    finally:
        cold.close()


@pytest.mark.parametrize('same_operation', [True, False])
def test_legacy_pending_never_becomes_not_dispatched_or_releases_occupancy(tmp_path, same_operation):
    service = build(tmp_path)
    old = legacy_fact(service, complete=False)
    before = service.image_receipts.recover_pending()
    native_before = service.adapter.path.read_bytes()
    value = image_input(service, operation=old['operation_id'] if same_operation else 'new-operation')
    try:
        with pytest.raises(RuntimeErrorResponse) as uncertain:
            service.submit('native-1', value)
        assert (uncertain.value.status, uncertain.value.code) == (
            (504, 'dispatch_uncertain') if same_operation else (409, 'input_in_progress'))
        assert 'admission' not in uncertain.value.payload() and not service.drain(0)
        for _ in range(2):
            assert service.view('native-1')['execution'] == 'unknown'
            assert not service.drain(0)
        assert service.image_receipts.recover_pending() == before
        assert service.adapter.path.read_bytes() == native_before
    finally:
        service.close()
