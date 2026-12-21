"""Retired Chat receipt owner is absent; saved metadata remains private."""

import json

from chat_history_fixtures import seed_legacy_branch_history, seed_legacy_session

from apps.aiops_k8s_gateway.chat_sessions import ChatSessions
from apps.aiops_k8s_gateway.gateway_db import GatewayDatabase


def snapshot(database):
    with database.connect() as conn:
        names = [
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        return {
            name: [
                dict(r) for r in conn.execute(f'SELECT * FROM "{name}" ORDER BY rowid')
            ]
            for name in names
        }


def test_unresolved_saved_receipt_is_frozen_while_metadata_reads_hide_it(tmp_path):
    db = GatewayDatabase(tmp_path / "gateway.db")
    chats = ChatSessions(db, clock=lambda: 1000)
    legacy = seed_legacy_session(
        db, chats=chats, owner_id="owner", idempotency_key="old"
    )
    seed_legacy_branch_history(
        db,
        chats=chats,
        owner_id="owner",
        session_id=legacy["id"],
        case="original",
        outcome="unknown",
    )
    before = snapshot(db)
    assert "messages" not in chats.get("owner", legacy["id"])
    assert "原部分输出" not in json.dumps(chats.list("owner"), ensure_ascii=False)
    assert snapshot(db) == before
