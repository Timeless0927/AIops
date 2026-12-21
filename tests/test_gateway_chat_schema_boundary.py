"""Database-first Source prerequisites and the public Chat deletion boundary."""

import hashlib
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from apps.aiops_k8s_gateway.gateway_db import GatewayDatabase


def test_scanning_migration_after_identity_first_boot_in_a_fresh_process(tmp_path):
    script = """
import sys
from pathlib import Path
sys.path.insert(0, 'tests')
from dsh_gateway_fixtures import gateway_state
from test_gateway_chat_attachment_replays import prepared
state = gateway_state(Path(sys.argv[1]))
service, chats, files, runtime, actor, chat, attachment, raw, scans = prepared(state)
assert files.download(actor.actor.actor_id, chat, attachment)[0] == raw
assert scans == [raw] and runtime.inputs == []
"""
    result = subprocess.run([sys.executable, "-c", script, str(tmp_path)], capture_output=True, text=True, timeout=30, check=False)
    assert result.returncode == 0, result.stderr


def test_attachment_scan_migration_keeps_old_ready_unproven_and_registers_once(tmp_path, monkeypatch):
    from apps.aiops_k8s_gateway import gateway_db
    from apps.aiops_k8s_gateway.chat_attachments import ChatAttachments
    from apps.aiops_k8s_gateway.chat_sessions import ChatSessions

    path = tmp_path / "gateway.db"
    database = GatewayDatabase(path)
    files = ChatAttachments(database)
    digest = hashlib.sha256(b"old").hexdigest()
    with monkeypatch.context() as previous:
        previous.delitem(gateway_db._MIGRATIONS, 102)
        chat = ChatSessions(database).create("owner", idempotency_key="old")["id"]
        with closing(database.connect()) as conn:
            conn.execute("INSERT INTO chat_attachment_blobs VALUES (?,3)", (digest,))
            conn.execute("""INSERT INTO chat_attachments(id,owner_id,session_id,filename,content_type,
                declared_size,size,sha256,status,parse_state,reserve_key,reserve_hash,created_at,updated_at)
                VALUES ('old-file','owner',?,'old.txt','text/plain',3,3,?,'ready','ready','old',?,1,1)""", (chat, digest, digest))
            conn.commit()
            assert "scan_sha256" not in {row[1] for row in conn.execute("PRAGMA table_info(chat_attachments)")}
    assert files.get("owner", chat, "old-file")["status"] == "ready"
    scanned = ChatAttachments(database, scanning_enabled=True)
    view = scanned.get("owner", chat, "old-file")
    assert view["status"] == "failed" and view["rejection_code"] == "scan_required"
    with closing(database.connect()) as conn:
        assert conn.execute("SELECT status,scan_sha256 FROM chat_attachments").fetchone()[:] == ("ready", None)
        versions = conn.execute("SELECT version,applied_at FROM schema_migrations").fetchall()
        assert [row[0] for row in versions].count(102) == 1
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert ChatAttachments(GatewayDatabase(path), scanning_enabled=True).get("owner", chat, "old-file") == view
    with closing(database.connect()) as conn:
        assert conn.execute("SELECT version,applied_at FROM schema_migrations").fetchall() == versions


