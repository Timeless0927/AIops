"""Original SKILL registry schema, registered independently of its runtime owner."""

from .gateway_db import register_migrations


_SCHEMA_VERSION = 50
_SCHEMA = """
CREATE TABLE skills (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    active_version INTEGER CHECK (active_version IS NULL OR active_version > 0),
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE skill_versions (
    skill_id TEXT NOT NULL REFERENCES skills(id),
    version INTEGER NOT NULL CHECK (version > 0),
    instruction TEXT NOT NULL,
    workflow_json TEXT NOT NULL CHECK (json_valid(workflow_json)),
    applicable_scope_json TEXT NOT NULL CHECK (json_valid(applicable_scope_json)),
    required_mcp_json TEXT NOT NULL CHECK (json_valid(required_mcp_json)),
    created_by TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (skill_id, version)
);
CREATE INDEX skills_by_active_version ON skills(active_version, created_at);
"""
register_migrations(((_SCHEMA_VERSION, _SCHEMA),))
