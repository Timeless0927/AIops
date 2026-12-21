"""Completion-owned append-only output checks; migration 105 does not switch versions."""

MIGRATIONS = ((105, """
CREATE TABLE dsh_investigation_output_checks (
    input_id TEXT PRIMARY KEY NOT NULL REFERENCES dsh_investigation_inputs(input_id),
    producer_digest TEXT NOT NULL REFERENCES dsh_producer_versions(digest),
    terminal_record_json TEXT NOT NULL CHECK (json_valid(terminal_record_json)
        AND json_type(terminal_record_json)='object'),
    output_unwrapped INTEGER CHECK (output_unwrapped IN (0,1)),
    output_sha256 TEXT CHECK (output_sha256 IS NULL OR
        (length(output_sha256)=64 AND output_sha256 NOT GLOB '*[^0-9a-f]*')),
    error_category TEXT,
    error_pointer TEXT,
    checked_at REAL NOT NULL,
    CHECK ((error_category IS NULL AND error_pointer IS NULL) OR
           (error_category IS NOT NULL AND error_category IN ('transport_unavailable','text_limit','invalid_unicode','depth_limit',
            'invalid_number','canonical_limit','enum','length_limit','schema_constraint',
            'action_reference','invalid_reference','invalid_output','not_json','duplicate_key',
            'additional_property','missing_required','type_mismatch') AND error_pointer IS NOT NULL
            AND (error_pointer='' OR substr(error_pointer,1,1)='/'))),
    CHECK (error_category IS NOT NULL OR (output_unwrapped IS NOT NULL AND output_sha256 IS NOT NULL))
);
CREATE TRIGGER dsh_output_check_bound BEFORE INSERT ON dsh_investigation_output_checks
WHEN NOT EXISTS (SELECT 1 FROM dsh_investigation_inputs p
    JOIN dsh_investigations d ON d.investigation_id=p.investigation_id
    JOIN dsh_producer_versions v ON v.digest=p.producer_digest
    WHERE p.input_id=NEW.input_id AND p.producer_digest=NEW.producer_digest
      AND p.terminal_record_json=NEW.terminal_record_json
      AND json_extract(NEW.terminal_record_json,'$.execution')='completed'
      AND json_extract(NEW.terminal_record_json,'$.native_id')=d.native_id
      AND json_extract(NEW.terminal_record_json,'$.input_operation_id')=p.input_id
      AND json_extract(NEW.terminal_record_json,'$.input_runtime_epoch')=p.runtime_epoch
      AND json_extract(NEW.terminal_record_json,'$.input_profile_digest')=p.profile_digest
      AND json_extract(NEW.terminal_record_json,'$.model_revision')=p.model_revision
      AND json_extract(NEW.terminal_record_json,'$.capacity_class')=p.capacity_class
      AND json_type(NEW.terminal_record_json,'$.input_seq')='integer'
      AND json_type(NEW.terminal_record_json,'$.turn_start_seq')='integer'
      AND json_type(NEW.terminal_record_json,'$.turn_end_seq')='integer'
      AND json_extract(NEW.terminal_record_json,'$.input_seq')>=0
      AND json_extract(NEW.terminal_record_json,'$.turn_start_seq')>=0
      AND json_extract(NEW.terminal_record_json,'$.turn_end_seq')>
          max(json_extract(NEW.terminal_record_json,'$.input_seq'),
              json_extract(NEW.terminal_record_json,'$.turn_start_seq'))
      AND p.admission='submitted' AND p.projected=0 AND p.publication='pending'
      AND p.error_code IS NULL AND v.state IN ('active','draining')
      AND json_extract(v.descriptor_json,'$.parser.implementation')='bounded_final_text_v3'
      AND NOT EXISTS (SELECT 1 FROM dsh_input_cutover_members m WHERE m.input_id=p.input_id))
BEGIN SELECT RAISE(ABORT,'output check requires exact completed input'); END;
CREATE TRIGGER dsh_output_check_no_replace BEFORE INSERT ON dsh_investigation_output_checks
WHEN EXISTS (SELECT 1 FROM dsh_investigation_output_checks WHERE input_id=NEW.input_id)
BEGIN SELECT RAISE(ABORT,'retained output check'); END;
CREATE TRIGGER dsh_output_check_immutable BEFORE UPDATE ON dsh_investigation_output_checks
BEGIN SELECT RAISE(ABORT,'immutable output check'); END;
CREATE TRIGGER dsh_output_check_retained BEFORE DELETE ON dsh_investigation_output_checks
BEGIN SELECT RAISE(ABORT,'retained output check'); END;
"""),)
