"""Gateway-owned routing, input receipts and native reconciliation progress."""

from .gateway_db import register_migrations

register_migrations(((62, """
ALTER TABLE diagnosis_requests ADD COLUMN routing_version TEXT NOT NULL DEFAULT 'legacy_v1'
    CHECK (routing_version IN ('legacy_v1','dsh_alert_v1'));
CREATE TRIGGER investigation_route_immutable BEFORE UPDATE OF routing_version ON diagnosis_requests
    WHEN NEW.routing_version != OLD.routing_version
    BEGIN SELECT RAISE(ABORT, 'immutable Investigation route'); END;
CREATE TABLE dsh_investigations (
    investigation_id TEXT PRIMARY KEY REFERENCES investigations(id),
    request_id TEXT NOT NULL UNIQUE REFERENCES diagnosis_requests(id),
    native_id TEXT NOT NULL UNIQUE,
    ingress_verified INTEGER NOT NULL CHECK (ingress_verified IN (0,1)),
    target_snapshot_json TEXT,
    binding_fingerprint TEXT,
    profile_digest TEXT,
    execution TEXT NOT NULL DEFAULT 'not_started',
    cursor TEXT,
    error_code TEXT,
    created_at REAL NOT NULL
);
CREATE TABLE dsh_investigation_inputs (
    input_id TEXT PRIMARY KEY,
    investigation_id TEXT NOT NULL REFERENCES dsh_investigations(investigation_id),
    idempotency_key TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('start','continue','confirm_query')),
    admission TEXT NOT NULL CHECK (admission IN ('reserved','submitted','rejected','uncertain')),
    process_epoch TEXT NOT NULL,
    runtime_epoch TEXT,
    model_revision TEXT,
    profile_digest TEXT,
    input_json TEXT,
    fact_json TEXT,
    command_ref TEXT REFERENCES connector_commands(id),
    projected INTEGER NOT NULL DEFAULT 0 CHECK (projected IN (0,1)),
    error_code TEXT,
    created_at REAL NOT NULL,
    UNIQUE(investigation_id,idempotency_key)
);
CREATE UNIQUE INDEX dsh_investigation_reservation
    ON dsh_investigation_inputs(investigation_id) WHERE admission='reserved';
"""),))

register_migrations(((63, """
ALTER TABLE dsh_investigations ADD COLUMN reconcile_order INTEGER NOT NULL DEFAULT 0;
-- Close already handled native failures from migration 62 without querying or replaying inputs.
UPDATE dsh_investigation_inputs SET error_code=(
    SELECT d.error_code FROM dsh_investigations d WHERE d.investigation_id=dsh_investigation_inputs.investigation_id
) WHERE admission='submitted' AND rowid IN (
    SELECT MAX(i.rowid) FROM dsh_investigation_inputs i JOIN dsh_investigations d
      ON d.investigation_id=i.investigation_id
    WHERE d.execution IN ('failed','interrupted') AND d.error_code IN ('native_failed','native_interrupted')
    GROUP BY i.investigation_id
);
"""),))

