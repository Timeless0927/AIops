"""Cold recovery observes durable input facts; no SDK, transport or replay."""
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from apps.aiops_dsh_runtime.input_delivery import ImageDeliveryConflict
from test_dsh_input_delivery import (
    COMPLETE, execution_input, input_terminal, owner, parent_proof, receipt_input, receipts, terminal,
)


@pytest.mark.parametrize("dispatch", ["reserved", "attempting", "accepted"])
def test_cold_pending_keeps_original_class_epoch_identity_and_native(dispatch, tmp_path):
    store = receipts(tmp_path)
    value = execution_input(capacity_class="alert")
    identity = owner(value)
    store.reserve("native-1", value, -1, 0)
    if dispatch != "reserved":
        store.mark_attempting(identity)
    if dispatch == "accepted":
        store.mark_accepted(identity)
    cold = receipts(tmp_path)
    before = cold.db_path.read_bytes()
    for _ in range(2):
        pending, = cold.recover_pending()
        assert pending["outcome"] == "unknown" and pending["persisted_outcome"] == "pending"
        assert pending["dispatch_state"] == dispatch and pending["capacity_class"] == "alert"
        assert pending["runtime_epoch"] == "dispatch-epoch" and pending["child_generation"] == "child-1"
        assert pending["operation_id"] == "input-1" and pending["native_id"] == "native-1"
        assert cold.project("native-1", input_terminal(value))["state"] == "unknown"
    assert cold.db_path.read_bytes() == before
    with pytest.raises(ImageDeliveryConflict, match="input_in_progress"):
        cold.reserve("native-1", execution_input("new-op", runtime_epoch="new-epoch"), -1, 0)
    with pytest.raises(ImageDeliveryConflict, match="idempotency_conflict"):
        cold.reserve("native-2", execution_input(runtime_epoch="new-epoch"), -1, 0)
    with pytest.raises(ImageDeliveryConflict, match="execution_not_quiesced"):
        cold.mark_quiesced(identity, fenced=True)


def test_definite_busy_refusal_has_no_sequences_and_does_not_occupy_native(tmp_path):
    store = receipts(tmp_path)
    busy = execution_input(child_generation=None)
    store.reserve("native-1", execution_input("running"), -1, 0)
    store.mark_not_dispatched("native-1", busy, "runtime_busy")
    store.mark_not_dispatched("native-1", busy, "runtime_busy")
    cold = receipts(tmp_path)
    fact = cold.get(owner(busy))
    assert (fact["dispatch_state"], fact["outcome"], fact["quiesced"], fact["error_code"]) == (
        "not_dispatched", "failed", 1, "runtime_busy")
    assert all(fact[k] is None for k in ("before_seq", "child_generation", "input_seq", "turn_start_seq", "turn_end_seq"))
    assert [row["operation_id"] for row in cold.recover_pending()] == ["running"]
    with pytest.raises(ImageDeliveryConflict):
        cold.reserve("native-2", execution_input(), -1, 0)
    for action in (lambda: cold.mark_attempting(owner(busy)), lambda: cold.mark_accepted(owner(busy)),
                   lambda: cold.mark_not_dispatched("native-1", busy, "different")):
        with pytest.raises(ImageDeliveryConflict):
            action()


@pytest.mark.parametrize("dispatch", ["reserved", "attempting", "accepted"])
def test_only_fenced_pre_attempt_reservation_can_be_not_dispatched(tmp_path, dispatch):
    store = receipts(tmp_path)
    store.reserve("native-1", execution_input(), -1, 0)
    if dispatch != "reserved":
        store.mark_attempting(owner())
    if dispatch == "accepted":
        store.mark_accepted(owner())
    cold = receipts(tmp_path)
    with pytest.raises(ImageDeliveryConflict, match="dispatch_may_have_started"):
        cold.mark_not_dispatched("native-1", execution_input(), "initialization_failed")
    if dispatch == "reserved":
        cold.mark_not_dispatched("native-1", execution_input(), "initialization_failed", fenced=True)
        assert cold.recover_pending() == []
        assert not cold.unresolved("native-1")
    else:
        with pytest.raises(ImageDeliveryConflict, match="dispatch_may_have_started"):
            cold.mark_not_dispatched("native-1", execution_input(), "initialization_failed", fenced=True)
        assert cold.unresolved("native-1")


@pytest.mark.parametrize("execution", ["failed", "interrupted"])
def test_exact_failed_parent_can_settle_but_needs_fence(tmp_path, execution):
    store = receipts(tmp_path)
    store.reserve("native-1", execution_input(), -1, 0)
    store.mark_attempting(owner())  # ACK may have been lost.
    native = input_terminal(execution=execution)
    store.freeze("native-1", "input-1", native, {"state": "failed", "error_code": "model_failed"},
                 identity=owner(), parent=parent_proof(failed=1))
    cold = receipts(tmp_path)
    assert cold.recover_pending()[0]["outcome"] == "unknown"
    assert cold.project("native-1", native)["state"] == "unknown"
    cold.mark_quiesced(owner(), fenced=True)
    assert not cold.unresolved("native-1")
    assert cold.project("native-1", native)["state"] == "failed"


