"""Complete offline ownership import, historical credentials and failure atomicity."""
import sqlite3
from pathlib import Path

import pytest

from apps.aiops_dsh_runtime.model_provider_crypto import CredentialCipher
from apps.aiops_dsh_runtime.model_provider_import import import_legacy, ModelProviderImportError
from apps.aiops_dsh_runtime.model_provider_repository import ModelProviderRepository, connect
from tests.model_provider_support import build_test_model_provider
from aiops.contracts.dsh_model_provider import VerificationResult


@pytest.fixture
def legacy(tmp_path):
    key = tmp_path / "key"
    key.write_bytes(b"k" * 32)
    path = tmp_path / "legacy.db"
    owner = build_test_model_provider(path, key, clock=lambda: 10)
    payload = {"endpoint": "https://models.example.test/v1", "endpoint_scope": "external",
               "model": "old", "timeout_seconds": 30, "api_key": "historical-fixture-secret"}
    first = owner.save(payload, actor_id="admin", operation_id="old-save1")["configuration_revision"]
    owner.start_verification(expected_revision=first, actor_id="admin", operation_id="old-test1")
    owner.run_verification_once(lambda *_: VerificationResult.succeeded(latency_ms=1, provider_summary="legacy"))
    second = owner.save({**payload, "model": "new"}, actor_id="admin", expected_revision=first,
                        operation_id="old-save2")["configuration_revision"]
    owner.start_verification(expected_revision=second, actor_id="admin", operation_id="interrupted")
    with connect(path) as conn:
        conn.execute("CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY,applied_at REAL)")
        conn.executemany("INSERT INTO schema_migrations VALUES (?,1)", [(3,), (4,), (6,), (9,)])
        conn.execute("CREATE TABLE diagnosis_job_fixture(id TEXT)")
        conn.execute("INSERT INTO diagnosis_job_fixture VALUES ('preserved')")
    cipher = CredentialCipher(b"k" * 32, nonce_source=lambda n: b"n" * n)
    return path, first, second, cipher


def test_all_five_tables_keys_aad_operations_and_archive_survive_once(legacy, tmp_path):
    source, first, second, cipher = legacy
    target, archive = tmp_path / "new.db", tmp_path / "archive.db"
    result = import_legacy(source, target, source_cipher=cipher, archive=archive, now=20, legacy_quiesced=True)
    assert result["status"] == "imported" and result["source_versions"] == [3, 4, 6, 9]
    assert result["counts"] == {"model_provider_revisions": 2, "model_provider_state": 1,
        "model_provider_verifications": 2, "model_provider_availability": 1, "model_provider_mutations": 2}
    assert archive.stat().st_mode & 0o777 == 0o600
    with sqlite3.connect(archive) as conn:
        assert conn.execute("SELECT id FROM diagnosis_job_fixture").fetchone()[0] == "preserved"
    owner = build_test_model_provider(target, tmp_path / "key", clock=lambda: 30)
    assert owner.provider_for_revision(first).api_key == "historical-fixture-secret"
    assert owner.provider_for_revision(second).model == "new"
    assert owner.detail()["readiness"] == "not_ready"
    assert owner.detail()["verification"]["reason_code"] == "native_reverification_required"
    with connect(target) as conn:
        assert conn.execute("SELECT state,reason_code FROM model_provider_verifications WHERE operation_id='interrupted'").fetchone()[:] == ("failed", "migration_interrupted")
        assert conn.execute("SELECT count(*) FROM model_provider_mutations").fetchone()[0] == 2
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("SELECT name FROM sqlite_master WHERE name='diagnosis_job_fixture'").fetchone() is None
    assert import_legacy(source, target, source_cipher=cipher, now=40, legacy_quiesced=True)["status"] == "already_imported"
    assert owner.mutation_exists("old-save1")


def test_wrong_key_quiescence_conflict_and_interruption_never_partial_import(legacy, tmp_path):
    source, _, _, cipher = legacy
    target = tmp_path / "target.db"
    wrong = CredentialCipher(b"x" * 32, nonce_source=lambda n: b"n" * n)
    for arguments in ({"source_cipher": wrong, "legacy_quiesced": True},
                      {"source_cipher": cipher, "legacy_quiesced": False}):
        with pytest.raises(ModelProviderImportError):
            import_legacy(source, target, now=20, **arguments)
    assert not target.exists()
    ModelProviderRepository(target)
    # A failed atomic import can resume into the empty initialized target.
    assert import_legacy(source, target, source_cipher=cipher, now=20, legacy_quiesced=True)["status"] == "imported"
    with connect(source) as conn:
        conn.execute("UPDATE model_provider_revisions SET model='changed' WHERE revision=(SELECT current_revision FROM model_provider_state)")
    with pytest.raises(ModelProviderImportError, match="Conflicting"):
        import_legacy(source, target, source_cipher=cipher, now=21, legacy_quiesced=True)


