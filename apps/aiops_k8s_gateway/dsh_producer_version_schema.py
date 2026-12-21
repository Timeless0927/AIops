"""Forward migrations for immutable producer admission and the text-version switch."""

D00_DIGEST = 'd00ad9ca18c39bf79cd82ca36ea34b98a9f2262294462e319ac99942be92e73c'
_DESCRIPTOR = '{"digest_algorithm":"sha256_prompt_utf8_legacy","evidence_generation":"gateway_attempt_v1","expected_result_schema":"investigation.v2","parser":{"duplicate_keys":"reject_at_every_object","format_normalization":"none","implementation":"strict_final_text_v1","json_decode":"python_json_loads_unique_object","max_depth":null,"max_fact_refs":100,"max_text_bytes":null,"recursion_error":"ValueError:Structured model output exceeds nesting limits","references":"nonempty_unique_per_group_ordered_union","schema_validation":"dsh_validate_v1_strict_json_no_nan"},"prompt":"Return only JSON with schema_version:\\"investigation.v2\\", summary:string, fact_refs:string[], findings:[{cause:string,fact_refs:string[],confidence:\\"low\\"|\\"medium\\"|\\"high\\"}], recommendations:[{summary:string,change_intent:\\"generic\\"|\\"controlled_restart\\",fact_refs:string[],safeguards:string[],action_reference:null|{action_revision:string,arguments:object}}], next_verification:string[]. Use only supplied fact IDs. Gateway has already recorded acquisition Steps. Your answer never creates or refreshes Evidence, Approval, or execution authority. Use null for ordinary guidance; never infer a registered action from change_intent. An action reference must name an exact enabled mutate tool revision and match its arguments schema. Do not emit evidence, authorization, approval, execution, actor, or target fields. Reused snapshots retain their original observation time. ","repair":{"max_attempts":0},"result_schema":"DshInvestigationResult","schemas":{"DshActionReference":{"additionalProperties":false,"properties":{"action_revision":{"maxLength":200,"minLength":1,"pattern":"^[a-z][a-z0-9_]{0,63}@[1-9][0-9]*$","type":"string"},"arguments":{"additionalProperties":true,"type":"object"}},"required":["action_revision","arguments"],"type":"object"},"DshInvestigationResult":{"additionalProperties":false,"properties":{"fact_refs":{"items":{"maxLength":200,"minLength":1,"type":"string"},"maxItems":100,"type":"array"},"findings":{"items":{"additionalProperties":false,"properties":{"cause":{"maxLength":1000,"minLength":1,"type":"string"},"confidence":{"enum":["low","medium","high"]},"fact_refs":{"items":{"maxLength":200,"minLength":1,"type":"string"},"maxItems":100,"type":"array"}},"required":["cause","fact_refs","confidence"],"type":"object"},"maxItems":8,"type":"array"},"next_verification":{"items":{"maxLength":1000,"minLength":1,"type":"string"},"maxItems":20,"type":"array"},"recommendations":{"items":{"additionalProperties":false,"properties":{"action_reference":{"oneOf":[{"$ref":"#/components/schemas/DshActionReference"},{"type":"null"}]},"change_intent":{"enum":["generic","controlled_restart"]},"fact_refs":{"items":{"maxLength":200,"minLength":1,"type":"string"},"maxItems":100,"type":"array"},"safeguards":{"items":{"maxLength":1000,"minLength":1,"type":"string"},"maxItems":10,"type":"array"},"summary":{"maxLength":1000,"minLength":1,"type":"string"}},"required":["summary","change_intent","fact_refs","safeguards","action_reference"],"type":"object"},"maxItems":10,"type":"array"},"schema_version":{"const":"investigation.v2"},"summary":{"maxLength":2000,"minLength":1,"type":"string"}},"required":["schema_version","summary","fact_refs","findings","recommendations","next_verification"],"type":"object"}},"transport":"final_text"}'

