"""Focused upgrade, retention and ownership constraints for migration 59."""

import hashlib
import sqlite3

import pytest

from chat_history_fixtures import seed_legacy_branch_history, seed_legacy_session
from apps.aiops_k8s_gateway import gateway_db
from apps.aiops_k8s_gateway import dsh_chat_message_schema  # noqa: F401 - upgrade under test
from apps.aiops_k8s_gateway.chat_sessions import ChatSessions
from apps.aiops_k8s_gateway.dsh_chat import DshChatError
from apps.aiops_k8s_gateway.chat_attachments import ChatAttachmentError, ChatAttachments
from dsh_gateway_fixtures import gateway_state
from test_gateway_dsh_chat import module, start


def test_upgrade_keeps_existing_chat_data_and_defaults_to_diagnosis(tmp_path, monkeypatch):
    # Reproduce the real pre-59 registry; later migrations require native tables.
    monkeypatch.setattr(gateway_db, "_MIGRATIONS", {v: sql for v, sql in gateway_db._MIGRATIONS.items() if v < 59 or v in {59, 61, 64, 65}})
    sql = gateway_db._MIGRATIONS.pop(59)
    revision_sql = gateway_db._MIGRATIONS.pop(61)
    message_sql = gateway_db._MIGRATIONS.pop(64)
    delivery_sql = gateway_db._MIGRATIONS.pop(65)
    database = gateway_db.GatewayDatabase(tmp_path / "gateway.db")
    try:
        with database.connect() as conn:
            conn.execute(
                """INSERT INTO chat_sessions
                   (id,owner_id,title,create_key,create_hash,created_at,updated_at,expires_at)
                   VALUES ('old-chat','owner','Existing Chat','old-key',?,1,1,1000)""",
                (hashlib.sha256(b"{}").hexdigest(),),
            )
    finally:
        gateway_db._MIGRATIONS[59] = sql
        gateway_db._MIGRATIONS[61] = revision_sql
        gateway_db._MIGRATIONS[64] = message_sql
        gateway_db._MIGRATIONS[65] = delivery_sql
    view = ChatSessions(database, clock=lambda: 2).get("owner", "old-chat")
    assert view["engine"] == "diagnosis" and view["title"] == "Existing Chat"
    with database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM schema_migrations WHERE version=59").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_deleted_or_expired_chat_cannot_access_native_history(tmp_path):
    state = gateway_state(tmp_path)
    core, chats, runtime = module(state)
    session = state.session()
    chat_id = chats.create(session.actor.actor_id, idempotency_key="chat", engine="dsh")["id"]
    core.submit_input(session, chat_id, start(state.target_id), request_id="start")
    before = len(runtime.reads)
    chats.delete(session.actor.actor_id, chat_id, idempotency_key="delete-chat")
    for method in (core.analysis, core.history, core.trace):
        with pytest.raises(DshChatError) as denied:
            method(session, chat_id, request_id="after-delete")
        assert denied.value.code == "not_found"
    assert len(runtime.reads) == before and len(runtime.calls) == 1
    with state.database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM dsh_chat_links").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM dsh_chat_inputs").fetchone()[0] == 0
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    chat_id = chats.create(session.actor.actor_id, idempotency_key="expired", engine="dsh")["id"]
    with state.database.connect() as conn:
        conn.execute("UPDATE chat_sessions SET expires_at=created_at+1 WHERE id=?", (chat_id,))
    state.now[0] += 2
    with pytest.raises(DshChatError) as denied:
        core.analysis(session, chat_id, request_id="expired")
    assert denied.value.code == "not_found"


