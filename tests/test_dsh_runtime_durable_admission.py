"""Durable negative admission through public APIs and real owned SQLite only."""
import copy
import hashlib
import sqlite3
import threading
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from aiops.contracts.dsh import canonical_json
from apps.aiops_dsh_runtime.admission import Admission, RuntimeErrorResponse
from apps.aiops_dsh_runtime.input_delivery import ImageDeliveryReceipts
from apps.aiops_dsh_runtime.model_provider_repository import ModelProviderRepository, connect
from apps.aiops_dsh_runtime.service import RuntimeService
from apps.aiops_dsh_runtime.model_runtime import NativeModelRuntime
from apps.aiops_dsh_runtime.sdk_adapter import DshRuntimeConfig
from test_dsh_input_delivery import admission_case
from test_dsh_runtime_capacity import CapacityIO
from test_dsh_capacity_protocol import value_for
from test_dsh_runtime_service import Adapter, DIGEST
from test_dsh_runtime_tool_proxy import grant

KINDS = [None, "chat", "investigation", "change_plan"]


class Controlled(Adapter):
    active_model_revision = "revision-1"

    def __init__(self):
        super().__init__()
        self.starts, self.changes = 0, []

    def start(self):
        self.starts += 1

    def activate(self, revision):
        self.changes.append(("activate", revision))

    def deactivate(self):
        self.changes.append(("deactivate",))

    def query(self, native_id, *, kind="view", **kwargs):
        result = super().query(native_id, kind=kind, **kwargs)
        if kind == "history":
            return {"native_id": native_id, "events": [{"seq": 8, "type": "answer",
                "time": "2026-11-02T00:00:00Z", "display": {
                    "input_id": self.projection.get("input_operation_id"), "summary": "Answer", "text": "Unproved"}}],
                "turn_proofs": [copy.deepcopy(result)], "has_more": False, "next_seq": None}
        if kind == "change_plan":
            result.pop("image_count", None)
            result.pop("result", None)
            result.update(tool_activity="none", error_code=None, output={
                "text": "Unproved", "sha256": hashlib.sha256(b"Unproved").hexdigest(), "utf8_bytes": 8})
        return result


def setup(tmp_path, store_type=ImageDeliveryReceipts):
    repo = ModelProviderRepository(tmp_path / "runtime.db")
    return store_type(repo.db_path)


def runtime(store, adapter=None):
    return RuntimeService(adapter or Controlled(), verify_profile=lambda: DIGEST, image_receipts=store)


def identity(value, native="native-1", tool_grant=None):
    request = {"native_id": native, "input": value}
    if tool_grant is not None:
        request["grant_sha256"] = hashlib.sha256(canonical_json(tool_grant)).hexdigest()
    return {**value, "native_id": native, "child_generation": "synthetic-fixture-child",
        "request_digest": hashlib.sha256(canonical_json(request)).hexdigest()}


def terminal(value, *, images=0):
    return {"native_id": "native-1", "execution": "completed", "last_seq": 10,
        "input_operation_id": value["operation_id"], "model_revision": value["model_revision"],
        "input_runtime_epoch": value["runtime_epoch"], "input_profile_digest": value["profile_digest"],
        "capacity_class": value.get("capacity_class"), "image_count": images,
        "input_digest": value.get("input_digest"), "input_seq": 1, "turn_start_seq": 2,
        "turn_end_seq": 10, "result": {"text": "Unproved", "fact_refs": []}}


def reserve(store, value, state):
    owner = identity(value)
    store.reserve("native-1", owner, -1, 0)
    if state != "reserved":
        store.mark_attempting(owner)
    if state in {"accepted", "complete"}:
        store.mark_accepted(owner)
    if state == "complete":
        store.freeze("native-1", value["operation_id"], terminal(value),
            {"state": "complete", "error_code": None}, identity=owner,
            parent={"identity": owner, "admitted": 1, "settled": 1, "failed": 0, "pending": 0})
    elif state == "unknown":
        store.freeze("native-1", value["operation_id"], terminal(value),
            {"state": "unknown", "error_code": None}, identity=owner)
    return owner


