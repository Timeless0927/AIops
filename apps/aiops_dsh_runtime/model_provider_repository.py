"""SQLite persistence adapter for runtime Model Provider state."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from contextlib import contextmanager

import sqlite3
import threading
from .lifecycle_operations import LifecycleOperations
from .lifecycle_budget import DeadlineExpired
from collections.abc import Iterable

from .input_delivery_schema import INPUT_DELIVERY_MIGRATION, PROVIDER_OBSERVATION_MIGRATION, TURN_BUDGET_MIGRATION


JSON = dict[str, Any]

_MIGRATIONS = (
    (
        3,
        """
        CREATE TABLE model_provider_revisions (
            revision TEXT PRIMARY KEY,
            endpoint TEXT NOT NULL,
            endpoint_scope TEXT NOT NULL CHECK (endpoint_scope IN ('external', 'cluster_internal')),
            model TEXT NOT NULL,
            timeout_seconds INTEGER NOT NULL CHECK (timeout_seconds BETWEEN 5 AND 120),
            credential_ciphertext TEXT NOT NULL,
            actor_id TEXT NOT NULL,
            created_at REAL NOT NULL
        );
        CREATE TABLE model_provider_state (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            current_revision TEXT NOT NULL REFERENCES model_provider_revisions(revision)
        );
        """,
    ),
    (
        4,
        """
        CREATE TABLE model_provider_verifications (
            operation_id TEXT PRIMARY KEY,
            revision TEXT NOT NULL REFERENCES model_provider_revisions(revision),
            nonce TEXT NOT NULL,
            state TEXT NOT NULL CHECK (state IN ('queued', 'running', 'verified', 'failed')),
            reason_code TEXT,
            actor_id TEXT NOT NULL,
            attempt_count INTEGER NOT NULL DEFAULT 0,
            lease_until REAL,
            checked_at REAL,
            latency_ms INTEGER,
            provider_summary TEXT,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        );
        CREATE INDEX model_provider_verification_due
            ON model_provider_verifications(state, created_at, operation_id);
        CREATE TABLE model_provider_availability (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            revision TEXT NOT NULL REFERENCES model_provider_revisions(revision),
            state TEXT NOT NULL CHECK (state IN ('available', 'degraded', 'unavailable')),
            observed_at REAL NOT NULL,
            reason_code TEXT
        );
        """,
    ),
    (
        6,
        """
        CREATE TABLE model_provider_mutations (
            operation_id TEXT PRIMARY KEY,
            action TEXT NOT NULL,
            mutation_hash TEXT NOT NULL,
            result_revision TEXT,
            created_at REAL NOT NULL
        );
        """,
    ),
    (
        9,
        """
        ALTER TABLE model_provider_revisions
            ADD COLUMN image_input_supported INTEGER NOT NULL DEFAULT 0
            CHECK (image_input_supported IN (0, 1));
        """,
    ),
    (
        10,
        """
        CREATE TABLE runtime_image_delivery (
            operation_id TEXT PRIMARY KEY,
            native_id TEXT NOT NULL,
            model_revision TEXT NOT NULL,
            profile_digest TEXT NOT NULL,
            runtime_epoch TEXT NOT NULL,
            before_seq INTEGER NOT NULL CHECK (before_seq >= -1),
            image_count INTEGER NOT NULL CHECK (image_count > 0),
            input_seq INTEGER,
            turn_start_seq INTEGER,
            turn_end_seq INTEGER,
            state TEXT NOT NULL CHECK (state IN ('reserved','complete','failed','unknown')),
            error_code TEXT,
            CHECK (state = 'reserved' OR (input_seq IS NOT NULL AND turn_start_seq IS NOT NULL AND turn_end_seq IS NOT NULL
                AND input_seq > before_seq AND turn_start_seq > before_seq
                AND turn_end_seq > input_seq AND turn_end_seq > turn_start_seq)),
            CHECK (state != 'complete' OR error_code IS NULL)
        );
        CREATE INDEX runtime_image_delivery_native ON runtime_image_delivery(native_id,state);
        """,
    ),
    (
        11,
        """
        ALTER TABLE model_provider_revisions
            ADD COLUMN context_window_tokens INTEGER NOT NULL DEFAULT 65536
            CHECK (typeof(context_window_tokens) = 'integer' AND context_window_tokens BETWEEN 8192 AND 1048576);
        ALTER TABLE model_provider_revisions
            ADD COLUMN max_output_tokens INTEGER NOT NULL DEFAULT 4096
            CHECK (typeof(max_output_tokens) = 'integer' AND max_output_tokens BETWEEN 1 AND context_window_tokens);
        """,
    ),
    (12, INPUT_DELIVERY_MIGRATION),
    (13, PROVIDER_OBSERVATION_MIGRATION),
    (14, TURN_BUDGET_MIGRATION),
)


def connect(path: Path, *, operations=None):
    if operations is not None:
        return _BoundedConnection(path, operations)
    connection = sqlite3.connect(str(path), timeout=5)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    return connection


def migrate(path: Path, migrations: Iterable[tuple[int, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with connect(path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("CREATE TABLE IF NOT EXISTS model_provider_schema_migrations "
                           "(version INTEGER PRIMARY KEY, applied_at REAL NOT NULL)")
        applied = {int(row[0]) for row in connection.execute(
            "SELECT version FROM model_provider_schema_migrations")}
        for version, schema in enumerate((sql for _, sql in migrations), 1):
            if version not in applied:
                statement = ""
                for character in schema:
                    statement += character
                    if character == ";" and sqlite3.complete_statement(statement):
                        connection.execute(statement)
                        statement = ""
                if statement.strip():
                    connection.execute(statement)
                connection.execute("INSERT INTO model_provider_schema_migrations VALUES (?, strftime('%s', 'now'))",
                                   (version,))


class RepositoryConflict(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class ModelProviderRepository:
    def __init__(self, db_path: Path | str, *, operations=None) -> None:
        self.operations = operations
        self.db_path = Path(db_path)
        migrate(self.db_path, _MIGRATIONS)

    @contextmanager
    def delivery_transaction(self, delivery_db_path):
        """Two durable owners share one transaction, never an I/O lifecycle."""
        if Path(delivery_db_path).resolve() != self.db_path.resolve():
            raise RepositoryConflict("delivery_database_mismatch")
        with connect(self.db_path, operations=self.operations) as connection:
            connection.execute("BEGIN IMMEDIATE")
            yield connection

    def allocate_admission(self, connection, revision: str) -> int:
        current = connection.execute(
            "SELECT current_revision FROM model_provider_state WHERE singleton=1").fetchone()
        if current is None or current[0] != revision:
            raise RepositoryConflict("revision_conflict")
        connection.execute("UPDATE model_provider_admission_counter SET last_seq=last_seq+1 WHERE singleton=1")
        return connection.execute(
            "SELECT last_seq FROM model_provider_admission_counter WHERE singleton=1").fetchone()[0]

    def apply_observation(self, connection, proof: JSON, outcome: JSON | None) -> bool:
        """Decide availability once, guarded by the failure-time admission frontier.

        The delivery owner validates and marks its frozen fact in this same
        transaction. No per-operation ledger is owned by this repository.
        """
        current = connection.execute(
            "SELECT current_revision FROM model_provider_state WHERE singleton=1").fetchone()
        if current is None or current[0] != proof["model_revision"]:
            return False
        if proof["provider_applied"]:
            return True
        if outcome is None:
            return True
        revision = proof["model_revision"]
        if outcome["reason_code"] is not None:
            frontier = connection.execute(
                "SELECT last_seq FROM model_provider_admission_counter WHERE singleton=1").fetchone()[0]
            connection.execute(
                "INSERT INTO model_provider_failure_cutoffs VALUES (?,?) ON CONFLICT(revision) "
                "DO UPDATE SET admission_seq=max(admission_seq,excluded.admission_seq)", (revision, frontier))
            if outcome["reason_code"] in {"authentication_failed", "provider_rejected"}:
                connection.execute(
                    "UPDATE model_provider_verifications SET state='failed',reason_code=?,checked_at=?,updated_at=? "
                    "WHERE revision=? AND state='verified'",
                    (outcome["reason_code"], outcome["observed_at"], outcome["observed_at"], revision))
        else:
            cutoff = connection.execute(
                "SELECT admission_seq FROM model_provider_failure_cutoffs WHERE revision=?", (revision,)).fetchone()
            latest = connection.execute(
                "SELECT state FROM model_provider_verifications WHERE revision=? "
                "ORDER BY created_at DESC,rowid DESC LIMIT 1", (revision,)).fetchone()
            if (cutoff is not None and proof["provider_admission_seq"] <= cutoff[0]
                    or latest is None or latest[0] != "verified"):
                return True
        _upsert_availability(connection, outcome)
        return True

    def save_revision(
        self,
        revision: JSON,
        *,
        expected_revision: str | None,
        operation_id: str | None,
        mutation_hash: str,
    ) -> None:
        with connect(self.db_path, operations=self.operations) as connection:
            connection.execute("BEGIN IMMEDIATE")
            if operation_id:
                mutation = connection.execute(
                    "SELECT action, mutation_hash FROM model_provider_mutations WHERE operation_id = ?",
                    (operation_id,),
                ).fetchone()
                if mutation is not None:
                    if str(mutation["action"]) != "save" or str(mutation["mutation_hash"]) != mutation_hash:
                        raise RepositoryConflict("operation_conflict")
                    return
            current = connection.execute(
                "SELECT current_revision FROM model_provider_state WHERE singleton = 1"
            ).fetchone()
            current_revision = str(current["current_revision"]) if current is not None else None
            if current_revision != expected_revision:
                raise RepositoryConflict("revision_conflict")
            connection.execute(
                """INSERT INTO model_provider_revisions
                   (revision, endpoint, endpoint_scope, model, timeout_seconds,
                    credential_ciphertext, actor_id, created_at, image_input_supported,
                    context_window_tokens, max_output_tokens)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    revision["revision"], revision["endpoint"], revision["endpoint_scope"],
                    revision["model"], revision["timeout_seconds"], revision["credential_ciphertext"],
                    revision["actor_id"], revision["created_at"],
                    int(bool(revision.get("image_input_supported", False))),
                    revision["context_window_tokens"], revision["max_output_tokens"],
                ),
            )
            connection.execute(
                """INSERT INTO model_provider_state (singleton, current_revision)
                   VALUES (1, ?) ON CONFLICT(singleton) DO UPDATE
                   SET current_revision = excluded.current_revision""",
                (revision["revision"],),
            )
            if operation_id:
                connection.execute(
                    "INSERT INTO model_provider_mutations VALUES (?, 'save', ?, ?, ?)",
                    (operation_id, mutation_hash, revision["revision"], revision["created_at"]),
                )

    def snapshot(self) -> tuple[JSON | None, JSON | None, JSON | None, JSON | None]:
        with connect(self.db_path, operations=self.operations) as connection:
            revision = connection.execute(
                """SELECT revisions.* FROM model_provider_state state
                   JOIN model_provider_revisions revisions ON revisions.revision = state.current_revision
                   WHERE state.singleton = 1"""
            ).fetchone()
            latest = None if revision is None else connection.execute(
                """SELECT * FROM model_provider_verifications
                   ORDER BY created_at DESC, rowid DESC LIMIT 1"""
            ).fetchone()
            availability = None if revision is None else connection.execute(
                "SELECT * FROM model_provider_availability WHERE singleton = 1"
            ).fetchone()
            verified = None if revision is None else connection.execute(
                """SELECT * FROM model_provider_verifications
                   WHERE revision = ? AND state = 'verified'
                   ORDER BY created_at DESC, rowid DESC LIMIT 1""",
                (str(revision["revision"]),),
            ).fetchone()
        return tuple(_row(item) for item in (revision, latest, availability, verified))  # type: ignore[return-value]

    def start_verification(self, operation: JSON) -> str | None:
        with connect(self.db_path, operations=self.operations) as connection:
            connection.execute("BEGIN IMMEDIATE")
            current = connection.execute(
                "SELECT current_revision FROM model_provider_state WHERE singleton = 1"
            ).fetchone()
            if current is None:
                raise RepositoryConflict("not_configured")
            if str(current["current_revision"]) != operation["revision"]:
                raise RepositoryConflict("revision_conflict")
            existing = connection.execute(
                "SELECT revision, state FROM model_provider_verifications WHERE operation_id = ?",
                (operation["operation_id"],),
            ).fetchone()
            if existing is not None:
                if str(existing["revision"]) != operation["revision"]:
                    raise RepositoryConflict("operation_conflict")
                return str(existing["state"])
            connection.execute(
                """INSERT INTO model_provider_verifications
                   (operation_id, revision, nonce, state, actor_id, created_at, updated_at)
                   VALUES (?, ?, ?, 'queued', ?, ?, ?)""",
                (
                    operation["operation_id"], operation["revision"], operation["nonce"],
                    operation["actor_id"], operation["created_at"], operation["created_at"],
                ),
            )
        return None

    def delete_current(
        self,
        *,
        expected_revision: str,
        operation_id: str | None,
        mutation_hash: str,
        now: float,
    ) -> None:
        with connect(self.db_path, operations=self.operations) as connection:
            connection.execute("BEGIN IMMEDIATE")
            if operation_id:
                mutation = connection.execute(
                    "SELECT action, mutation_hash FROM model_provider_mutations WHERE operation_id = ?",
                    (operation_id,),
                ).fetchone()
                if mutation is not None:
                    if str(mutation["action"]) != "delete" or str(mutation["mutation_hash"]) != mutation_hash:
                        raise RepositoryConflict("operation_conflict")
                    return
            current = connection.execute(
                "SELECT current_revision FROM model_provider_state WHERE singleton = 1"
            ).fetchone()
            if current is None or str(current["current_revision"]) != expected_revision:
                raise RepositoryConflict("revision_conflict")
            connection.execute("DELETE FROM model_provider_state WHERE singleton = 1")
            connection.execute("DELETE FROM model_provider_availability WHERE singleton = 1")
            if operation_id:
                connection.execute(
                    "INSERT INTO model_provider_mutations VALUES (?, 'delete', ?, ?, ?)",
                    (operation_id, mutation_hash, expected_revision, now),
                )

    def claim_verification(self, *, now: float, lease_until: float, operation_id: str | None = None, reclaim: bool = True) -> JSON | None:
        with connect(self.db_path, operations=self.operations) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """SELECT * FROM model_provider_verifications
                   WHERE (state = 'queued' OR (? AND state = 'running' AND lease_until <= ?))
                   AND (? IS NULL OR operation_id = ?)
                   ORDER BY created_at, operation_id LIMIT 1""",
                (int(reclaim), now, operation_id, operation_id),
            ).fetchone()
            if row is None:
                return None
            connection.execute(
                """UPDATE model_provider_verifications
                   SET state = 'running', attempt_count = attempt_count + 1,
                       lease_until = ?, updated_at = ? WHERE operation_id = ?""",
                (lease_until, now, str(row["operation_id"])),
            )
        return _row(row)

    def complete_verification(self, operation_id: str, outcome: JSON) -> None:
        with connect(self.db_path, operations=self.operations) as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """UPDATE model_provider_verifications
                   SET state = ?, reason_code = ?, checked_at = ?, latency_ms = ?,
                       provider_summary = ?, lease_until = NULL, updated_at = ?
                   WHERE operation_id = ? AND state = 'running'""",
                (
                    outcome["state"], outcome["reason_code"], outcome["checked_at"],
                    outcome["latency_ms"], outcome["provider_summary"], outcome["checked_at"],
                    operation_id,
                ),
            )
            _upsert_availability(connection, outcome)

    def interrupt_verifications(self, *, now: float) -> None:
        """Startup recovery records abandoned operations; it never requeues a probe."""
        with connect(self.db_path, operations=self.operations) as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "UPDATE model_provider_verifications SET state='failed',reason_code='verification_interrupted',"
                "lease_until=NULL,checked_at=?,updated_at=? WHERE state IN ('queued','running')", (now, now))
            current = connection.execute("SELECT current_revision FROM model_provider_state").fetchone()
            if current is not None and connection.execute(
                "SELECT 1 FROM model_provider_verifications WHERE revision=? AND reason_code='verification_interrupted'",
                (current[0],),
            ).fetchone():
                _upsert_availability(connection, {"revision": current[0], "availability_state": "unavailable",
                    "reason_code": "verification_interrupted", "observed_at": now})

    def mutation(self, operation_id: str) -> JSON | None:
        with connect(self.db_path, operations=self.operations) as connection:
            return _row(connection.execute(
                "SELECT * FROM model_provider_mutations WHERE operation_id=?", (operation_id,)
            ).fetchone())

    def verification(self, operation_id: str) -> JSON | None:
        with connect(self.db_path, operations=self.operations) as connection:
            return _row(connection.execute(
                "SELECT * FROM model_provider_verifications WHERE operation_id=?", (operation_id,)
            ).fetchone())

    def fail_verification(self, operation_id: str, *, now: float) -> None:
        with connect(self.db_path, operations=self.operations) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT revision FROM model_provider_verifications WHERE operation_id=? AND state IN ('queued','running')",
                (operation_id,),
            ).fetchone()
            if row is None:
                return
            connection.execute(
                "UPDATE model_provider_verifications SET state='failed',reason_code='provider_unavailable',"
                "checked_at=?,updated_at=?,lease_until=NULL WHERE operation_id=?", (now, now, operation_id))
            _upsert_availability(connection, {"revision": row["revision"], "availability_state": "unavailable",
                                             "reason_code": "provider_unavailable", "observed_at": now})

    def revision(self, revision: str) -> JSON | None:
        with connect(self.db_path, operations=self.operations) as connection:
            return _row(connection.execute(
                "SELECT * FROM model_provider_revisions WHERE revision = ?",
                (revision,),
            ).fetchone())


