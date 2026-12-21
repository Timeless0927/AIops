"""Upgrade populated pre-Handoff SQLite without losing receipts or retained blobs."""

import hashlib

import pytest

from chat_history_fixtures import seed_legacy_branch_history, seed_legacy_session
from apps.aiops_k8s_gateway import gateway_db
from apps.aiops_k8s_gateway.chat_attachments import ChatAttachmentError, ChatAttachments
from apps.aiops_k8s_gateway.chat_sessions import ChatSessions


def test_upgrade66_67_preserves_automatic_inputs_and_legacy_pins(tmp_path, monkeypatch):
    import json
    from contextlib import contextmanager
    from importlib import import_module

    from apps.aiops_k8s_gateway.investigation_events import legacy_human_inputs_in

    # Register the historical Handoff tables through their existing schema owner.
    import_module("apps.aiops_k8s_gateway.chat_handoffs")
    database = gateway_db.GatewayDatabase(tmp_path / "gateway.db")
    chats = ChatSessions(database, clock=lambda: 1000, id_factory=lambda: "saved-chat")
    files = ChatAttachments(database, scanner=lambda _raw: True, clock=lambda: 1000)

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

    content = b"retained historical log\n"
    file_hash = hashlib.sha256(content).hexdigest()
    blob = tmp_path / "chat-attachments" / "blobs" / file_hash
    blob.parent.mkdir(parents=True, exist_ok=True)
    blob.write_bytes(content)
    with at_version(65):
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
            attachment["input_id"] = None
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
            parameters = encoded({"resource_kind": "deployments", "namespace": "shop", "name": "checkout"})
            command_result = encoded({"status": "succeeded", "stdout": "{}", "stderr": "", "exit_code": 0,
                                     "truncated": False, "error_code": None, "error_message": None})
            command = {"id": "saved-command", "connector_id": "saved-connector", "cluster_id": "saved-cluster",
                "namespace": "shop", "action": "get_resource", "parameters_json": parameters,
                "kubernetes_execution_grant_id": None, "execution_grant_expires_at": None, "action_hash": None,
                "status": "succeeded", "lease_id": "saved-lease", "lease_expires_at": 1030.0,
                "execution_expires_at": None, "attempt_count": 1, "result_json": command_result,
                "result_hash": digest(command_result), "result_received_at": 1001.0,
                "journal_recorded_at": 1001.0, "created_at": 1000.0, "updated_at": 1001.0}
            saved_row(conn, "connector_commands", command)
            saved_row(conn, "command_leases", {"lease_id": "saved-lease", "command_id": "saved-command",
                "connector_id": "saved-connector", "granted_at": 1000.0, "expires_at": 1030.0, "started_at": 1000.0})
            # A separate automatic lineage; the Handoff above stays legacy.
            saved_row(conn, "investigations", {"id": "saved-automatic", "incident_id": "saved-incident",
                "sequence": 2, "status": "completed", "created_at": 1002.0, "updated_at": 1003.0})
            saved_row(conn, "diagnosis_requests", {"id": "saved-automatic-request", "investigation_id": "saved-automatic",
                "status": "accepted", "attempt_count": 1, "next_attempt_at": 1002.0, "deadline_at": 1902.0,
                "last_error": None, "result_hash": None, "result_json": None, "outcome": None,
                "created_at": 1002.0, "updated_at": 1003.0, "accepted_at": 1003.0, "routing_version": "dsh_alert_v1"})
            old_link = {"investigation_id": "saved-automatic", "request_id": "saved-automatic-request",
                "native_id": "saved-native", "ingress_verified": 1, "target_snapshot_json": None,
                "binding_fingerprint": None, "profile_digest": digest("saved-profile"), "execution": "completed",
                "cursor": "saved-cursor", "error_code": None, "created_at": 1002.0, "reconcile_order": 0}
            saved_row(conn, "dsh_investigations", old_link)
            # Saved pre66 confirm receipt, not current confirm execution on an old schema.
            input_material = encoded({"action": "confirm_query", "content": "历史显式查询", "expected_cursor": None,
                                      "idempotency_key": "old-input"})
            old_input = {"input_id": "saved-input", "investigation_id": "saved-automatic", "idempotency_key": "old-input",
                "request_hash": digest(input_material), "actor_id": "owner", "action": "confirm_query", "admission": "submitted",
                "process_epoch": "old-process", "runtime_epoch": "old-runtime", "model_revision": "old-revision",
                "profile_digest": digest("saved-profile"), "input_json": input_material, "fact_json": "[]",
                "command_ref": "saved-command", "projected": 1, "error_code": None, "created_at": 1002.0}
            saved_row(conn, "dsh_investigation_inputs", old_input)
            old_requests = [dict(row) for row in conn.execute("SELECT * FROM diagnosis_requests ORDER BY id")]
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
            assert conn.execute("SELECT version FROM schema_migrations WHERE version>65").fetchall() == []
    with at_version(67):
        for _ in range(2):
            with database.connect() as conn:
                assert dict(conn.execute("SELECT * FROM chat_attachments").fetchone()) == attachment
                assert dict(conn.execute("SELECT * FROM dsh_investigations").fetchone()) == {**old_link, "start_policy": "automatic_alert"}
                assert [dict(row) for row in conn.execute("SELECT * FROM dsh_investigation_inputs")] == [old_input]
                assert dict(conn.execute("SELECT * FROM chat_handoff_attachments").fetchone()) == {**pin, "source_input_id": None}
                assert dict(conn.execute("SELECT * FROM chat_handoffs").fetchone()) == {**handoff, "native_selection_json": None}
                assert [dict(row) for row in conn.execute("SELECT * FROM diagnosis_requests ORDER BY id")] == old_requests
                assert dict(conn.execute("SELECT * FROM connector_commands").fetchone()) == command
                assert [r[0] for r in conn.execute(
                    "SELECT version FROM schema_migrations WHERE version>65 ORDER BY version")] == [66, 67]
                assert legacy_human_inputs_in(conn, "saved-investigation") == legacy_input
                assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    for _ in range(2):
        with database.connect() as conn:
            assert conn.execute("SELECT count(*) FROM chat_attachments").fetchone()[0] == 0
            assert dict(conn.execute("SELECT * FROM dsh_investigations").fetchone()) == {
                **old_link, "start_policy": "automatic_alert", "resource_snapshot_json": None}
            saved = dict(conn.execute("SELECT * FROM dsh_investigation_inputs").fetchone())
            assert {key: saved[key] for key in old_input} == old_input
            assert saved == {**old_input, "capacity_class": None, "session_hash": None,
                "terminal_record_json": None, "expected_result_schema": None, "evidence_generation": "legacy_cutover",
                "producer_digest": None, "evidence_refs_json": None, "publication": "published_history",
                "terminal_reconciled": 0, "terminal_proof_digest": None, "terminal_text_digest": None}
            members = [dict(r) for r in conn.execute("SELECT * FROM dsh_input_cutover_members ORDER BY cutover_id")]
            assert [m["cutover_id"] for m in members] == ["e_gateway_attempt_v1", "x_investigation_v2"]
            for member in members:
                snapshot = json.loads(member["snapshot_json"])
                assert member["input_id"] == old_input["input_id"] and member["publication"] == "published_history"
                assert member["snapshot_digest"] == digest(member["snapshot_json"])
                assert snapshot["input_digest"] == digest(input_material) and snapshot["fact_digest"] == digest("[]")
            assert dict(conn.execute("SELECT * FROM connector_commands").fetchone()) == command
            assert [dict(r) for r in conn.execute("SELECT * FROM diagnosis_requests ORDER BY id")] == old_requests
            assert dict(conn.execute("SELECT * FROM chat_handoff_attachments").fetchone()) == {**pin, "source_input_id": None}
            assert dict(conn.execute("SELECT * FROM chat_handoffs").fetchone()) == {**handoff, "native_selection_json": None}
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    with pytest.raises(ChatAttachmentError) as hidden:
        files.download("owner", chat_id, "saved-file")
    assert hidden.value.code == "attachment_not_found"
    chats.delete("owner", chat_id, idempotency_key="delete-old-source")
    files.collect_garbage()
    assert blob.read_bytes() == content and hashlib.sha256(blob.read_bytes()).hexdigest() == file_hash
    with database.connect() as conn:
        pin_after = conn.execute("SELECT * FROM chat_handoff_attachments WHERE handoff_id='saved-handoff'").fetchone()
        assert pin_after["source_message_id"] == message_id and pin_after["source_input_id"] is None
        assert conn.execute("SELECT count(*) FROM chat_attachments").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM dsh_investigation_inputs").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM connector_commands WHERE json_extract(parameters_json,'$.resource_kind')='deployments'").fetchone()[0] == 1
        assert dict(conn.execute("SELECT * FROM investigation_events WHERE investigation_id='saved-investigation'").fetchone()) == human_event
        assert legacy_human_inputs_in(conn, "saved-investigation") == legacy_input
        assert [r[0] for r in conn.execute("SELECT version FROM schema_migrations ORDER BY version")] == sorted(migrations)
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
