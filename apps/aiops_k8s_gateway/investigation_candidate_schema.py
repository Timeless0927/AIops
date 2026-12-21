"""Forward schema for Investigation candidate selection and its change feed."""
from .gateway_db import register_migrations

SCHEMA_VERSION = 93
_SCHEMA = """
CREATE TABLE investigation_action_candidates (
    investigation_id TEXT NOT NULL,
    action_id TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (version>0),
    input_id TEXT NOT NULL REFERENCES dsh_investigation_inputs(input_id),
    action_hash TEXT NOT NULL CHECK (length(action_hash)=64),
    action_reference_json TEXT NOT NULL CHECK (json_valid(action_reference_json)),
    created_at REAL NOT NULL,
    gate_revision INTEGER NOT NULL DEFAULT 0 CHECK (gate_revision>=0),
    state TEXT CHECK (state IN ('eligible','unavailable')),
    state_digest TEXT CHECK (state_digest IS NULL OR length(state_digest)=64),
    PRIMARY KEY (investigation_id,action_id,version),
    FOREIGN KEY (investigation_id,action_id,version) REFERENCES recommended_actions(investigation_id,id,version)
);
CREATE INDEX investigation_candidate_order ON investigation_action_candidates(created_at,investigation_id,action_id,version);
INSERT INTO investigation_action_candidates
    (investigation_id,action_id,version,input_id,action_hash,action_reference_json,created_at)
SELECT a.investigation_id,a.id,a.version,p.input_id,a.action_hash,a.action_reference_json,a.created_at
FROM recommended_actions a JOIN dsh_investigation_inputs p ON p.investigation_id=a.investigation_id
    AND substr(a.id,1,length(p.input_id)+8)=p.input_id||':action:'
WHERE a.action_reference_json IS NOT NULL AND p.projected=1 AND p.publication='published'
    AND p.expected_result_schema='investigation.v2' AND p.evidence_generation='gateway_attempt_v1'
    AND NOT EXISTS (SELECT 1 FROM dsh_input_cutover_members m WHERE m.input_id=p.input_id);
CREATE TRIGGER investigation_candidate_identity_frozen BEFORE UPDATE ON investigation_action_candidates
WHEN NEW.investigation_id IS NOT OLD.investigation_id OR NEW.action_id IS NOT OLD.action_id
    OR NEW.version IS NOT OLD.version OR NEW.input_id IS NOT OLD.input_id
    OR NEW.action_hash IS NOT OLD.action_hash OR NEW.action_reference_json IS NOT OLD.action_reference_json
    OR NEW.created_at IS NOT OLD.created_at OR NEW.gate_revision!=OLD.gate_revision+1
BEGIN SELECT RAISE(ABORT,'immutable candidate identity or invalid revision'); END;
CREATE TRIGGER investigation_candidate_retained BEFORE DELETE ON investigation_action_candidates
BEGIN SELECT RAISE(ABORT,'retained candidate'); END;
CREATE TABLE investigation_candidate_changes (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    investigation_id TEXT NOT NULL,
    action_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    gate_revision INTEGER NOT NULL CHECK (gate_revision>0),
    state TEXT NOT NULL CHECK (state IN ('eligible','unavailable','invalidated')),
    payload_json TEXT NOT NULL CHECK (json_valid(payload_json)),
    investigation_event_id INTEGER NOT NULL,
    created_at REAL NOT NULL,
    UNIQUE (investigation_id,action_id,version,gate_revision),
    FOREIGN KEY (investigation_id,action_id,version)
        REFERENCES investigation_action_candidates(investigation_id,action_id,version),
    FOREIGN KEY (investigation_id,investigation_event_id) REFERENCES investigation_events(investigation_id,event_id)
);
CREATE TRIGGER investigation_candidate_change_frozen BEFORE UPDATE ON investigation_candidate_changes
BEGIN SELECT RAISE(ABORT,'immutable candidate change'); END;
CREATE TRIGGER investigation_candidate_change_retained BEFORE DELETE ON investigation_candidate_changes
BEGIN SELECT RAISE(ABORT,'retained candidate change'); END;
"""
register_migrations(((SCHEMA_VERSION, _SCHEMA),))
