"""Synthetic parent facts exercise the public owners; no SDK/child proof is claimed."""
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from aiops.contracts.dsh_model_provider import VerificationResult
from apps.aiops_dsh_runtime.input_delivery import ImageDeliveryConflict, ImageDeliveryReceipts
from apps.aiops_dsh_runtime.model_provider_repository import ModelProviderRepository, RepositoryConflict
from tests.model_provider_support import build_test_model_provider

PAYLOAD = {"endpoint": "https://models.example.test/v1", "endpoint_scope": "external",
           "model": "synthetic", "timeout_seconds": 30, "api_key": "synthetic-only"}


@pytest.fixture
def owners(tmp_path):
    key = tmp_path / "key"
    key.write_bytes(b"k" * 32)
    clock = [100.0]
    owner = build_test_model_provider(tmp_path / "provider.db", key, clock=lambda: clock[0])
    revision = owner.save(PAYLOAD, actor_id="admin")["configuration_revision"]
    verify(owner, revision, "initial")
    return owner, ModelProviderRepository(owner.db_path), ImageDeliveryReceipts(owner.db_path), revision, clock


def verify(owner, revision, operation):
    owner.start_verification(expected_revision=revision, actor_id="admin", operation_id=operation)
    assert owner.run_verification_once(
        lambda *_: VerificationResult.succeeded(latency_ms=1, provider_summary="synthetic"))


def reserve(owners, operation, **changes):
    owner, repository, deliveries, revision, _ = owners
    identity = {"operation_id": operation, "native_id": "native:" + operation, "runtime_epoch": "epoch",
                "capacity_class": "interactive", "child_generation": "child:" + operation,
                "model_revision": revision, "profile_digest": "profile", "request_digest": "a" * 64}
    identity.update(changes)
    deliveries.reserve(identity["native_id"], identity, -1, 0, provider=repository)
    return identity


def freeze(owners, delivery_identity, reason=None, **parent_changes):
    deliveries = owners[2]
    identity = delivery_identity
    deliveries.mark_attempting(identity)
    deliveries.mark_accepted(identity)
    native = {"native_id": identity["native_id"], "input_operation_id": identity["operation_id"],
              "model_revision": identity["model_revision"], "input_profile_digest": identity["profile_digest"],
              "input_runtime_epoch": identity["runtime_epoch"], "image_count": 0,
              "input_seq": 0, "turn_start_seq": 1, "turn_end_seq": 2,
              "execution": "completed" if reason is None else "failed"}
    parent = {"identity": identity, "admitted": 3, "settled": 3, "pending": 0,
              "failed": 0 if reason is None else 1, "reason_code": reason, **parent_changes}
    deliveries.freeze(identity["native_id"], identity["operation_id"], native,
                      {"state": "complete" if reason is None else "failed", "error_code": reason},
                      identity=identity, parent=parent)


def durable_state(owners):
    owner, _, deliveries, _, _ = owners
    with sqlite3.connect(owner.db_path) as conn:
        tables = ("model_provider_availability", "model_provider_verifications", "model_provider_failure_cutoffs")
        return {table: conn.execute("SELECT * FROM " + table).fetchall() for table in tables} | {
            "deliveries": [deliveries.lookup_operation(op) for op in ("A", "B")]
        }


@pytest.mark.parametrize("failure,success", [("A", "B"), ("B", "A")])
def test_failure_frontier_includes_every_already_admitted_operation(owners, failure, success):
    owner, _, deliveries, revision, clock = owners
    identities = {name: reserve(owners, name) for name in ("A", "B")}
    assert [deliveries.get(identities[name])["provider_admission_seq"] for name in ("A", "B")] == [1, 2]
    freeze(owners, identities[failure], "timeout")
    freeze(owners, identities[success])
    assert owner.record_input_result(deliveries, identities[failure])
    before = owner.detail()
    clock[0] += 1
    assert owner.record_input_result(deliveries, identities[success])
    assert owner.detail() == before
    with sqlite3.connect(owner.db_path) as conn:
        assert conn.execute("SELECT admission_seq FROM model_provider_failure_cutoffs WHERE revision=?",
                            (revision,)).fetchone() == (2,)
    for identity in identities.values():
        assert deliveries.get(identity)["provider_applied"] == 1
        assert deliveries.get(identity)["quiesced"] == 0
        assert deliveries.unresolved(identity["native_id"])
    later = reserve(owners, "C")
    freeze(owners, later)
    assert owner.record_input_result(deliveries, later)
    assert owner.detail()["readiness"] == "ready"


