"""SQLite migrations owned by Gateway evidence and recommendation decisions."""

from __future__ import annotations


MIGRATIONS = (
    (
        9,
        """
        CREATE TABLE evidence_steps (
            id TEXT NOT NULL,
            investigation_id TEXT NOT NULL,
            sequence INTEGER NOT NULL CHECK (sequence > 0),
            purpose TEXT NOT NULL CHECK (length(purpose) > 0),
            source TEXT NOT NULL CHECK (length(source) > 0),
            scope_json TEXT NOT NULL,
            state TEXT NOT NULL CHECK (state IN ('running', 'succeeded', 'partial', 'failed', 'skipped')),
            result TEXT,
            impact TEXT NOT NULL CHECK (length(impact) > 0),
            evidence_references_json TEXT NOT NULL,
            missing_guidance TEXT,
            observed_at REAL NOT NULL,
            expires_at REAL NOT NULL CHECK (expires_at >= observed_at),
            PRIMARY KEY (investigation_id, id),
            UNIQUE (investigation_id, sequence),
            FOREIGN KEY (investigation_id) REFERENCES investigations(id)
        );
        CREATE INDEX evidence_steps_by_investigation
            ON evidence_steps(investigation_id, sequence);

        CREATE TABLE investigation_judgments (
            investigation_id TEXT PRIMARY KEY,
            summary TEXT NOT NULL CHECK (length(summary) > 0),
            valid INTEGER NOT NULL DEFAULT 1 CHECK (valid IN (0, 1)),
            evidence_gate_status TEXT NOT NULL CHECK (evidence_gate_status IN ('complete', 'incomplete')),
            next_evidence_guidance_json TEXT NOT NULL,
            FOREIGN KEY (investigation_id) REFERENCES investigations(id)
        );

        CREATE TABLE recommended_actions (
            id TEXT NOT NULL,
            investigation_id TEXT NOT NULL,
            version INTEGER NOT NULL CHECK (version > 0),
            action_type TEXT NOT NULL CHECK (length(action_type) > 0),
            summary TEXT NOT NULL CHECK (length(summary) > 0),
            target_json TEXT NOT NULL,
            parameters_json TEXT NOT NULL,
            evidence_step_ids_json TEXT NOT NULL,
            safeguards_json TEXT NOT NULL,
            rollback_plan_json TEXT NOT NULL,
            gate_status TEXT NOT NULL CHECK (gate_status IN ('complete', 'incomplete')),
            gate_reasons_json TEXT NOT NULL,
            action_hash TEXT NOT NULL CHECK (length(action_hash) = 64),
            stale INTEGER NOT NULL DEFAULT 0 CHECK (stale IN (0, 1)),
            created_at REAL NOT NULL,
            PRIMARY KEY (investigation_id, id, version),
            FOREIGN KEY (investigation_id) REFERENCES investigations(id)
        );
        CREATE INDEX recommended_actions_by_investigation
            ON recommended_actions(investigation_id, version, id);
        """,
    ),
    (
        36,
        """
        ALTER TABLE recommended_actions RENAME TO recommended_actions_v35;
        DROP INDEX recommended_actions_by_investigation;
        CREATE TABLE recommended_actions (
            id TEXT NOT NULL,
            investigation_id TEXT NOT NULL,
            version INTEGER NOT NULL CHECK (version > 0),
            summary TEXT NOT NULL CHECK (length(summary) > 0),
            change_intent TEXT NOT NULL CHECK (change_intent IN ('generic', 'controlled_restart')),
            target_json TEXT NOT NULL CHECK (json_valid(target_json)),
            evidence_step_ids_json TEXT NOT NULL CHECK (json_valid(evidence_step_ids_json)),
            safeguards_json TEXT NOT NULL CHECK (json_valid(safeguards_json)),
            gate_status TEXT NOT NULL CHECK (gate_status IN ('complete', 'incomplete')),
            gate_reasons_json TEXT NOT NULL CHECK (json_valid(gate_reasons_json)),
            action_hash TEXT NOT NULL CHECK (length(action_hash) = 64),
            stale INTEGER NOT NULL DEFAULT 0 CHECK (stale IN (0, 1)),
            created_at REAL NOT NULL,
            PRIMARY KEY (investigation_id, id, version),
            FOREIGN KEY (investigation_id) REFERENCES investigations(id)
        );
        INSERT INTO recommended_actions (
            id, investigation_id, version, summary, change_intent, target_json,
            evidence_step_ids_json, safeguards_json, gate_status,
            gate_reasons_json, action_hash, stale, created_at
        )
        SELECT id, investigation_id, version, summary,
               CASE action_type
                   WHEN 'restart_deployment' THEN 'controlled_restart'
                   ELSE 'generic'
               END,
               target_json,
               evidence_step_ids_json, safeguards_json, gate_status,
               gate_reasons_json, action_hash, stale, created_at
        FROM recommended_actions_v35;
        CREATE INDEX recommended_actions_by_investigation
            ON recommended_actions(investigation_id, version, id);
        DROP TABLE recommended_actions_v35;
        """,
    ),
)


