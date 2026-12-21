"""Upgrade real pre-108 Gateway data and enforce receipt/cancel frozen identities."""
import sqlite3

import pytest

from apps.aiops_k8s_gateway import gateway_db
from apps.aiops_k8s_gateway.chat_sessions import ChatSessions
from dsh_gateway_fixtures import gateway_state
from test_dsh_web_commands import scene


def test_upgrade_preserves_old_input_and_enforces_unique_request_and_frozen_cancel(tmp_path, monkeypatch):
    # Register the new capability, then construct the actual prior schema.
    scene(tmp_path / 'register')
    with monkeypatch.context() as patch:
        patch.setattr(gateway_db, '_MIGRATIONS', {v: sql for v, sql in gateway_db._MIGRATIONS.items() if v < 108})
        state = gateway_state(tmp_path / 'old')
        chats = ChatSessions(state.database, clock=lambda: state.now[0])
        alice = state.session()
        chat = chats.create(alice.actor.actor_id, idempotency_key='old-chat', engine='dsh')['id']
        with state.database.connect() as conn:
            conn.execute("INSERT INTO dsh_chat_links VALUES (?, 'old-native', NULL, NULL, ?, 1)", (chat, 'a' * 64))
            conn.execute("""INSERT INTO dsh_chat_inputs
                (input_id,chat_id,idempotency_key,request_hash,actor_id,action,admission,process_epoch,runtime_epoch,created_at,updated_at,capacity_class,input_profile_digest)
                VALUES ('old-input',?,'old-key',? ,?,'message','submitted','gateway','runtime',1,1,'interactive',?)""",
                (chat, 'a' * 64, alice.actor.actor_id, 'a' * 64))
            before = dict(conn.execute('SELECT * FROM dsh_chat_inputs').fetchone())
    with state.database.connect() as conn:
        upgraded = dict(conn.execute('SELECT * FROM dsh_chat_inputs').fetchone())
        assert {key: upgraded[key] for key in before} == before
        assert upgraded['client_request_id'] is None and upgraded['native_message_id'] is None
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
        conn.execute("INSERT INTO dsh_chat_cancels VALUES (?, 'C', ?, 'epoch', 10, NULL, NULL, 1)", (chat, alice.actor.actor_id))
        with pytest.raises(sqlite3.IntegrityError, match='immutable cancel target'):
            conn.execute("UPDATE dsh_chat_cancels SET turn_start_seq=20")
        # The request identity is inserted atomically, then cannot be retargeted.
        new = {**upgraded, 'input_id': 'web-input', 'idempotency_key': 'web-key', 'client_request_id': 'R'}
        sql = 'INSERT INTO dsh_chat_inputs (' + ','.join(new) + ') VALUES (' + ','.join('?' for _ in new) + ')'
        conn.execute(sql, tuple(new.values()))
        with pytest.raises(sqlite3.IntegrityError, match='UNIQUE'):
            conn.execute(sql, tuple({**new, 'input_id': 'duplicate', 'idempotency_key': 'other-key'}.values()))
        with pytest.raises(sqlite3.IntegrityError, match='immutable client request identity'):
            conn.execute("UPDATE dsh_chat_inputs SET client_request_id='changed' WHERE input_id='web-input'")
    chats.delete(alice.actor.actor_id, chat, idempotency_key='delete')
    with state.database.connect() as conn:
        assert conn.execute('SELECT count(*) FROM dsh_chat_inputs').fetchone()[0] == 0
        assert conn.execute('SELECT count(*) FROM dsh_chat_cancels').fetchone()[0] == 0