def test_native_chat_after_database_first_boot_keeps_schema_dependencies_complete(tmp_path: Path) -> None:
    path = tmp_path / "gateway.db"
    database = GatewayDatabase(path)
    loaded_before = set(sys.modules)
    with closing(database.connect()) as conn:
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert not {
        "apps.aiops_k8s_gateway.main", "apps.aiops_k8s_gateway.incident",
        "apps.aiops_k8s_gateway.investigation_dispatch", "apps.aiops_k8s_gateway.investigation_events",
        "apps.aiops_k8s_gateway.investigation_retirement_schema",
        "apps.aiops_k8s_gateway.chat_sessions", "apps.aiops_k8s_gateway.dsh_chat",
    } & (sys.modules.keys() - loaded_before)

    # Only now load and assemble the real public consumers and controlled Runtime.
    from dsh_gateway_fixtures import gateway_state
    from test_gateway_dsh_messages import core, message, query_count, upload

    state = gateway_state(tmp_path)
    service, chats, files, runtime = core(state)
    session = state.session("bob")
    owner = session.actor.actor_id
    chat_id = chats.create(owner, engine="dsh", idempotency_key="database-first")["id"]
    attachment = upload(files, owner, chat_id)
    receipt, created = service.submit_input(
        session, chat_id, message(attachments=[attachment["id"]]), request_id="database-first-send",
    )
    assert created and receipt["admission"] == "submitted"
    assert files.list(owner, chat_id)[0]["input_id"] == receipt["input_id"]
    with closing(database.connect()) as conn:
        versions = conn.execute("SELECT version, applied_at FROM schema_migrations ORDER BY version").fetchall()
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []

    restarted, _, reopened_files, _ = core(state, runtime, epoch="database-first-reopened")
    assert restarted.analysis(session, chat_id, request_id="reopen")["execution"] == "completed"
    events = restarted.history(session, chat_id, request_id="history")["events"]
    assert events[0]["display"]["input_id"] == receipt["input_id"]
    assert reopened_files.list(owner, chat_id)[0]["input_id"] == receipt["input_id"]
    assert len(runtime.inputs) == 1 and query_count(state) == 0
    with closing(GatewayDatabase(path).connect()) as conn:
        assert conn.execute("SELECT version, applied_at FROM schema_migrations ORDER BY version").fetchall() == versions
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_database_first_then_public_chat_delete_is_idempotent_and_private(tmp_path: Path) -> None:
    path = tmp_path / "gateway.db"
    with closing(GatewayDatabase(path).connect()) as conn:
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1

    # Import the public consumer only after the database-only initialization.
    from apps.aiops_k8s_gateway.chat_sessions import ChatError, ChatSessions

    ids = iter(("delete-me", "keep-me"))
    chats = ChatSessions(path, clock=lambda: 1000.0, id_factory=lambda: next(ids))
    first = chats.create("owner", idempotency_key="create-1")
    second = chats.create("owner", idempotency_key="create-2")
    receipt = chats.delete("owner", str(first["id"]), idempotency_key="delete-1")
    assert receipt == {"chat_session_id": first["id"], "deleted": True}
    reopened = ChatSessions(path, clock=lambda: 1000.0)
    assert reopened.delete("owner", str(first["id"]), idempotency_key="delete-1") == receipt
    assert reopened.get("owner", str(second["id"])) == second
    with pytest.raises(ChatError) as hidden:
        reopened.get("other-user", str(second["id"]))
    assert hidden.value.code == "chat_not_found"
    with closing(GatewayDatabase(path).connect()) as conn:
        assert conn.execute("SELECT count(*) FROM chat_sessions WHERE id='delete-me'").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM chat_session_mutations WHERE action='delete'").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_fresh_database_has_complete_foreign_key_targets(tmp_path: Path) -> None:
    loaded_before = set(sys.modules)
    database = GatewayDatabase(tmp_path / "gateway.db")
    with closing(database.connect()) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        targets = {r[2] for table in tables for r in conn.execute(f'PRAGMA foreign_key_list("{table}")')}
        assert targets and targets <= tables
        assert {"tool_calls", "investigations", "chat_sessions", "connector_commands"} <= targets
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        versions = conn.execute("SELECT version, applied_at FROM schema_migrations ORDER BY version").fetchall()
        # Required closure, without excluding schemas registered by real consumers.
        assert {
            1, 2, 3, 4, 5, 6, 10, 18, 38, 43, 44, 45, 46, 47, 51, 69, 70, 75, 76, 81, 84, 87, 91,
        } <= {r[0] for r in versions}
        conn.execute("INSERT INTO incidents(id,title,severity,status,created_at,updated_at) "
                     "VALUES ('retained','retained','low','active',1,1)")
        conn.commit()
        retained = tuple(conn.execute("SELECT * FROM incidents WHERE id='retained'").fetchone())
    with closing(database.connect()) as conn:
        assert conn.execute("SELECT version, applied_at FROM schema_migrations ORDER BY version").fetchall() == versions
        assert tuple(conn.execute("SELECT * FROM incidents WHERE id='retained'").fetchone()) == retained
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert not {
        "apps.aiops_k8s_gateway.incident", "apps.aiops_k8s_gateway.main",
        "apps.aiops_k8s_gateway.tool_access", "apps.aiops_k8s_gateway.chat_sessions",
    } & (sys.modules.keys() - loaded_before)