def error(call):
    with pytest.raises(RuntimeErrorResponse) as caught:
        call()
    return caught.value


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("status", [429, 503])
def test_capacity_refusal_survives_new_owner_epoch_and_passive_reads(tmp_path, kind, status):
    store = setup(tmp_path)
    service = runtime(store)
    value = value_for(service, kind)
    if status == 503:
        service.begin_shutdown()
    with (service.management_guard() if status == 429 else nullcontext()):
        first = error(lambda: service.submit("native-1", value))
    assert (first.status, first.code) == (status, "runtime_busy" if status == 429 else "runtime_unavailable")
    row = store.lookup_operation(value["operation_id"])
    assert (row["dispatch_state"], row["quiesced"], row["child_generation"], row["before_seq"]) == (
        "not_dispatched", 1, None, None)
    before = copy.deepcopy(row)
    service.close()
    cold = runtime(setup(tmp_path))
    assert cold.runtime_epoch != value["runtime_epoch"]
    for _ in range(3):
        assert error(lambda: cold.submit("native-1", value)).payload() == first.payload()
        assert cold.view("native-1")["execution"] == "not_started"
        assert cold.drain(0) and cold.adapter.dispatched == []
        assert store.lookup_operation(value["operation_id"]) == before
    cold.activate("synthetic-revision")
    assert cold.adapter.changes == [("activate", "synthetic-revision")]
    assert error(lambda: cold.submit("native-1", value)).payload() == first.payload()
    cold.close()


@pytest.mark.parametrize("change", ["native", "content", "capacity_class", "model_revision",
                                   "profile_digest", "runtime_epoch", "grant"])
def test_durable_op_cannot_change_frozen_request_or_grant(tmp_path, change):
    store = setup(tmp_path)
    service = runtime(store)
    value = value_for(service, "investigation")
    initial_grant = grant()
    with service.management_guard():
        assert error(lambda: service.submit("native-1", value, tool_grant=initial_grant)).status == 429
    service.close()
    cold = runtime(setup(tmp_path))
    changed, native, changed_grant = copy.deepcopy(value), "native-1", copy.deepcopy(initial_grant)
    if change == "native":
        native = "native-2"
    elif change == "grant":
        changed_grant["capability"] = "B" * 43
    else:
        changed[change] = {"content": "Different", "capacity_class": "alert", "model_revision": "other-revision",
            "profile_digest": "b" * 64, "runtime_epoch": "other-epoch"}[change]
    original = store.lookup_operation(value["operation_id"])
    failure = error(lambda: cold.submit(native, changed, tool_grant=changed_grant))
    assert failure.code == "idempotency_conflict" and failure.admission is None
    assert store.lookup_operation(value["operation_id"]) == original
    assert cold.adapter.dispatched == [] and cold.drain(0)
    cold.close()


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("state", ["reserved", "attempting", "accepted", "complete", "unknown"])
def test_cold_blockers_keep_single_slot_and_never_release_on_native_terminal(tmp_path, kind, state):
    store = setup(tmp_path)
    initial = runtime(store)
    value = value_for(initial, kind)
    reserve(store, value, state)
    initial.close()
    before = store.lookup_operation(value["operation_id"])
    adapter = Controlled()
    adapter.execution, adapter.seq, adapter.projection = "completed", 10, terminal(value)
    cold = runtime(setup(tmp_path), adapter)
    assert cold.runtime_epoch != value["runtime_epoch"]
    for _ in range(2):
        assert error(lambda: cold.submit("native-1", value)).code == "dispatch_uncertain"
        other = value_for(cold, "investigation")
        other["operation_id"] = "new-attempt"
        assert error(lambda: cold.submit("native-1", other)).code == "input_in_progress"
        assert cold.view("native-1")["execution"] == "unknown"
        assert "result" not in cold.view("native-1")
        if kind == "change_plan":
            result = cold.change_plan_result("native-1")
            assert result["execution"] == "unknown" and result["output"] is None
        history = cold.history("native-1")
        assert history["events"][0]["type"] == "status"
        assert "text" not in history["events"][0]["display"]
        # This Adapter reports an active revision; known-class ownership is separate from readiness.
        assert cold.health()["ready"] is True
        snapshot = cold.snapshot()
        assert snapshot["interactive"]["occupied"] == snapshot["interactive"]["unknown"] == 1
        assert snapshot["alert"]["occupied"] == 0
        assert not cold.drain(0)
        assert error(lambda: cold.activate("new-revision")).code == "runtime_busy"
        assert error(cold.deactivate).code == "runtime_busy"
        with pytest.raises(RuntimeErrorResponse):
            with cold.management_guard():
                pytest.fail("Recovered ownership must block all model administration")
    foreign = value_for(cold, "investigation")
    foreign["operation_id"] = "foreign-attempt"
    assert error(lambda: cold.submit("native-2", foreign)).code == "runtime_busy"
    cold.start()  # Only the read-only Host starts; recovered input is never dispatched.
    assert adapter.starts == 1
    assert adapter.dispatched == adapter.changes == []
    assert store.lookup_operation(value["operation_id"]) == before
    assert cold.close() is False


