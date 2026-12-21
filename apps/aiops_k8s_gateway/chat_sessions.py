"""Gateway-owned private Chat metadata; native history stays with DSH."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Callable

from .chat_attachments import ChatAttachments
from .chat_content_safety import redact
from .chat_session_schema import (
    _SCHEMA_VERSION,
    _SCHEMA,
    _RESULT_SCHEMA_VERSION,
    _RESULT_SCHEMA,
    _MANAGEMENT_SCHEMA_VERSION,
    _MANAGEMENT_SCHEMA,
)

from .gateway_db import GatewayDatabase, register_migrations
from . import dsh_chat_schema  # noqa: F401 - register the Chat engine migration


JSON = dict[str, object]
_RETENTION_SECONDS = 30 * 24 * 60 * 60

register_migrations((
    (_SCHEMA_VERSION, _SCHEMA),
    (_RESULT_SCHEMA_VERSION, _RESULT_SCHEMA),
    (_MANAGEMENT_SCHEMA_VERSION, _MANAGEMENT_SCHEMA),
))


class ChatError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class ChatSessions:
    """Own private Chat metadata and stable management receipts."""

    def __init__(
        self,
        database: GatewayDatabase | Path | str,
        *,
        clock: Callable[[], float] = time.time,
        id_factory: Callable[[], str] = lambda: uuid.uuid4().hex,
    ) -> None:
        self._database = database if isinstance(database, GatewayDatabase) else GatewayDatabase(database)
        self._clock = clock
        self._id_factory = id_factory
        from . import chat_branch_schema, dsh_chat_message_schema  # noqa: F401 - historical prerequisites
        from .chat_retirement_schema import MIGRATIONS

        register_migrations(MIGRATIONS)

    def create(self, owner_id: str, *, idempotency_key: str, engine: str = "dsh") -> JSON:
        owner_id = _required(owner_id, "owner_id", 200)
        idempotency_key = _required(idempotency_key, "idempotency_key", 200)
        if engine != "dsh":
            raise ChatError("invalid_request", "Invalid Chat engine")
        now = self._clock()
        with self._database.connect() as conn:
            self._purge_in(conn, now)
            row = conn.execute(
                "SELECT id, create_hash FROM chat_sessions WHERE owner_id = ? AND create_key = ?",
                (owner_id, idempotency_key),
            ).fetchone()
            request_hash = _hash({"engine": engine})
            if row is not None:
                if str(row["create_hash"]) != request_hash:
                    raise ChatError("idempotency_conflict", "Chat Session request conflicts with an accepted request")
                session_id = str(row["id"])
            else:
                session_id = self._id_factory()
                conn.execute(
                    """INSERT INTO chat_sessions
                       (id, owner_id, title, create_key, create_hash, created_at, updated_at, expires_at, engine)
                       VALUES (?, ?, '新对话', ?, ?, ?, ?, ?, ?)""",
                    (session_id, owner_id, idempotency_key, request_hash, now, now, now + _RETENTION_SECONDS, engine),
                )
                self._append_event(conn, session_id, "session.created", f"session:{session_id}", {"session_id": session_id}, now)
        return self.get(owner_id, session_id)

    def list(self, owner_id: str, *, query: str = "", filter: str = "all", attachment_session_ids: set[str] | None = None) -> list[JSON]:
        owner_id = _required(owner_id, "owner_id", 200)
        query = _required(query, "query", 200) if query else ""
        if filter not in {"all", "normal", "pinned", "archived"}:
            raise ChatError("invalid_filter", "Chat Session filter is invalid")
        with self._database.connect() as conn:
            where = ["s.owner_id = ?"]
            params: list[object] = [owner_id]
            if filter == "archived":
                where.append("s.archived = 1")
            elif filter in {"normal", "pinned"} or not query:
                where.append("s.archived = 0")
                if filter == "pinned":
                    where.append("s.pinned = 1")
                elif filter == "normal":
                    where.append("s.pinned = 0")
            if query:
                escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                clauses = ["s.title LIKE ? ESCAPE '\\'"]
                params.append(f"%{escaped}%")
                if attachment_session_ids:
                    placeholders = ",".join("?" for _ in attachment_session_ids)
                    clauses.append(f"s.id IN ({placeholders})")
                    params.extend(sorted(attachment_session_ids))
                where.append(f"({' OR '.join(clauses)})")
            rows = conn.execute(
                f"SELECT s.* FROM chat_sessions s WHERE {' AND '.join(where)} ORDER BY s.pinned DESC, s.updated_at DESC, s.id",
                params,
            ).fetchall()
            return [self._summary_in(conn, row) for row in rows]

    def update(
        self,
        owner_id: str,
        session_id: str,
        *,
        idempotency_key: str,
        title: str | None = None,
        pinned: bool | None = None,
        archived: bool | None = None,
    ) -> JSON:
        owner_id = _required(owner_id, "owner_id", 200)
        session_id = _required(session_id, "session_id", 200)
        idempotency_key = _required(idempotency_key, "idempotency_key", 200)
        if title is None and pinned is None and archived is None:
            raise ChatError("invalid_request", "Chat Session update is empty")
        if title is not None:
            title = _safe_title(title)
        request_hash = _hash({"title": title, "pinned": pinned, "archived": archived})
        now = self._clock()
        with self._database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            replay = conn.execute(
                "SELECT request_hash, response_json FROM chat_session_mutations WHERE owner_id = ? AND idempotency_key = ?",
                (owner_id, idempotency_key),
            ).fetchone()
            if replay is not None:
                if str(replay["request_hash"]) != request_hash:
                    raise ChatError("idempotency_conflict", "Chat Session request conflicts with an accepted request")
                return _metadata_snapshot(json.loads(str(replay["response_json"])))
            row = self._owned_in(conn, owner_id, session_id)
            before = self._summary_in(conn, row)
            values: list[object] = []
            assignments: list[str] = []
            if title is not None:
                assignments.extend(["title = ?", "title_manual = 1"])
                values.append(title)
            if pinned is not None:
                assignments.append("pinned = ?")
                values.append(int(pinned))
            if archived is not None:
                assignments.append("archived = ?")
                values.append(int(archived))
                if archived:
                    assignments.append("pinned = 0")
            assignments.append("updated_at = ?")
            values.extend([now, session_id])
            conn.execute(f"UPDATE chat_sessions SET {', '.join(assignments)} WHERE id = ?", values)
            self._append_event(
                conn,
                session_id,
                "session.updated",
                f"session:update:{idempotency_key}",
                {"title": title, "pinned": pinned, "archived": archived},
                now,
            )
            response = self._get_in(conn, owner_id, session_id)
            self._record_mutation(conn, owner_id, session_id, "update", idempotency_key, request_hash, before, response, now)
            conn.commit()
            return response

    def delete(self, owner_id: str, session_id: str, *, idempotency_key: str) -> JSON:
        owner_id = _required(owner_id, "owner_id", 200)
        session_id = _required(session_id, "session_id", 200)
        idempotency_key = _required(idempotency_key, "idempotency_key", 200)
        request_hash = _hash({"session_id": session_id})
        now = self._clock()
        with self._database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            replay = conn.execute(
                "SELECT request_hash, response_json FROM chat_session_mutations WHERE owner_id = ? AND idempotency_key = ?",
                (owner_id, idempotency_key),
            ).fetchone()
            if replay is not None:
                if str(replay["request_hash"]) != request_hash:
                    raise ChatError("idempotency_conflict", "Chat Session request conflicts with an accepted request")
                return json.loads(str(replay["response_json"]))
            row = self._owned_in(conn, owner_id, session_id)
            before = self._summary_in(conn, row)
            response: JSON = {"chat_session_id": session_id, "deleted": True}
            self._record_mutation(conn, owner_id, session_id, "delete", idempotency_key, request_hash, before, response, now)
            conn.execute("DELETE FROM chat_sessions WHERE id = ? AND owner_id = ?", (session_id, owner_id))
            conn.commit()
            try:
                ChatAttachments(self._database).collect_garbage()
            except OSError:
                # Deletion is already committed; retry cleanup on a later maintenance pass.
                pass
            return response

    def get(self, owner_id: str, session_id: str) -> JSON:
        owner_id = _required(owner_id, "owner_id", 200)
        session_id = _required(session_id, "session_id", 200)
        with self._database.connect() as conn:
            return self._get_in(conn, owner_id, session_id)


    def metadata_in(self, conn: sqlite3.Connection, owner_id: str, session_id: str) -> JSON:
        row = self._owned_in(conn, owner_id, session_id)
        if float(row["expires_at"]) <= self._clock():
            raise ChatError("chat_not_found", "Chat Session not found")
        return {key: row[key] for key in ("id", "owner_id", "engine", "expires_at")}

    def _owned_in(self, conn: sqlite3.Connection, owner_id: str, session_id: str) -> sqlite3.Row:
        row = conn.execute(
            "SELECT * FROM chat_sessions WHERE id = ? AND owner_id = ?",
            (session_id, owner_id),
        ).fetchone()
        if row is None:
            raise ChatError("chat_not_found", "Chat Session not found")
        return row

    def _summary_in(self, conn: sqlite3.Connection, row: sqlite3.Row) -> JSON:
        message_count = conn.execute(
            "SELECT COUNT(*) FROM chat_messages WHERE session_id = ?", (row["id"],)
        ).fetchone()[0]
        return {
            "id": str(row["id"]),
            "engine": str(row["engine"]),
            "title": str(row["title"]),
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
            "expires_at": None,
            "message_count": int(message_count),
            "selected_scope": json.loads(str(row["last_scope_json"])) if row["last_scope_json"] else None,
            "pinned": bool(row["pinned"]),
            "archived": bool(row["archived"]),
            "title_manual": bool(row["title_manual"]),
        }

    def _get_in(self, conn: sqlite3.Connection, owner_id: str, session_id: str) -> JSON:
        return self._summary_in(conn, self._owned_in(conn, owner_id, session_id))

    @staticmethod
    def _record_mutation(
        conn: sqlite3.Connection,
        owner_id: str,
        session_id: str,
        action: str,
        idempotency_key: str,
        request_hash: str,
        before: JSON,
        response: JSON,
        created_at: float,
    ) -> None:
        conn.execute(
            """INSERT INTO chat_session_mutations
               (owner_id, session_id, action, idempotency_key, request_hash, before_json, response_json, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (owner_id, session_id, action, idempotency_key, request_hash, _canonical(before), _canonical(response), created_at),
        )

    @staticmethod
    def _append_event(
        conn: sqlite3.Connection,
        session_id: str,
        event_type: str,
        idempotency_key: str,
        payload: JSON,
        created_at: float,
    ) -> None:
        conn.execute(
            "INSERT INTO chat_events (session_id, type, idempotency_key, payload_json, created_at) VALUES (?, ?, ?, ?, ?)",
            (session_id, event_type, idempotency_key, json.dumps(payload, sort_keys=True, separators=(",", ":")), created_at),
        )

    @staticmethod
    def _purge_in(conn: sqlite3.Connection, now: float) -> None:
        del conn, now


_METADATA_FIELDS = (
    "id", "engine", "title", "created_at", "updated_at", "expires_at", "message_count",
    "selected_scope", "pinned", "archived", "title_manual",
)


def _metadata_snapshot(value: JSON) -> JSON:
    """Project saved metadata receipts through the same public summary boundary."""
    return {key: value[key] for key in _METADATA_FIELDS if key in value}


def _required(value: object, field: str, maximum: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > maximum:
        raise ChatError("invalid_request", f"{field} is required")
    return value.strip()


def _safe_title(title: str) -> str:
    value = _safe_content(title).strip()
    if not value or len(value) > 120:
        raise ChatError("invalid_title", "Chat Session title must be between 1 and 120 characters")
    return value


def _safe_content(content: str) -> str:
    return redact(content)


def _hash(value: JSON) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _canonical(value: object) -> str | None:
    return None if value is None else json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
