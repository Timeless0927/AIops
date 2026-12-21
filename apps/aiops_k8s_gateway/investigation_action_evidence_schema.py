"""Immutable input-bound action preflight facts; existing Evidence owns attempts."""
from .gateway_db import register_migrations

SCHEMA_VERSION = 94
MIGRATIONS = ((SCHEMA_VERSION, """
CREATE TABLE investigation_action_preflights (
    input_id TEXT PRIMARY KEY REFERENCES dsh_investigation_inputs(input_id),
    investigation_id TEXT NOT NULL REFERENCES investigations(id),
    step_id TEXT NOT NULL UNIQUE,
    fact_id TEXT NOT NULL UNIQUE,
    command_ref TEXT NOT NULL UNIQUE REFERENCES connector_commands(id),
    fact_json TEXT NOT NULL CHECK (json_valid(fact_json)),
    fact_digest TEXT NOT NULL CHECK (length(fact_digest)=64),
    created_at REAL NOT NULL CHECK (typeof(created_at) IN ('real','integer')
        AND abs(created_at)<1.7976931348623157e308),
    FOREIGN KEY (investigation_id,step_id) REFERENCES evidence_steps(investigation_id,id)
);
CREATE TRIGGER investigation_preflight_association BEFORE INSERT ON investigation_action_preflights
WHEN NOT EXISTS (
    SELECT 1 FROM investigation_evidence_attempts a
    JOIN evidence_steps s ON s.investigation_id=a.investigation_id AND s.id=a.attempt_id
    WHERE a.attempt_id=NEW.step_id AND a.input_id=NEW.input_id
      AND a.investigation_id=NEW.investigation_id AND a.fact_digest=NEW.fact_digest
      AND a.command_or_call_ref=NEW.command_ref AND s.state IN ('succeeded','partial')
      AND s.source='k8s' AND json_array_length(s.evidence_references_json)=1
      AND json_extract(s.evidence_references_json,'$[0]')=NEW.fact_id
      AND json_extract(a.metadata_json,'$.tool_revision')='k8s.deployment_preflight@1'
      AND json_extract(NEW.fact_json,'$.schema')='governed_preflight_fact.v1'
      AND json_extract(NEW.fact_json,'$.fact_id')=NEW.fact_id
      AND json_extract(NEW.fact_json,'$.command_ref')=NEW.command_ref
      AND sha256(NEW.fact_json)=NEW.fact_digest
)
BEGIN SELECT RAISE(ABORT,'preflight Evidence association mismatch'); END;
CREATE TRIGGER investigation_preflight_frozen BEFORE UPDATE ON investigation_action_preflights
BEGIN SELECT RAISE(ABORT,'immutable Investigation preflight'); END;
CREATE TRIGGER investigation_preflight_retained BEFORE DELETE ON investigation_action_preflights
BEGIN SELECT RAISE(ABORT,'retained Investigation preflight'); END;
"""),)
register_migrations(MIGRATIONS)