def _partial_source_predecessor(path: Path) -> None:
    """Rebuild the observed partial predecessor from unchanged production SQL.

    These imports supply historical migration data only. No registry mutation,
    dummy FK targets, disabled triggers, or new connect initialization is used.
    """
    from aiops.domain.identity import SQLiteIdentityStore
    from apps.aiops_k8s_gateway import connector_commands, gateway_db, resource_catalog  # noqa: F401
    from apps.aiops_k8s_gateway.chat_sessions import ChatSessions

    ChatSessions(path, clock=lambda: 1000.0)  # Registers the original branch schema, without connecting.
    SQLiteIdentityStore(path).close()
    versions = (1, 2, 4, 10, 38, 45, 46, 51, 52, 53, 54, 59, 61, 70, 76, 81, 84, 87)
    with closing(sqlite3.connect(path)) as conn:
        conn.create_function("sha256", 1, lambda value: hashlib.sha256(value.encode()).hexdigest(), deterministic=True)
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at REAL NOT NULL)")
        for version in versions:
            # Read the real declarations and their FK mode, never alter the registry.
            sql = gateway_db._MIGRATIONS[version]
            fk_off = gateway_db._MIGRATION_FK_OFF[version]
            if fk_off:
                conn.execute("PRAGMA foreign_keys=OFF")
            conn.executescript(f"BEGIN IMMEDIATE;\n{sql}\n")
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
            conn.execute("INSERT INTO schema_migrations VALUES (?, 1)", (version,))
            conn.commit()
            conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("INSERT INTO chat_sessions(id,owner_id,title,create_key,create_hash,created_at,updated_at,expires_at) "
                     "VALUES ('retained','owner','historical','create-old',?,1,1,9999)", ("a" * 64,))
        conn.execute("INSERT INTO chat_messages(id,session_id,role,status,position,content,created_at,updated_at) "
                     "VALUES ('message-old','retained','user','completed',1,'old question',1,1)")
        conn.execute("INSERT INTO chat_events(session_id,type,idempotency_key,payload_json,created_at) "
                     "VALUES ('retained','session.created','event-old','{}',1)")
        conn.execute("INSERT INTO chat_session_mutations(owner_id,session_id,action,idempotency_key,request_hash,response_json,created_at) "
                     "VALUES ('owner','retained','update','receipt-old',?,'{}',1)", ("b" * 64,))
        conn.execute("INSERT INTO admin_audit(target_type,action,reason,result,request_id,created_at) "
                     "VALUES ('chat','historical','retained','accepted','audit-old',1)")
        conn.execute("INSERT INTO source_evidence_sources(source_key) VALUES ('source-old')")
        conn.execute("INSERT INTO source_evidence_records VALUES "
                     "(?,'issuer','source_policy','old',1,'source-old',NULL,?,'{}','old','future')", ("c" * 64, b"{}"))
        conn.commit()


