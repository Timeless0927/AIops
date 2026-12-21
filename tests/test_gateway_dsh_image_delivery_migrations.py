"""Existing accepted receipts and attachment bindings survive forward upgrade65."""

import sqlite3

import pytest

from apps.aiops_k8s_gateway import gateway_db
from dsh_gateway_fixtures import gateway_state
from test_gateway_dsh_messages import core, message, upload


def test_upgrade65_keeps_real_v64_receipt_and_native_attachment_binding(tmp_path):
    sql = gateway_db._MIGRATIONS.pop(65)
    try:
        state = gateway_state(tmp_path)
        service, chats, files, runtime = core(state)
        actor = state.session("bob")
        owner = actor.actor.actor_id
        chat = chats.create(owner, engine="dsh", idempotency_key="chat")["id"]
        item = upload(files, owner, chat)
        receipt, _ = service.submit_input(actor, chat, message(attachments=[item["id"]]), request_id="send")
        with state.database.connect() as conn:
            assert conn.execute("SELECT max(version) FROM schema_migrations").fetchone()[0] == 64
            before = dict(conn.execute("SELECT * FROM dsh_chat_inputs WHERE input_id=?", (receipt["input_id"],)).fetchone())
        bound = files.get(owner, chat, item["id"])
    finally:
        gateway_db._MIGRATIONS[65] = sql
    with state.database.connect() as conn:
        after = dict(conn.execute("SELECT * FROM dsh_chat_inputs WHERE input_id=?", (receipt["input_id"],)).fetchone())
        assert {key: after[key] for key in before} == before
        assert all(after[key] is None for key in ("image_delivery_state", "image_delivery_error_code", "image_delivery_seq"))
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("SELECT count(*) FROM schema_migrations WHERE version=65").fetchone()[0] == 1
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE dsh_chat_inputs SET image_delivery_state='completed' WHERE input_id=?", (receipt["input_id"],))
    assert files.get(owner, chat, item["id"]) == bound
    assert bound["input_id"] == receipt["input_id"] and files.download(owner, chat, item["id"])[0] == b"upstream timed out\n"
    assert len(runtime.inputs) == 1
