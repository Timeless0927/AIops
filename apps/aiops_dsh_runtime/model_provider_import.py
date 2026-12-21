"""Offline, atomic five-table import into the sole Model Provider owner.

Run only during a maintenance stop. The source remains an archive; this tool
never starts an owner/worker, executes a model request or changes legacy Jobs.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import tempfile
from pathlib import Path
from urllib.parse import quote

from aiops.contracts.dsh_model_provider import DEFAULT_CONTEXT_WINDOW_TOKENS, DEFAULT_MAX_OUTPUT_TOKENS
from .model_provider_crypto import CredentialCipher, read_encryption_key
from .model_provider_repository import ModelProviderRepository, connect


_TABLES = ("model_provider_revisions", "model_provider_state", "model_provider_verifications",
           "model_provider_availability", "model_provider_mutations")


class ModelProviderImportError(ValueError):
    pass


def import_legacy(source: Path, target: Path, *, source_cipher: CredentialCipher,
                  target_cipher: CredentialCipher | None = None, archive: Path | None = None,
                  now: float, legacy_quiesced: bool) -> dict:
    if not legacy_quiesced:
        raise ModelProviderImportError("Legacy owner and executions must be stopped")
    if source.resolve() == target.resolve() or not source.is_file():
        raise ModelProviderImportError("Invalid import source or target")
    if archive is not None and archive.resolve() in {source.resolve(), target.resolve()}:
        raise ModelProviderImportError("Archive must be an independent path")
    try:
        with sqlite3.connect("file:" + quote(str(source.resolve()), safe="/") + "?mode=ro", uri=True) as old:
            old.row_factory = sqlite3.Row
            old.execute("BEGIN")
            versions = [int(row[0]) for row in old.execute("SELECT version FROM schema_migrations ORDER BY version")]
            if not {3, 4, 6, 9} <= set(versions):
                raise ModelProviderImportError("Source provider schema is incomplete")
            rows = {table: [dict(row) for row in old.execute("SELECT * FROM " + table + " ORDER BY rowid")]
                    for table in _TABLES}
            fingerprint = hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            # Authentication/decryption must succeed for every historical credential before any target write.
            for row in rows[_TABLES[0]]:
                plaintext = source_cipher.decrypt(row["credential_ciphertext"])
                if target_cipher is not None:
                    row["credential_ciphertext"] = target_cipher.encrypt(plaintext)
            if archive is not None:
                if archive.exists():
                    if archive.is_symlink() or not archive.is_file():
                        raise ModelProviderImportError("Invalid existing archive")
                    with sqlite3.connect("file:" + quote(str(archive.resolve()), safe="/") + "?mode=ro", uri=True) as saved:
                        saved.row_factory = sqlite3.Row
                        archived_rows = {table: [dict(row) for row in saved.execute("SELECT * FROM " + table + " ORDER BY rowid")]
                                         for table in _TABLES}
                    archive_fingerprint = hashlib.sha256(json.dumps(archived_rows, sort_keys=True,
                        separators=(",", ":")).encode()).hexdigest()
                    if archive_fingerprint != fingerprint:
                        raise ModelProviderImportError("Existing archive does not match source")
                else:
                    archive.parent.mkdir(parents=True, exist_ok=True)
                    fd, temporary = tempfile.mkstemp(prefix=".model-provider-archive-", dir=archive.parent)
                    os.close(fd)
                    try:
                        with sqlite3.connect(temporary) as backup:
                            old.backup(backup)
                        # Atomic exclusive publication; never overwrite an existing archive.
                        os.link(temporary, archive)
                    finally:
                        Path(temporary).unlink(missing_ok=True)
        repository = ModelProviderRepository(target)
        with connect(repository.db_path) as new:
            new.execute("BEGIN IMMEDIATE")
            new.execute("CREATE TABLE IF NOT EXISTS model_provider_imports "
                        "(fingerprint TEXT PRIMARY KEY, source_versions TEXT NOT NULL, imported_at REAL NOT NULL)")
            imported = new.execute("SELECT fingerprint FROM model_provider_imports").fetchall()
            if imported:
                if len(imported) != 1 or imported[0][0] != fingerprint:
                    raise ModelProviderImportError("Conflicting provider import")
                return {"status": "already_imported", "fingerprint": fingerprint,
                        "counts": {t: len(r) for t, r in rows.items()}}
            if any(new.execute("SELECT 1 FROM " + table + " LIMIT 1").fetchone() for table in _TABLES):
                raise ModelProviderImportError("Target already contains provider state")
            for table in _TABLES:
                columns = [str(row[1]) for row in new.execute("PRAGMA table_info(" + table + ")")]
                for row in rows[table]:
                    if table == "model_provider_revisions":
                        row = {"context_window_tokens": DEFAULT_CONTEXT_WINDOW_TOKENS,
                               "max_output_tokens": DEFAULT_MAX_OUTPUT_TOKENS, **row}
                    if set(row) != set(columns):
                        raise ModelProviderImportError("Source provider columns differ")
                    new.execute("INSERT INTO " + table + " (" + ",".join(columns) + ") VALUES ("
                                + ",".join("?" for _ in columns) + ")", [row[c] for c in columns])
            if new.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise ModelProviderImportError("Provider reference validation failed")
            # Retain old outcomes as history, but never resume an old queued/running probe.
            new.execute("UPDATE model_provider_verifications SET state='failed',reason_code='migration_interrupted',"
                        "lease_until=NULL,checked_at=?,updated_at=? WHERE state IN ('queued','running')", (now, now))
            current = new.execute("SELECT current_revision FROM model_provider_state").fetchone()
            if current:
                new.execute("INSERT INTO model_provider_verifications "
                    "(operation_id,revision,nonce,state,reason_code,actor_id,checked_at,created_at,updated_at) "
                    "VALUES (?,?,?,'failed','native_reverification_required','maintenance-import',?,?,?)",
                    ("native-import:" + fingerprint, current[0], "not-executed", now, now, now))
                new.execute("INSERT INTO model_provider_availability VALUES (1,?,'unavailable',?,'native_reverification_required') "
                    "ON CONFLICT(singleton) DO UPDATE SET revision=excluded.revision,state=excluded.state,"
                    "observed_at=excluded.observed_at,reason_code=excluded.reason_code", (current[0], now))
            new.execute("INSERT INTO model_provider_imports VALUES (?,?,?)", (fingerprint, json.dumps(versions), now))
        return {"status": "imported", "fingerprint": fingerprint, "source_versions": versions,
                "counts": {t: len(r) for t, r in rows.items()}, "native_reverification_required": bool(current)}
    except ModelProviderImportError:
        raise
    except Exception as exc:
        # Never include ciphertext, plaintext, endpoint credentials or source exception text.
        raise ModelProviderImportError("Model Provider import validation failed") from exc


def main():
    import time
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--target", required=True, type=Path)
    parser.add_argument("--key-file", required=True, type=Path)
    parser.add_argument("--archive", required=True, type=Path)
    parser.add_argument("--legacy-quiesced", required=True, action="store_true")
    args = parser.parse_args()
    try:
        cipher = CredentialCipher(read_encryption_key(args.key_file), nonce_source=os.urandom)
        result = import_legacy(args.source, args.target, source_cipher=cipher,
            archive=args.archive, now=time.time(), legacy_quiesced=args.legacy_quiesced)
    except Exception:
        print(json.dumps({"status": "rejected", "error": {"code": "provider_import_failed",
            "message": "Model Provider import failed; source, archive and target remain retained"}}))
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