register_migrations(((66, """
CREATE TABLE dsh_investigations_new (
    investigation_id TEXT PRIMARY KEY REFERENCES investigations(id),
    request_id TEXT UNIQUE REFERENCES diagnosis_requests(id),
    native_id TEXT NOT NULL UNIQUE,
    ingress_verified INTEGER NOT NULL CHECK (ingress_verified IN (0,1)),
    target_snapshot_json TEXT,
    binding_fingerprint TEXT,
    profile_digest TEXT,
    execution TEXT NOT NULL DEFAULT 'not_started',
    cursor TEXT,
    error_code TEXT,
    created_at REAL NOT NULL,
    reconcile_order INTEGER NOT NULL DEFAULT 0,
    start_policy TEXT NOT NULL DEFAULT 'automatic_alert'
        CHECK (start_policy IN ('automatic_alert','explicit')),
    CHECK ((start_policy='automatic_alert' AND request_id IS NOT NULL)
        OR (start_policy='explicit' AND request_id IS NULL AND ingress_verified=0
            AND target_snapshot_json IS NOT NULL AND binding_fingerprint IS NOT NULL))
);
INSERT INTO dsh_investigations_new SELECT *, 'automatic_alert' FROM dsh_investigations;
CREATE TABLE dsh_investigation_inputs_new (
    input_id TEXT PRIMARY KEY,
    investigation_id TEXT NOT NULL REFERENCES dsh_investigations_new(investigation_id),
    idempotency_key TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('start','continue','confirm_query')),
    admission TEXT NOT NULL CHECK (admission IN ('reserved','submitted','rejected','uncertain')),
    process_epoch TEXT NOT NULL,
    runtime_epoch TEXT,
    model_revision TEXT,
    profile_digest TEXT,
    input_json TEXT,
    fact_json TEXT,
    command_ref TEXT REFERENCES connector_commands(id),
    projected INTEGER NOT NULL DEFAULT 0 CHECK (projected IN (0,1)),
    error_code TEXT,
    created_at REAL NOT NULL,
    UNIQUE(investigation_id,idempotency_key)
);
INSERT INTO dsh_investigation_inputs_new SELECT * FROM dsh_investigation_inputs;
DROP TABLE dsh_investigation_inputs;
DROP TABLE dsh_investigations;
ALTER TABLE dsh_investigations_new RENAME TO dsh_investigations;
ALTER TABLE dsh_investigation_inputs_new RENAME TO dsh_investigation_inputs;
CREATE UNIQUE INDEX dsh_investigation_reservation
    ON dsh_investigation_inputs(investigation_id) WHERE admission='reserved';
CREATE TRIGGER dsh_investigation_route_immutable
BEFORE UPDATE OF start_policy,request_id,native_id,ingress_verified ON dsh_investigations
WHEN NEW.start_policy IS NOT OLD.start_policy OR NEW.request_id IS NOT OLD.request_id
    OR NEW.native_id IS NOT OLD.native_id OR NEW.ingress_verified IS NOT OLD.ingress_verified
BEGIN SELECT RAISE(ABORT, 'immutable dsh Investigation route'); END;
"""),))

register_migrations(((77, """
ALTER TABLE dsh_investigation_inputs ADD COLUMN capacity_class TEXT
    CHECK (capacity_class IN ('interactive','alert'));
CREATE TRIGGER dsh_investigation_class_required BEFORE INSERT ON dsh_investigation_inputs
WHEN NEW.capacity_class IS NULL
BEGIN SELECT RAISE(ABORT, 'missing input class'); END;
CREATE TRIGGER dsh_investigation_class_immutable BEFORE UPDATE OF capacity_class ON dsh_investigation_inputs
WHEN NEW.capacity_class IS NOT OLD.capacity_class
BEGIN SELECT RAISE(ABORT, 'immutable input class'); END;
"""),))

