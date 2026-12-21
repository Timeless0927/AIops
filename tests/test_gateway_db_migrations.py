"""Focused transaction tests for Gateway migrations with foreign keys disabled."""

from __future__ import annotations

import sqlite3

import pytest

from apps.aiops_k8s_gateway import gateway_db


@pytest.fixture
def isolated_migration_registry(tmp_path):
    # Complete lazy registration before snapshotting the registry restored below.
    gateway_db.GatewayDatabase(tmp_path / "registry-baseline.db").connect().close()
    migrations = gateway_db._MIGRATIONS.copy()  # noqa: SLF001 - registry seam under test
    modes = gateway_db._MIGRATION_FK_OFF.copy()  # noqa: SLF001 - registry seam under test
    try:
        yield
    finally:
        gateway_db._MIGRATIONS.clear()  # noqa: SLF001
        gateway_db._MIGRATIONS.update(migrations)  # noqa: SLF001
        gateway_db._MIGRATION_FK_OFF.clear()  # noqa: SLF001
        gateway_db._MIGRATION_FK_OFF.update(modes)  # noqa: SLF001


def _register(version: int, sql: str, *, fk_off: bool = True) -> None:
    gateway_db.register_migrations(((version, sql),), fk_off=fk_off)


@pytest.fixture
def opened_connections(monkeypatch):
    opened = []
    connect = sqlite3.connect

    class ObservedConnection(sqlite3.Connection):
        foreign_keys_at_close = None

        def close(self):
            self.foreign_keys_at_close = self.execute("PRAGMA foreign_keys").fetchone()[0]
            super().close()

    def open_connection(*args, **kwargs):
        conn = connect(*args, **kwargs, factory=ObservedConnection)
        opened.append(conn)
        return conn

    monkeypatch.setattr(sqlite3, "connect", open_connection)
    return opened


def _existing_parent_and_child(tmp_path):
    _register(9000, """
        CREATE TABLE fk_parent (id INTEGER PRIMARY KEY, marker TEXT NOT NULL);
        CREATE TABLE fk_child (id INTEGER PRIMARY KEY, parent_id INTEGER NOT NULL REFERENCES fk_parent(id));
        INSERT INTO fk_parent VALUES (1, 'original');
        INSERT INTO fk_child VALUES (1, 1);
    """, fk_off=False)
    database = gateway_db.GatewayDatabase(tmp_path / "gateway.db")
    database.connect().close()
    return database


def test_registration_conflict_includes_fk_mode(isolated_migration_registry):
    _register(9001, "CREATE TABLE migration_mode_probe (id INTEGER PRIMARY KEY)")

    with pytest.raises(RuntimeError, match="already registered"):
        gateway_db.register_migrations(((9001, "CREATE TABLE migration_mode_probe (id INTEGER PRIMARY KEY)"),), fk_off=False)
    with pytest.raises(RuntimeError, match="already registered"):
        _register(9001, "CREATE TABLE migration_mode_probe (id TEXT PRIMARY KEY)")


def test_fk_off_success_commits_schema_data_and_version(tmp_path, isolated_migration_registry):
    database = _existing_parent_and_child(tmp_path)
    _register(9002, """
        CREATE TABLE fk_parent_new (id INTEGER PRIMARY KEY, marker TEXT NOT NULL, added TEXT DEFAULT 'ready');
        INSERT INTO fk_parent_new (id, marker) SELECT id, marker FROM fk_parent;
        DROP TABLE fk_parent;
        ALTER TABLE fk_parent_new RENAME TO fk_parent;
    """)

    with database.connect() as conn:
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert tuple(conn.execute("SELECT * FROM fk_parent").fetchone()) == (1, "original", "ready")
        assert conn.execute("SELECT parent_id FROM fk_child").fetchone()[0] == 1
        assert conn.execute("SELECT version FROM schema_migrations WHERE version=9002").fetchone()[0] == 9002
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_fk_off_sql_failure_rolls_back_everything_and_closes_failed_upgrade(tmp_path, isolated_migration_registry, opened_connections):
    database = _existing_parent_and_child(tmp_path)
    _register(9003, """
        UPDATE fk_parent SET marker='changed';
        CREATE TABLE fk_partial (id INTEGER PRIMARY KEY);
        INSERT INTO fk_partial VALUES (1);
        THIS IS NOT VALID SQL;
    """)

    with pytest.raises(sqlite3.Error):
        database.connect()

    failed = opened_connections[-1]
    assert failed.foreign_keys_at_close == 1
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        failed.execute("SELECT 1")

    with sqlite3.connect(tmp_path / "gateway.db") as conn:
        assert conn.execute("SELECT name FROM sqlite_master WHERE name='fk_partial'").fetchone() is None
        assert conn.execute("SELECT marker FROM fk_parent").fetchone()[0] == "original"
        assert conn.execute("SELECT parent_id FROM fk_child").fetchone()[0] == 1
        assert conn.execute("SELECT version FROM schema_migrations WHERE version=9003").fetchone() is None


def test_fk_off_foreign_key_violation_rolls_back_everything(tmp_path, isolated_migration_registry, opened_connections):
    database = _existing_parent_and_child(tmp_path)
    _register(9004, """
        ALTER TABLE fk_parent ADD COLUMN failed_column TEXT;
        UPDATE fk_parent SET marker='changed';
        INSERT INTO fk_child VALUES (2, 404);
    """)

    with pytest.raises(sqlite3.IntegrityError, match="foreign-key"):
        database.connect()

    failed = opened_connections[-1]
    assert failed.foreign_keys_at_close == 1
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        failed.execute("SELECT 1")

    with sqlite3.connect(tmp_path / "gateway.db") as conn:
        assert [row[1] for row in conn.execute("PRAGMA table_info(fk_parent)")] == ["id", "marker"]
        assert conn.execute("SELECT marker FROM fk_parent").fetchone()[0] == "original"
        assert conn.execute("SELECT id,parent_id FROM fk_child").fetchall() == [(1, 1)]
        assert conn.execute("SELECT version FROM schema_migrations WHERE version=9004").fetchone() is None
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_default_migration_keeps_existing_path(tmp_path, isolated_migration_registry):
    _register(9005, "CREATE TABLE default_mode_probe (id INTEGER PRIMARY KEY);", fk_off=False)

    with gateway_db.GatewayDatabase(tmp_path / "gateway.db").connect() as conn:
        assert gateway_db._MIGRATION_FK_OFF[9005] is False  # noqa: SLF001
        assert conn.execute("SELECT name FROM sqlite_master WHERE name='default_mode_probe'").fetchone() is not None
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