MIGRATIONS = ((103, """
CREATE TABLE dsh_producer_versions (
    digest TEXT PRIMARY KEY NOT NULL CHECK (length(digest)=64 AND digest NOT GLOB '*[^0-9a-f]*'),
    descriptor_json TEXT NOT NULL CHECK (json_valid(descriptor_json) AND json_type(descriptor_json)='object'),
    state TEXT NOT NULL CHECK (state IN ('active','draining','retired')),
    created_at REAL NOT NULL,
    state_changed_at REAL NOT NULL CHECK (state_changed_at >= created_at)
);
CREATE UNIQUE INDEX dsh_producer_one_active ON dsh_producer_versions(state) WHERE state='active';
CREATE TRIGGER dsh_producer_no_replace BEFORE INSERT ON dsh_producer_versions
WHEN EXISTS (SELECT 1 FROM dsh_producer_versions WHERE digest=NEW.digest)
    OR (NEW.state='active' AND EXISTS (SELECT 1 FROM dsh_producer_versions WHERE state='active'))
BEGIN SELECT RAISE(ABORT,'retained producer version'); END;
CREATE TRIGGER dsh_producer_immutable BEFORE UPDATE ON dsh_producer_versions
WHEN NEW.digest IS NOT OLD.digest OR NEW.descriptor_json IS NOT OLD.descriptor_json
    OR NEW.created_at IS NOT OLD.created_at OR NEW.state_changed_at < OLD.state_changed_at
    OR NOT ((OLD.state='active' AND NEW.state='draining') OR (OLD.state='draining' AND NEW.state='retired'))
BEGIN SELECT RAISE(ABORT,'immutable producer or invalid transition'); END;
CREATE TRIGGER dsh_producer_retained BEFORE DELETE ON dsh_producer_versions
BEGIN SELECT RAISE(ABORT,'retained producer version'); END;
INSERT INTO dsh_producer_versions VALUES (
    '""" + D00_DIGEST + """','""" + _DESCRIPTOR + """','active',
    CAST(strftime('%s','now') AS REAL),CAST(strftime('%s','now') AS REAL));
DROP TRIGGER dsh_v2_input_contract;
DROP TRIGGER dsh_v2_publication_contract;
CREATE TRIGGER dsh_v2_input_contract BEFORE INSERT ON dsh_investigation_inputs
WHEN NEW.expected_result_schema IS NOT 'investigation.v2' OR NEW.evidence_generation IS NOT 'gateway_attempt_v1'
    OR NOT EXISTS (SELECT 1 FROM dsh_producer_versions WHERE digest=NEW.producer_digest AND state='active')
BEGIN SELECT RAISE(ABORT,'v2 input contract required'); END;
CREATE TRIGGER dsh_v2_publication_contract BEFORE UPDATE OF projected ON dsh_investigation_inputs
WHEN NEW.projected=1 AND OLD.projected=0 AND
    (NEW.expected_result_schema IS NOT 'investigation.v2' OR NEW.evidence_generation IS NOT 'gateway_attempt_v1'
     OR NOT EXISTS (SELECT 1 FROM dsh_producer_versions WHERE digest=NEW.producer_digest AND state IN ('active','draining'))
     OR NEW.publication!='published'
     OR EXISTS (SELECT 1 FROM dsh_input_cutover_members WHERE input_id=NEW.input_id))
BEGIN SELECT RAISE(ABORT,'frozen input cannot publish'); END;
"""),)