def test_unknown_parent_cannot_release_but_exact_later_proof_can_settle(tmp_path):
    store = receipts(tmp_path)
    store.reserve("native-1", execution_input(), -1, 0)
    store.mark_attempting(owner())
    native = input_terminal()
    store.freeze("native-1", "input-1", native, {"state": "unknown", "error_code": None}, identity=owner())
    cold = receipts(tmp_path)
    with pytest.raises(ImageDeliveryConflict):
        cold.mark_quiesced(owner(), fenced=True)
    assert cold.unresolved("native-1")
    cold.freeze("native-1", "input-1", native, COMPLETE, identity=owner(), parent=parent_proof())
    assert cold.unresolved("native-1")
    cold.mark_quiesced(owner(), fenced=True)
    assert cold.project("native-1", native)["state"] == "complete"


def test_legacy_unknown_is_global_and_never_assigned_a_class(tmp_path):
    store = receipts(tmp_path)
    store.reserve("native-1", receipt_input(), -1, 1)
    store.freeze("native-1", "image-1", terminal(), {"state": "unknown", "error_code": None})
    cold = receipts(tmp_path)
    pending, = cold.recover_pending()
    assert pending["capacity_class"] is None and pending["child_generation"] is None and pending["legacy"] == 1
    with pytest.raises(ImageDeliveryConflict):
        cold.mark_quiesced(owner(receipt_input()), fenced=True)
    assert cold.project("native-1", terminal())["state"] == "unknown"


def test_simultaneous_reservations_have_one_native_owner_and_keep_rejected_op_free(tmp_path):
    store = receipts(tmp_path)
    barrier = Barrier(2)
    def reserve(operation):
        barrier.wait(timeout=3)
        try:
            store.reserve("native-1", execution_input(operation), -1, 0)
            return operation, "reserved"
        except ImageDeliveryConflict as exc:
            return operation, str(exc)
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(reserve, ["first", "second"]))
    assert sorted(result for _, result in results) == ["input_in_progress", "reserved"]
    loser = next(operation for operation, result in results if result == "input_in_progress")
    assert len(receipts(tmp_path).recover_pending()) == 1
    store.reserve("native-2", execution_input(loser), -1, 0)
    assert len(store.recover_pending()) == 2


def test_failed_parent_commit_leaves_no_partial_proof_or_release(tmp_path):
    store = receipts(tmp_path)
    store.reserve("native-1", execution_input(), -1, 0)
    store.mark_attempting(owner())
    with sqlite3.connect(store.db_path) as connection:
        connection.execute("""CREATE TRIGGER fail_parent BEFORE UPDATE ON runtime_input_delivery
                              BEGIN SELECT RAISE(ABORT, 'controlled parent failure'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="controlled parent failure"):
        store.freeze("native-1", "input-1", input_terminal(), COMPLETE, identity=owner(), parent=parent_proof())
    cold = receipts(tmp_path)
    fact = cold.get(owner())
    assert fact["outcome"] == "pending" and fact["parent_admitted"] is None and fact["input_seq"] is None
    assert cold.unresolved("native-1")


def test_settlement_retry_cannot_replace_frozen_native_sequence(tmp_path):
    store = receipts(tmp_path)
    store.reserve("native-1", execution_input(), -1, 0)
    store.mark_attempting(owner())
    store.freeze("native-1", "input-1", input_terminal(), {"state": "unknown", "error_code": None}, identity=owner())
    with pytest.raises(ImageDeliveryConflict):
        store.freeze("native-1", "input-1", input_terminal(turn_end_seq=4), COMPLETE,
                     identity=owner(), parent=parent_proof())
    assert store.get(owner())["turn_end_seq"] == 3
    assert store.get(owner())["outcome"] == "unknown"


def test_prior_success_never_overrides_newer_unknown_or_another_input(tmp_path):
    store = receipts(tmp_path)
    store.reserve("native-1", execution_input(), -1, 0)
    store.mark_attempting(owner())
    store.freeze("native-1", "input-1", input_terminal(), COMPLETE, identity=owner(), parent=parent_proof())
    store.mark_quiesced(owner(), fenced=True)
    value = execution_input("next-input", child_generation="next-child")
    store.reserve("native-1", value, 3, 0)
    cold = receipts(tmp_path)
    assert cold.pending_after("native-1", 3)
    assert cold.project("native-1", input_terminal())["state"] == "complete"
    assert cold.project("native-1", input_terminal(value))["state"] == "unknown"
    assert [row["operation_id"] for row in cold.recover_pending()] == ["next-input"]


def test_failed_fence_commit_cannot_release_complete_record(tmp_path):
    store = receipts(tmp_path)
    store.reserve("native-1", execution_input(), -1, 0)
    store.mark_attempting(owner())
    store.freeze("native-1", "input-1", input_terminal(), COMPLETE, identity=owner(), parent=parent_proof())
    with sqlite3.connect(store.db_path) as connection:
        connection.execute("""CREATE TRIGGER fail_fence BEFORE UPDATE ON runtime_input_delivery
                              BEGIN SELECT RAISE(ABORT, 'controlled fence failure'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="controlled fence failure"):
        store.mark_quiesced(owner(), fenced=True)
    cold = receipts(tmp_path)
    assert cold.get(owner())["outcome"] == "complete" and cold.get(owner())["quiesced"] == 0
    assert cold.unresolved("native-1")
    assert cold.project("native-1", input_terminal())["state"] == "unknown"
