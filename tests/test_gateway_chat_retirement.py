"""Forward legacy Chat retirement through the real migration runner and GC."""

import hashlib
import json
import sqlite3
from contextlib import contextmanager

import pytest
from chat_history_fixtures import (
    seed_committed_handoff,
    seed_legacy_branch_history,
    seed_legacy_session,
)
from dsh_handoff_fixtures import handoff_state, transfer

from apps.aiops_k8s_gateway import gateway_db, main  # noqa: F401 - real assembled registry
from apps.aiops_k8s_gateway.chat_attachments import ChatAttachmentError
from apps.aiops_k8s_gateway.chat_sessions import ChatError, ChatSessions


@contextmanager
def predecessor(monkeypatch):
    """Initialize the actual pre-100 schema, never disable FK or fake a ledger."""
    from apps.aiops_k8s_gateway import chat_sessions

    ChatSessions(
        gateway_db.GatewayDatabase()
    )  # preload declarations before freezing the registry
    register = gateway_db.register_migrations
    with monkeypatch.context() as patch:
        patch.setattr(
            gateway_db,
            "_MIGRATIONS",
            {v: sql for v, sql in gateway_db._MIGRATIONS.items() if v < 100},
        )
        patch.setattr(
            gateway_db,
            "_MIGRATION_FK_OFF",
            {v: f for v, f in gateway_db._MIGRATION_FK_OFF.items() if v < 100},
        )

        def historical(items, *, fk_off=False):
            register(((v, sql) for v, sql in items if v < 100), fk_off=fk_off)

        patch.setattr(gateway_db, "register_migrations", historical)
        patch.setattr(chat_sessions, "register_migrations", historical)
        yield


def rows(database, tables):
    with database.connect() as conn:
        return {
            t: [dict(r) for r in conn.execute(f'SELECT * FROM "{t}" ORDER BY rowid')]
            for t in tables
        }


