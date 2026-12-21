"""Original MCP registry schema, registered independently of its runtime owner."""

from .gateway_db import register_migrations


_SCHEMA_VERSION = 49
_SCHEMA = """
CREATE TABLE mcp_integrations (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    credential_nonce BLOB,
    credential_ciphertext BLOB,
    credential_sha256 TEXT,
    credential_key_fingerprint TEXT,
    capabilities_json TEXT NOT NULL CHECK (json_valid(capabilities_json)),
    allowed_scope_json TEXT NOT NULL CHECK (json_valid(allowed_scope_json)),
    enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
    revision TEXT NOT NULL,
    verification_state TEXT NOT NULL CHECK (verification_state IN ('unverified', 'verified', 'failed')),
    verification_reason TEXT,
    verified_revision TEXT,
    capability_snapshot_json TEXT CHECK (capability_snapshot_json IS NULL OR json_valid(capability_snapshot_json)),
    verified_snapshot_json TEXT CHECK (verified_snapshot_json IS NULL OR json_valid(verified_snapshot_json)),
    health_status TEXT NOT NULL CHECK (health_status IN ('unknown', 'ok', 'unavailable')),
    health_error TEXT,
    health_checked_at REAL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    CHECK ((credential_nonce IS NULL) = (credential_ciphertext IS NULL)),
    CHECK ((credential_nonce IS NULL) = (credential_sha256 IS NULL)),
    CHECK ((credential_nonce IS NULL) = (credential_key_fingerprint IS NULL))
);
CREATE INDEX mcp_integrations_by_enabled ON mcp_integrations(enabled, verification_state);
"""
register_migrations(((_SCHEMA_VERSION, _SCHEMA),))