def test_upgrade64_preserves_bound_attachment_native_receipt_and_handoff_pin(tmp_path, monkeypatch):
    import json
    from contextlib import contextmanager
    from importlib import import_module

    from apps.aiops_k8s_gateway.dsh_chat_schema import (
        register_fact_observation_migration,
    )
    from apps.aiops_k8s_gateway.investigation_events import legacy_human_inputs_in

    # Register the historical Handoff tables through their existing schema owner.
    import_module("apps.aiops_k8s_gateway.chat_handoffs")
    database = gateway_db.GatewayDatabase(tmp_path / "gateway.db")
    chats = ChatSessions(database, clock=lambda: 1000, id_factory=lambda: "saved-chat")
    files = ChatAttachments(database, scanner=lambda _raw: True, clock=lambda: 1000)

    register_fact_observation_migration()
    # Load declarations before freezing the registry; no database I/O here.
    gateway_db._register_source_dependencies()
    migrations = dict(gateway_db._MIGRATIONS)
    fk_flags = dict(gateway_db._MIGRATION_FK_OFF)
    register = gateway_db.register_migrations

    @contextmanager
    def at_version(cut):
        with monkeypatch.context() as patch:
            patch.setattr(gateway_db, "_MIGRATIONS", {v: sql for v, sql in migrations.items() if v <= cut})
            patch.setattr(gateway_db, "_MIGRATION_FK_OFF", {v: flag for v, flag in fk_flags.items() if v <= cut})

            def historical_registration(items, *, fk_off=False):
                register(((v, sql) for v, sql in items
                          if v <= cut and v not in gateway_db._MIGRATIONS), fk_off=fk_off)

            patch.setattr(gateway_db, "register_migrations", historical_registration)
            try:
                yield
            finally:
                patch.undo()
                assert gateway_db._MIGRATIONS == migrations
                assert gateway_db._MIGRATION_FK_OFF == fk_flags
                assert gateway_db.register_migrations is register

    def saved_row(conn, table, row):
        # All historical columns are explicit; no current owner creates these records.
        assert set(row) == {col[1] for col in conn.execute(f"PRAGMA table_info({table})")}
        conn.execute(f"INSERT INTO {table} ({','.join(row)}) VALUES ({','.join('?' for _ in row)})",
                     tuple(row.values()))

    def encoded(value):
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    def digest(value):
        return hashlib.sha256(value.encode()).hexdigest()

    content = b"error_rate=42\n"
    file_hash = hashlib.sha256(content).hexdigest()
    blob = tmp_path / "chat-attachments" / "blobs" / file_hash
    blob.parent.mkdir(parents=True, exist_ok=True)
    blob.write_bytes(content)
    with at_version(63):
        chat_id = seed_legacy_session(database, chats=chats, owner_id="owner", idempotency_key="legacy", session_id="saved-chat")["id"]
        history = seed_legacy_branch_history(database, chats=chats, owner_id="owner", session_id=chat_id,
            case="original", key="send", contents={"u0": "保留这份日志", "a0": "旧轮已记录"}).current
        message_id = history["messages"][0]["id"]
        with database.connect() as conn:
            saved_row(conn, "incidents", {
                "id": "saved-incident", "title": "历史告警", "severity": "high", "status": "active",
                "created_at": 1000.0, "updated_at": 1000.0, "cluster_id": None, "namespace": None,
                "alertname": "HighErrorRate", "binding_status": "unbound", "correlation_key": "saved-alert",
                "deployment_target_id": None, "resource_binding_id": None, "binding_revision": None,
                "service_id": None, "team_id": None, "workload_kind": None, "workload_name": None,
                "revision": 1, "lifecycle_state": "firing", "resolved_at": None, "reopened_at": None,
                "evidence_revision": 0, "origin": "alert",
            })
            saved_row(conn, "investigations", {
                "id": "saved-investigation", "incident_id": "saved-incident", "sequence": 1,
                "status": "queued", "created_at": 1000.0, "updated_at": 1000.0,
            })
            saved_row(conn, "diagnosis_requests", {
                "id": "saved-request", "investigation_id": "saved-investigation", "status": "pending",
                "attempt_count": 0, "next_attempt_at": 1000.0, "deadline_at": 1900.0, "last_error": None,
                "result_hash": None, "result_json": None, "outcome": None, "created_at": 1000.0,
                "updated_at": 1000.0, "accepted_at": None, "routing_version": "legacy_v1",
            })
            handoff = {"id": "saved-handoff", "actor_id": "owner", "chat_session_id": chat_id,
                "idempotency_key": "old-pin", "request_hash": digest(encoded({
                    "chat_session_id": chat_id, "message_ids": [message_id],
                    "target_type": "existing_incident", "target": "saved-incident"})),
                "target_type": "existing_incident", "incident_id": "saved-incident",
                "investigation_id": "saved-investigation", "selected_message_ids_json": encoded([message_id]),
                "created_at": 1001.0}
            saved_row(conn, "chat_handoffs", handoff)
            saved_row(conn, "chat_attachment_blobs", {"sha256": file_hash, "size": len(content)})
            attachment = {"id": "saved-file", "owner_id": "owner", "session_id": chat_id, "filename": "legacy.log",
                "content_type": "text/plain", "declared_size": len(content), "size": len(content),
                "sha256": file_hash, "status": "ready", "rejection_code": None,
                "extracted_text": content.decode(), "reserve_key": "reserve-old",
                "reserve_hash": digest(encoded({"session_id": chat_id, "filename": "legacy.log",
                    "content_type": "text/plain", "declared_size": len(content)})),
                "message_id": message_id, "created_at": 1000.0, "updated_at": 1000.0,
                "parse_state": "ready", "extracted_sha256": file_hash, "model_use_status": "included"}
            saved_row(conn, "chat_attachments", attachment)
            pin = {"handoff_id": "saved-handoff", "investigation_id": "saved-investigation",
                "source_attachment_id": "saved-file", "source_message_id": message_id,
                "sha256": file_hash, "filename": "legacy.log", "content_type": "text/plain",
                "size": len(content), "extracted_sha256": file_hash, "created_at": 1001.0}
            saved_row(conn, "chat_handoff_attachments", pin)
            human_payload = {"content": history["messages"][0]["content"], "source": "chat_handoff",
                "content_sha256": digest(history["messages"][0]["content"]), "handoff_id": "saved-handoff",
                "chat_session_id": chat_id, "chat_message_id": message_id, "chat_role": "user",
                "attachments": [{"source_attachment_id": "saved-file",
                    "retained_reference_id": "handoff:saved-handoff:attachment:saved-file", "filename": "legacy.log",
                    "content_type": "text/plain", "size": len(content), "sha256": file_hash,
                    "extracted_sha256": file_hash}]}
            human_event = {"investigation_id": "saved-investigation", "event_id": 1,
                "idempotency_key": "handoff:saved-handoff:message:" + message_id,
                "event_type": "human_input.assertion", "actor_id": "owner", "payload_json": encoded(human_payload),
                "content_hash": digest("human_input.assertion\0owner\0" + encoded(human_payload)), "created_at": 1001.0}
            saved_row(conn, "investigation_events", human_event)
            legacy_input = [{"event_id": 1, "kind": "assertion", "actor_id": "owner",
                             "payload": human_payload, "created_at": 1001.0}]
            assert legacy_human_inputs_in(conn, "saved-investigation") == legacy_input
            saved_row(conn, "connector_enrollments", {
                "id": "saved-enrollment", "connector_id": "saved-connector", "cluster_id": "saved-cluster",
                "credential_hash": digest("saved-test-credential"), "active": 1,
                "created_at": 1000.0, "updated_at": 1000.0, "rotation_state": "current",
                "candidate_credential_hash": None, "candidate_expires_at": None,
            })
            saved_row(conn, "clusters", {
                "cluster_id": "saved-cluster", "connector_id": "saved-connector", "display_name": "Saved",
                "environment": "test", "governance_notes": "", "mutation_enabled": 0,
                "runtime_status": "online", "failure_summary": "", "last_heartbeat": 1000.0,
                "created_at": 1000.0, "updated_at": 1000.0,
            })
            saved_row(conn, "discovery_candidates", {
                "id": "saved-candidate", "cluster_id": "saved-cluster", "namespace": "shop",
                "workload_kind": "Deployment", "workload_name": "checkout", "service_name": None,
                "service_hint": None, "team_hint": None, "first_seen_at": 1000.0, "last_seen_at": 1000.0,
                "deleted_at": None,
            })
            saved_row(conn, "deployment_targets", {
                "id": "saved-target", "candidate_id": "saved-candidate", "cluster_id": "saved-cluster",
                "namespace": "shop", "workload_kind": "Deployment", "workload_name": "checkout",
                "service_identity": None, "created_at": 1000.0,
            })
            link = {"chat_id": chat_id, "native_id": "persisted-native", "deployment_target_id": "saved-target",
                    "binding_fingerprint": digest("saved-binding"), "profile_digest": digest("saved-profile"),
                    "created_at": 1000.0}
            saved_row(conn, "dsh_chat_links", link)
            receipt = {"input_id": "old-input", "chat_id": chat_id, "idempotency_key": "old-key",
                "request_hash": digest(encoded({"action": "start", "idempotency_key": "old-key"})),
                "actor_id": "owner", "action": "start", "admission": "submitted", "process_epoch": "old-process",
                "runtime_epoch": "old-runtime", "command_ref": None, "fact_id": "old-fact",
                "fact_digest": digest("saved-fact"), "error_code": None, "created_at": 1000.0,
                "updated_at": 1000.0, "model_revision": "old-revision"}
            saved_row(conn, "dsh_chat_inputs", receipt)
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
            assert conn.execute("SELECT version FROM schema_migrations WHERE version>63").fetchall() == []
    with at_version(65):
        for _ in range(2):
            with database.connect() as conn:
                assert dict(conn.execute("SELECT * FROM chat_handoff_attachments").fetchone()) == pin
                assert dict(conn.execute("SELECT * FROM chat_handoffs").fetchone()) == handoff
                assert dict(conn.execute("SELECT * FROM dsh_chat_links").fetchone()) == link
                assert dict(conn.execute("SELECT * FROM chat_attachments").fetchone()) == {**attachment, "input_id": None}
                assert dict(conn.execute("SELECT * FROM dsh_chat_inputs").fetchone()) == {
                    **receipt, "image_delivery_state": None, "image_delivery_error_code": None, "image_delivery_seq": None}
                assert [r[0] for r in conn.execute(
                    "SELECT version FROM schema_migrations WHERE version>63 ORDER BY version")] == [64, 65]
                assert legacy_human_inputs_in(conn, "saved-investigation") == legacy_input
                assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    with database.connect() as conn:
        assert dict(conn.execute("SELECT * FROM chat_handoff_attachments").fetchone()) == {**pin, "source_input_id": None}
        assert dict(conn.execute("SELECT * FROM chat_handoffs").fetchone()) == {**handoff, "native_selection_json": None}
        assert dict(conn.execute("SELECT * FROM dsh_chat_links").fetchone()) == link
        assert dict(conn.execute("SELECT * FROM chat_attachments").fetchone()) == {**attachment, "input_id": None}
        assert dict(conn.execute("SELECT * FROM dsh_chat_inputs").fetchone()) == {
            **receipt, "image_delivery_state": None, "image_delivery_error_code": None, "image_delivery_seq": None,
            "capacity_class": None, "input_profile_digest": None, "fact_observed_at": None}
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    with pytest.raises(ChatAttachmentError) as hidden:
        files.download("owner", chat_id, "saved-file")
    assert hidden.value.code == "attachment_not_found"
    chats.delete("owner", chat_id, idempotency_key="delete")
    files.collect_garbage()
    assert blob.read_bytes() == content and hashlib.sha256(blob.read_bytes()).hexdigest() == file_hash
    with database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM chat_handoff_attachments WHERE handoff_id='saved-handoff'").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM chat_attachments").fetchone()[0] == 0
        assert dict(conn.execute("SELECT * FROM investigation_events WHERE investigation_id='saved-investigation'").fetchone()) == human_event
        assert legacy_human_inputs_in(conn, "saved-investigation") == legacy_input
        assert [r[0] for r in conn.execute("SELECT version FROM schema_migrations ORDER BY version")] == sorted(migrations)
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_upgrade80_preserves_old_receipt_with_unknown_time_and_new_prefetch_original_time(tmp_path):
    from test_gateway_dsh_tool_access import scene, rows, continuation
    f = scene(tmp_path)
    first, _ = f.submit(start(f.state.target_id))
    before = rows(f, 'dsh_chat_inputs')[0]
    with f.state.database.connect() as conn:
        conn.execute('ALTER TABLE dsh_chat_inputs DROP COLUMN fact_observed_at')
        conn.execute('DELETE FROM schema_migrations WHERE version=80')
    upgraded = gateway_db.GatewayDatabase(f.state.database.db_path)
    with upgraded.connect() as conn:
        restored = dict(conn.execute('SELECT * FROM dsh_chat_inputs WHERE input_id=?', (first['input_id'],)).fetchone())
        assert restored['fact_observed_at'] is None
        assert {key: value for key, value in restored.items() if key != 'fact_observed_at'} == {
            key: value for key, value in before.items() if key != 'fact_observed_at'}
    second, _ = f.submit(continuation(f, 'read-again', action='confirm_query'))
    saved = next(row for row in rows(f, 'dsh_chat_inputs') if row['input_id'] == second['input_id'])
    assert saved['fact_observed_at'] == f.runtime.calls[-1]['facts'][0]['observed_at']
    assert saved['fact_id'] == f.runtime.calls[-1]['facts'][0]['fact_id']