# L: historical cycles and principals deliberately remain unknown.
register_migrations(((88, """
ALTER TABLE incidents ADD COLUMN cycle_id INTEGER CHECK (cycle_id IS NULL OR cycle_id > 0);
ALTER TABLE investigations ADD COLUMN cycle_id INTEGER CHECK (cycle_id IS NULL OR cycle_id > 0);
ALTER TABLE dsh_investigations ADD COLUMN resource_snapshot_json TEXT
    CHECK (resource_snapshot_json IS NULL OR json_valid(resource_snapshot_json));
CREATE TRIGGER incident_initial_cycle AFTER INSERT ON incidents
BEGIN UPDATE incidents SET cycle_id=1 WHERE id=NEW.id; END;
CREATE TRIGGER investigation_initial_cycle AFTER INSERT ON investigations
BEGIN UPDATE investigations SET cycle_id=(SELECT cycle_id FROM incidents WHERE id=NEW.incident_id)
      WHERE id=NEW.id; END;
CREATE TRIGGER investigation_cycle_immutable BEFORE UPDATE OF cycle_id ON investigations
WHEN NEW.cycle_id IS NOT OLD.cycle_id AND NOT
    (OLD.cycle_id IS NULL AND NEW.cycle_id=(SELECT cycle_id FROM incidents WHERE id=NEW.incident_id)
     AND NOT EXISTS (SELECT 1 FROM investigation_events WHERE investigation_id=NEW.id))
BEGIN SELECT RAISE(ABORT,'immutable Investigation cycle'); END;
CREATE TABLE investigation_principals (
    investigation_id TEXT PRIMARY KEY REFERENCES dsh_investigations(investigation_id),
    principal_id TEXT NOT NULL UNIQUE,
    user_id TEXT REFERENCES users(id),
    trigger_event_id TEXT REFERENCES alert_source_events(event_id),
    proof_ref TEXT REFERENCES alert_source_proofs(proof_ref),
    source_id TEXT,
    auth_revision INTEGER,
    body_digest TEXT,
    normalized_digest TEXT,
    alertname TEXT,
    fingerprint TEXT,
    started_at TEXT,
    CHECK ((user_id IS NOT NULL AND trigger_event_id IS NULL AND proof_ref IS NULL AND source_id IS NULL)
        OR (user_id IS NULL AND trigger_event_id IS NOT NULL AND proof_ref IS NOT NULL
            AND source_id IS NOT NULL AND auth_revision > 0 AND body_digest IS NOT NULL
            AND normalized_digest IS NOT NULL AND alertname IS NOT NULL
            AND fingerprint IS NOT NULL AND started_at IS NOT NULL))
);
CREATE TRIGGER investigation_principal_immutable BEFORE UPDATE ON investigation_principals
BEGIN SELECT RAISE(ABORT,'immutable Investigation principal'); END;
CREATE TRIGGER investigation_principal_no_delete BEFORE DELETE ON investigation_principals
BEGIN SELECT RAISE(ABORT,'immutable Investigation principal'); END;
ALTER TABLE dsh_investigation_inputs ADD COLUMN session_hash TEXT;
ALTER TABLE dsh_investigation_inputs ADD COLUMN terminal_record_json TEXT
    CHECK (terminal_record_json IS NULL OR json_valid(terminal_record_json));
CREATE TRIGGER investigation_terminal_immutable BEFORE UPDATE OF terminal_record_json ON dsh_investigation_inputs
WHEN OLD.terminal_record_json IS NOT NULL AND NEW.terminal_record_json IS NOT OLD.terminal_record_json
BEGIN SELECT RAISE(ABORT,'immutable native terminal association'); END;
"""),))