@pytest.mark.parametrize("reason", ["authentication_failed", "provider_rejected"])
def test_business_success_cannot_restore_invalid_verification(owners, reason):
    owner, _, deliveries, revision, _ = owners
    first = reserve(owners, "A")
    freeze(owners, first, reason)
    owner.record_input_result(deliveries, first)
    assert owner.detail()["verification"]["state"] == "failed"
    second = reserve(owners, "B")
    freeze(owners, second)
    before = owner.detail()
    owner.record_input_result(deliveries, second)
    assert owner.detail() == before
    verify(owner, revision, "explicit-recovery")
    assert owner.detail()["readiness"] == "ready"


def test_fresh_success_cannot_bypass_failed_explicit_retest(owners):
    owner, _, deliveries, revision, _ = owners
    owner.start_verification(expected_revision=revision, actor_id="admin", operation_id="retest")
    owner.run_verification_once(lambda *_: VerificationResult.failed("timeout"))
    identity = reserve(owners, "A")
    freeze(owners, identity)
    before = owner.detail()
    owner.record_input_result(deliveries, identity)
    assert owner.detail() == before


def test_duplicate_reopen_and_changed_reason_cannot_reapply_original_failure(owners, tmp_path):
    owner, _, deliveries, revision, clock = owners
    identity = reserve(owners, "A")
    freeze(owners, identity, "timeout")
    owner.record_input_result(deliveries, identity)
    later = reserve(owners, "B")
    freeze(owners, later)
    owner.record_input_result(deliveries, later)
    before = durable_state(owners)
    clock[0] += 10
    reopened = build_test_model_provider(owner.db_path, tmp_path / "key", clock=lambda: clock[0])
    assert reopened.record_input_result(ImageDeliveryReceipts(owner.db_path), identity)
    assert durable_state(owners) == before
    with pytest.raises(TypeError):
        reopened.record_input_result(deliveries, identity, reason_code="authentication_failed")
    with pytest.raises(ImageDeliveryConflict):
        freeze(owners, identity, "authentication_failed")
    assert durable_state(owners) == before
    assert reopened.provider_for_new_job().revision == revision


@pytest.mark.parametrize("field,value", [("operation_id", "missing"), ("native_id", "wrong"),
    ("child_generation", "wrong"), ("request_digest", "b" * 64), ("runtime_epoch", "old"),
    ("model_revision", "old"), ("profile_digest", "wrong"), ("capacity_class", "alert")])
def test_wrong_frozen_identity_never_changes_provider(owners, field, value):
    owner, _, deliveries, _, _ = owners
    identity = reserve(owners, "A")
    freeze(owners, identity, "timeout")
    before = durable_state(owners)
    with pytest.raises(ImageDeliveryConflict):
        owner.record_input_result(deliveries, {**identity, field: value})
    assert durable_state(owners) == before


@pytest.mark.parametrize("delta", [{"admitted": 0}, {"settled": 2}, {"pending": 1},
    {"failed": 1}, {"admitted": True}, {"reason_code": "timeout"}, {"identity": {}}])
def test_incomplete_or_inconsistent_aggregate_never_becomes_applyable(owners, delta):
    owner, _, deliveries, _, _ = owners
    identity = reserve(owners, "A")
    with pytest.raises(ImageDeliveryConflict):
        freeze(owners, identity, **delta)
    assert deliveries.get(identity)["outcome"] == "pending"
    with pytest.raises(ImageDeliveryConflict):
        owner.record_input_result(deliveries, identity)
    assert owner.detail()["readiness"] == "ready"


def test_missing_identity_and_unsequenced_historical_fact_do_not_fall_back(owners):
    owner, _, deliveries, revision, _ = owners
    identity = reserve(owners, "A")
    with pytest.raises(ImageDeliveryConflict):
        owner.record_input_result(deliveries, None)
    with pytest.raises(ImageDeliveryConflict):
        owner.record_input_result(deliveries, identity)
    unsequenced = {**identity, "operation_id": "old", "native_id": "native:old"}
    deliveries.reserve(unsequenced["native_id"], unsequenced, -1, 0)
    freeze(owners, unsequenced)
    with pytest.raises(ImageDeliveryConflict):
        owner.record_input_result(deliveries, unsequenced)
    assert owner.provider_for_new_job().revision == revision


def test_stale_revision_is_not_applied_and_global_sequence_survives_revision_change(owners):
    owner, _, deliveries, revision, _ = owners
    old = reserve(owners, "A")
    freeze(owners, old, "authentication_failed")
    current = owner.save(PAYLOAD, actor_id="admin", expected_revision=revision)["configuration_revision"]
    verify(owner, current, "current")
    before = durable_state(owners)
    assert owner.record_input_result(deliveries, old) is False
    assert durable_state(owners) == before
    fresh = reserve(owners, "B", model_revision=current)
    assert deliveries.get(fresh)["provider_admission_seq"] == 2
    with pytest.raises(RepositoryConflict):
        reserve(owners, "stale")