# E candidate: forward-only; migration 9 and its saved rows remain unchanged.
MIGRATIONS += ((89, """
-- No other existing table has a foreign key to evidence_steps. Copy/recreate
-- avoids ALTER RENAME validating unrelated, sparsely registered legacy triggers.
CREATE TABLE evidence_steps_e89 AS SELECT * FROM evidence_steps;
DROP TABLE evidence_steps;
CREATE TABLE evidence_steps (
    id TEXT NOT NULL,
    investigation_id TEXT NOT NULL REFERENCES investigations(id),
    sequence INTEGER NOT NULL CHECK (sequence > 0),
    purpose TEXT NOT NULL CHECK (length(purpose) > 0),
    source TEXT NOT NULL CHECK (length(source) > 0),
    scope_json TEXT NOT NULL CHECK (json_valid(scope_json)),
    state TEXT NOT NULL CHECK (state IN ('running','succeeded','partial','failed','skipped')),
    result TEXT,
    impact TEXT NOT NULL CHECK (length(impact) > 0),
    evidence_references_json TEXT NOT NULL CHECK (json_valid(evidence_references_json)),
    missing_guidance TEXT,
    observed_at REAL,
    expires_at REAL,
    attempt_started_at REAL,
    attempt_finished_at REAL,
    PRIMARY KEY (investigation_id,id),
    UNIQUE (investigation_id,sequence),
    CHECK ((observed_at IS NULL AND expires_at IS NULL
            AND state IN ('running','failed','skipped') AND result IS NULL
            AND json_type(evidence_references_json)='array'
            AND json_array_length(evidence_references_json)=0
            AND COALESCE(length(missing_guidance),0)>0)
        OR (observed_at IS NOT NULL AND expires_at IS NOT NULL
            AND typeof(observed_at) IN ('real','integer')
            AND typeof(expires_at) IN ('real','integer')
            AND abs(observed_at)<1.7976931348623157e308
            AND abs(expires_at)<1.7976931348623157e308
            AND expires_at>=observed_at AND expires_at-observed_at<=300)),
    CHECK ((attempt_started_at IS NULL AND attempt_finished_at IS NULL AND observed_at IS NOT NULL)
        OR (attempt_started_at IS NOT NULL
            AND typeof(attempt_started_at) IN ('real','integer')
            AND abs(attempt_started_at)<1.7976931348623157e308
            AND ((state='running' AND attempt_finished_at IS NULL AND observed_at IS NULL)
                OR (state!='running' AND attempt_finished_at IS NOT NULL
                    AND typeof(attempt_finished_at) IN ('real','integer')
                    AND abs(attempt_finished_at)<1.7976931348623157e308
                    AND attempt_finished_at>=attempt_started_at
                    AND (observed_at IS NULL OR (observed_at<=attempt_finished_at
                        AND state IN ('succeeded','partial')
                        AND json_type(evidence_references_json)='array'
                        AND json_array_length(evidence_references_json)>0
                        AND (state!='succeeded' OR COALESCE(length(result),0)>0)
                        AND (state!='partial' OR COALESCE(length(missing_guidance),0)>0)))))))
);
INSERT INTO evidence_steps (
    id,investigation_id,sequence,purpose,source,scope_json,state,result,impact,
    evidence_references_json,missing_guidance,observed_at,expires_at)
SELECT id,investigation_id,sequence,purpose,source,scope_json,state,result,impact,
       evidence_references_json,missing_guidance,observed_at,expires_at FROM evidence_steps_e89;
DROP TABLE evidence_steps_e89;
CREATE INDEX evidence_steps_by_investigation ON evidence_steps(investigation_id,sequence);
CREATE TABLE investigation_evidence_attempts (
    attempt_id TEXT PRIMARY KEY,
    investigation_id TEXT NOT NULL,
    input_id TEXT NOT NULL REFERENCES dsh_investigation_inputs(input_id),
    principal_ref TEXT NOT NULL REFERENCES investigation_principals(principal_id),
    metadata_json TEXT NOT NULL CHECK (json_valid(metadata_json)),
    fact_digest TEXT CHECK (fact_digest IS NULL OR length(fact_digest)=64),
    command_or_call_ref TEXT,
    FOREIGN KEY (investigation_id,attempt_id) REFERENCES evidence_steps(investigation_id,id)
);
CREATE TRIGGER evidence_attempt_context BEFORE INSERT ON investigation_evidence_attempts
WHEN NOT EXISTS (SELECT 1 FROM dsh_investigation_inputs p
    JOIN investigation_principals r ON r.investigation_id=p.investigation_id
    WHERE p.input_id=NEW.input_id AND p.investigation_id=NEW.investigation_id
      AND r.principal_id=NEW.principal_ref)
BEGIN SELECT RAISE(ABORT,'Evidence attempt context mismatch'); END;
CREATE TRIGGER evidence_attempt_identity_immutable BEFORE UPDATE ON investigation_evidence_attempts
WHEN NEW.attempt_id IS NOT OLD.attempt_id OR NEW.investigation_id IS NOT OLD.investigation_id
    OR NEW.input_id IS NOT OLD.input_id OR NEW.principal_ref IS NOT OLD.principal_ref
    OR NEW.metadata_json IS NOT OLD.metadata_json
    OR (OLD.fact_digest IS NOT NULL AND NEW.fact_digest IS NOT OLD.fact_digest)
    OR (OLD.command_or_call_ref IS NOT NULL AND NEW.command_or_call_ref IS NOT OLD.command_or_call_ref)
BEGIN SELECT RAISE(ABORT,'immutable Evidence attempt association'); END;
CREATE TRIGGER evidence_attempt_no_delete BEFORE DELETE ON investigation_evidence_attempts
BEGIN SELECT RAISE(ABORT,'durable Evidence attempt'); END;
"""),)

from .dsh_investigation_schema import E89_INPUT_SQL
MIGRATIONS = tuple((version, sql + E89_INPUT_SQL if version == 89 else sql) for version, sql in MIGRATIONS)

from .dsh_investigation_schema import X92_INPUT_SQL
MIGRATIONS += ((92, """
ALTER TABLE recommended_actions ADD COLUMN action_reference_json TEXT
    CHECK (action_reference_json IS NULL OR CASE WHEN json_valid(action_reference_json) THEN
        json_type(action_reference_json)='object'
        AND json_type(action_reference_json,'$.action_revision')='text'
        AND json_type(action_reference_json,'$.arguments')='object' ELSE 0 END);
CREATE TRIGGER recommended_action_reference_frozen BEFORE UPDATE OF action_reference_json ON recommended_actions
WHEN NEW.action_reference_json IS NOT OLD.action_reference_json
BEGIN SELECT RAISE(ABORT,'immutable recommended action reference'); END;
""" + X92_INPUT_SQL),)
