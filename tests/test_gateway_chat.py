"""Private Chat metadata owner, stable keys, search and explicit management."""

from pathlib import Path

import pytest
from chat_history_fixtures import seed_legacy_branch_history, seed_legacy_session

from apps.aiops_k8s_gateway.chat_sessions import ChatError, ChatSessions
from apps.aiops_k8s_gateway.gateway_db import GatewayDatabase


def test_metadata_survives_reopen_without_legacy_payload(tmp_path: Path):
    db = GatewayDatabase(tmp_path / "gateway.db")
    chats = ChatSessions(db, clock=lambda: 1000)
    old = seed_legacy_session(db, chats=chats, owner_id="owner", idempotency_key="old")
    history = seed_legacy_branch_history(
        db,
        chats=chats,
        owner_id="owner",
        session_id=old["id"],
        case="original",
        outcome="unknown",
    )
    current = ChatSessions(db).get("owner", old["id"])
    assert set(current) == {
        "id",
        "engine",
        "title",
        "created_at",
        "updated_at",
        "expires_at",
        "message_count",
        "selected_scope",
        "pinned",
        "archived",
        "title_manual",
    }
    assert current["message_count"] == 2 and current["engine"] == "diagnosis"
    for retired in (
        "send",
        "retry",
        "edit",
        "reload",
        "cancel",
        "switch_branch",
        "list_events",
    ):
        assert not hasattr(chats, retired)
    assert chats.list("owner", query=history.current["messages"][0]["content"]) == []
    with pytest.raises(ChatError) as error:
        chats.get("other", old["id"])
    assert error.value.code == "chat_not_found"
    with pytest.raises(ChatError) as error:
        chats.create("owner", idempotency_key="old")
    assert error.value.code == "idempotency_conflict"


def test_session_management_search_sort_archive_restore_and_idempotent_delete(
    tmp_path: Path,
):
    db = GatewayDatabase(tmp_path / "gateway.db")
    chats = ChatSessions(db, clock=lambda: 1000)
    first = chats.create("owner", idempotency_key="first")
    second = chats.create("owner", idempotency_key="second")
    assert first["engine"] == "dsh"
    assert chats.create("owner", idempotency_key="first", engine="dsh") == first
    saved = chats.update(
        "owner", first["id"], title="checkout", pinned=True, idempotency_key="pin"
    )
    assert (
        chats.update(
            "owner", first["id"], title="checkout", pinned=True, idempotency_key="pin"
        )
        == saved
    )
    assert chats.list("owner")[0]["id"] == first["id"]
    assert [s["id"] for s in chats.list("owner", query="checkout")] == [first["id"]]
    chats.update("owner", first["id"], archived=True, idempotency_key="archive")
    assert [s["id"] for s in chats.list("owner")] == [second["id"]]
    assert chats.list("owner", filter="archived")[0]["id"] == first["id"]
    chats.update("owner", first["id"], archived=False, idempotency_key="restore")
    result = chats.delete("owner", first["id"], idempotency_key="delete")
    assert chats.delete("owner", first["id"], idempotency_key="delete") == result


def test_patch_replay_projects_old_snapshot_without_changing_key_or_hash(tmp_path):
    import json

    from apps.aiops_k8s_gateway.chat_sessions import _hash

    db = GatewayDatabase(tmp_path / "gateway.db")
    chats = ChatSessions(db, clock=lambda: 1000)
    old = seed_legacy_session(db, chats=chats, owner_id="owner", idempotency_key="old")
    saved = {
        **old,
        "title": "saved",
        "messages": [{"content": "SECRET"}],
        "event_cursor": 1,
        "arbitrary": "HIDDEN",
    }
    digest = _hash({"title": "saved", "pinned": None, "archived": None})
    with db.connect() as conn:
        conn.execute(
            """INSERT INTO chat_session_mutations(owner_id,session_id,action,idempotency_key,request_hash,response_json,created_at)
            VALUES (?,?,'update','patch',?,?,1)""",
            ("owner", old["id"], digest, json.dumps(saved)),
        )
    assert chats.update("owner", old["id"], title="saved", idempotency_key="patch") == {
        **old,
        "title": "saved",
    }
    with db.connect() as conn:
        row = conn.execute(
            "SELECT request_hash,response_json FROM chat_session_mutations WHERE idempotency_key='patch'"
        ).fetchone()
        assert (
            row["request_hash"] == digest and json.loads(row["response_json"]) == saved
        )
    with pytest.raises(ChatError):
        chats.update("owner", old["id"], title="changed", idempotency_key="patch")


def test_delete_succeeds_when_post_commit_attachment_cleanup_fails(
    tmp_path, monkeypatch
):
    from apps.aiops_k8s_gateway.chat_attachments import ChatAttachments

    chats = ChatSessions(tmp_path / "gateway.db")
    session = chats.create("owner", idempotency_key="new")

    def fail(_self):
        raise OSError("GC unavailable")

    monkeypatch.setattr(ChatAttachments, "collect_garbage", fail)
    assert chats.delete("owner", session["id"], idempotency_key="delete")["deleted"]
