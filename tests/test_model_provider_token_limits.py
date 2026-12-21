"""Revision limits survive actual SQLite upgrades, frozen reads and replay."""

import hashlib
import json
import sqlite3

import pytest

from aiops.contracts.dsh_model_provider import ModelProviderError, VerificationResult
from apps.aiops_dsh_runtime.model_provider_crypto import CredentialCipher
from tests.model_provider_support import build_test_model_provider

PAYLOAD = {"endpoint": "https://models.example.test/v1", "endpoint_scope": "external", "model": "ops-model",
           "timeout_seconds": 30, "api_key": "synthetic-fixture-only"}


def owner(tmp_path):
    key = tmp_path / "key"
    key.write_bytes(b"k" * 32)
    return build_test_model_provider(tmp_path / "provider.db", key, clock=lambda: 100)


def test_limits_freeze_with_revision_and_ready_status_follows_current_verified_revision(tmp_path):
    configuration = owner(tmp_path)
    first = configuration.save({**PAYLOAD, "context_window_tokens": 1048576, "max_output_tokens": 8192},
                               actor_id="admin")["configuration_revision"]
    assert "context_window_tokens" not in configuration.public_status()
    configuration.start_verification(expected_revision=first, actor_id="admin", operation_id="verify")
    configuration.run_verification_once(lambda *_: VerificationResult.succeeded(latency_ms=1, provider_summary="fixture"))
    assert configuration.public_status()["context_window_tokens"] == 1048576
    frozen = configuration.provider_for_new_job()
    second = configuration.save(PAYLOAD, actor_id="admin", expected_revision=first)["configuration_revision"]
    assert "context_window_tokens" not in configuration.public_status()
    assert (frozen.context_window_tokens, frozen.max_output_tokens) == (1048576, 8192)
    assert configuration.provider_for_revision(first) == frozen
    assert configuration.provider_for_revision(second).context_window_tokens == 1048576
    assert configuration.provider_for_revision(second).max_output_tokens == 8192
    reset = configuration.save({**PAYLOAD, "context_window_tokens": 65536, "max_output_tokens": 4096},
                               actor_id="admin", expected_revision=second)["configuration_revision"]
    assert configuration.provider_for_revision(reset).context_window_tokens == 65536
    assert configuration.provider_for_revision(reset).max_output_tokens == 4096


def test_limit_inheritance_replay_uses_expected_revision_after_delete_and_recreate(tmp_path):
    configuration = owner(tmp_path)
    first = configuration.save({**PAYLOAD, "context_window_tokens": 1048576, "max_output_tokens": 8192},
                               actor_id="admin", operation_id="first")
    first_revision = first["configuration_revision"]
    second = configuration.save(PAYLOAD, actor_id="admin", expected_revision=first_revision,
                                operation_id="second")
    second_revision = second["configuration_revision"]
    assert (configuration.provider_for_revision(second_revision).context_window_tokens,
            configuration.provider_for_revision(second_revision).max_output_tokens) == (1048576, 8192)
    configuration.delete(expected_revision=second_revision, operation_id="delete")
    recreated = configuration.save(PAYLOAD, actor_id="admin", operation_id="recreated")
    assert (recreated["configuration"]["context_window_tokens"],
            recreated["configuration"]["max_output_tokens"]) == (65536, 4096)
    assert configuration.mutation_replay("save", {**PAYLOAD, "expected_revision": first_revision,
                                                    "operation_id": "second"}) is True
    assert configuration.save(PAYLOAD, actor_id="admin", expected_revision=first_revision,
                              operation_id="second")["configuration_revision"] == recreated["configuration_revision"]
    with pytest.raises(ModelProviderError) as error:
        configuration.save(PAYLOAD, actor_id="admin", expected_revision=first_revision,
                           operation_id="stale-update")
    assert error.value.code == "revision_conflict"


def test_partial_limits_inherit_independently_and_validate_combined_values(tmp_path):
    configuration = owner(tmp_path)
    first = configuration.save({**PAYLOAD, "context_window_tokens": 1048576, "max_output_tokens": 16384},
                               actor_id="admin")["configuration_revision"]
    with pytest.raises(ModelProviderError) as error:
        configuration.save({**PAYLOAD, "context_window_tokens": 8192}, actor_id="admin", expected_revision=first)
    assert error.value.code == "invalid_configuration"
    second = configuration.save({**PAYLOAD, "max_output_tokens": 8192}, actor_id="admin",
                                expected_revision=first)["configuration"]
    assert (second["context_window_tokens"], second["max_output_tokens"]) == (1048576, 8192)