def test_cold_inactive_model_remains_unready_with_known_class_unknown(tmp_path):
    initial, _, store, provider = admission_case(tmp_path)
    value = value_for(initial)
    reserve(store, value, "accepted")
    assert initial.close() is True  # No execution was submitted to this preparation instance.
    before = store.lookup_operation(value["operation_id"])
    io = CapacityIO()
    native = NativeModelRuntime(
        DshRuntimeConfig(dsh_home=tmp_path / "cold-home", workspace=tmp_path / "cold-work"),
        SimpleNamespace(require_allowed=lambda *_: None), sdk_factory=io.sdk, transport_factory=io.transport)
    cold = RuntimeService(native, verify_profile=lambda: DIGEST, model_provider=provider, image_receipts=store)
    try:
        cold.start()
        assert native.active_model_revision is None and cold.health()["ready"] is False
        other = {**value_for(cold), "operation_id": "inactive-alert", "purpose": "investigation", "capacity_class": "alert"}
        refused = error(lambda: cold.submit("native-2", other))
        assert (refused.status, refused.code) == (503, "runtime_unavailable")
        assert error(lambda: cold.activate(provider.provider_for_new_job())).code == "runtime_busy"
        assert io.prompts == [] and store.lookup_operation(value["operation_id"]) == before
    finally:
        assert cold.close() is False


@pytest.mark.parametrize("state", ["reserved", "unknown"])
def test_legacy_unknown_blocks_other_native_and_cannot_be_assigned_identity(tmp_path, state):
    store = setup(tmp_path)
    initial = runtime(store)
    value = value_for(initial)
    value.pop("capacity_class")
    store.reserve("native-1", value, -1, 1)
    if state == "unknown":
        store.freeze("native-1", value["operation_id"], terminal(value, images=1),
            {"state": "unknown", "error_code": None})
    before = store.recover_pending()
    initial.close()
    cold = runtime(setup(tmp_path))
    attempted = value_for(cold, "investigation")
    assert error(lambda: cold.submit("native-1", attempted)).code == "dispatch_uncertain"
    attempted["operation_id"] = "other-op"
    assert error(lambda: cold.submit("native-2", attempted)).code == "runtime_busy"
    assert error(cold.deactivate).code == "runtime_busy"
    assert not cold.drain(0) and store.recover_pending() == before
    assert cold.adapter.dispatched == []
    cold.close()


def test_lookup_returns_copy_absence_is_not_database_failure(tmp_path):
    store = setup(tmp_path)
    assert store.lookup_operation("missing") is None
    service = runtime(store)
    value = value_for(service)
    with service.management_guard():
        error(lambda: service.submit("native-1", value))
    row = store.lookup_operation(value["operation_id"])
    row["request_digest"] = "forged"
    assert store.lookup_operation(value["operation_id"])["request_digest"] != "forged"
    with connect(store.db_path) as conn:
        conn.execute("ALTER TABLE runtime_input_delivery RENAME TO unavailable_delivery")
    with pytest.raises(sqlite3.OperationalError):
        store.lookup_operation("missing")
    failure = error(lambda: service.submit("native-1", value))
    assert failure.code == "dispatch_uncertain" and failure.admission is None
    with connect(store.db_path) as conn:
        conn.execute("ALTER TABLE unavailable_delivery RENAME TO runtime_input_delivery")
    assert not service.health()["ready"] and not service.drain(0)
    assert error(service.deactivate).code == "runtime_busy"
    assert service.adapter.dispatched == []
    service.close()


