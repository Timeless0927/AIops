"""Migration 59: immutable Chat engine and Gateway-owned dsh input receipts."""

from .gateway_db import register_migrations


register_migrations(((59, """
ALTER TABLE chat_sessions ADD COLUMN engine TEXT NOT NULL DEFAULT 'diagnosis'
    CHECK (engine IN ('diagnosis', 'dsh'));
CREATE TRIGGER chat_engine_immutable BEFORE UPDATE OF engine ON chat_sessions
    WHEN NEW.engine != OLD.engine BEGIN SELECT RAISE(ABORT, 'immutable Chat engine'); END;
CREATE TABLE dsh_chat_links (
    chat_id TEXT PRIMARY KEY REFERENCES chat_sessions(id) ON DELETE CASCADE,
    native_id TEXT NOT NULL UNIQUE,
    deployment_target_id TEXT NOT NULL REFERENCES deployment_targets(id),
    binding_fingerprint TEXT NOT NULL CHECK (length(binding_fingerprint)=64),
    profile_digest TEXT NOT NULL CHECK (length(profile_digest)=64),
    created_at REAL NOT NULL
);
CREATE TABLE dsh_chat_inputs (
    input_id TEXT PRIMARY KEY,
    chat_id TEXT NOT NULL REFERENCES dsh_chat_links(chat_id) ON DELETE CASCADE,
    idempotency_key TEXT NOT NULL,
    request_hash TEXT NOT NULL CHECK (length(request_hash)=64),
    actor_id TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('start','continue','confirm_query')),
    admission TEXT NOT NULL CHECK (admission IN ('reserved','submitted','rejected','uncertain')),
    process_epoch TEXT NOT NULL,
    runtime_epoch TEXT,
    command_ref TEXT REFERENCES connector_commands(id),
    fact_id TEXT,
    fact_digest TEXT,
    error_code TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(chat_id, idempotency_key)
);
CREATE INDEX dsh_chat_inputs_recent ON dsh_chat_inputs(chat_id, created_at DESC);
CREATE UNIQUE INDEX dsh_chat_input_reservation ON dsh_chat_inputs(chat_id) WHERE admission='reserved';
"""),))


# Accepted input revision is a durable receipt fact, never the current configuration.
register_migrations(((61, """
ALTER TABLE dsh_chat_inputs ADD COLUMN model_revision TEXT;
"""),))

def register_fact_observation_migration():
    """Register after Chat's message-table replacement, which copies its old shape."""
    register_migrations(((80, """
    ALTER TABLE dsh_chat_inputs ADD COLUMN fact_observed_at TEXT
        CHECK (fact_observed_at IS NULL OR length(fact_observed_at) BETWEEN 1 AND 64);
    """),))