def _upsert_availability(connection, outcome: JSON) -> None:
    observed_at = outcome.get("observed_at", outcome.get("checked_at"))
    connection.execute(
        """INSERT INTO model_provider_availability
           (singleton, revision, state, observed_at, reason_code)
           VALUES (1, ?, ?, ?, ?) ON CONFLICT(singleton) DO UPDATE SET
           revision = excluded.revision, state = excluded.state,
           observed_at = excluded.observed_at, reason_code = excluded.reason_code""",
        (outcome["revision"], outcome["availability_state"], observed_at, outcome["reason_code"]),
    )


def _row(row) -> JSON | None:
    return dict(row) if row is not None else None


class _BoundedConnection:
    """Serialize real SQLite calls; a late commit remains an outcome observation."""
    def __init__(self, path, operations):
        self.operations, self._lock, self._raw = operations, threading.Lock(), None
        self.deadline = operations.deadline(60)
        def opened(raw):
            self._raw = raw
            if self.deadline.remaining() <= 0:
                raw.close()
        try:
            with operations.scope(self.deadline):
                operations.call(self, "sqlite-open", lambda: sqlite3.connect(
                    str(path), timeout=min(5, self.deadline.remaining()), check_same_thread=False), acquired=opened)
                self._raw.row_factory = sqlite3.Row
                self._raw.set_progress_handler(lambda: int(self.deadline.remaining() <= 0), 100)
                self.execute("PRAGMA foreign_keys=ON")
        except BaseException:
            # Construction failure has no context-manager exit. The original
            # outer operation owns this wait; a late open closes in opened().
            with self._lock:
                if self._raw is not None:
                    self._raw.close()
            raise

    def _call(self, phase, operation):
        def serialized():
            with self._lock:
                self.deadline.check()
                return operation()
        with self.operations.scope(self.deadline):
            try:
                return self.operations.call(self, phase, serialized)
            except DeadlineExpired:
                # Interrupt is advisory. The original call and connection remain owned.
                with self.operations.scope(self.deadline.cleanup(), cleanup=True):
                    self.operations.call(self, "sqlite-interrupt", self._raw.interrupt)
                raise

    def execute(self, *args):
        return _BoundedCursor(self, self._call("sqlite-execute", lambda: self._raw.execute(*args)))

    def __enter__(self):
        return self

    def __exit__(self, kind, value, traceback):
        def finish():
            with self._lock:
                try:
                    if kind is None:
                        self.deadline.check()
                        self._raw.commit()
                    else:
                        self._raw.rollback()
                finally:
                    self._raw.close()
        # Finalize on the transaction-owning management thread. Its outer HTTP
        # attempt bounds observation while retaining the native write window/token.
        # OS commit/rollback/close may remain unsupported for interruption.
        finish()


class _BoundedCursor:
    def __init__(self, connection, cursor):
        self.connection, self.cursor = connection, cursor

    def fetchone(self):
        return self.connection._call("sqlite-fetch", self.cursor.fetchone)

    def fetchall(self):
        return self.connection._call("sqlite-fetch", self.cursor.fetchall)

    @property
    def rowcount(self):
        return self.cursor.rowcount
