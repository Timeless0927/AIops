"""Chat persistence migration 52; register only when its consumers are loaded."""

from .gateway_db import register_migrations

_SCHEMA_VERSION = 52
_SCHEMA = """
ALTER TABLE chat_messages RENAME TO chat_messages_legacy;
CREATE TABLE chat_messages (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    status TEXT NOT NULL CHECK (status IN ('sending', 'completed', 'failed')),
    position INTEGER NOT NULL CHECK (position > 0),
    content TEXT NOT NULL,
    parent_id TEXT REFERENCES chat_messages(id),
    reply_to_id TEXT REFERENCES chat_messages(id),
    idempotency_key TEXT,
    request_hash TEXT,
    error_code TEXT,
    scope_json TEXT,
    result_json TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(session_id, idempotency_key),
    UNIQUE(session_id, position)
);
INSERT INTO chat_messages (
    id, session_id, role, status, position, content, parent_id, reply_to_id,
    idempotency_key, request_hash, error_code, scope_json, result_json, created_at, updated_at
)
SELECT
    legacy.id, legacy.session_id, legacy.role, legacy.status, legacy.position, legacy.content,
    CASE
        WHEN legacy.role = 'assistant' THEN legacy.reply_to_id
        ELSE (
            SELECT previous.id FROM chat_messages_legacy previous
            WHERE previous.session_id = legacy.session_id AND previous.position = legacy.position - 1
        )
    END,
    legacy.reply_to_id, legacy.idempotency_key, legacy.request_hash, legacy.error_code,
    legacy.scope_json, legacy.result_json, legacy.created_at, legacy.updated_at
FROM chat_messages_legacy legacy
ORDER BY legacy.session_id, legacy.position;
DROP TABLE chat_messages_legacy;
CREATE INDEX chat_messages_session ON chat_messages(session_id, created_at, id);
CREATE INDEX chat_messages_parent ON chat_messages(session_id, parent_id, role, position);
ALTER TABLE chat_sessions ADD COLUMN current_head_id TEXT REFERENCES chat_messages(id);
UPDATE chat_sessions
SET current_head_id = (
    SELECT messages.id FROM chat_messages messages
    WHERE messages.session_id = chat_sessions.id
    ORDER BY messages.position DESC LIMIT 1
);
CREATE TABLE chat_branch_operations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id TEXT NOT NULL,
    session_id TEXT NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE,
    operation TEXT NOT NULL CHECK (operation IN ('edit', 'reload', 'switch')),
    idempotency_key TEXT NOT NULL,
    request_hash TEXT NOT NULL CHECK (length(request_hash) = 64),
    source_message_id TEXT NOT NULL,
    created_message_id TEXT,
    response_json TEXT,
    created_at REAL NOT NULL,
    UNIQUE(owner_id, idempotency_key)
);
CREATE INDEX chat_branch_operations_session ON chat_branch_operations(owner_id, session_id, created_at DESC);
"""
register_migrations(((_SCHEMA_VERSION, _SCHEMA),))
