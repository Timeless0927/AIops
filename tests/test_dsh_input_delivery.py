"""Input Delivery public receipts against a real task-owned SQLite database."""

import sqlite3

import pytest

from apps.aiops_dsh_runtime.input_delivery import ImageDeliveryConflict, ImageDeliveryReceipts
from apps.aiops_dsh_runtime.model_provider_repository import ModelProviderRepository


def receipt_input(operation="image-1"):
    return {"operation_id": operation, "model_revision": "revision-1",
            "profile_digest": "a" * 64, "runtime_epoch": "dispatch-epoch"}


def terminal(operation="image-1", **changes):
    value = receipt_input(operation)
    return {"native_id": "native-1", "input_operation_id": value["operation_id"],
            "model_revision": value["model_revision"], "input_profile_digest": value["profile_digest"],
            "input_runtime_epoch": value["runtime_epoch"], "image_count": 1, "execution": "completed",
            "input_seq": 1, "turn_start_seq": 0, "turn_end_seq": 3, **changes}


def receipts(tmp_path):
    return ImageDeliveryReceipts(ModelProviderRepository(tmp_path / "runtime.db").db_path)


COMPLETE = {"state": "complete", "error_code": None}


def test_complete_receipt_survives_reopen_and_remains_immutable(tmp_path):
    store = receipts(tmp_path)
    store.reserve("native-1", receipt_input(), -1, 1)
    assert store.unresolved("native-1") and store.pending_after("native-1", -1)
    store.freeze("native-1", "image-1", terminal(), COMPLETE)
    del store

    cold = receipts(tmp_path)
    assert cold.project("native-1", terminal()) == {**COMPLETE, "runtime_epoch": "dispatch-epoch"}
    assert not cold.unresolved("native-1") and not cold.pending_after("native-1", 3)
    with pytest.raises(ImageDeliveryConflict, match="image_delivery_incomplete"):
        cold.freeze("native-1", "image-1", terminal(), {"state": "failed", "error_code": "late-failure"})
    assert cold.project("native-1", terminal())["state"] == "complete"
    assert cold.project("native-1", terminal(input_runtime_epoch="other-epoch"))["state"] == "unknown"


def test_conflicting_reserve_rolls_back_without_claiming_another_native(tmp_path):
    store = receipts(tmp_path)
    store.reserve("native-1", receipt_input(), -1, 1)
    with pytest.raises(ImageDeliveryConflict, match="idempotency_conflict"):
        store.reserve("native-2", receipt_input(), -1, 1)
    assert not store.unresolved("native-2")
    with pytest.raises(ImageDeliveryConflict, match="input_in_progress"):
        store.reserve("native-1", receipt_input("image-2"), -1, 1)
    store.freeze("native-1", "image-1", terminal(), COMPLETE)
    # The rejected operation was never persisted; it can now claim this native.
    store.reserve("native-1", receipt_input("image-2"), 3, 1)
    assert store.pending_after("native-1", 3)
    assert store.project("native-1", terminal())["state"] == "complete"


