"""Gateway Investigation request schema declaration, migration 7."""

_SCHEMA_VERSION = 7
_SCHEMA = """
CREATE TABLE diagnosis_requests (
    id TEXT PRIMARY KEY,
    investigation_id TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL CHECK (status IN ('pending', 'accepted', 'rejected', 'expired', 'cancelled')),
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    next_attempt_at REAL NOT NULL,
    deadline_at REAL NOT NULL,
    last_error TEXT,
    result_hash TEXT,
    result_json TEXT,
    outcome TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    accepted_at REAL,
    FOREIGN KEY (investigation_id) REFERENCES investigations(id)
);
CREATE INDEX diagnosis_requests_due ON diagnosis_requests(status, next_attempt_at, created_at);
"""