@pytest.mark.parametrize("table,event", [("model_provider_failure_cutoffs", "INSERT"),
    ("model_provider_verifications", "UPDATE"), ("model_provider_availability", "INSERT"),
    ("runtime_input_delivery", "UPDATE OF provider_applied")])
def test_apply_failure_rolls_back_every_owner_then_reconciles_without_model_io(owners, tmp_path, table, event):
    owner, _, deliveries, _, _ = owners
    identity = reserve(owners, "A")
    freeze(owners, identity, "authentication_failed")
    before = durable_state(owners)
    with sqlite3.connect(owner.db_path) as conn:
        conn.execute(f"CREATE TRIGGER fail_apply BEFORE {event} ON {table} "
                     "BEGIN SELECT RAISE(ABORT,'synthetic apply failure'); END")
    with pytest.raises(sqlite3.IntegrityError, match="synthetic apply failure"):
        owner.record_input_result(deliveries, identity)
    assert durable_state(owners) == before
    assert deliveries.get(identity)["outcome"] == "failed"
    assert deliveries.get(identity)["provider_applied"] == 0
    with pytest.raises(ImageDeliveryConflict, match="execution_not_quiesced"):
        deliveries.mark_quiesced(identity, fenced=True)
    assert deliveries.unresolved(identity["native_id"])
    with sqlite3.connect(owner.db_path) as conn:
        conn.execute("DROP TRIGGER fail_apply")
    reopened = build_test_model_provider(owner.db_path, tmp_path / "key", clock=lambda: 101)
    assert reopened.record_input_result(ImageDeliveryReceipts(owner.db_path), identity)
    assert reopened.detail()["verification"]["state"] == "failed"
    assert deliveries.get(identity)["provider_applied"] == 1
    assert deliveries.get(identity)["quiesced"] == 0
    assert deliveries.recover_pending()[0]["persisted_outcome"] == "failed"


def test_reserve_failure_rolls_back_counter_and_parent_together(owners):
    owner, _, deliveries, _, _ = owners
    identity = reserve(owners, "A")
    with pytest.raises(ImageDeliveryConflict):
        reserve(owners, "B", native_id=identity["native_id"])
    with sqlite3.connect(owner.db_path) as conn:
        conn.execute("CREATE TRIGGER fail_reserve BEFORE INSERT ON runtime_input_delivery "
                     "BEGIN SELECT RAISE(ABORT,'reserve failed'); END")
    with pytest.raises(sqlite3.IntegrityError):
        reserve(owners, "C")
    with sqlite3.connect(owner.db_path) as conn:
        assert conn.execute("SELECT last_seq FROM model_provider_admission_counter").fetchone() == (1,)
        conn.execute("DROP TRIGGER fail_reserve")
    next_identity = reserve(owners, "D")
    assert deliveries.get(next_identity)["provider_admission_seq"] == 2
    assert deliveries.lookup_operation("B") is None and deliveries.lookup_operation("C") is None


def test_two_repository_instances_allocate_one_global_durable_sequence(owners):
    owner, _, deliveries, _, _ = owners
    barrier = Barrier(2)

    def concurrent_reserve(number):
        other = (owner, ModelProviderRepository(owner.db_path), ImageDeliveryReceipts(owner.db_path), owners[3], owners[4])
        barrier.wait(timeout=5)
        return reserve(other, str(number))

    with ThreadPoolExecutor(max_workers=2) as pool:
        identities = list(pool.map(concurrent_reserve, (1, 2)))
    assert sorted(deliveries.get(identity)["provider_admission_seq"] for identity in identities) == [1, 2]
    reopened = (owner, ModelProviderRepository(owner.db_path), deliveries, owners[3], owners[4])
    after_restart = reserve(reopened, "after-restart")
    assert deliveries.get(after_restart)["provider_admission_seq"] == 3


def test_mismatched_database_seam_rejects_before_either_owner_changes(owners, tmp_path):
    owner, repository, _, _, _ = owners
    other = ImageDeliveryReceipts(tmp_path / "other.db")
    with pytest.raises(RepositoryConflict, match="delivery_database_mismatch"):
        owner.record_input_result(other, {})
    with pytest.raises(RepositoryConflict, match="delivery_database_mismatch"):
        other.reserve("native", {"operation_id": "A", "runtime_epoch": "epoch", "model_revision": owners[3],
            "profile_digest": "profile", "capacity_class": "interactive", "child_generation": "child",
            "request_digest": "a" * 64}, -1, 0, provider=repository)
    assert not (tmp_path / "other.db").exists()


@pytest.mark.parametrize("reason", ["unrecognized", 42, ""])
def test_invalid_aggregate_reason_is_rejected_without_normalizing_new_proof(owners, reason):
    identity = reserve(owners, "A")
    with pytest.raises(ImageDeliveryConflict, match="parent_incomplete"):
        freeze(owners, identity, reason)
    assert owners[2].get(identity)["outcome"] == "pending"