# Composed into the single undeployed E migration89 by the Evidence schema owner.
# The saved producer prefix length/digests are immutable migration material.
E89_INPUT_SQL = """
ALTER TABLE dsh_investigation_inputs ADD COLUMN expected_result_schema TEXT;
ALTER TABLE dsh_investigation_inputs ADD COLUMN evidence_generation TEXT;
ALTER TABLE dsh_investigation_inputs ADD COLUMN producer_digest TEXT CHECK (producer_digest IS NULL OR length(producer_digest)=64);
ALTER TABLE dsh_investigation_inputs ADD COLUMN evidence_refs_json TEXT CHECK (evidence_refs_json IS NULL OR json_valid(evidence_refs_json));
ALTER TABLE dsh_investigation_inputs ADD COLUMN publication TEXT NOT NULL DEFAULT 'unclassified'
    CHECK (publication IN ('unclassified','pending','published','published_history','rejected_history','withheld_legacy_cutover','rejected'));
ALTER TABLE dsh_investigation_inputs ADD COLUMN terminal_reconciled INTEGER NOT NULL DEFAULT 0 CHECK (terminal_reconciled IN (0,1));
ALTER TABLE dsh_investigation_inputs ADD COLUMN terminal_proof_digest TEXT CHECK (terminal_proof_digest IS NULL OR length(terminal_proof_digest)=64);
ALTER TABLE dsh_investigation_inputs ADD COLUMN terminal_text_digest TEXT CHECK (terminal_text_digest IS NULL OR length(terminal_text_digest)=64);
CREATE TABLE dsh_input_cutovers (
    cutover_id TEXT PRIMARY KEY,
    from_format TEXT NOT NULL,
    to_format TEXT NOT NULL,
    producer_digest TEXT NOT NULL CHECK (length(producer_digest)=64),
    receipt_count INTEGER NOT NULL CHECK (receipt_count>=0),
    receipt_set_digest TEXT NOT NULL CHECK (length(receipt_set_digest)=64),
    created_at REAL NOT NULL
);
CREATE TABLE dsh_input_cutover_members (
    input_id TEXT PRIMARY KEY REFERENCES dsh_investigation_inputs(input_id),
    cutover_id TEXT NOT NULL REFERENCES dsh_input_cutovers(cutover_id),
    expected_result_schema TEXT,
    publication TEXT NOT NULL,
    snapshot_json TEXT NOT NULL CHECK (json_valid(snapshot_json)),
    snapshot_digest TEXT NOT NULL CHECK (length(snapshot_digest)=64)
);
CREATE TEMP TABLE dsh_e89_freeze AS
SELECT p.input_id,
    CASE WHEN json_valid(p.input_json) THEN CASE WHEN
        json_type(p.input_json,'$.runtime_input')='object'
        AND json_extract(p.input_json,'$.runtime_input.operation_id')=p.input_id
        AND json_extract(p.input_json,'$.runtime_input.runtime_epoch')=p.runtime_epoch
        AND json_extract(p.input_json,'$.runtime_input.model_revision')=p.model_revision
        AND json_extract(p.input_json,'$.runtime_input.profile_digest')=p.profile_digest
        AND json_extract(p.input_json,'$.runtime_input.capacity_class')=p.capacity_class
        AND json_extract(p.input_json,'$.runtime_input.purpose')='investigation'
        AND json_extract(p.input_json,'$.runtime_input.action') IN ('start','continue')
        AND json_type(p.input_json,'$.runtime_input.expected_cursor') IN ('text','null')
        AND json_type(p.input_json,'$.runtime_input.facts')='array'
        AND json(json_extract(p.input_json,'$.runtime_input.facts'))=
            CASE WHEN json_valid(p.fact_json) THEN json(p.fact_json) END
        AND sha256(substr(json_extract(p.input_json,'$.runtime_input.content'),1,602))=
            'da8aa7e3558d9b0b4cb6dd568ece704d32709b23868b197ec180e0123c52a307'
        THEN 'investigation.v1' END END AS expected_result_schema,
    CASE WHEN p.projected=1 THEN 'published_history'
         WHEN p.admission='rejected' OR COALESCE(p.error_code,'') IN
            ('invalid_output','scope_changed','native_failed','native_interrupted','human_input_changed')
         THEN 'rejected_history' ELSE 'withheld_legacy_cutover' END AS publication,
    json_object('input_id',p.input_id,'investigation_id',p.investigation_id,'native_id',d.native_id,
        'request_hash',p.request_hash,'runtime_epoch',p.runtime_epoch,'model_revision',p.model_revision,
        'profile_digest',p.profile_digest,'capacity_class',p.capacity_class,'admission',p.admission,
        'projected',p.projected,'error_code',p.error_code,'input_digest',sha256(COALESCE(p.input_json,'null')),
        'fact_digest',sha256(COALESCE(p.fact_json,'null'))) AS snapshot_json
FROM dsh_investigation_inputs p JOIN dsh_investigations d ON d.investigation_id=p.investigation_id;
INSERT INTO dsh_input_cutovers SELECT 'e_gateway_attempt_v1','legacy_or_unproven','investigation.v1',
    '7528c27bc8599ee8e2394103541d721f63a0dc65c5a7b7bb7ac8a895d836b2ff',count(*),
    sha256((SELECT json_group_array(json(member)) FROM (
        SELECT json_object('snapshot',json(snapshot_json),'expected_result_schema',expected_result_schema,
                           'publication',publication) AS member FROM dsh_e89_freeze ORDER BY input_id))),
    CAST(strftime('%s','now') AS REAL) FROM dsh_e89_freeze;
INSERT INTO dsh_input_cutover_members SELECT input_id,'e_gateway_attempt_v1',expected_result_schema,publication,
    snapshot_json,sha256(snapshot_json) FROM dsh_e89_freeze;
UPDATE dsh_investigation_inputs SET evidence_generation='legacy_cutover',
    expected_result_schema=(SELECT expected_result_schema FROM dsh_e89_freeze f WHERE f.input_id=dsh_investigation_inputs.input_id),
    producer_digest=CASE WHEN (SELECT expected_result_schema FROM dsh_e89_freeze f WHERE f.input_id=dsh_investigation_inputs.input_id) IS NOT NULL
        THEN 'da8aa7e3558d9b0b4cb6dd568ece704d32709b23868b197ec180e0123c52a307' END,
    publication=(SELECT publication FROM dsh_e89_freeze f WHERE f.input_id=dsh_investigation_inputs.input_id);
INSERT INTO admin_audit(actor_id,target_type,target_id,action,reason,after_json,result,request_id,created_at)
SELECT NULL,'investigation_cutover',cutover_id,'dsh_input_cutover','freeze_legacy_unpublished',
    json_object('receipt_count',receipt_count,'receipt_set_digest',receipt_set_digest),
    'frozen',cutover_id,created_at FROM dsh_input_cutovers;
DROP TABLE dsh_e89_freeze;
CREATE TRIGGER dsh_cutover_frozen_update BEFORE UPDATE ON dsh_input_cutovers
BEGIN SELECT RAISE(ABORT,'immutable input cutover'); END;
CREATE TRIGGER dsh_cutover_frozen_delete BEFORE DELETE ON dsh_input_cutovers
BEGIN SELECT RAISE(ABORT,'retained input cutover'); END;
CREATE TRIGGER dsh_cutover_members_no_add BEFORE INSERT ON dsh_input_cutover_members
BEGIN SELECT RAISE(ABORT,'closed input cutover set'); END;
CREATE TRIGGER dsh_cutover_members_no_update BEFORE UPDATE ON dsh_input_cutover_members
BEGIN SELECT RAISE(ABORT,'immutable input cutover member'); END;
CREATE TRIGGER dsh_cutover_members_no_delete BEFORE DELETE ON dsh_input_cutover_members
BEGIN SELECT RAISE(ABORT,'retained input cutover member'); END;
CREATE TRIGGER dsh_receipt_contract_immutable BEFORE UPDATE OF expected_result_schema,evidence_generation,producer_digest
ON dsh_investigation_inputs
WHEN NEW.expected_result_schema IS NOT OLD.expected_result_schema OR NEW.evidence_generation IS NOT OLD.evidence_generation
    OR NEW.producer_digest IS NOT OLD.producer_digest
BEGIN SELECT RAISE(ABORT,'immutable input contract'); END;
CREATE TRIGGER dsh_receipt_frozen_input BEFORE UPDATE OF input_json,fact_json ON dsh_investigation_inputs
WHEN EXISTS (SELECT 1 FROM dsh_input_cutover_members WHERE input_id=OLD.input_id)
    AND (NEW.input_json IS NOT OLD.input_json OR NEW.fact_json IS NOT OLD.fact_json)
BEGIN SELECT RAISE(ABORT,'immutable cutover input material'); END;
CREATE TRIGGER dsh_receipt_terminal_proof_immutable BEFORE UPDATE OF terminal_proof_digest,terminal_text_digest,terminal_reconciled
ON dsh_investigation_inputs WHEN OLD.terminal_proof_digest IS NOT NULL AND
    (NEW.terminal_proof_digest IS NOT OLD.terminal_proof_digest OR NEW.terminal_text_digest IS NOT OLD.terminal_text_digest
     OR NEW.terminal_reconciled IS NOT OLD.terminal_reconciled)
BEGIN SELECT RAISE(ABORT,'immutable cutover terminal proof'); END;
"""

