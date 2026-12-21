"""Forward-only acquisition identity, budgets and accepted Automation receipts."""
from .gateway_db import register_migrations

SCHEMA_VERSION = 98
MIGRATIONS = ((SCHEMA_VERSION, """
CREATE TABLE investigation_automation_acquisitions (
    id TEXT PRIMARY KEY NOT NULL CHECK(length(id) BETWEEN 1 AND 100),
    investigation_id TEXT NOT NULL,
    action_id TEXT NOT NULL,
    version INTEGER NOT NULL CHECK(typeof(version)='integer' AND version>=1),
    input_id TEXT NOT NULL REFERENCES dsh_investigation_inputs(input_id),
    candidate_json TEXT NOT NULL CHECK(json_valid(candidate_json) AND json_type(candidate_json)='object'),
    candidate_digest TEXT NOT NULL CHECK(length(candidate_digest)=64 AND sha256(candidate_json)=candidate_digest),
    specs_json TEXT NOT NULL CHECK(json_valid(specs_json) AND json_type(specs_json)='array'
        AND json_array_length(specs_json) BETWEEN 1 AND 8),
    request_id TEXT NOT NULL CHECK(length(request_id) BETWEEN 1 AND 200),
    started_at REAL NOT NULL CHECK(typeof(started_at) IN ('real','integer') AND abs(started_at)<1.7976931348623157e308),
    expires_at REAL NOT NULL CHECK(typeof(expires_at) IN ('real','integer') AND abs(expires_at)<1.7976931348623157e308
        AND expires_at>started_at AND expires_at-started_at<=120),
    max_calls INTEGER NOT NULL CHECK(typeof(max_calls)='integer' AND max_calls BETWEEN 1 AND 8
        AND max_calls=json_array_length(specs_json)),
    max_result_bytes INTEGER NOT NULL CHECK(typeof(max_result_bytes)='integer' AND max_result_bytes BETWEEN 1 AND 163840),
    UNIQUE(investigation_id,action_id,version),
    UNIQUE(id,investigation_id,input_id),
    FOREIGN KEY(investigation_id,action_id,version) REFERENCES investigation_action_candidates(investigation_id,action_id,version),
    CHECK(COALESCE(json_extract(candidate_json,'$.investigation_id')=investigation_id
        AND json_extract(candidate_json,'$.id')=action_id AND json_extract(candidate_json,'$.version')=version
        AND json_extract(candidate_json,'$.input_id')=input_id,0))
);
CREATE TRIGGER automation_acquisition_frozen BEFORE UPDATE ON investigation_automation_acquisitions
BEGIN SELECT RAISE(ABORT,'immutable automation acquisition'); END;
CREATE TRIGGER automation_acquisition_retained BEFORE DELETE ON investigation_automation_acquisitions
BEGIN SELECT RAISE(ABORT,'retained automation acquisition'); END;
CREATE TRIGGER automation_acquisition_no_replace BEFORE INSERT ON investigation_automation_acquisitions
WHEN EXISTS(SELECT 1 FROM investigation_automation_acquisitions
    WHERE id=NEW.id OR (investigation_id=NEW.investigation_id AND action_id=NEW.action_id AND version=NEW.version))
BEGIN SELECT RAISE(ABORT,'retained automation acquisition identity'); END;

-- The read grant is still owned by ToolAccess. It never becomes a Runtime grant.
ALTER TABLE tool_grant_authorizations ADD COLUMN automation_acquisition_id TEXT
    REFERENCES investigation_automation_acquisitions(id);
CREATE UNIQUE INDEX automation_one_read_grant ON tool_grant_authorizations(automation_acquisition_id)
    WHERE automation_acquisition_id IS NOT NULL;
CREATE TRIGGER automation_grant_context BEFORE INSERT ON tool_grant_authorizations
WHEN NEW.automation_acquisition_id IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM investigation_automation_acquisitions a JOIN tool_grants g ON g.id=NEW.grant_id
    JOIN tool_sessions s ON s.id=g.tool_session_id
    WHERE a.id=NEW.automation_acquisition_id AND NEW.input_bound=1 AND NEW.principal_kind='alert'
      AND NEW.actor_id=json_extract(a.candidate_json,'$.principal_id')
      AND NEW.alert_investigation_id=a.investigation_id AND g.issuing_input_id=a.input_id
      AND s.context_kind='investigation' AND s.context_id=a.investigation_id
      AND g.max_calls<=a.max_calls AND g.max_result_bytes<=a.max_result_bytes AND g.expires_at<=a.expires_at)
BEGIN SELECT RAISE(ABORT,'automation read grant context mismatch'); END;

CREATE TABLE investigation_automation_preflights (
    acquisition_id TEXT PRIMARY KEY NOT NULL REFERENCES investigation_automation_acquisitions(id),
    investigation_id TEXT NOT NULL,
    input_id TEXT NOT NULL,
    step_id TEXT NOT NULL UNIQUE,
    command_ref TEXT NOT NULL UNIQUE REFERENCES connector_commands(id),
    fact_id TEXT NOT NULL UNIQUE,
    fact_json TEXT NOT NULL CHECK(json_valid(fact_json)),
    fact_digest TEXT NOT NULL CHECK(length(fact_digest)=64 AND sha256(fact_json)=fact_digest),
    FOREIGN KEY(acquisition_id,investigation_id,input_id)
        REFERENCES investigation_automation_acquisitions(id,investigation_id,input_id),
    FOREIGN KEY(investigation_id,step_id) REFERENCES evidence_steps(investigation_id,id)
);
CREATE TRIGGER automation_preflight_accepted BEFORE INSERT ON investigation_automation_preflights
WHEN NOT EXISTS (
    SELECT 1 FROM investigation_automation_acquisitions a
    JOIN investigation_evidence_attempts e ON e.attempt_id=NEW.step_id
    JOIN evidence_steps s ON s.investigation_id=NEW.investigation_id AND s.id=NEW.step_id
    WHERE a.id=NEW.acquisition_id AND e.investigation_id=NEW.investigation_id AND e.input_id=NEW.input_id
      AND e.fact_digest=NEW.fact_digest AND e.command_or_call_ref=NEW.command_ref
      AND s.state='succeeded' AND s.attempt_started_at>=a.started_at
      AND json_extract(e.metadata_json,'$.tool_revision')='k8s.deployment_preflight@1'
      AND json_extract(NEW.fact_json,'$.schema')='governed_preflight_fact.v1'
      AND json_extract(NEW.fact_json,'$.command_ref')=NEW.command_ref
      AND json_extract(NEW.fact_json,'$.fact_id')=NEW.fact_id
      AND json_array_length(s.evidence_references_json)=1
      AND json_extract(s.evidence_references_json,'$[0]')=NEW.fact_id)
BEGIN SELECT RAISE(ABORT,'automation preflight acceptance mismatch'); END;
CREATE TRIGGER automation_preflight_frozen BEFORE UPDATE ON investigation_automation_preflights
BEGIN SELECT RAISE(ABORT,'immutable automation preflight'); END;
CREATE TRIGGER automation_preflight_retained BEFORE DELETE ON investigation_automation_preflights
BEGIN SELECT RAISE(ABORT,'retained automation preflight'); END;
CREATE TRIGGER automation_preflight_no_replace BEFORE INSERT ON investigation_automation_preflights
WHEN EXISTS(SELECT 1 FROM investigation_automation_preflights WHERE acquisition_id=NEW.acquisition_id)
BEGIN SELECT RAISE(ABORT,'retained automation preflight identity'); END;

-- One terminal receipt. An acquisition without one is unknown and cannot replay.
CREATE TABLE investigation_automation_receipts (
    acquisition_id TEXT PRIMARY KEY NOT NULL REFERENCES investigation_automation_acquisitions(id),
    outcome TEXT NOT NULL CHECK(outcome IN ('accepted','failed','unknown')),
    reason TEXT NOT NULL CHECK(length(reason) BETWEEN 1 AND 200),
    fact_json TEXT NOT NULL CHECK(json_valid(fact_json) AND json_type(fact_json)='array'),
    evidence_refs_json TEXT NOT NULL CHECK(json_valid(evidence_refs_json) AND json_type(evidence_refs_json)='array'),
    associations_json TEXT NOT NULL CHECK(json_valid(associations_json) AND json_type(associations_json)='array'),
    result_bytes INTEGER NOT NULL CHECK(typeof(result_bytes)='integer' AND result_bytes>=0),
    finished_at REAL NOT NULL CHECK(typeof(finished_at) IN ('real','integer') AND abs(finished_at)<1.7976931348623157e308),
    CHECK((outcome='accepted' AND json_array_length(fact_json)>1
            AND json_array_length(evidence_refs_json)=json_array_length(fact_json)
            AND json_array_length(associations_json)=json_array_length(fact_json)-1)
        OR (outcome!='accepted' AND fact_json='[]' AND evidence_refs_json='[]'
            AND associations_json='[]' AND result_bytes=0))
);
CREATE TRIGGER automation_receipt_bounds BEFORE INSERT ON investigation_automation_receipts
WHEN NOT EXISTS(SELECT 1 FROM investigation_automation_acquisitions a WHERE a.id=NEW.acquisition_id
    AND NEW.finished_at>=a.started_at AND (NEW.outcome!='accepted' OR (
        NEW.finished_at<=a.expires_at AND NEW.result_bytes<=a.max_result_bytes
        AND json_array_length(NEW.associations_json)=a.max_calls
        AND EXISTS(SELECT 1 FROM investigation_automation_preflights p WHERE p.acquisition_id=a.id))))
BEGIN SELECT RAISE(ABORT,'automation receipt bounds mismatch'); END;
CREATE TRIGGER automation_receipt_frozen BEFORE UPDATE ON investigation_automation_receipts
BEGIN SELECT RAISE(ABORT,'immutable automation receipt'); END;
CREATE TRIGGER automation_receipt_retained BEFORE DELETE ON investigation_automation_receipts
BEGIN SELECT RAISE(ABORT,'retained automation receipt'); END;
CREATE TRIGGER automation_receipt_no_replace BEFORE INSERT ON investigation_automation_receipts
WHEN EXISTS(SELECT 1 FROM investigation_automation_receipts WHERE acquisition_id=NEW.acquisition_id)
BEGIN SELECT RAISE(ABORT,'retained automation receipt identity'); END;
"""),)
register_migrations(MIGRATIONS)
