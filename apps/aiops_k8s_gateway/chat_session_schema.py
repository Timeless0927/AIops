"""Pure Chat Session migration data; registration stays with callers."""

_SCHEMA_VERSION = 45

_SCHEMA = """
CREATE TABLE chat_sessions (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    title TEXT NOT NULL,
    create_key TEXT NOT NULL,
    create_hash TEXT NOT NULL CHECK (length(create_hash) = 64),
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    expires_at REAL NOT NULL CHECK (expires_at > created_at),
    UNIQUE(owner_id, create_key)
);
CREATE INDEX chat_sessions_owner ON chat_sessions(owner_id, updated_at DESC);
CREATE INDEX chat_sessions_expiry ON chat_sessions(expires_at);

CREATE TABLE chat_messages (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    status TEXT NOT NULL CHECK (status IN ('sending', 'completed', 'failed')),
    position INTEGER NOT NULL CHECK (position > 0),
    content TEXT NOT NULL,
    reply_to_id TEXT REFERENCES chat_messages(id),
    idempotency_key TEXT,
    request_hash TEXT,
    error_code TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(session_id, idempotency_key),
    UNIQUE(session_id, position),
    UNIQUE(reply_to_id)
);
CREATE INDEX chat_messages_session ON chat_messages(session_id, created_at, id);

CREATE TABLE chat_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE,
    type TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at REAL NOT NULL,
    UNIQUE(session_id, idempotency_key)
);
CREATE INDEX chat_events_session ON chat_events(session_id, event_id);
"""

_RESULT_SCHEMA_VERSION = 46

_RESULT_SCHEMA = """
ALTER TABLE chat_sessions ADD COLUMN last_scope_json TEXT;
ALTER TABLE chat_messages ADD COLUMN scope_json TEXT;
ALTER TABLE chat_messages ADD COLUMN result_json TEXT;
"""

_MANAGEMENT_SCHEMA_VERSION = 51

_MANAGEMENT_SCHEMA = """
ALTER TABLE chat_sessions ADD COLUMN title_manual INTEGER NOT NULL DEFAULT 0 CHECK (title_manual IN (0, 1));
ALTER TABLE chat_sessions ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0 CHECK (pinned IN (0, 1));
ALTER TABLE chat_sessions ADD COLUMN archived INTEGER NOT NULL DEFAULT 0 CHECK (archived IN (0, 1));
CREATE TABLE chat_session_mutations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    action TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_hash TEXT NOT NULL CHECK (length(request_hash) = 64),
    before_json TEXT,
    response_json TEXT NOT NULL,
    created_at REAL NOT NULL,
    UNIQUE(owner_id, idempotency_key)
);
CREATE INDEX chat_session_mutations_session ON chat_session_mutations(owner_id, session_id, created_at DESC);
"""

MIGRATIONS = (
    (_SCHEMA_VERSION, _SCHEMA),
    (_RESULT_SCHEMA_VERSION, _RESULT_SCHEMA),
    (_MANAGEMENT_SCHEMA_VERSION, _MANAGEMENT_SCHEMA),
)
