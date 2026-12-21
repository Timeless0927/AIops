"""Forward migration of synthetic pre-C1 Runtime SQLite, including atomic failure."""
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from apps.aiops_dsh_runtime.input_delivery import ImageDeliveryReceipts
from apps.aiops_dsh_runtime.model_provider_repository import ModelProviderRepository, migrate
from apps.aiops_dsh_runtime import model_provider_repository as repository
from test_dsh_input_delivery import execution_input, owner, terminal


OLD_SCHEMA = """
CREATE TABLE model_provider_schema_migrations (version INTEGER PRIMARY KEY, applied_at REAL NOT NULL);
CREATE TABLE runtime_image_delivery (
    operation_id TEXT PRIMARY KEY, native_id TEXT NOT NULL, model_revision TEXT NOT NULL,
    profile_digest TEXT NOT NULL, runtime_epoch TEXT NOT NULL,
    before_seq INTEGER NOT NULL CHECK (before_seq >= -1), image_count INTEGER NOT NULL CHECK (image_count>0),
    input_seq INTEGER, turn_start_seq INTEGER, turn_end_seq INTEGER,
    state TEXT NOT NULL CHECK (state IN ('reserved','complete','failed','unknown')), error_code TEXT,
    CHECK (state='reserved' OR (input_seq IS NOT NULL AND turn_start_seq IS NOT NULL AND turn_end_seq IS NOT NULL
        AND input_seq>before_seq AND turn_start_seq>before_seq AND turn_end_seq>input_seq AND turn_end_seq>turn_start_seq)),
    CHECK (state!='complete' OR error_code IS NULL)
);
CREATE INDEX runtime_image_delivery_native ON runtime_image_delivery(native_id,state);
"""


def old_database(path):
    # Prior Runtime's six positional migrations are already recorded. Only the
    # owned capability's schema/data is needed; no user DB or provider secrets.
    with sqlite3.connect(path) as connection:
        connection.executescript(OLD_SCHEMA)
        connection.executemany("INSERT INTO model_provider_schema_migrations VALUES (?,1)", [(i,) for i in range(1, 7)])
        for state in ("reserved", "complete", "failed", "unknown"):
            seqs = (None, None, None) if state == "reserved" else (1, 0, 3)
            connection.execute("INSERT INTO runtime_image_delivery VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                               (state, state + "-native", "revision-1", "a" * 64, "dispatch-epoch", -1, 1,
                                *seqs, state, "model_failed" if state == "failed" else None))