def load_mixed(tmp_path, monkeypatch):
    # These are real native receipts, Human Input and pins; no source payload clone.
    with predecessor(monkeypatch):
        env = handoff_state(tmp_path)
        state, _, _, _, _, chats, files, _, session, native_id, _, _ = env
        pinned = files.reserve(
            session.actor.actor_id,
            native_id,
            filename="native.txt",
            content_type="text/plain",
            declared_size=3,
            idempotency_key="native-pin",
        )
        # Native pin lifecycle has its own direct test; the saved native payload is protected here.
        files.upload(
            session.actor.actor_id,
            native_id,
            pinned["id"],
            b"pin",
            idempotency_key="native-upload",
        )
        from test_gateway_dsh_messages import message

        chat = env[4]
        cursor = chat.analysis(session, native_id, request_id="before-pin")["cursor"]
        chat.submit_input(
            session,
            native_id,
            message(key="with-pin", cursor=cursor, attachments=[pinned["id"]]),
            request_id="pin",
        )
        refs = [
            e["handoff"]
            for e in chat.history(session, native_id, request_id="pin-history")[
                "events"
            ][-2:]
        ]
        accepted = transfer(env, refs=refs)
        owner = session.actor.actor_id
        for outcome in ("completed", "failed", "sending", "unknown", "cancelled"):
            seed_legacy_session(
                state.database,
                chats=chats,
                owner_id=owner,
                idempotency_key=outcome,
                session_id=outcome,
            )
            seed_legacy_branch_history(
                state.database,
                chats=chats,
                owner_id=owner,
                session_id=outcome,
                case="original",
                outcome=outcome,
            )
        for case in ("edit", "reload-edit"):
            seed_legacy_branch_history(
                state.database,
                chats=chats,
                owner_id=owner,
                session_id="completed",
                case=case,
            )
        seed_legacy_session(
            state.database,
            chats=chats,
            owner_id=owner,
            idempotency_key="empty",
            session_id="empty",
        )
        metadata = chats.get(owner, "completed")
        with state.database.connect() as conn:
            conn.execute(
                "INSERT INTO chat_events(session_id,type,idempotency_key,payload_json,created_at) VALUES ('empty','session.created','empty','{}',1)"
            )
            # An earlier successful PATCH saved the entire payload, including forbidden extra fields.
            response = {
                **metadata,
                "messages": [{"content": "PRIVATE_OLD_PAYLOAD"}],
                "current_branch_head_id": "completed-a0",
                "event_cursor": 123,
                "unknown_extra": "secret",
            }
            from apps.aiops_k8s_gateway.chat_sessions import _hash

            conn.execute(
                """INSERT INTO chat_session_mutations
                (owner_id,session_id,action,idempotency_key,request_hash,before_json,response_json,created_at)
                VALUES (?,'completed','update','old-patch',?,'{}',?,1)""",
                (
                    owner,
                    _hash({"title": "old-title", "pinned": None, "archived": None}),
                    json.dumps(response),
                ),
            )
        # Source blobs are fixed predecessor data, shared once with a native attachment.
        for sid, raw in [("completed", b"old"), ("empty", b"gc!"), ("failed", b"pin")]:
            digest = hashlib.sha256(raw).hexdigest()
            blob = tmp_path / "chat-attachments" / "blobs" / digest
            blob.parent.mkdir(parents=True, exist_ok=True)
            blob.write_bytes(raw)
            with state.database.connect() as conn:
                conn.execute(
                    "INSERT OR IGNORE INTO chat_attachment_blobs VALUES (?,?)",
                    (digest, len(raw)),
                )
                conn.execute(
                    """INSERT INTO chat_attachments
                    (id,owner_id,session_id,filename,content_type,declared_size,size,sha256,status,reserve_key,reserve_hash,
                     message_id,created_at,updated_at,parse_state,model_use_status)
                    VALUES (?,?,?,'old.txt','text/plain',3,3,?,'ready',?,? ,?,1,1,'ready','included')""",
                    (
                        "file-" + sid,
                        owner,
                        sid,
                        digest,
                        "reserve-" + sid,
                        "a" * 64,
                        sid + "-u0" if sid != "empty" else None,
                    ),
                )
        seed_committed_handoff(
            state.database,
            actor_id=owner,
            session_id="completed",
            message_ids=["completed-u0"],
            idempotency_key="saved-legacy",
            target_incident_id=accepted["incident_id"],
        )
        from apps.aiops_k8s_gateway.investigation_events import InvestigationEvents

        events = InvestigationEvents(state.database, clock=lambda: state.now[0])
        assertion = events.submit_human_input(
            accepted["investigation_id"],
            kind="assertion",
            content="保留人工材料",
            actor_id=owner,
            idempotency_key="human",
        )
        correction = events.submit_human_input(
            accepted["investigation_id"],
            kind="correction",
            content="纠正",
            actor_id=owner,
            idempotency_key="correction",
            target_event_id=assertion["id"],
        )
        events.submit_human_input(
            accepted["investigation_id"],
            kind="retraction",
            content="撤回",
            actor_id=owner,
            idempotency_key="retraction",
            target_event_id=correction["id"],
        )
        from legacy_investigation_fixtures import load_legacy_investigation

        from apps.aiops_k8s_gateway.incident import AlertSignal

        legacy = load_legacy_investigation(
            state.database,
            signal=AlertSignal(
                fingerprint="saved",
                alertname="Legacy",
                status="firing",
                severity="high",
                cluster_id="cluster-test",
                namespace="shop",
                workload_kind="Deployment",
                workload_name="checkout",
            ),
            target_id=state.target_id,
            attempted=True,
        )
        # A 99-protected unresolved attempted request remains unchanged by 100.
        with state.database.connect() as conn:
            conn.execute(
                "UPDATE investigations SET status='completed' WHERE id=?",
                (legacy.investigation["id"],),
            )
        retained = [
            "dsh_chat_links",
            "dsh_chat_inputs",
            "chat_handoffs",
            "chat_handoff_attachments",
            "investigation_events",
            "diagnosis_requests",
            "incidents",
            "investigations",
            "evidence_steps",
            "admin_audit",
            "dsh_investigations",
            "dsh_investigation_inputs",
            "connector_commands",
        ]
        before = rows(state.database, retained)
        with state.database.connect() as conn:
            all_tables = [
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                )
            ]
        protected = rows(
            state.database,
            [
                t
                for t in all_tables
                if not t.startswith("chat_") and t != "schema_migrations"
            ],
        )
        with state.database.connect() as conn:
            frozen = {
                t: [
                    dict(r)
                    for r in conn.execute(
                        f"SELECT * FROM {t} WHERE session_id IN ('failed','sending','unknown','cancelled') ORDER BY rowid"
                    )
                ]
                for t in ("chat_messages", "chat_events", "chat_attachments")
            }
    # Constructor registers the declared migration after its historical prerequisites.
    ChatSessions(state.database)
    return state, chats, files, owner, before, protected, frozen, accepted