def test_failed_freeze_transaction_keeps_pending_proof_for_exact_retry(tmp_path):
    store = receipts(tmp_path)
    store.reserve("native-1", receipt_input(), -1, 1)
    # A real SQLite write failure, rather than replacing the persistence adapter.
    with sqlite3.connect(store.db_path) as connection:
        connection.execute("""CREATE TRIGGER fail_freeze BEFORE UPDATE ON runtime_input_delivery
                              BEGIN SELECT RAISE(ABORT, 'controlled freeze failure'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="controlled freeze failure"):
        store.freeze("native-1", "image-1", terminal(), COMPLETE)
    cold = receipts(tmp_path)
    assert cold.unresolved("native-1") and cold.pending_after("native-1", -1)
    assert cold.project("native-1", terminal())["state"] == "unknown"
    with sqlite3.connect(cold.db_path) as connection:
        connection.execute("DROP TRIGGER fail_freeze")
    cold.freeze("native-1", "image-1", terminal(), COMPLETE)
    assert cold.project("native-1", terminal())["state"] == "complete"


def execution_input(operation="input-1", **changes):
    return {**receipt_input(operation), "capacity_class": "interactive", "child_generation": "child-1",
            "request_digest": "b" * 64, **changes}


def owner(value=None, native_id="native-1"):
    return {"native_id": native_id, **(value or execution_input())}


def parent_proof(identity=None, **changes):
    return {"identity": identity or owner(), "admitted": 2, "settled": 2, "failed": 0, "pending": 0, **changes}


def input_terminal(value=None, **changes):
    value = value or execution_input()
    return terminal(value["operation_id"], image_count=0, model_revision=value["model_revision"],
                    input_profile_digest=value["profile_digest"], input_runtime_epoch=value["runtime_epoch"], **changes)


@pytest.mark.parametrize("images", [0, 1])
@pytest.mark.parametrize("capacity_class", ["interactive", "alert"])
def test_all_input_parent_proof_and_fence_are_separate_durable_facts(tmp_path, images, capacity_class):
    store = receipts(tmp_path)
    value = execution_input(capacity_class=capacity_class)
    identity = owner(value)
    native = terminal(value["operation_id"], image_count=images)
    store.reserve("native-1", value, -1, images)
    store.mark_attempting(identity)
    store.mark_attempting(identity)  # Recording a fact twice never means calling prompt twice.
    store.mark_accepted(identity)
    store.mark_accepted(identity)
    cold = receipts(tmp_path)
    assert cold.get(identity)["dispatch_state"] == "accepted"
    cold.freeze("native-1", value["operation_id"], native, COMPLETE,
                identity=identity, parent=parent_proof(identity))
    assert cold.unresolved("native-1")
    assert cold.project("native-1", native)["state"] == "unknown"
    assert cold.get(identity)["parent_admitted"] == 2
    with pytest.raises(ImageDeliveryConflict, match="execution_not_quiesced"):
        cold.mark_quiesced(identity, fenced=False)
    cold.mark_quiesced(identity, fenced=True)
    cold.mark_quiesced(identity, fenced=True)
    assert not cold.unresolved("native-1")
    assert cold.recover_pending() == []
    assert receipts(tmp_path).project("native-1", native) == {**COMPLETE, "runtime_epoch": "dispatch-epoch"}
    assert cold.get(identity)["request_digest"] == value["request_digest"]


@pytest.mark.parametrize("changes", [
    {"capacity_class": None}, {"capacity_class": "other"}, {"child_generation": None},
    {"request_digest": None}, {"request_digest": "z" * 64}, {"request_digest": "b" * 63},
])
def test_partial_control_identity_never_falls_back_to_legacy(tmp_path, changes):
    store = receipts(tmp_path)
    with pytest.raises(ImageDeliveryConflict, match="invalid_delivery_identity"):
        store.reserve("native-1", execution_input(**changes), -1, 0)
    assert store.recover_pending() == []


@pytest.mark.parametrize("changes", [
    {"native_id": "native-2"}, {"operation_id": "input-2"}, {"runtime_epoch": "new-epoch"},
    {"capacity_class": "alert"}, {"child_generation": "old-child"}, {"model_revision": "new-rev"},
    {"profile_digest": "c" * 64}, {"request_digest": "d" * 64},
])
def test_wrong_execution_cannot_advance_or_release(tmp_path, changes):
    store = receipts(tmp_path)
    store.reserve("native-1", execution_input(), -1, 0)
    wrong = {**owner(), **changes}
    for action in (lambda: store.mark_attempting(wrong), lambda: store.mark_accepted(wrong),
                   lambda: store.mark_quiesced(wrong, fenced=True), lambda: store.get(wrong)):
        with pytest.raises(ImageDeliveryConflict):
            action()
    assert store.get(owner())["dispatch_state"] == "reserved"
    assert len(store.recover_pending()) == 1


@pytest.mark.parametrize("proof", [None, {"admitted": 0, "settled": 0},
    {"admitted": 2, "settled": 1}, {"pending": 1}, {"failed": 1},
    {"admitted": True}, {"identity": owner(execution_input(child_generation="old"))}])
def test_native_complete_alone_or_other_parent_cannot_prove_delivery(tmp_path, proof):
    store = receipts(tmp_path)
    store.reserve("native-1", execution_input(), -1, 0)
    store.mark_attempting(owner())
    aggregate = None if proof is None else parent_proof(**proof)
    with pytest.raises(ImageDeliveryConflict):
        store.freeze("native-1", "input-1", input_terminal(), COMPLETE, identity=owner(), parent=aggregate)
    assert store.get(owner())["outcome"] == "pending"
    assert store.project("native-1", input_terminal())["state"] == "unknown"
    with pytest.raises(ImageDeliveryConflict):
        store.mark_quiesced(owner(), fenced=True)


@pytest.mark.parametrize("changes", [
    {"native_id": "wrong"}, {"input_operation_id": "other"}, {"model_revision": "other"},
    {"input_profile_digest": "c" * 64}, {"input_runtime_epoch": "current-epoch"}, {"image_count": 1},
    {"input_seq": -1}, {"turn_start_seq": -1}, {"turn_end_seq": 1},
    {"input_seq": True}, {"execution": "running"}, {"execution": "failed"}, {"image_offloaded": True},
])
def test_exact_native_identity_and_sequence_required(tmp_path, changes):
    store = receipts(tmp_path)
    store.reserve("native-1", execution_input(), -1, 0)
    store.mark_attempting(owner())
    with pytest.raises(ImageDeliveryConflict):
        store.freeze("native-1", "input-1", {**input_terminal(), **changes}, COMPLETE,
                     identity=owner(), parent=parent_proof())
    assert store.get(owner())["outcome"] == "pending"


def test_storage_failure_cannot_turn_attempt_into_refusal_or_release(tmp_path):
    store = receipts(tmp_path)
    store.reserve("native-1", execution_input(), -1, 0)
    store.mark_attempting(owner())
    with sqlite3.connect(store.db_path) as connection:
        connection.execute("""CREATE TRIGGER fail_ack BEFORE UPDATE ON runtime_input_delivery
                              BEGIN SELECT RAISE(ABORT, 'controlled ACK failure'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="controlled ACK failure"):
        store.mark_accepted(owner())
    cold = receipts(tmp_path)
    assert cold.get(owner())["dispatch_state"] == "attempting"
    with pytest.raises(ImageDeliveryConflict, match="dispatch_may_have_started"):
        cold.mark_not_dispatched("native-1", execution_input(), "runtime_busy", fenced=True)
    assert cold.unresolved("native-1")


# Admission integration: real fact/Provider transactions; controlled native I/O.
class InputAdapter:
    alive = True
    tool_proxy_state = 'disabled'
    def __init__(self, revision):
        import threading
        self.active_model_revision = revision
        self.release = threading.Event()
        self.identity = None
        self.calls = []
        self.native = {"execution": "not_started", "last_seq": -1}
        self.parent_failed = 0
        self.parent_count = 1
        self.parent_pending = 0
        self.close_unknown = self.lose_ack = False
        self.delivery = "complete"
        self.retired = []

    def start(self): pass
    def close(self): self.release.set()
    def query(self, native_id, **kwargs): return {"native_id": native_id, **self.native}
    def prepare_input(self, identity): self.identity = dict(identity)
    def bind_input(self, identity, grant): pass
    def stop_input(self, identity): pass
    def stop_admission(self): pass
    def dispatch(self, native_id, content, *, action, images=(), required_images=0, execution_deadline=None):
        import json
        envelope = json.loads(content)
        self.calls.append((native_id, envelope, action))
        before = self.native['last_seq']
        self.native = {'execution': 'running', 'last_seq': before + 2,
            'input_operation_id': envelope['operation_id'], 'model_revision': envelope['model_revision'],
            'input_runtime_epoch': envelope['runtime_epoch'], 'input_profile_digest': envelope['profile_digest'],
            'capacity_class': envelope['capacity_class'], 'input_seq': before + 1,
            'turn_start_seq': before + 2, 'image_count': required_images,
            **({'input_digest': envelope['input_digest'], 'tool_activity': 'none', 'error_code': None,
                'output': {'status': 'needs_input', 'question': 'Which target?'}} if envelope.get('purpose') == 'change_plan' else {})}
        if self.lose_ack: raise TimeoutError('controlled lost ACK')
    def wait(self, native_id):
        assert self.release.wait(3)
        self.native.update(execution='failed' if self.parent_failed else 'completed',
            turn_end_seq=self.native['last_seq'] + 2, last_seq=self.native['last_seq'] + 2,
            result={'text': 'owned answer', 'fact_refs': []})
    def parent_result(self, identity):
        return {'identity': dict(self.identity), 'admitted': self.parent_count, 'settled': self.parent_count,
            'pending': self.parent_pending, 'failed': self.parent_failed,
            'reason_code': 'authentication_failed' if self.parent_failed else None}
    def image_delivery(self, identity): return {'state': self.delivery, 'error_code': None}
    def retire_input(self, identity):
        assert identity == self.identity
        if self.close_unknown: raise RuntimeError('controlled unknown close')
        self.retired.append(dict(identity))
        return True


def admission_case(tmp_path, *, store_type=ImageDeliveryReceipts, adapter=None, digest="a" * 64):
    import secrets

    from aiops.contracts.dsh_model_provider import VerificationResult
    from apps.aiops_dsh_runtime.model_provider import ModelProviderConfiguration
    from apps.aiops_dsh_runtime.model_provider_crypto import CredentialCipher
    from apps.aiops_dsh_runtime.service import RuntimeService
    repository = ModelProviderRepository(tmp_path / 'admission.db')
    key = tmp_path / "admission.key"
    if not key.exists(): key.write_bytes(secrets.token_bytes(32))
    provider = ModelProviderConfiguration(repository,
        CredentialCipher(key.read_bytes(), nonce_source=secrets.token_bytes),
        clock=lambda: 100, revision_id=lambda: 'revision-1', verification_nonce=lambda: 'controlled')
    if provider.detail()["configuration_revision"] is None:
        provider.save({'endpoint': 'https://controlled.invalid/v1', 'endpoint_scope': 'external',
            'model': 'controlled', 'timeout_seconds': 10, 'api_key': 'synthetic-only',
            'image_input_supported': True}, actor_id='test')
        provider.start_verification(expected_revision='revision-1', actor_id='test', operation_id='verify')
        provider.run_verification_once(lambda *_: VerificationResult.succeeded(latency_ms=1,
            provider_summary='controlled', image_input_supported=True), operation_id='verify', reclaim=False)
    adapter = adapter if adapter is not None else InputAdapter('revision-1')
    deliveries = store_type(repository.db_path)
    service = RuntimeService(adapter, verify_profile=lambda: digest,
                             model_provider=provider, image_receipts=deliveries)
    return service, adapter, deliveries, provider


def admission_input(service, *, images=False, planning=False):
    from test_dsh_runtime_service import input_for
    value = {**input_for(service), 'purpose': 'chat', 'facts': [], 'attachments': []}
    if images:
        from image_input_fixtures import image_attachment
        value['attachments'] = [image_attachment()]
    if planning:
        from test_dsh_runtime_change_planning_service import planning_input
        value = planning_input(service)
    return value


def signed_input_client(service):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from test_dsh_capacity_protocol import SignedAdapter

    from apps.aiops_k8s_gateway.dsh_runtime_client import DshRuntimeClient
    key = Ed25519PrivateKey.from_private_bytes(b's' * 32)
    nonces = iter(range(10))
    return DshRuntimeClient('https://runtime.test', 'key', key, opener=SignedAdapter(service, key),
        clock=lambda: 123, nonce=lambda: f'{next(nonces):032x}')


@pytest.mark.parametrize('kind', ['text', 'image', 'planning'])
def test_admission_all_inputs_freeze_apply_and_quiesce_only_after_local_retirement(tmp_path, kind):
    service, adapter, deliveries, provider = admission_case(tmp_path)
    value = admission_input(service, images=kind == 'image', planning=kind == 'planning')
    try:
        assert service.submit('native-1', value)[0] == 202
        identity = dict(adapter.identity)
        row = deliveries.get(identity)
        assert row['dispatch_state'] == 'accepted' and row['outcome'] == 'pending'
        assert row['capacity_class'] == 'interactive' and row['child_generation']
        assert row['before_seq'] == -1 and row['provider_admission_seq'] > 0
        assert service.submit('native-1', value)[0] == 200 and len(adapter.calls) == 1
        with pytest.raises(RuntimeError), service.management_guard():
            pytest.fail("active input must hold management barrier")
        adapter.release.set()
        assert service.drain(1)
        frozen = deliveries.get(identity)
        assert (frozen['outcome'], frozen['provider_applied'], frozen['quiesced']) == ('complete', 1, 1)
        assert frozen['parent_admitted'] == frozen['parent_settled'] == 1
        assert adapter.retired == [identity]
        before = provider.detail()
        assert provider.record_input_result(deliveries, identity)
        assert provider.detail() == before and len(adapter.calls) == 1
        assert not deliveries.recover_pending()
        with service.management_guard(): pass
    finally:
        service.close()


@pytest.mark.parametrize('phase', ['reserve', 'attempting', 'accepted', 'freeze', 'apply', 'quiesce', 'refusal'])
def test_admission_transaction_failure_is_uncertain_never_replays_or_releases(tmp_path, phase):
    from apps.aiops_dsh_runtime.service import RuntimeErrorResponse
    service, adapter, deliveries, _ = admission_case(tmp_path)
    if phase == 'refusal':
        def fail_prepare(identity):
            adapter.identity = dict(identity)
            raise OSError('controlled failure before prompt')
        adapter.prepare_input = fail_prepare
    predicates = {'refusal': "NEW.dispatch_state='not_dispatched'", 'attempting': "NEW.dispatch_state='attempting'", 'accepted': "NEW.dispatch_state='accepted'",
        'freeze': "NEW.outcome='complete'", 'apply': 'NEW.provider_applied=1', 'quiesce': 'NEW.quiesced=1'}
    with sqlite3.connect(deliveries.db_path) as db:
        db.execute("CREATE TRIGGER input_failure BEFORE " + ('INSERT' if phase == 'reserve' else 'UPDATE') +
            " ON runtime_input_delivery " + ('' if phase == 'reserve' else 'WHEN ' + predicates[phase]) +
            " BEGIN SELECT RAISE(ABORT, 'controlled input failure'); END")
    value = admission_input(service)
    try:
        if phase in {'reserve', 'attempting', 'accepted', 'refusal'}:
            with pytest.raises(RuntimeErrorResponse) as caught:
                service.submit('native-1', value)
            assert caught.value.code == 'dispatch_uncertain'
            assert 'admission' not in caught.value.payload()
            from apps.aiops_k8s_gateway.dsh_runtime_client import DshRuntimeError
            with pytest.raises(DshRuntimeError) as client_error:
                signed_input_client(service).submit('native-1', value)
            assert client_error.value.uncertain is True and client_error.value.code == 'dispatch_uncertain'
        else:
            assert service.submit('native-1', value)[0] == 202
        adapter.release.set()
        assert not service.drain(.05)
        original_calls = len(adapter.calls)
        assert original_calls == (0 if phase in {'reserve', 'attempting', 'refusal'} else 1)
        for _ in range(2):
            try: service.submit('native-1', value)
            except RuntimeErrorResponse: pass
            assert not service.drain(0)
            assert service.view('native-1')['execution'] == 'unknown'
        assert len(adapter.calls) == original_calls
        with pytest.raises(RuntimeErrorResponse), service.management_guard():
            pytest.fail("uncertain input must hold management barrier")
        row = deliveries.lookup_operation(value['operation_id'])
        assert row is None if phase == 'reserve' else row['quiesced'] == 0
        if phase == 'quiesce':
            assert row['provider_applied'] == 1 and adapter.retired
    finally:
        service.close()


@pytest.mark.parametrize('missing', ['no_request', 'pending_parent', 'wrong_identity', 'close_unknown', 'image_f3'])
def test_native_terminal_cannot_release_without_this_parent_and_local_fence(tmp_path, missing):
    service, adapter, deliveries, _ = admission_case(tmp_path)
    if missing == 'no_request': adapter.parent_count = 0
    if missing == 'pending_parent': adapter.parent_pending = 1
    if missing == 'close_unknown': adapter.close_unknown = True
    if missing == 'image_f3': adapter.delivery = 'unknown'
    value = admission_input(service, images=missing == 'image_f3')
    try:
        assert service.submit('native-1', value)[0] == 202
        if missing == 'wrong_identity': adapter.identity = {**adapter.identity, 'child_generation': 'old-child'}
        adapter.release.set()
        assert not service.drain(.05)
        assert service.view('native-1')['execution'] == 'unknown'
        assert deliveries.lookup_operation(value['operation_id'])['quiesced'] == 0
        assert len(adapter.calls) == 1
    finally:
        service.close()


def test_parent_failure_applies_once_and_native_failure_can_retire_without_replay(tmp_path):
    service, adapter, deliveries, provider = admission_case(tmp_path)
    adapter.parent_failed = 1
    try:
        assert service.submit('native-1', admission_input(service))[0] == 202
        identity = dict(adapter.identity)
        adapter.release.set()
        assert service.drain(1)
        row = deliveries.get(identity)
        assert row['outcome'] == 'failed' and row['parent_failed'] == 1 and row['quiesced'] == 1
        assert provider.detail()['availability']['reason_code'] == 'authentication_failed'
        assert provider.record_input_result(deliveries, identity)
        assert len(adapter.calls) == 1 and adapter.retired == [identity]
    finally:
        service.close()


@pytest.mark.parametrize('unproved_close', [False, True])
def test_pre_prompt_setup_failure_only_releases_after_fenced_not_dispatched(tmp_path, unproved_close):
    from apps.aiops_dsh_runtime.service import RuntimeErrorResponse
    service, adapter, deliveries, _ = admission_case(tmp_path)
    adapter.close_unknown = unproved_close
    def fail_prepare(identity):
        adapter.identity = dict(identity)
        raise OSError('controlled setup failure before attempting')
    adapter.prepare_input = fail_prepare
    try:
        value = admission_input(service)
        with pytest.raises(RuntimeErrorResponse) as caught:
            service.submit('native-1', value)
        assert caught.value.code == ('dispatch_uncertain' if unproved_close else 'runtime_unavailable')
        row = deliveries.lookup_operation(value['operation_id'])
        assert row['dispatch_state'] == ('reserved' if unproved_close else 'not_dispatched')
        assert row['quiesced'] == int(not unproved_close)
        assert service.drain(.01) is not unproved_close
        assert adapter.calls == []
        payload = caught.value.payload()
        if unproved_close:
            assert 'admission' not in payload
        else:
            proof = {'native_id': 'native-1', 'dispatch_state': 'not_dispatched',
                **{key: value[key] for key in ('operation_id', 'runtime_epoch', 'capacity_class', 'model_revision', 'profile_digest')}}
            assert payload['admission'] == proof
            assert caught.value.status == 503 and caught.value.code == row['error_code']
        with pytest.raises(RuntimeErrorResponse) as replay:
            service.submit('native-1', value)
        assert replay.value.payload() == payload
        from apps.aiops_k8s_gateway.dsh_runtime_client import DshRuntimeError
        client = signed_input_client(service)
        for _ in range(2):
            with pytest.raises(DshRuntimeError) as refused:
                client.submit('native-1', value)
            assert refused.value.code == caught.value.code and refused.value.uncertain is unproved_close
        assert adapter.calls == []
    finally:
        service.close()


def test_alert_remains_hard_rejected_without_child_or_prompt(tmp_path):
    from apps.aiops_dsh_runtime.service import RuntimeErrorResponse
    service, adapter, deliveries, _ = admission_case(tmp_path)
    try:
        from test_dsh_runtime_service import input_for
        value = {**input_for(service), 'purpose': 'investigation', 'capacity_class': 'alert'}
        with pytest.raises(RuntimeErrorResponse) as denied:
            service.submit('native-1', value)
        assert denied.value.code == 'runtime_unavailable'
        row = deliveries.lookup_operation(value['operation_id'])
        assert row['dispatch_state'] == 'not_dispatched' and row['quiesced'] == 1
        assert adapter.identity is None and adapter.calls == [] and service.drain(.01)
    finally:
        service.close()
