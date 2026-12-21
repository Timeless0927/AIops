"""Investigation-specific data contracts; no execution or authorization fields."""


import hashlib

LEGACY_OUTPUT_INSTRUCTION = (
    'Return only JSON with schema_version:"investigation.v1", summary:string, fact_refs:string[], '
    'findings:[{cause:string,fact_refs:string[],confidence:"low"|"medium"|"high"}], '
    'recommendations:[{summary:string,change_intent:"generic"|"controlled_restart",'
    'fact_refs:string[],safeguards:string[]}], next_verification:string[]. '
    'Use only supplied fact IDs. Facts are Gateway observations; you provide judgment and guidance only. '
    'Do not emit evidence, authorization, approval, execution, actor, or target fields. '
    'Metrics and logs have not been collected. Reused snapshots retain their original observation time. '
)

EVIDENCE_GENERATION = "gateway_attempt_v1"
GATEWAY_V1_OUTPUT_INSTRUCTION = LEGACY_OUTPUT_INSTRUCTION + (
    "Gateway has already recorded acquisition Steps. Reference only supplied facts; "
    "your answer never creates or refreshes Evidence. "
)
EXPECTED_RESULT_SCHEMA = "investigation.v2"
OUTPUT_INSTRUCTION = (
    'Return only JSON with schema_version:"investigation.v2", summary:string, fact_refs:string[], '
    'findings:[{cause:string,fact_refs:string[],confidence:"low"|"medium"|"high"}], '
    'recommendations:[{summary:string,change_intent:"generic"|"controlled_restart",'
    'fact_refs:string[],safeguards:string[],action_reference:null|{action_revision:string,arguments:object}}], '
    'next_verification:string[]. Use only supplied fact IDs. Gateway has already recorded acquisition Steps. '
    'Your answer never creates or refreshes Evidence, Approval, or execution authority. '
    'Use null for ordinary guidance; never infer a registered action from change_intent. '
    'An action reference must name an exact enabled mutate tool revision and match its arguments schema. '
    'Do not emit evidence, authorization, approval, execution, actor, or target fields. '
    'Reused snapshots retain their original observation time. '
)
PRODUCER_DIGEST = hashlib.sha256(OUTPUT_INSTRUCTION.encode()).hexdigest()
GATEWAY_V1_PRODUCER_DIGEST = hashlib.sha256(GATEWAY_V1_OUTPUT_INSTRUCTION.encode()).hexdigest()
LEGACY_PRODUCER_DIGEST = hashlib.sha256(LEGACY_OUTPUT_INSTRUCTION.encode()).hexdigest()


def text(maximum=200, nullable=False):
    return {"type": ["string", "null"] if nullable else "string", "minLength": 1, "maxLength": maximum}


def obj(properties):
    return {"type": "object", "additionalProperties": False, "required": list(properties), "properties": properties}


def ref(name):
    return {"$ref": f"#/components/schemas/{name}"}


def array(items, maximum):
    return {"type": "array", "items": items, "maxItems": maximum}


SCHEMAS = {
    "DshActionReference": obj({
        "action_revision": {**text(), "pattern": r"^[a-z][a-z0-9_]{0,63}@[1-9][0-9]*$"},
        "arguments": {"type": "object", "additionalProperties": True},
    }),
    "DshInvestigationInput": obj({
        "action": {"enum": ["continue", "confirm_query"]}, "idempotency_key": text(),
        "content": text(3000), "expected_cursor": text(1024, True),
    }),
    "DshInvestigationSubmission": obj({
        "input_id": text(), "investigation_id": text(),
        "action": {"enum": ["start", "continue", "confirm_query"]},
        "admission": {"enum": ["reserved", "submitted", "rejected", "uncertain"]},
        "error_code": text(nullable=True),
        "expected_result_schema": {"enum": ["investigation.v1", EXPECTED_RESULT_SCHEMA, None]},
        "evidence_generation": {"enum": [EVIDENCE_GENERATION, "legacy_cutover", None]},
        "producer_digest": text(64, True),
        "publication": {"enum": ["unclassified", "pending", "published", "published_history", "rejected_history",
                                  "withheld_legacy_cutover", "rejected"]},
    }),
    "DshInvestigationAnalysis": obj({
        "investigation_id": text(), "applicable": {"type": "boolean"},
        "engine": {"enum": ["dsh", "diagnosis"]},
        "start_policy": {"enum": ["automatic_alert", "explicit", None]},
        "execution": {"enum": ["not_started", "running", "completed", "interrupted", "failed", "unknown"]},
        "cursor": text(1024, True),
        "resource_target": {"oneOf": [ref("DshResourceTarget"), {"type": "null"}]},
        "latest_submission": {"oneOf": [ref("DshInvestigationSubmission"), {"type": "null"}]},
        "allowed_actions": array({"enum": ["continue", "confirm_query"]}, 2),
        "error_code": text(nullable=True), "result_projected": {"type": "boolean"},
        "legacy_terminal": {"oneOf": [ref("DshInvestigationLegacyTerminal"), {"type": "null"}]},
    }),
    "DshInvestigationLegacyTerminal": obj({
        "input_id": text(), "execution": {"enum": ["unknown", "completed", "failed", "interrupted", "not_dispatched"]},
        "publication": {"enum": ["withheld_legacy_cutover", "rejected_history"]},
        "reason": text(), "proof_digest": text(64, True), "result_text": text(16384, True),
        "text_unavailable_reason": text(nullable=True),
    }),
    "DshInvestigationResult": obj({
        "schema_version": {"const": EXPECTED_RESULT_SCHEMA}, "summary": text(2000),
        "fact_refs": array(text(), 100), "findings": array(obj({
            "cause": text(1000), "fact_refs": array(text(), 100),
            "confidence": {"enum": ["low", "medium", "high"]},
        }), 8),
        "recommendations": array(obj({
            "summary": text(1000), "change_intent": {"enum": ["generic", "controlled_restart"]},
            "fact_refs": array(text(), 100), "safeguards": array(text(1000), 10),
            "action_reference": {"oneOf": [ref("DshActionReference"), {"type": "null"}]},
        }), 10),
        "next_verification": array(text(1000), 20),
    }),
}
SCHEMAS["DshInvestigationSubmission"]["properties"]["output_unwrapped"] = {"type": "boolean"}

SCHEMAS["DshInvestigationAnalysisResponse"] = obj({"request_id": text(), "analysis": ref("DshInvestigationAnalysis")})
SCHEMAS["DshInvestigationSubmissionResponse"] = obj({"request_id": text(), "submission": ref("DshInvestigationSubmission")})
SCHEMAS["DshInvestigationErrorResponse"] = obj({
    "request_id": text(), "status": {"const": "failed"}, "service": text(),
    "error": obj({"code": text(), "message": text(500)}),
    "submission": ref("DshInvestigationSubmission"),
})
SCHEMAS["DshInvestigationErrorResponse"]["required"].remove("submission")