def test_mixed_upgrade_preserves_shells_keys_unknown_governance_and_gc(
    tmp_path, monkeypatch
):
    state, chats, files, owner, before, protected, frozen, _ = load_mixed(
        tmp_path, monkeypatch
    )
    assert rows(state.database, before) == before
    assert rows(state.database, protected) == protected
    with state.database.connect() as conn:
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        for table in (
            "chat_messages",
            "chat_events",
            "chat_attachments",
            "chat_branch_operations",
        ):
            assert (
                conn.execute(
                    f"SELECT count(*) FROM {table} WHERE session_id IN ('completed','empty')"
                ).fetchone()[0]
                == 0
            )
        for table, expected in frozen.items():
            assert [
                dict(r)
                for r in conn.execute(
                    f"SELECT * FROM {table} WHERE session_id IN ('failed','sending','unknown','cancelled') ORDER BY rowid"
                )
            ] == expected
        assert (
            conn.execute(
                "SELECT current_head_id FROM chat_sessions WHERE id='completed'"
            ).fetchone()[0]
            is None
        )
        saved = conn.execute(
            "SELECT response_json FROM chat_session_mutations WHERE idempotency_key='old-patch'"
        ).fetchone()[0]
        assert "PRIVATE_OLD_PAYLOAD" not in saved and "messages" not in saved
        assert isinstance(json.loads(saved)["pinned"], bool)
        applied = conn.execute(
            "SELECT applied_at FROM schema_migrations WHERE version=100"
        ).fetchone()[0]
    replay = chats.update(
        owner, "completed", idempotency_key="old-patch", title="old-title"
    )
    assert (
        set(replay) == set(chats.get(owner, "completed")) and "messages" not in replay
    )
    for sid in ("completed", "empty", "unknown"):
        with pytest.raises(ChatError, match="conflicts"):
            chats.create(owner, idempotency_key=sid)
        assert chats.get(owner, sid)["engine"] == "diagnosis"
    with pytest.raises(ChatAttachmentError):
        files.list(owner, "failed")
    files.collect_garbage()
    assert not (
        tmp_path / "chat-attachments" / "blobs" / hashlib.sha256(b"gc!").hexdigest()
    ).exists()
    assert (
        tmp_path / "chat-attachments" / "blobs" / hashlib.sha256(b"old").hexdigest()
    ).read_bytes() == b"old"
    assert (
        tmp_path / "chat-attachments" / "blobs" / hashlib.sha256(b"pin").hexdigest()
    ).read_bytes() == b"pin"
    with state.database.connect() as conn:
        assert (
            conn.execute(
                "SELECT applied_at FROM schema_migrations WHERE version=100"
            ).fetchone()[0]
            == applied
        )


@pytest.mark.parametrize(
    "blocker",
    [
        "invalid_result",
        "missing_completion",
        "branch",
        "attachment",
        "input_bound",
        "dsh_link",
        "sibling_unknown",
        "user_only",
        "empty_branch_receipt",
    ],
)
def test_incomplete_source_is_frozen_as_a_whole(tmp_path, monkeypatch, blocker):
    from apps.aiops_k8s_gateway.chat_retirement_schema import MIGRATIONS

    with predecessor(monkeypatch):
        db = gateway_db.GatewayDatabase(tmp_path / "gateway.db")
        chats = ChatSessions(db, clock=lambda: 1000)
        seed_legacy_session(
            db,
            chats=chats,
            owner_id="owner",
            idempotency_key="source",
            session_id="source",
        )
        seed_legacy_branch_history(
            db, chats=chats, owner_id="owner", session_id="source", case="original"
        )
        with db.connect() as conn:
            if blocker == "user_only":
                conn.execute(
                    "UPDATE chat_sessions SET current_head_id='source-u0' WHERE id='source'"
                )
                conn.execute("DELETE FROM chat_messages WHERE role='assistant'")
            elif blocker == "empty_branch_receipt":
                conn.execute(
                    "INSERT INTO chat_branch_operations(owner_id,session_id,operation,idempotency_key,request_hash,source_message_id,response_json,created_at) VALUES ('owner','source','reload','empty-receipt',?,'source-a0','{}',1)",
                    ("a" * 64,),
                )
            elif blocker == "invalid_result":
                conn.execute(
                    "UPDATE chat_messages SET result_json='broken' WHERE role='assistant'"
                )
            elif blocker == "missing_completion":
                conn.execute(
                    "UPDATE chat_messages SET result_json='{}' WHERE role='assistant'"
                )
            elif blocker == "branch":
                conn.execute(
                    "INSERT INTO chat_branch_operations(owner_id,session_id,operation,idempotency_key,request_hash,source_message_id,created_at) VALUES ('owner','source','reload','pending',?,'source-a0',1)",
                    ("a" * 64,),
                )
            elif blocker == "sibling_unknown":
                conn.execute(
                    "INSERT INTO chat_messages(id,session_id,role,status,position,content,parent_id,result_json,created_at,updated_at) VALUES ('sibling','source','assistant','completed',3,'unknown','source-u0','{}',1,1)"
                )
            elif blocker == "dsh_link":
                conn.execute(
                    "INSERT INTO dsh_chat_links(chat_id,native_id,profile_digest,created_at) VALUES ('source','native',?,1)",
                    ("a" * 64,),
                )
            else:
                if blocker == "input_bound":
                    conn.execute(
                        "INSERT INTO dsh_chat_links(chat_id,native_id,profile_digest,created_at) VALUES ('source','native',?,1)",
                        ("a" * 64,),
                    )
                    conn.execute(
                        "INSERT INTO dsh_chat_inputs(input_id,chat_id,idempotency_key,request_hash,actor_id,action,admission,process_epoch,created_at,updated_at,capacity_class,input_profile_digest) VALUES ('input','source','key',?,'owner','message','uncertain','epoch',1,1,'interactive',?)",
                        ("a" * 64, "a" * 64),
                    )
                conn.execute(
                    """INSERT INTO chat_attachments(id,owner_id,session_id,filename,content_type,declared_size,status,reserve_key,reserve_hash,input_id,created_at,updated_at)
                    VALUES ('file','owner','source','x.txt','text/plain',1,'pending','reserve',?,?,1,1)""",
                    ("a" * 64, "input" if blocker == "input_bound" else None),
                )
        before = rows(
            db,
            [
                "chat_sessions",
                "chat_messages",
                "chat_events",
                "chat_attachments",
                "chat_branch_operations",
            ],
        )
    gateway_db.register_migrations(MIGRATIONS)
    assert rows(db, before) == before


