"""Input Delivery's forward-only schema; assembled by Runtime DB migrations."""

INPUT_DELIVERY_MIGRATION = """
CREATE TABLE runtime_input_delivery (
    operation_id TEXT PRIMARY KEY,
    native_id TEXT NOT NULL,
    model_revision TEXT NOT NULL,
    profile_digest TEXT NOT NULL,
    runtime_epoch TEXT NOT NULL,
    capacity_class TEXT CHECK (capacity_class IN ('interactive','alert')),
    child_generation TEXT,
    request_digest TEXT,
    legacy INTEGER NOT NULL CHECK (legacy IN (0,1)),
    before_seq INTEGER CHECK (before_seq IS NULL OR (typeof(before_seq)='integer' AND before_seq >= -1)),
    image_count INTEGER NOT NULL CHECK (typeof(image_count)='integer' AND image_count >= 0),
    input_seq INTEGER,
    turn_start_seq INTEGER,
    turn_end_seq INTEGER,
    dispatch_state TEXT NOT NULL CHECK (dispatch_state IN ('reserved','attempting','accepted','not_dispatched')),
    outcome TEXT NOT NULL CHECK (outcome IN ('pending','complete','failed','unknown')),
    error_code TEXT,
    quiesced INTEGER NOT NULL CHECK (quiesced IN (0,1)),
    parent_admitted INTEGER,
    parent_settled INTEGER,
    parent_failed INTEGER,
    CHECK ((legacy=1 AND capacity_class IS NULL AND child_generation IS NULL AND request_digest IS NULL
            AND image_count>0) OR
           (legacy=0 AND capacity_class IS NOT NULL AND request_digest IS NOT NULL AND length(request_digest)=64
            AND request_digest NOT GLOB '*[^0-9a-f]*'
            AND ((child_generation IS NOT NULL AND length(child_generation)>0) OR dispatch_state='not_dispatched'))),
    CHECK (dispatch_state='not_dispatched' OR before_seq IS NOT NULL),
    CHECK (dispatch_state!='not_dispatched' OR
           (outcome='failed' AND quiesced=1 AND error_code IS NOT NULL
            AND input_seq IS NULL AND turn_start_seq IS NULL AND turn_end_seq IS NULL
            AND parent_admitted IS NULL)),
    CHECK (outcome!='complete' OR error_code IS NULL),
    CHECK (outcome NOT IN ('complete','failed') OR dispatch_state='not_dispatched' OR
           (typeof(input_seq)='integer' AND typeof(turn_start_seq)='integer' AND typeof(turn_end_seq)='integer'
            AND input_seq>before_seq AND turn_start_seq>before_seq
            AND turn_end_seq>input_seq AND turn_end_seq>turn_start_seq)),
    CHECK (quiesced=0 OR outcome IN ('complete','failed')),
    CHECK ((parent_admitted IS NULL AND parent_settled IS NULL AND parent_failed IS NULL) OR
           (typeof(parent_admitted)='integer' AND parent_admitted>0
            AND typeof(parent_settled)='integer' AND parent_settled=parent_admitted
            AND typeof(parent_failed)='integer' AND parent_failed BETWEEN 0 AND parent_settled)),
    CHECK (legacy=1 OR outcome NOT IN ('complete','failed') OR dispatch_state='not_dispatched' OR
           (parent_admitted IS NOT NULL AND (outcome!='complete' OR parent_failed=0)))
);
INSERT INTO runtime_input_delivery
    (operation_id,native_id,model_revision,profile_digest,runtime_epoch,legacy,before_seq,image_count,
     input_seq,turn_start_seq,turn_end_seq,dispatch_state,outcome,error_code,quiesced)
SELECT operation_id,native_id,model_revision,profile_digest,runtime_epoch,1,before_seq,image_count,
       input_seq,turn_start_seq,turn_end_seq,
       CASE WHEN state='reserved' THEN 'reserved' ELSE 'accepted' END,
       CASE WHEN state='reserved' THEN 'pending' ELSE state END,error_code,
       CASE WHEN state IN ('complete','failed') THEN 1 ELSE 0 END
FROM runtime_image_delivery;
DROP TABLE runtime_image_delivery;
CREATE INDEX runtime_input_delivery_native ON runtime_input_delivery(native_id,outcome,quiesced);
"""

# No historical admission or application evidence is reconstructed.
PROVIDER_OBSERVATION_MIGRATION = """
ALTER TABLE runtime_input_delivery ADD COLUMN provider_admission_seq INTEGER
    CHECK (provider_admission_seq IS NULL OR
           (typeof(provider_admission_seq)='integer' AND provider_admission_seq>0));
ALTER TABLE runtime_input_delivery ADD COLUMN provider_reason_code TEXT;
ALTER TABLE runtime_input_delivery ADD COLUMN provider_applied INTEGER
    CHECK (provider_applied IS NULL OR provider_applied IN (0,1));
CREATE UNIQUE INDEX runtime_input_delivery_provider_seq
    ON runtime_input_delivery(provider_admission_seq);
CREATE TABLE model_provider_admission_counter (
    singleton INTEGER PRIMARY KEY CHECK (singleton=1),
    last_seq INTEGER NOT NULL CHECK (typeof(last_seq)='integer' AND last_seq>=0)
);
INSERT INTO model_provider_admission_counter VALUES (1,0);
CREATE TABLE model_provider_failure_cutoffs (
    revision TEXT PRIMARY KEY REFERENCES model_provider_revisions(revision),
    admission_seq INTEGER NOT NULL CHECK (typeof(admission_seq)='integer' AND admission_seq>=0)
);
"""