def test_recovery_read_failure_before_construction_never_starts_or_admits(tmp_path):
    store = setup(tmp_path)
    with connect(store.db_path) as conn:
        conn.execute("ALTER TABLE runtime_input_delivery RENAME TO unavailable_delivery")
    adapter = Controlled()
    admission = Admission(adapter, verify_profile=lambda: DIGEST, image_receipts=store)
    value = value_for(admission)
    assert error(admission.start).status == 503
    assert error(lambda: admission.submit("native-1", value)).code == "dispatch_uncertain"
    assert error(lambda: admission.activate("revision")).code == "runtime_busy"
    assert not admission.health()["ready"] and not admission.drain(0)
    assert adapter.starts == 0 and adapter.dispatched == adapter.changes == []
    admission.close()


def test_refusal_transaction_failure_never_proves_or_leaves_partial_fact(tmp_path):
    store = setup(tmp_path)
    service = runtime(store)
    value = value_for(service)
    with connect(store.db_path) as conn:
        conn.execute("CREATE TABLE refusal_audit (operation_id TEXT)")
        conn.execute("""CREATE TRIGGER deny_refusal AFTER INSERT ON runtime_input_delivery
            BEGIN INSERT INTO refusal_audit VALUES (NEW.operation_id);
            SELECT RAISE(ABORT, 'controlled refusal commit failure'); END""")
    with service.management_guard():
        failure = error(lambda: service.submit("native-1", value))
    assert failure.code == "dispatch_uncertain" and failure.admission is None
    assert store.lookup_operation(value["operation_id"]) is None
    with connect(store.db_path) as conn:
        assert conn.execute("SELECT * FROM refusal_audit").fetchall() == []
        conn.execute("DROP TRIGGER deny_refusal")
    assert not service.drain(0) and not service.health()["ready"]
    assert error(service.deactivate).code == "runtime_busy"
    assert service.adapter.dispatched == []
    service.close()


def test_final_refusal_transaction_cannot_overwrite_concurrent_attempting_owner(tmp_path):
    entered, proceed = threading.Event(), threading.Event()

    class PausedRefusal(ImageDeliveryReceipts):
        def mark_not_dispatched(self, native_id, value, error_code, **kwargs):
            entered.set()
            assert proceed.wait(2)
            return super().mark_not_dispatched(native_id, value, error_code, **kwargs)

    store = setup(tmp_path, PausedRefusal)
    real_store = ImageDeliveryReceipts(store.db_path)
    service = runtime(store)
    value = value_for(service)
    outcomes = []
    failures = []

    def reserve_during_refusal():
        try:
            assert entered.wait(2)
            owner = identity(value)
            real_store.reserve("native-1", owner, -1, 0)
            real_store.mark_attempting(owner)
        except BaseException as exc:
            failures.append(exc)
        finally:
            proceed.set()

    worker = threading.Thread(target=reserve_during_refusal)
    worker.start()
    try:
        with service.management_guard():
            outcomes.append(error(lambda: service.submit("native-1", value)))
    finally:
        proceed.set()
        worker.join(2)
    assert not worker.is_alive() and failures == []
    assert outcomes[0].code == "dispatch_uncertain" and outcomes[0].admission is None
    row = real_store.lookup_operation(value["operation_id"])
    assert row["dispatch_state"] == "attempting" and row["quiesced"] == 0
    assert not service.drain(0) and service.adapter.dispatched == []
    assert error(lambda: service.submit("native-1", value)).code == "dispatch_uncertain"
    assert real_store.lookup_operation(value["operation_id"]) == row
    service.close()


def test_direct_and_transferred_management_share_one_guard_without_releasing_next_slot(tmp_path):
    service = runtime(setup(tmp_path))
    with service.management_guard():
        service.activate("first")
        service.deactivate()
    done, release, finished = threading.Event(), threading.Event(), threading.Event()
    def change():
        service.deactivate()
        done.set()
        assert release.wait(2)
        service.activate("second")
        finished.set()
    try:
        with service.management_guard():
            service.start_management_task(change)
        assert done.wait(2)
        assert error(service.deactivate).code == "runtime_busy"
        assert not service.drain(0)
    finally:
        release.set()
        try:
            assert finished.wait(2)
        finally:
            service.close()
    assert service.adapter.changes == [
        ("activate", "first"), ("deactivate",), ("deactivate",), ("activate", "second")]


