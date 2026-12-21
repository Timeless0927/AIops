"""Shared Gateway database constraints."""

from __future__ import annotations

import hashlib
import math
import os
import sqlite3
import threading
from pathlib import Path
from typing import Iterable

from aiops.domain.identity import SQLiteIdentityStore


_MIGRATIONS: dict[int, str] = {}
_MIGRATION_FK_OFF: dict[int, bool] = {}
_MIGRATION_LOCK = threading.Lock()


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def register_migrations(migrations: Iterable[tuple[int, str]], *, fk_off: bool = False) -> None:
    for version, sql in migrations:
        previous = _MIGRATIONS.get(version)
        previous_fk_off = _MIGRATION_FK_OFF.get(version, False)
        if previous is not None and (previous != sql or previous_fk_off != fk_off):
            raise RuntimeError(f"Gateway migration version {version} is already registered")
        if previous is None:
            _MIGRATIONS[version] = sql
            _MIGRATION_FK_OFF[version] = fk_off


_BASE_MIGRATIONS = (
    (
        1,
        """
        CREATE TABLE IF NOT EXISTS session_actors (
            actor_id TEXT PRIMARY KEY,
            actor_json TEXT NOT NULL CHECK (json_valid(actor_json))
        );

        CREATE TABLE IF NOT EXISTS sessions (
            token_hash TEXT PRIMARY KEY CHECK (length(token_hash) = 64),
            actor_id TEXT NOT NULL,
            created_at REAL NOT NULL,
            expires_at REAL NOT NULL CHECK (expires_at > created_at),
            FOREIGN KEY (actor_id) REFERENCES session_actors(actor_id) ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS sessions_by_expiry ON sessions(expires_at);

        CREATE TABLE IF NOT EXISTS incidents (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL CHECK (length(title) > 0),
            severity TEXT NOT NULL CHECK (severity IN ('critical', 'high', 'medium', 'low')),
            status TEXT NOT NULL CHECK (status IN ('active', 'resolved')),
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL CHECK (updated_at >= created_at)
        );
        """,
    ),
    (
        2,
        """
        ALTER TABLE sessions ADD COLUMN fresh_at REAL;
        UPDATE sessions SET fresh_at = created_at WHERE fresh_at IS NULL;

        CREATE TABLE teams (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL UNIQUE CHECK (length(name) > 0),
            description TEXT NOT NULL DEFAULT '',
            active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        );

        CREATE TABLE team_memberships (
            id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            team_id TEXT NOT NULL,
            active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            UNIQUE (user_id, team_id),
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
            FOREIGN KEY (team_id) REFERENCES teams(id) ON DELETE CASCADE
        );

        CREATE TABLE role_bindings (
            id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            role TEXT NOT NULL CHECK (role IN ('platform_administrator', 'sre')),
            scope_type TEXT NOT NULL CHECK (scope_type IN ('platform', 'team')),
            scope_id TEXT,
            active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            CHECK (
                (role = 'platform_administrator' AND scope_type = 'platform' AND scope_id IS NULL)
                OR (role = 'sre' AND scope_type = 'team' AND scope_id IS NOT NULL)
            ),
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
            FOREIGN KEY (scope_id) REFERENCES teams(id) ON DELETE CASCADE
        );
        CREATE UNIQUE INDEX role_binding_identity
            ON role_bindings(user_id, role, scope_type, IFNULL(scope_id, ''));

        CREATE TABLE admin_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            actor_id TEXT,
            target_type TEXT NOT NULL,
            target_id TEXT,
            action TEXT NOT NULL,
            reason TEXT NOT NULL,
            before_json TEXT,
            after_json TEXT,
            result TEXT NOT NULL,
            request_id TEXT NOT NULL,
            created_at REAL NOT NULL
        );
        CREATE INDEX admin_audit_recent ON admin_audit(created_at DESC);
        """,
    ),
)
register_migrations(_BASE_MIGRATIONS)

from .source_evidence_schema import MIGRATIONS as _SOURCE_EVIDENCE_MIGRATIONS
register_migrations(_SOURCE_EVIDENCE_MIGRATIONS)
from .observability_read_schema import MIGRATIONS as _OBSERVABILITY_READ_MIGRATIONS
register_migrations(_OBSERVABILITY_READ_MIGRATIONS)


