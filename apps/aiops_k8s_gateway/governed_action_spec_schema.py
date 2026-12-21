"""Registry-owned immutable governed-action metadata, forward migration 82."""
from .gateway_db import register_migrations

SCHEMA_VERSION = 82

_SCHEMA = """
CREATE TABLE governed_action_specs (
    tool_revision TEXT PRIMARY KEY NOT NULL REFERENCES tool_registrations(tool_revision),
    idempotency TEXT NOT NULL CHECK (idempotency = 'execution_id'),
    outcome_query TEXT NOT NULL REFERENCES tool_registrations(tool_revision),
    preflight TEXT NOT NULL CHECK (preflight = 'server_dry_run'),
    post_check TEXT NOT NULL CHECK (post_check = 'annotation_and_rollout'),
    rollback TEXT NOT NULL CHECK (rollback = 'none'),
    reversible INTEGER NOT NULL CHECK (typeof(reversible) = 'integer' AND reversible = 0),
    execution_timeout_seconds INTEGER NOT NULL CHECK (
        typeof(execution_timeout_seconds) = 'integer' AND execution_timeout_seconds BETWEEN 300 AND 1800)
);
CREATE TRIGGER governed_action_specs_parent BEFORE INSERT ON governed_action_specs
    WHEN NOT EXISTS (SELECT 1 FROM tool_registrations
                     WHERE tool_revision=NEW.tool_revision AND risk='mutate')
    BEGIN SELECT RAISE(ABORT, 'governed action requires mutation registration'); END;
CREATE TRIGGER governed_action_specs_no_replace BEFORE INSERT ON governed_action_specs
    WHEN EXISTS (SELECT 1 FROM governed_action_specs WHERE tool_revision=NEW.tool_revision)
    BEGIN SELECT RAISE(ABORT, 'immutable governed action specification'); END;
CREATE TRIGGER governed_action_specs_frozen BEFORE UPDATE ON governed_action_specs
    BEGIN SELECT RAISE(ABORT, 'immutable governed action specification'); END;
CREATE TRIGGER governed_action_specs_no_delete BEFORE DELETE ON governed_action_specs
    BEGIN SELECT RAISE(ABORT, 'retained governed action specification'); END;
"""

register_migrations(((SCHEMA_VERSION, _SCHEMA),))
