"""Immutable MCP observations owned by MCP Integration (migration 72)."""

from .gateway_db import register_migrations

SCHEMA_VERSION = 72
_SCHEMA = """
CREATE TABLE mcp_verifications (
    id TEXT PRIMARY KEY,
    integration_id TEXT NOT NULL REFERENCES mcp_integrations(id),
    integration_revision TEXT NOT NULL,
    observed_json TEXT NOT NULL CHECK (json_valid(observed_json)),
    digest TEXT NOT NULL CHECK (length(digest) = 64),
    verified_by TEXT NOT NULL,
    verified_at REAL NOT NULL
);
CREATE TRIGGER mcp_verifications_frozen BEFORE UPDATE ON mcp_verifications
BEGIN SELECT RAISE(ABORT, 'MCP verification is immutable'); END;
CREATE TRIGGER mcp_verifications_retained BEFORE DELETE ON mcp_verifications
BEGIN SELECT RAISE(ABORT, 'MCP verification is immutable'); END;
ALTER TABLE mcp_integrations ADD COLUMN current_verification_id TEXT REFERENCES mcp_verifications(id);
"""
register_migrations(((SCHEMA_VERSION, _SCHEMA),))

SCOPE_PROOF_SCHEMA_VERSION = 74
_SCOPE_PROOF_SCHEMA = """
ALTER TABLE mcp_verifications ADD COLUMN observability_scope_proof_json TEXT
    CHECK (observability_scope_proof_json IS NULL OR json_valid(observability_scope_proof_json));
"""
register_migrations(((SCOPE_PROOF_SCHEMA_VERSION, _SCOPE_PROOF_SCHEMA),))