def test_capacity_without_durable_owner_cannot_claim_durable_rejection():
    service = RuntimeService(Controlled(), verify_profile=lambda: DIGEST)
    with service.management_guard():
        failure = error(lambda: service.submit("native-1", value_for(service)))
    assert failure.status == 429 and failure.admission is None and service.adapter.dispatched == []
    service.close()


@pytest.mark.parametrize("fault", ["schema", "epoch", "profile"])
def test_invalid_or_stale_input_never_creates_not_dispatched_proof(tmp_path, fault):
    store = setup(tmp_path)
    service = runtime(store)
    value = value_for(service)
    if fault == "schema":
        value["unexpected_control"] = True
    else:
        value["runtime_epoch" if fault == "epoch" else "profile_digest"] = "other" if fault == "epoch" else "b" * 64
    failure = error(lambda: service.submit("native-1", value))
    assert failure.code == {"schema": "invalid_request", "epoch": "stale_cursor", "profile": "profile_mismatch"}[fault]
    assert failure.admission is None and store.lookup_operation(value["operation_id"]) is None
    assert service.adapter.dispatched == [] and service.drain(0)
    service.close()


def test_old_epoch_signed_wire_remains_uncertain_without_changing_pending_fact(tmp_path):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from apps.aiops_k8s_gateway.dsh_runtime_client import DshRuntimeClient, DshRuntimeError
    from test_dsh_capacity_protocol import SignedAdapter
    store = setup(tmp_path)
    first = runtime(store)
    value = value_for(first)
    reserve(store, value, "attempting")
    first.close()
    cold = runtime(setup(tmp_path))
    before = store.lookup_operation(value["operation_id"])
    key = Ed25519PrivateKey.generate()
    wire = SignedAdapter(cold, key)
    client = DshRuntimeClient("https://runtime.test", "key", key, opener=wire,
                              clock=lambda: 123, nonce=lambda: "a" * 32)
    with pytest.raises(DshRuntimeError) as failure:
        client.submit("native-1", value)
    assert failure.value.code == "stale_cursor" and failure.value.uncertain
    assert len(wire.calls) == 1 and cold.adapter.dispatched == []
    assert store.lookup_operation(value["operation_id"]) == before and not cold.drain(0)
    cold.close()


@pytest.mark.parametrize("method, suffix", [("PUT", ""), ("DELETE", ""), ("POST", "/test")])
def test_recovered_barrier_blocks_real_provider_management_before_mutation(tmp_path, method, suffix):
    from apps.aiops_dsh_runtime.model_provider_http import ModelProviderHTTPAdapter
    from apps.aiops_dsh_runtime.model_provider_targets import ApprovedModelTargets
    from tests.model_provider_support import build_test_model_provider
    from test_runtime_model_provider_http import TARGET
    key = tmp_path / "fixture-key"
    key.write_bytes(b"k" * 32)
    store = setup(tmp_path)
    owner = build_test_model_provider(store.db_path, key)
    saved = owner.save({"endpoint": TARGET["endpoint"], "endpoint_scope": "external",
        "model": "synthetic", "timeout_seconds": 120, "api_key": "synthetic-only-key"}, actor_id="fixture-admin")
    service = runtime(store)
    value = value_for(service)
    reserve(store, value, "attempting")
    service.close()
    cold = runtime(setup(tmp_path))
    adapter = ModelProviderHTTPAdapter(owner, management_guard=cold.management_guard,
        start_management_task=cold.start_management_task, runtime_state=cold.runtime_state,
        activate=cold.activate, deactivate=cold.deactivate, approved_targets=ApprovedModelTargets([TARGET]),
        probe=lambda *_args: pytest.fail("Recovered barrier must prevent a probe"))
    before = owner.detail()
    payload = {"actor_id": "fixture-admin", "operation_id": "admin-change",
               "expected_revision": saved["configuration_revision"]}
    if method == "PUT":
        payload.update(endpoint=TARGET["endpoint"], endpoint_scope="external", model="other",
                       timeout_seconds=120, api_key="synthetic-only-new-key")
    status, response = adapter.dispatch(method, "/internal/v1/model-provider" + suffix, payload, role="gateway")
    assert status == 409 and response["error"]["code"] == "runtime_busy"
    assert owner.detail() == before and cold.adapter.changes == cold.adapter.dispatched == []
    assert owner.verification_operation("admin-change") is None
    cold.close()