# Frozen T1 descriptor: migration history must not follow mutable codec material.
_TEXT_DIGEST = 'f16ada7abfee4c4138726b756129328dfc750ec08fd8deb91d0e87ef90a5daf0'
_TEXT_DESCRIPTOR = '{"digest_algorithm":"sha256_canonical_descriptor_json","evidence_generation":"gateway_attempt_v1","expected_result_schema":"investigation.v2","parser":{"diagnostics":"reject_first_then_rfc6901_pointer_then_fixed_category_order_no_values_typed_oneof_branch","duplicate_keys":"inspect_every_occurrence_no_value_selection_no_duplicate_publication","fence":"three_backticks_optional_lowercase_json_LF_body_LF_three_backticks_no_internal_triple","format_categories":["not_json","duplicate_key","additional_property","missing_required","type_mismatch"],"format_normalization":"python_str_strip_then_fullmatch_single_fence_v1","gateway_diagnostics":"all_readable_reference_groups_and_unique_schema_valid_recommendation_fields_even_with_format_errors_no_publication","implementation":"bounded_final_text_v3","json_decode":"python_json_loads_pairs_explicit_numeric_hooks_v2","max_canonical_bytes":64000,"max_depth":32,"max_fact_refs":100,"max_number_digits":256,"max_text_bytes":64000,"max_text_codepoints":16000,"numbers":"decimal_digits_max256_before_conversion_int_or_finite_binary64_constants_reject","references":"reject_empty_original_group_or_duplicate_readable_strings_even_in_mixed_list_ordered_readable_union_for_diagnostics_only","reject_categories":["transport_unavailable","text_limit","invalid_unicode","depth_limit","invalid_number","canonical_limit","enum","length_limit","schema_constraint","action_reference","invalid_reference","invalid_output"],"schema_validation":"frozen_closure_pairs_all_failures_reject_priority_v2","stage_order":["transport","raw_size","unicode","lexical_depth","fence","json","canonical_size","schema_and_reference_shape","gateway_semantics"],"unicode":"strict_utf8_raw_keys_and_values_no_normalization"},"prompt":"Return a single raw JSON object with no Markdown, code fences, preamble, or trailing prose.\\nDo not emit fields not declared in the result schema.\\nReturn only JSON with schema_version:\\"investigation.v2\\", summary:string, fact_refs:string[], findings:[{cause:string,fact_refs:string[],confidence:\\"low\\"|\\"medium\\"|\\"high\\"}], recommendations:[{summary:string,change_intent:\\"generic\\"|\\"controlled_restart\\",fact_refs:string[],safeguards:string[],action_reference:null|{action_revision:string,arguments:object}}], next_verification:string[]. Use only supplied fact IDs. Gateway has already recorded acquisition Steps. Your answer never creates or refreshes Evidence, Approval, or execution authority. Use null for ordinary guidance; never infer a registered action from change_intent. An action reference must name an exact enabled mutate tool revision and match its arguments schema. Do not emit evidence, authorization, approval, execution, actor, or target fields. Reused snapshots retain their original observation time. ","repair":{"max_new_inputs":0,"mode":"none"},"result_schema":"DshInvestigationResult","schemas":{"DshActionReference":{"additionalProperties":false,"properties":{"action_revision":{"maxLength":200,"minLength":1,"pattern":"^[a-z][a-z0-9_]{0,63}@[1-9][0-9]*$","type":"string"},"arguments":{"additionalProperties":true,"type":"object"}},"required":["action_revision","arguments"],"type":"object"},"DshInvestigationResult":{"additionalProperties":false,"properties":{"fact_refs":{"items":{"maxLength":200,"minLength":1,"type":"string"},"maxItems":100,"type":"array"},"findings":{"items":{"additionalProperties":false,"properties":{"cause":{"maxLength":1000,"minLength":1,"type":"string"},"confidence":{"enum":["low","medium","high"]},"fact_refs":{"items":{"maxLength":200,"minLength":1,"type":"string"},"maxItems":100,"type":"array"}},"required":["cause","fact_refs","confidence"],"type":"object"},"maxItems":8,"type":"array"},"next_verification":{"items":{"maxLength":1000,"minLength":1,"type":"string"},"maxItems":20,"type":"array"},"recommendations":{"items":{"additionalProperties":false,"properties":{"action_reference":{"oneOf":[{"$ref":"#/components/schemas/DshActionReference"},{"type":"null"}]},"change_intent":{"enum":["generic","controlled_restart"]},"fact_refs":{"items":{"maxLength":200,"minLength":1,"type":"string"},"maxItems":100,"type":"array"},"safeguards":{"items":{"maxLength":1000,"minLength":1,"type":"string"},"maxItems":10,"type":"array"},"summary":{"maxLength":1000,"minLength":1,"type":"string"}},"required":["summary","change_intent","fact_refs","safeguards","action_reference"],"type":"object"},"maxItems":10,"type":"array"},"schema_version":{"const":"investigation.v2"},"summary":{"maxLength":2000,"minLength":1,"type":"string"}},"required":["schema_version","summary","fact_refs","findings","recommendations","next_verification"],"type":"object"}},"transport":"final_text"}'

MIGRATIONS += ((106, """
CREATE TEMP TABLE dsh_text_switch_guard (ready INTEGER NOT NULL CHECK (ready=1));
INSERT INTO dsh_text_switch_guard
SELECT count(*)=1 AND min(digest)='""" + D00_DIGEST + """'
    AND min(descriptor_json)='""" + _DESCRIPTOR + """' AND min(state)='active'
FROM dsh_producer_versions;
DROP TABLE dsh_text_switch_guard;
UPDATE dsh_producer_versions
SET state='draining', state_changed_at=max(state_changed_at,CAST(strftime('%s','now') AS REAL))
WHERE digest='""" + D00_DIGEST + """';
INSERT INTO dsh_producer_versions
SELECT '""" + _TEXT_DIGEST + """','""" + _TEXT_DESCRIPTOR + """','active',state_changed_at,state_changed_at
FROM dsh_producer_versions WHERE digest='""" + D00_DIGEST + """';
"""),)