@pytest.mark.parametrize(
    "failure", ["delete", "ledger", "cross_message", "cross_attachment"]
)
def test_upgrade_failure_rolls_back_payload_gc_and_version(
    tmp_path, monkeypatch, failure
):
    with predecessor(monkeypatch):
        db = gateway_db.GatewayDatabase(tmp_path / "gateway.db")
        chats = ChatSessions(db, clock=lambda: 1000)
        seed_legacy_session(
            db,
            chats=chats,
            owner_id="owner",
            idempotency_key="source",
            session_id="source",
        )
        seed_legacy_branch_history(
            db, chats=chats, owner_id="owner", session_id="source", case="original"
        )
        if failure.startswith("cross"):
            native = chats.create("owner", idempotency_key="native")["id"]
        with db.connect() as conn:
            if failure == "delete":
                conn.execute(
                    "CREATE TRIGGER fail_delete BEFORE DELETE ON chat_messages BEGIN SELECT RAISE(ABORT,'delete failed'); END"
                )
            elif failure == "ledger":
                conn.execute(
                    "CREATE TRIGGER fail_ledger BEFORE INSERT ON schema_migrations WHEN NEW.version=100 BEGIN SELECT RAISE(ABORT,'ledger failed'); END"
                )
            elif failure == "cross_message":
                conn.execute(
                    "UPDATE chat_sessions SET current_head_id=? WHERE id=?",
                    ("source-a0", native),
                )
            else:
                conn.execute(
                    """INSERT INTO chat_attachments(id,owner_id,session_id,filename,content_type,declared_size,status,reserve_key,reserve_hash,message_id,created_at,updated_at)
                VALUES ('cross','owner',?,'x.txt','text/plain',1,'pending','reserve',?,'source-u0',1,1)""",
                    (native, "a" * 64),
                )
        before = rows(
            db,
            [
                "chat_sessions",
                "chat_messages",
                "chat_events",
                "chat_attachments",
                "chat_attachment_gc",
            ],
        )
    from apps.aiops_k8s_gateway.chat_retirement_schema import MIGRATIONS

    gateway_db.register_migrations(MIGRATIONS)
    with pytest.raises(sqlite3.IntegrityError):
        db.connect()
    # Raw read of failed predecessor: a reconnect would correctly retry migration.
    with sqlite3.connect(db.db_path) as conn:
        conn.row_factory = sqlite3.Row
        assert (
            conn.execute(
                "SELECT count(*) FROM schema_migrations WHERE version=100"
            ).fetchone()[0]
            == 0
        )
        assert {
            t: [dict(r) for r in conn.execute(f'SELECT * FROM "{t}" ORDER BY rowid')]
            for t in before
        } == before


def test_new_install_and_old_patch_snapshot_are_metadata_only(tmp_path):
    chats = ChatSessions(tmp_path / "gateway.db")
    result = chats.create("owner", idempotency_key="new")
    assert result["engine"] == "dsh" and "messages" not in result
    assert chats.create("owner", idempotency_key="new", engine="dsh") == result
    with pytest.raises(ChatError):
        chats.create("owner", idempotency_key="old", engine="diagnosis")
    assert (
        chats.update("owner", result["id"], idempotency_key="patch", title="new title")[
            "title"
        ]
        == "new title"
    )