def test_foreign_key_corruption_rolls_back_all_target_rows(legacy, tmp_path):
    source, _, _, cipher = legacy
    with sqlite3.connect(source) as conn:
        conn.execute("UPDATE model_provider_state SET current_revision='missing'")
    target = tmp_path / "target.db"
    with pytest.raises(ModelProviderImportError):
        import_legacy(source, target, source_cipher=cipher, now=20, legacy_quiesced=True)
    with connect(target) as conn:
        assert conn.execute("SELECT count(*) FROM model_provider_revisions").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM model_provider_state").fetchone()[0] == 0


def test_exact_cli_rerun_preserves_archive_and_missing_key_is_safe(legacy, tmp_path):
    import json
    import subprocess
    import sys
    source, _, _, _ = legacy
    archive, target = tmp_path / "archive.db", tmp_path / "new.db"
    command = [sys.executable, "-m", "apps.aiops_dsh_runtime.model_provider_import", "--source", str(source),
        "--target", str(target), "--key-file", str(tmp_path / "key"), "--archive", str(archive), "--legacy-quiesced"]
    first = subprocess.run(command, capture_output=True, text=True)
    assert first.returncode == 0 and json.loads(first.stdout)["status"] == "imported"
    before = archive.read_bytes()
    repeated = subprocess.run(command, capture_output=True, text=True)
    assert repeated.returncode == 0 and json.loads(repeated.stdout)["status"] == "already_imported"
    assert archive.read_bytes() == before
    (tmp_path / "key").unlink()
    failure = subprocess.run(command, capture_output=True, text=True)
    assert failure.returncode == 1 and json.loads(failure.stdout)["error"]["code"] == "provider_import_failed"
    assert "Traceback" not in failure.stderr + failure.stdout
    assert "historical-fixture-secret" not in failure.stderr + failure.stdout


def test_key_rotation_preserves_every_historical_revision_without_plaintext_artifacts(legacy, tmp_path):
    source, first, second, cipher = legacy
    replacement = CredentialCipher(b"r" * 32, nonce_source=lambda n: b"z" * n)
    target = tmp_path / "rotated.db"
    result = import_legacy(source, target, source_cipher=cipher, target_cipher=replacement,
                           now=20, legacy_quiesced=True)
    assert result["status"] == "imported"
    with connect(target) as conn:
        for revision in (first, second):
            ciphertext = conn.execute("SELECT credential_ciphertext FROM model_provider_revisions WHERE revision=?", (revision,)).fetchone()[0]
            assert replacement.decrypt(ciphertext) == "historical-fixture-secret"
            with pytest.raises(Exception):
                cipher.decrypt(ciphertext)
    assert b"historical-fixture-secret" not in target.read_bytes()


def test_raw_32_byte_key_does_not_strip_valid_whitespace_bytes(tmp_path):
    from apps.aiops_dsh_runtime.model_provider_crypto import read_encryption_key
    key = tmp_path / "key"
    raw = b"\n" + b"k" * 30 + b" "
    key.write_bytes(raw)
    assert read_encryption_key(key) == raw


def test_pre_token_limit_source_import_uses_defaults_without_changing_source(legacy, tmp_path):
    source, first, second, cipher = legacy
    with sqlite3.connect(source) as conn:
        conn.execute("ALTER TABLE model_provider_revisions DROP COLUMN max_output_tokens")
        conn.execute("ALTER TABLE model_provider_revisions DROP COLUMN context_window_tokens")
    original = source.read_bytes()
    target = tmp_path / "token-upgrade.db"
    import_legacy(source, target, source_cipher=cipher, now=20, legacy_quiesced=True)
    owner = build_test_model_provider(target, tmp_path / "key", clock=lambda: 30)
    for revision in (first, second):
        value = owner.provider_for_revision(revision)
        assert (value.context_window_tokens, value.max_output_tokens) == (65536, 4096)
        assert value.api_key == "historical-fixture-secret"
    assert source.read_bytes() == original