@pytest.mark.parametrize("limits", [
    {"context_window_tokens": True}, {"context_window_tokens": 8191}, {"context_window_tokens": 1048577},
    {"context_window_tokens": "65536"}, {"context_window_tokens": 65536.0},
    {"max_output_tokens": False}, {"max_output_tokens": 0}, {"max_output_tokens": -1},
    {"context_window_tokens": 8192, "max_output_tokens": 8193}, {"max_output_tokens": "4096"},
])
def test_invalid_token_limits_never_create_revision(tmp_path, limits):
    configuration = owner(tmp_path)
    with pytest.raises(ModelProviderError) as error:
        configuration.save({**PAYLOAD, **limits}, actor_id="admin")
    assert error.value.code == "invalid_configuration"
    assert configuration.detail()["configuration_revision"] is None
    with sqlite3.connect(configuration.db_path) as conn:
        assert conn.execute("SELECT count(*) FROM model_provider_revisions").fetchone()[0] == 0


@pytest.mark.parametrize("window,output", [(8192, 1), (8192, 8192), (1048576, 1048576)])
def test_token_limit_boundaries_persist_through_public_revision_interface(tmp_path, window, output):
    configuration = owner(tmp_path)
    revision = configuration.save({**PAYLOAD, "context_window_tokens": window, "max_output_tokens": output},
                                  actor_id="admin")["configuration_revision"]
    frozen = configuration.provider_for_revision(revision)
    assert (frozen.context_window_tokens, frozen.max_output_tokens) == (window, output)