def test_partial_source_predecessor_fails_before_chat_mutation(tmp_path: Path) -> None:
    path = tmp_path / "partial.db"
    _partial_source_predecessor(path)
    # Capture every existing business table using its original columns, allowing
    # earlier schema versions to commit before a later migration refuses the DB.
    with closing(sqlite3.connect(path)) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"tool_calls", "investigations"}.isdisjoint(tables)
        columns = {t: [r[1] for r in conn.execute(f'PRAGMA table_info("{t}")')]
                   for t in tables - {"schema_migrations", "sqlite_sequence"}}
        before = {t: conn.execute(f'SELECT * FROM "{t}" ORDER BY rowid').fetchall() for t in columns}
        assert all(before[t] for t in ("chat_sessions", "chat_messages", "chat_events", "chat_session_mutations",
                                      "admin_audit", "source_evidence_sources", "source_evidence_records"))
        trigger = conn.execute("SELECT sql FROM sqlite_master WHERE name='source_evidence_read_link'").fetchone()[0]

    from apps.aiops_k8s_gateway.chat_sessions import ChatSessions

    with pytest.raises(sqlite3.OperationalError, match="source_evidence_read_link: no such table: main.tool_calls"):
        ChatSessions(path, clock=lambda: 1000.0).delete("owner", "retained", idempotency_key="delete-new")

    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
        for table, names in columns.items():
            projection = ",".join(f'"{name}"' for name in names)
            assert conn.execute(f'SELECT {projection} FROM "{table}" ORDER BY rowid').fetchall() == before[table]
        assert conn.execute("SELECT count(*) FROM chat_sessions WHERE id='retained'").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM chat_session_mutations WHERE idempotency_key='delete-new'").fetchone()[0] == 0
        assert conn.execute("SELECT sql FROM sqlite_master WHERE name='source_evidence_read_link'").fetchone()[0] == trigger
        new_tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")} - tables
        assert all(conn.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0] == 0 for t in new_tables)


@pytest.mark.parametrize("consumer", ["chat_sessions", "chat_attachments", "dsh_chat_message_schema", "chat_branch_schema"])
def test_branch_schema_registration_stays_at_consumer_assembly(tmp_path: Path, consumer: str) -> None:
    """Use a fresh interpreter so another selected Module cannot register 52 first."""
    import json
    import subprocess
    import textwrap

    probe = textwrap.dedent('''
        import hashlib
        import importlib
        import json
        import sys
        from contextlib import closing
        from pathlib import Path

        from apps.aiops_k8s_gateway.gateway_db import GatewayDatabase
        from apps.aiops_k8s_gateway import gateway_db

        path, consumer = Path(sys.argv[1]), sys.argv[2]
        database = GatewayDatabase(path)
        with closing(database.connect()) as conn:
            assert 52 not in gateway_db._MIGRATIONS
            assert conn.execute("SELECT count(*) FROM schema_migrations WHERE version=52").fetchone()[0] == 0
            assert "current_head_id" not in {row[1] for row in conn.execute("PRAGMA table_info(chat_sessions)")}
            assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        module = importlib.import_module("apps.aiops_k8s_gateway." + consumer)
        if consumer in {"chat_sessions", "chat_attachments"}:
            assert 52 not in gateway_db._MIGRATIONS
            if consumer == "chat_sessions":
                module.ChatSessions(database)
            else:
                module.ChatAttachments(database)
        assert gateway_db._MIGRATION_FK_OFF[52] is False
        sql_digest = hashlib.sha256(gateway_db._MIGRATIONS[52].encode()).hexdigest()
        with closing(database.connect()) as conn:
            assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
            assert "current_head_id" in {row[1] for row in conn.execute("PRAGMA table_info(chat_sessions)")}
            assert "parent_id" in {row[1] for row in conn.execute("PRAGMA table_info(chat_messages)")}
            applied_at = conn.execute("SELECT applied_at FROM schema_migrations WHERE version=52").fetchone()[0]
        with closing(database.connect()) as conn:
            assert [tuple(row) for row in conn.execute("SELECT applied_at FROM schema_migrations WHERE version=52")] == [(applied_at,)]
        print(json.dumps({"sql_sha256": sql_digest, "version": 52}))
    ''')
    result = subprocess.run(
        [sys.executable, "-B", "-c", probe, str(tmp_path / "gateway.db"), consumer],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=30, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout) == {
        "sql_sha256": "f649a3c071b9ba503a2a635d1ce30941498d43243b9c5ac510aff2c16c170693",
        "version": 52,
    }