def tables(path):
    with sqlite3.connect(path) as connection:
        return {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def test_old_images_migrate_once_preserving_terminal_proof_and_unknown_identity(tmp_path):
    path = tmp_path / "runtime.db"
    old_database(path)
    ModelProviderRepository(path)
    store = ImageDeliveryReceipts(path)
    for state in ("complete", "failed"):
        native = terminal(state, native_id=state + "-native", execution="completed" if state == "complete" else "failed")
        projected = store.project(state + "-native", native)
        assert projected == {"state": state, "runtime_epoch": "dispatch-epoch",
                             "error_code": None if state == "complete" else "model_failed"}
    pending = store.recover_pending()
    assert {row["operation_id"] for row in pending} == {"reserved", "unknown"}
    assert all(row["capacity_class"] is None and row["child_generation"] is None and row["request_digest"] is None
               and row["legacy"] == 1 and row["outcome"] == "unknown" for row in pending)
    assert "runtime_image_delivery" not in tables(path)
    before = path.read_bytes()
    ModelProviderRepository(path)
    assert path.read_bytes() == before
    with sqlite3.connect(path) as connection:
        assert list(connection.execute("SELECT version FROM model_provider_schema_migrations ORDER BY version")) == [
            (i,) for i in range(1, 10)]
        assert connection.execute("SELECT count(*) FROM runtime_input_delivery").fetchone() == (4,)


def test_migration_drop_failure_rolls_back_copy_and_version_then_reopen_succeeds(tmp_path, monkeypatch):
    path = tmp_path / "runtime.db"
    old_database(path)
    real_connect = repository.connect
    def guarded_connect(db_path):
        connection = real_connect(db_path)
        connection.set_authorizer(lambda action, name, *_: sqlite3.SQLITE_DENY
                                  if action == sqlite3.SQLITE_DROP_TABLE and name == "runtime_image_delivery"
                                  else sqlite3.SQLITE_OK)
        return connection
    with monkeypatch.context() as patch:
        patch.setattr(repository, "connect", guarded_connect)
        with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
            ModelProviderRepository(path)
    assert "runtime_input_delivery" not in tables(path)
    assert "runtime_image_delivery" in tables(path)
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT count(*) FROM runtime_image_delivery").fetchone() == (4,)
        assert connection.execute("SELECT max(version) FROM model_provider_schema_migrations").fetchone() == (6,)
    ModelProviderRepository(path)
    assert "runtime_image_delivery" not in tables(path)
    assert len(ImageDeliveryReceipts(path).recover_pending()) == 2


def test_bad_migration_copy_cannot_destroy_original_facts(tmp_path):
    path = tmp_path / "runtime.db"
    old_database(path)
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA ignore_check_constraints=ON")
        connection.execute("UPDATE runtime_image_delivery SET image_count=0 WHERE operation_id='unknown'")
    with pytest.raises(sqlite3.IntegrityError):
        ModelProviderRepository(path)
    assert "runtime_input_delivery" not in tables(path)
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT image_count FROM runtime_image_delivery WHERE operation_id='unknown'").fetchone() == (0,)
        assert connection.execute("SELECT max(version) FROM model_provider_schema_migrations").fetchone() == (6,)


@pytest.mark.parametrize("existing", [False, True])
def test_concurrent_migration_rechecks_versions_under_write_lock(tmp_path, existing):
    path = tmp_path / "runtime.db"
    if existing:
        old_database(path)
    barrier = Barrier(2)
    def open_store(_):
        barrier.wait(timeout=3)
        return ModelProviderRepository(path).db_path
    with ThreadPoolExecutor(max_workers=2) as workers:
        assert list(workers.map(open_store, [0, 1])) == [path, path]
    assert "runtime_image_delivery" not in tables(path)
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT count(*) FROM model_provider_schema_migrations").fetchone() == (9,)
        assert connection.execute("SELECT count(*) FROM runtime_input_delivery").fetchone() == (4 if existing else 0,)


def test_migration_runner_does_not_record_partial_or_incomplete_script(tmp_path):
    path = tmp_path / "runtime.db"
    with pytest.raises(sqlite3.OperationalError, match="incomplete input"):
        migrate(path, [(1, "CREATE TABLE incomplete (")])
    assert tables(path) == set()


def test_migration_runner_preserves_sqlite_script_statement_boundaries(tmp_path):
    path = tmp_path / "runtime.db"
    migrate(path, [(1, "CREATE TABLE fact (value TEXT); CREATE TRIGGER add_fact AFTER INSERT ON fact "
                      "WHEN NEW.value='first;value' BEGIN INSERT INTO fact VALUES ('second'); END; "
                      "INSERT INTO fact VALUES ('first;value')")])
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT value FROM fact ORDER BY rowid").fetchall() == [('first;value',), ('second',)]


@pytest.mark.parametrize("changes", [
    {"request_digest": None}, {"child_generation": None}, {"capacity_class": None},
    {"dispatch_state": "not_dispatched"}, {"quiesced": 1},
    {"outcome": "complete"}, {"outcome": "failed"}, {"image_count": -1},
])
def test_schema_rejects_unsafe_partial_facts(tmp_path, changes):
    store = ImageDeliveryReceipts(ModelProviderRepository(tmp_path / "runtime.db").db_path)
    store.reserve("native-1", execution_input(), -1, 0)
    with sqlite3.connect(store.db_path) as connection:
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("UPDATE runtime_input_delivery SET " + ",".join(k + "=?" for k in changes), tuple(changes.values()))
    assert store.get(owner())["outcome"] == "pending"


def test_budget_check_rebuild_preserves_all_pre9_values_indexes_and_rollback(tmp_path):
    from apps.aiops_dsh_runtime.model_provider_repository import _MIGRATIONS, migrate
    def index_shape(conn):
        return sorted((row[1], row[2], conn.execute('PRAGMA index_info("'+row[1]+'")').fetchall())
                      for row in conn.execute('PRAGMA index_list(runtime_input_delivery)').fetchall())
    path = tmp_path / 'pre9.db'
    old_database(path)
    migrate(path, _MIGRATIONS[:8])
    with sqlite3.connect(path) as conn:
        before = conn.execute('SELECT * FROM runtime_input_delivery ORDER BY operation_id').fetchall()
        indexes = index_shape(conn)
        conn.execute('CREATE TABLE runtime_input_delivery_budget(blocker INTEGER)')
    with pytest.raises(sqlite3.OperationalError, match='already exists'):
        ModelProviderRepository(path)
    with sqlite3.connect(path) as conn:
        assert conn.execute('SELECT * FROM runtime_input_delivery ORDER BY operation_id').fetchall() == before
        assert conn.execute('SELECT max(version) FROM model_provider_schema_migrations').fetchone() == (8,)
        assert index_shape(conn) == indexes
        conn.execute('DROP TABLE runtime_input_delivery_budget')
    ModelProviderRepository(path)
    with sqlite3.connect(path) as conn:
        assert conn.execute('SELECT * FROM runtime_input_delivery ORDER BY operation_id').fetchall() == before
        assert conn.execute('SELECT max(version) FROM model_provider_schema_migrations').fetchone() == (9,)
        assert index_shape(conn) == indexes
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