def test_existing_database_migration_preserves_ready_revision_credential_and_old_mutation_replay(tmp_path):
    path = tmp_path / "provider.db"
    ciphertext = CredentialCipher(b"k" * 32, nonce_source=lambda size: b"n" * size).encrypt(PAYLOAD["api_key"])
    # Fixed pre-S2 schema, not the new repository's own schema used as its oracle.
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            CREATE TABLE model_provider_schema_migrations(version INTEGER PRIMARY KEY, applied_at REAL NOT NULL);
            INSERT INTO model_provider_schema_migrations VALUES (1,1),(2,1),(3,1),(4,1),(5,1);
            CREATE TABLE model_provider_revisions (
                revision TEXT PRIMARY KEY, endpoint TEXT NOT NULL, endpoint_scope TEXT NOT NULL, model TEXT NOT NULL,
                timeout_seconds INTEGER NOT NULL, credential_ciphertext TEXT NOT NULL, actor_id TEXT NOT NULL,
                created_at REAL NOT NULL, image_input_supported INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE model_provider_state(singleton INTEGER PRIMARY KEY, current_revision TEXT REFERENCES model_provider_revisions(revision));
            CREATE TABLE model_provider_verifications (
                operation_id TEXT PRIMARY KEY, revision TEXT REFERENCES model_provider_revisions(revision), nonce TEXT,
                state TEXT, reason_code TEXT, actor_id TEXT, attempt_count INTEGER DEFAULT 0, lease_until REAL,
                checked_at REAL, latency_ms INTEGER, provider_summary TEXT, created_at REAL, updated_at REAL);
            CREATE TABLE model_provider_availability (
                singleton INTEGER PRIMARY KEY, revision TEXT REFERENCES model_provider_revisions(revision), state TEXT,
                observed_at REAL, reason_code TEXT);
            CREATE TABLE model_provider_mutations (
                operation_id TEXT PRIMARY KEY, action TEXT, mutation_hash TEXT, result_revision TEXT, created_at REAL);
            CREATE TABLE runtime_image_delivery (
                operation_id TEXT PRIMARY KEY, native_id TEXT NOT NULL, model_revision TEXT NOT NULL,
                profile_digest TEXT NOT NULL, runtime_epoch TEXT NOT NULL,
                before_seq INTEGER NOT NULL CHECK (before_seq >= -1),
                image_count INTEGER NOT NULL CHECK (image_count > 0),
                input_seq INTEGER, turn_start_seq INTEGER, turn_end_seq INTEGER,
                state TEXT NOT NULL CHECK (state IN ('reserved','complete','failed','unknown')), error_code TEXT,
                CHECK (state = 'reserved' OR (input_seq IS NOT NULL AND turn_start_seq IS NOT NULL AND turn_end_seq IS NOT NULL
                    AND input_seq > before_seq AND turn_start_seq > before_seq
                    AND turn_end_seq > input_seq AND turn_end_seq > turn_start_seq)),
                CHECK (state != 'complete' OR error_code IS NULL)
            );
            CREATE INDEX runtime_image_delivery_native ON runtime_image_delivery(native_id,state);
            INSERT INTO model_provider_state VALUES(1,'old-revision');
            INSERT INTO model_provider_verifications VALUES('old-verify','old-revision','nonce','verified',NULL,'admin',1,NULL,10,1,'fixture',10,10);
            INSERT INTO model_provider_availability VALUES(1,'old-revision','available',10,NULL);
        """)
        conn.execute("INSERT INTO model_provider_revisions VALUES(?,?,?,?,?,?,?,?,?)", (
            "old-revision", PAYLOAD["endpoint"], PAYLOAD["endpoint_scope"], PAYLOAD["model"], 30, ciphertext, "admin", 10, 0))
        old_hash = hashlib.sha256(json.dumps({"action": "save", **PAYLOAD, "image_input_supported": False,
                                             "expected_revision": None}, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        conn.execute("INSERT INTO model_provider_mutations VALUES('old-save','save',?,'old-revision',10)", (old_hash,))
        before = conn.execute("SELECT * FROM model_provider_revisions").fetchone()
    configuration = owner(tmp_path)
    frozen = configuration.provider_for_new_job()
    assert frozen.revision == "old-revision" and frozen.api_key == PAYLOAD["api_key"]
    assert (frozen.context_window_tokens, frozen.max_output_tokens, frozen.timeout_seconds) == (65536, 4096, 30)
    assert configuration.public_status()["context_window_tokens"] == 65536
    assert configuration.save(PAYLOAD, actor_id="admin", operation_id="old-save")["configuration_revision"] == "old-revision"
    assert configuration.mutation_replay("save", {**PAYLOAD, "expected_revision": None, "operation_id": "old-save"})
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT * FROM model_provider_revisions").fetchone() == (*before, 65536, 4096)
        assert conn.execute("SELECT count(*) FROM model_provider_revisions").fetchone()[0] == 1
        assert conn.execute("SELECT version FROM model_provider_schema_migrations ORDER BY version").fetchall() == [
            (version,) for version in range(1, 9)]
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    # Reopening is idempotent; a fresh revision can opt into 1M without changing history.
    reopened = owner(tmp_path)
    detail = reopened.save({**PAYLOAD, "context_window_tokens": 1048576, "max_output_tokens": 8192},
                           actor_id="admin", expected_revision="old-revision")
    assert detail["configuration"]["context_window_tokens"] == 1048576
    assert reopened.provider_for_revision("old-revision") == frozen


def test_token_limit_migration_failure_rolls_back_first_column_and_version(tmp_path):
    from apps.aiops_dsh_runtime.model_provider_repository import ModelProviderRepository
    configuration = owner(tmp_path)
    revision = configuration.save(PAYLOAD, actor_id="admin")["configuration_revision"]
    with sqlite3.connect(configuration.db_path) as conn:
        conn.execute("ALTER TABLE model_provider_revisions DROP COLUMN max_output_tokens")
        conn.execute("ALTER TABLE model_provider_revisions DROP COLUMN context_window_tokens")
        conn.execute("DELETE FROM model_provider_schema_migrations WHERE version=6")
        # Force the second ALTER to fail, after the first ALTER has executed.
        conn.execute("ALTER TABLE model_provider_revisions ADD COLUMN max_output_tokens INTEGER DEFAULT 4096")
        before = conn.execute("SELECT * FROM model_provider_revisions").fetchone()
    with pytest.raises(sqlite3.OperationalError, match="duplicate column"):
        ModelProviderRepository(configuration.db_path)
    with sqlite3.connect(configuration.db_path) as conn:
        assert "context_window_tokens" not in {row[1] for row in conn.execute("PRAGMA table_info(model_provider_revisions)")}
        assert conn.execute("SELECT version FROM model_provider_schema_migrations ORDER BY version").fetchall() == [
            (1,), (2,), (3,), (4,), (5,), (7,), (8,)]
        assert conn.execute("SELECT * FROM model_provider_revisions WHERE revision=?", (revision,)).fetchone() == before
