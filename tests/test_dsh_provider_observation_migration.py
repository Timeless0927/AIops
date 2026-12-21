"""Forward Runtime v8, with original 1..7 SQL and actual owned SQLite rollback."""
import sqlite3

import pytest

from apps.aiops_dsh_runtime.input_delivery import ImageDeliveryReceipts
from apps.aiops_dsh_runtime.model_provider_repository import ModelProviderRepository, _MIGRATIONS, migrate


def prior_database(tmp_path):
    path = tmp_path / "pre8.db"
    # Actual historical migration chain, not a newly invented version-8 oracle.
    migrate(path, _MIGRATIONS[:7])
    deliveries = ImageDeliveryReceipts(path)
    legacy = {"operation_id": "legacy", "model_revision": "old", "profile_digest": "p", "runtime_epoch": "old"}
    deliveries.reserve("native:legacy", legacy, -1, 1)
    modern = {**legacy, "operation_id": "modern", "child_generation": "old-child",
              "capacity_class": "interactive", "request_digest": "a" * 64}
    deliveries.reserve("native:modern", modern, -1, 0)
    deliveries.mark_attempting({**modern, "native_id": "native:modern"})
    with sqlite3.connect(path) as conn:
        before = conn.execute("SELECT * FROM runtime_input_delivery ORDER BY operation_id").fetchall()
        assert conn.execute("SELECT version FROM model_provider_schema_migrations ORDER BY version").fetchall() == [
            (v,) for v in range(1, 8)]
    return path, before


def test_pre8_rows_are_preserved_without_inventing_sequence_or_applied_proof(tmp_path):
    path, before = prior_database(tmp_path)
    ModelProviderRepository(path)
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT * FROM runtime_input_delivery ORDER BY operation_id").fetchall() == [
            (*row, None, None, None) for row in before]
        assert conn.execute("SELECT last_seq FROM model_provider_admission_counter").fetchall() == [(0,)]
        assert conn.execute("SELECT * FROM model_provider_failure_cutoffs").fetchall() == []
        assert conn.execute("SELECT version FROM model_provider_schema_migrations ORDER BY version").fetchall() == [
            (v,) for v in range(1, 10)]
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert len(ImageDeliveryReceipts(path).recover_pending()) == 2
    ModelProviderRepository(path)
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT count(*) FROM model_provider_schema_migrations").fetchone() == (9,)
        assert conn.execute("SELECT * FROM runtime_input_delivery ORDER BY operation_id").fetchall() == [
            (*row, None, None, None) for row in before]


def test_failed_forward_migration_rolls_back_columns_index_counter_and_registration(tmp_path):
    path, before = prior_database(tmp_path)
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE model_provider_failure_cutoffs(existing TEXT)")
    with pytest.raises(sqlite3.OperationalError, match="already exists"):
        ModelProviderRepository(path)
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT * FROM runtime_input_delivery ORDER BY operation_id").fetchall() == before
        assert conn.execute("SELECT name FROM sqlite_master WHERE name IN "
                            "('model_provider_admission_counter','runtime_input_delivery_provider_seq')").fetchall() == []
        assert conn.execute("SELECT version FROM model_provider_schema_migrations ORDER BY version").fetchall() == [
            (v,) for v in range(1, 8)]
        conn.execute("DROP TABLE model_provider_failure_cutoffs")
    ModelProviderRepository(path)
    assert ImageDeliveryReceipts(path).lookup_operation("modern")["provider_admission_seq"] is None


def test_fresh_database_registers_exactly_versions_one_through_nine(tmp_path):
    path = tmp_path / "fresh.db"
    ModelProviderRepository(path)
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT version FROM model_provider_schema_migrations ORDER BY version").fetchall() == [
            (v,) for v in range(1, 10)]
        assert conn.execute("SELECT * FROM runtime_input_delivery").fetchall() == []
        assert conn.execute("SELECT * FROM model_provider_admission_counter").fetchall() == [(1, 0)]