def _register_source_dependencies() -> None:
    """Close the retained Source schema's existing domain prerequisites."""
    from . import (  # noqa: F401 - register owned schemas
        connector_commands,
        connector_enrollments,
        resource_catalog,
        tool_access_schema,
    )
    from .chat_session_schema import MIGRATIONS as chat_migrations
    from .incident_schema import MIGRATIONS as incident_migrations

    register_migrations(incident_migrations)
    register_migrations(chat_migrations)

    # Producer triggers need the input/cutover schema even on database-first boot.
    from . import alert_source_schema  # noqa: F401 - principal foreign-key prerequisite
    from .evidence_decision_schema import MIGRATIONS as evidence_migrations
    from .investigation_dispatch_schema import _SCHEMA as request_schema
    from .investigation_dispatch_schema import _SCHEMA_VERSION as request_version
    from .investigation_event_schema import _SCHEMA as event_schema
    from .investigation_event_schema import _SCHEMA_VERSION as event_version

    register_migrations(((request_version, request_schema), (event_version, event_schema)))
    register_migrations(evidence_migrations)
    from .dsh_producer_version_schema import MIGRATIONS as producer_migrations

    register_migrations(producer_migrations)
    from .dsh_investigation_text_schema import MIGRATIONS as output_check_migrations

    register_migrations(output_check_migrations)

    from . import incident_reports  # noqa: F401 - Report14 prerequisite
    from .user_incident_resolution_schema import (
        MIGRATIONS as manual_resolution_migrations,
    )

    register_migrations(manual_resolution_migrations)

    if 98 not in _MIGRATIONS:
        return

    # Keep Automation's additional candidate schema behind its existing guard.
    from . import investigation_candidate_schema  # noqa: F401 - register owned schema


class GatewayDatabase:
    def __init__(self, db_path: Path | str | None = None) -> None:
        self._configured_path = Path(db_path).expanduser() if db_path else None

    @property
    def db_path(self) -> Path:
        return self._configured_path or Path(os.getenv("AIOPS_DATA_DIR", "data")).expanduser() / "gateway.db"

    def connect(self) -> sqlite3.Connection:
        _register_source_dependencies()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        SQLiteIdentityStore(self.db_path).close()
        conn = sqlite3.connect(str(self.db_path), timeout=5)
        conn.create_function("sha256", 1, lambda value: None if value is None else hashlib.sha256(
            value.encode("utf-8") if isinstance(value, str) else value).hexdigest(), deterministic=True)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA secure_delete=ON")
        with _MIGRATION_LOCK:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, applied_at REAL NOT NULL)"
            )
            applied = {int(row[0]) for row in conn.execute("SELECT version FROM schema_migrations")}
            for version, sql in sorted(_MIGRATIONS.items()):
                if version in applied:
                    continue
                if _MIGRATION_FK_OFF.get(version, False):
                    _apply_migration_with_fk_off(conn, version, sql)
                    continue
                try:
                    conn.executescript(
                        f"BEGIN IMMEDIATE;\n{sql}\n"
                        f"INSERT INTO schema_migrations (version, applied_at) VALUES ({version}, strftime('%s', 'now'));\n"
                        "COMMIT;"
                    )
                except BaseException:
                    if conn.in_transaction:
                        conn.rollback()
                    conn.close()
                    raise
        return conn

    def connect_existing(self, *, remaining_seconds) -> sqlite3.Connection:
        """Bounded lock wait, existing configured DB only; never initialize/migrate."""
        if (self._configured_path is None or type(remaining_seconds) not in (int, float)
                or not math.isfinite(remaining_seconds) or not 0 < remaining_seconds <= 12):
            raise ValueError('existing database unavailable')
        path = self._configured_path.absolute()
        if path.is_symlink() or not path.is_file():
            raise ValueError('existing database unavailable')
        conn = sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, timeout=remaining_seconds)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute('PRAGMA foreign_keys=ON')
            conn.execute('PRAGMA secure_delete=ON')
            conn.execute(f'PRAGMA busy_timeout={math.floor(remaining_seconds * 1000)}')
            installed = {r[0] for r in conn.execute('SELECT version FROM schema_migrations WHERE version IN (83,84,87)')}
            if installed != {83,84,87}:
                raise ValueError('phase record schema unavailable')
            return conn
        except BaseException:
            conn.close()
            raise


def _apply_migration_with_fk_off(conn: sqlite3.Connection, version: int, sql: str) -> None:
    """Apply one parent-table rebuild migration with foreign keys disabled.

    ``executescript`` commits any open transaction before running its script,
    so the ``BEGIN IMMEDIATE`` must be part of the script itself.  The
    migration SQL deliberately omits both the version insert and ``COMMIT``;
    those happen only after the foreign-key check succeeds.
    """
    if conn.in_transaction:
        conn.close()
        raise RuntimeError(f"Gateway migration {version} started inside a transaction")
    committed = False
    try:
        conn.execute("PRAGMA foreign_keys=OFF")
        if conn.execute("PRAGMA foreign_keys").fetchone()[0] != 0:
            raise RuntimeError("Gateway migration could not disable foreign keys")
        conn.executescript(f"BEGIN IMMEDIATE;\n{sql}\n")
        if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise sqlite3.IntegrityError(f"Gateway migration {version} left foreign-key violations")
        conn.execute(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (?, strftime('%s', 'now'))",
            (version,),
        )
        conn.commit()
        committed = True
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            if conn.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
                raise RuntimeError("Gateway migration could not restore foreign keys")
        except BaseException:
            conn.close()
            raise
        finally:
            if not committed:
                conn.close()