# X1 is one atomic forward migration with the recommendation schema. The saved
# v1 producer and the new v2 digest are fixed migration material, not live imports.
X92_INPUT_SQL = """
DROP TRIGGER dsh_cutover_members_no_add;
DROP TRIGGER dsh_cutover_members_no_update;
DROP TRIGGER dsh_cutover_members_no_delete;
DROP TRIGGER dsh_receipt_frozen_input;
CREATE TEMP TABLE dsh_members_x92 AS SELECT * FROM dsh_input_cutover_members;
DROP TABLE dsh_input_cutover_members;
CREATE TABLE dsh_input_cutover_members (
    input_id TEXT NOT NULL REFERENCES dsh_investigation_inputs(input_id),
    cutover_id TEXT NOT NULL REFERENCES dsh_input_cutovers(cutover_id),
    expected_result_schema TEXT,
    publication TEXT NOT NULL,
    snapshot_json TEXT NOT NULL CHECK (json_valid(snapshot_json)),
    snapshot_digest TEXT NOT NULL CHECK (length(snapshot_digest)=64),
    PRIMARY KEY (cutover_id,input_id)
);
CREATE INDEX dsh_cutover_member_input ON dsh_input_cutover_members(input_id);
INSERT INTO dsh_input_cutover_members SELECT * FROM dsh_members_x92;
DROP TABLE dsh_members_x92;
CREATE TEMP TABLE dsh_x92_freeze AS
SELECT p.input_id,
    CASE WHEN json_valid(p.input_json) THEN CASE WHEN
        p.expected_result_schema='investigation.v1' AND p.evidence_generation='gateway_attempt_v1'
        AND p.producer_digest='7528c27bc8599ee8e2394103541d721f63a0dc65c5a7b7bb7ac8a895d836b2ff'
        AND json_type(p.input_json,'$.runtime_input')='object'
        AND json_extract(p.input_json,'$.runtime_input.operation_id')=p.input_id
        AND json_extract(p.input_json,'$.runtime_input.runtime_epoch')=p.runtime_epoch
        AND json_extract(p.input_json,'$.runtime_input.model_revision')=p.model_revision
        AND json_extract(p.input_json,'$.runtime_input.profile_digest')=p.profile_digest
        AND json_extract(p.input_json,'$.runtime_input.capacity_class')=p.capacity_class
        AND json_extract(p.input_json,'$.runtime_input.purpose')='investigation'
        AND json_extract(p.input_json,'$.runtime_input.action') IN ('start','continue')
        AND json_type(p.input_json,'$.runtime_input.expected_cursor') IN ('text','null')
        AND json_type(p.input_json,'$.runtime_input.facts')='array'
        AND json(json_extract(p.input_json,'$.runtime_input.facts'))=
            CASE WHEN json_valid(p.fact_json) THEN json(p.fact_json) END
        AND sha256(substr(json_extract(p.input_json,'$.runtime_input.content'),1,730))=
            '7528c27bc8599ee8e2394103541d721f63a0dc65c5a7b7bb7ac8a895d836b2ff'
        THEN 'investigation.v1' END END AS expected_result_schema,
    CASE WHEN p.projected=1 THEN 'published_history'
         WHEN p.publication IN ('rejected_history','withheld_legacy_cutover') THEN p.publication
         WHEN p.admission='rejected' OR COALESCE(p.error_code,'') IN
            ('invalid_output','scope_changed','native_failed','native_interrupted','human_input_changed')
         THEN 'rejected_history' ELSE 'withheld_legacy_cutover' END AS publication,
    json_object('input_id',p.input_id,'investigation_id',p.investigation_id,'native_id',d.native_id,
        'request_hash',p.request_hash,'runtime_epoch',p.runtime_epoch,'model_revision',p.model_revision,
        'profile_digest',p.profile_digest,'capacity_class',p.capacity_class,'admission',p.admission,
        'projected',p.projected,'error_code',p.error_code,'input_digest',sha256(COALESCE(p.input_json,'null')),
        'fact_digest',sha256(COALESCE(p.fact_json,'null'))) AS snapshot_json
FROM dsh_investigation_inputs p JOIN dsh_investigations d ON d.investigation_id=p.investigation_id;
INSERT INTO dsh_input_cutovers SELECT 'x_investigation_v2','investigation.v1','investigation.v2',
    'd00ad9ca18c39bf79cd82ca36ea34b98a9f2262294462e319ac99942be92e73c',count(*),
    sha256((SELECT json_group_array(json(member)) FROM (
        SELECT json_object('snapshot',json(snapshot_json),'expected_result_schema',expected_result_schema,
                           'publication',publication) AS member FROM dsh_x92_freeze ORDER BY input_id))),
    CAST(strftime('%s','now') AS REAL) FROM dsh_x92_freeze;
INSERT INTO dsh_input_cutover_members SELECT input_id,'x_investigation_v2',expected_result_schema,publication,
    snapshot_json,sha256(snapshot_json) FROM dsh_x92_freeze;
UPDATE dsh_investigation_inputs SET publication=(SELECT publication FROM dsh_x92_freeze f
    WHERE f.input_id=dsh_investigation_inputs.input_id)
WHERE NOT EXISTS (SELECT 1 FROM dsh_input_cutover_members m
    WHERE m.input_id=dsh_investigation_inputs.input_id AND m.cutover_id='e_gateway_attempt_v1');
INSERT INTO admin_audit(actor_id,target_type,target_id,action,reason,after_json,result,request_id,created_at)
SELECT NULL,'investigation_cutover',cutover_id,'dsh_input_cutover','freeze_v1_unpublished',
    json_object('receipt_count',receipt_count,'receipt_set_digest',receipt_set_digest),
    'frozen',cutover_id,created_at FROM dsh_input_cutovers WHERE cutover_id='x_investigation_v2';
DROP TABLE dsh_x92_freeze;
CREATE TRIGGER dsh_cutover_members_no_add BEFORE INSERT ON dsh_input_cutover_members
BEGIN SELECT RAISE(ABORT,'closed input cutover set'); END;
CREATE TRIGGER dsh_cutover_members_no_update BEFORE UPDATE ON dsh_input_cutover_members
BEGIN SELECT RAISE(ABORT,'immutable input cutover member'); END;
CREATE TRIGGER dsh_cutover_members_no_delete BEFORE DELETE ON dsh_input_cutover_members
BEGIN SELECT RAISE(ABORT,'retained input cutover member'); END;
CREATE TRIGGER dsh_receipt_frozen_input BEFORE UPDATE OF input_json,fact_json ON dsh_investigation_inputs
WHEN EXISTS (SELECT 1 FROM dsh_input_cutover_members WHERE input_id=OLD.input_id)
    AND (NEW.input_json IS NOT OLD.input_json OR NEW.fact_json IS NOT OLD.fact_json)
BEGIN SELECT RAISE(ABORT,'immutable cutover input material'); END;
CREATE TRIGGER dsh_v2_input_contract BEFORE INSERT ON dsh_investigation_inputs
WHEN NEW.expected_result_schema IS NOT 'investigation.v2' OR NEW.evidence_generation IS NOT 'gateway_attempt_v1'
    OR NEW.producer_digest IS NOT (SELECT producer_digest FROM dsh_input_cutovers WHERE cutover_id='x_investigation_v2')
BEGIN SELECT RAISE(ABORT,'v2 input contract required'); END;
CREATE TRIGGER dsh_v2_publication_contract BEFORE UPDATE OF projected ON dsh_investigation_inputs
WHEN NEW.projected=1 AND OLD.projected=0 AND
    (NEW.expected_result_schema IS NOT 'investigation.v2' OR NEW.evidence_generation IS NOT 'gateway_attempt_v1'
     OR NEW.producer_digest IS NOT (SELECT producer_digest FROM dsh_input_cutovers WHERE cutover_id='x_investigation_v2')
     OR NEW.publication!='published'
     OR EXISTS (SELECT 1 FROM dsh_input_cutover_members WHERE input_id=NEW.input_id))
BEGIN SELECT RAISE(ABORT,'frozen input cannot publish'); END;
"""
