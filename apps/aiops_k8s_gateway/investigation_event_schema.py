"""Gateway Investigation event schema declaration, migration 8."""

_SCHEMA_VERSION = 8
_SCHEMA = """
CREATE TABLE investigation_events (
    investigation_id TEXT NOT NULL,
    event_id INTEGER NOT NULL CHECK (event_id > 0),
    idempotency_key TEXT NOT NULL CHECK (length(idempotency_key) > 0),
    event_type TEXT NOT NULL CHECK (length(event_type) > 0),
    actor_id TEXT,
    payload_json TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (investigation_id, event_id),
    UNIQUE (investigation_id, idempotency_key),
    FOREIGN KEY (investigation_id) REFERENCES investigations(id)
);
CREATE INDEX investigation_events_replay ON investigation_events(investigation_id, event_id);
"""