def test_upgrade80_failure_rolls_back_column_and_migration_version(tmp_path, monkeypatch):
    from test_gateway_dsh_tool_access import scene
    f = scene(tmp_path)
    with f.state.database.connect() as conn:
        conn.execute('ALTER TABLE dsh_chat_inputs DROP COLUMN fact_observed_at')
        conn.execute('DELETE FROM schema_migrations WHERE version=80')
    original = gateway_db._MIGRATIONS[80]
    with monkeypatch.context() as patch:
        patch.setitem(gateway_db._MIGRATIONS, 80, original + '\nSELECT missing_column FROM dsh_chat_inputs;')
        with pytest.raises(sqlite3.OperationalError):
            gateway_db.GatewayDatabase(f.state.database.db_path).connect()
    with sqlite3.connect(f.state.database.db_path) as conn:
        assert 'fact_observed_at' not in {row[1] for row in conn.execute('PRAGMA table_info(dsh_chat_inputs)')}
        assert conn.execute('SELECT count(*) FROM schema_migrations WHERE version=80').fetchone()[0] == 0
    with gateway_db.GatewayDatabase(f.state.database.db_path).connect() as conn:
        assert 'fact_observed_at' in {row[1] for row in conn.execute('PRAGMA table_info(dsh_chat_inputs)')}
