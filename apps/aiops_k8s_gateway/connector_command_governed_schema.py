"""Command-owned forward migration for the governed mutation transport."""

from .gateway_db import register_migrations

SCHEMA_VERSION = 96
_SCHEMA = """
PRAGMA legacy_alter_table=ON;
CREATE TABLE connector_commands_s7 (
    id TEXT PRIMARY KEY,
    connector_id TEXT NOT NULL REFERENCES connector_enrollments(connector_id),
    cluster_id TEXT NOT NULL REFERENCES clusters(cluster_id),
    namespace TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN (
        'get_resource', 'validate_kubernetes_change', 'reconcile_kubernetes_change',
        'execute_kubernetes_change', 'execute_governed_action'
    )),
    parameters_json TEXT NOT NULL CHECK (json_valid(parameters_json)),
    kubernetes_execution_grant_id TEXT UNIQUE REFERENCES kubernetes_execution_grants(id),
    execution_grant_expires_at REAL,
    action_hash TEXT,
    status TEXT NOT NULL CHECK (status IN (
        'queued', 'leased', 'started', 'succeeded', 'failed', 'rejected', 'unknown_outcome'
    )),
    lease_id TEXT,
    lease_expires_at REAL,
    execution_expires_at REAL,
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count BETWEEN 0 AND 3),
    result_json TEXT CHECK (result_json IS NULL OR json_valid(result_json)),
    result_hash TEXT,
    result_received_at REAL,
    journal_recorded_at REAL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    governed_grant_id TEXT UNIQUE REFERENCES governed_execution_grants(id),
    CHECK (
        (action IN ('get_resource', 'validate_kubernetes_change', 'reconcile_kubernetes_change')
         AND kubernetes_execution_grant_id IS NULL AND governed_grant_id IS NULL
         AND execution_grant_expires_at IS NULL AND action_hash IS NULL)
        OR (action = 'execute_kubernetes_change'
            AND kubernetes_execution_grant_id IS NOT NULL AND governed_grant_id IS NULL
            AND execution_grant_expires_at IS NOT NULL AND length(action_hash) = 64)
        OR (action = 'execute_governed_action'
            AND kubernetes_execution_grant_id IS NULL AND governed_grant_id IS NOT NULL
            AND execution_grant_expires_at IS NOT NULL
            AND action_hash IS NOT NULL AND length(action_hash) = 64)
    )
);
INSERT INTO connector_commands_s7 SELECT *, NULL FROM connector_commands;
DROP TABLE connector_commands;
ALTER TABLE connector_commands_s7 RENAME TO connector_commands;
CREATE INDEX connector_commands_poll
    ON connector_commands(connector_id, cluster_id, status, lease_expires_at, created_at);
PRAGMA legacy_alter_table=OFF;
"""
register_migrations(((SCHEMA_VERSION, _SCHEMA),), fk_off=True)