# Forward rebuild: preserve every original field and both indexes; no old proof is inferred.
TURN_BUDGET_MIGRATION = """
CREATE TABLE runtime_input_delivery_budget (
    operation_id TEXT PRIMARY KEY,
    native_id TEXT NOT NULL,
    model_revision TEXT NOT NULL,
    profile_digest TEXT NOT NULL,
    runtime_epoch TEXT NOT NULL,
    capacity_class TEXT CHECK (capacity_class IN ('interactive','alert')),
    child_generation TEXT,
    request_digest TEXT,
    legacy INTEGER NOT NULL CHECK (legacy IN (0,1)),
    before_seq INTEGER CHECK (before_seq IS NULL OR (typeof(before_seq)='integer' AND before_seq >= -1)),
    image_count INTEGER NOT NULL CHECK (typeof(image_count)='integer' AND image_count >= 0),
    input_seq INTEGER,
    turn_start_seq INTEGER,
    turn_end_seq INTEGER,
    dispatch_state TEXT NOT NULL CHECK (dispatch_state IN ('reserved','attempting','accepted','not_dispatched')),
    outcome TEXT NOT NULL CHECK (outcome IN ('pending','complete','failed','unknown')),
    error_code TEXT,
    quiesced INTEGER NOT NULL CHECK (quiesced IN (0,1)),
    parent_admitted INTEGER,
    parent_settled INTEGER,
    parent_failed INTEGER,
    provider_admission_seq INTEGER CHECK (provider_admission_seq IS NULL OR
        (typeof(provider_admission_seq)='integer' AND provider_admission_seq>0)),
    provider_reason_code TEXT,
    provider_applied INTEGER CHECK (provider_applied IS NULL OR provider_applied IN (0,1)),
    CHECK ((legacy=1 AND capacity_class IS NULL AND child_generation IS NULL AND request_digest IS NULL
            AND image_count>0) OR
           (legacy=0 AND capacity_class IS NOT NULL AND request_digest IS NOT NULL AND length(request_digest)=64
            AND request_digest NOT GLOB '*[^0-9a-f]*'
            AND ((child_generation IS NOT NULL AND length(child_generation)>0) OR dispatch_state='not_dispatched'))),
    CHECK (dispatch_state='not_dispatched' OR before_seq IS NOT NULL),
    CHECK (dispatch_state!='not_dispatched' OR
           (outcome='failed' AND quiesced=1 AND error_code IS NOT NULL
            AND input_seq IS NULL AND turn_start_seq IS NULL AND turn_end_seq IS NULL
            AND parent_admitted IS NULL)),
    CHECK (outcome!='complete' OR error_code IS NULL),
    CHECK (outcome NOT IN ('complete','failed') OR dispatch_state='not_dispatched' OR
           (typeof(input_seq)='integer' AND typeof(turn_start_seq)='integer' AND typeof(turn_end_seq)='integer'
            AND input_seq>before_seq AND turn_start_seq>before_seq
            AND turn_end_seq>input_seq AND turn_end_seq>turn_start_seq)),
    CHECK (quiesced=0 OR outcome IN ('complete','failed')),
    CHECK ((parent_admitted IS NULL AND parent_settled IS NULL AND parent_failed IS NULL) OR
           (typeof(parent_admitted)='integer' AND (parent_admitted>0 OR
             (parent_admitted=0 AND parent_settled=0 AND parent_failed=0 AND legacy=0
              AND outcome='failed' AND provider_reason_code IS NULL
              AND error_code IN ('turn_budget_exhausted','step_budget_exhausted',
                                 'budget_exhausted','session_budget_exhausted','grant_expired')))
            AND typeof(parent_settled)='integer' AND parent_settled=parent_admitted
            AND typeof(parent_failed)='integer' AND parent_failed BETWEEN 0 AND parent_settled)),
    CHECK (legacy=1 OR outcome NOT IN ('complete','failed') OR dispatch_state='not_dispatched' OR
           (parent_admitted IS NOT NULL AND (outcome!='complete' OR parent_failed=0)))
);
INSERT INTO runtime_input_delivery_budget (operation_id,native_id,model_revision,profile_digest,runtime_epoch,capacity_class,child_generation,request_digest,legacy,before_seq,image_count,input_seq,turn_start_seq,turn_end_seq,dispatch_state,outcome,error_code,quiesced,parent_admitted,parent_settled,parent_failed,provider_admission_seq,provider_reason_code,provider_applied)
SELECT operation_id,native_id,model_revision,profile_digest,runtime_epoch,capacity_class,child_generation,request_digest,legacy,before_seq,image_count,input_seq,turn_start_seq,turn_end_seq,dispatch_state,outcome,error_code,quiesced,parent_admitted,parent_settled,parent_failed,provider_admission_seq,provider_reason_code,provider_applied FROM runtime_input_delivery;
DROP TABLE runtime_input_delivery;
ALTER TABLE runtime_input_delivery_budget RENAME TO runtime_input_delivery;
CREATE INDEX runtime_input_delivery_native ON runtime_input_delivery(native_id,outcome,quiesced);
CREATE UNIQUE INDEX runtime_input_delivery_provider_seq ON runtime_input_delivery(provider_admission_seq);
"""
