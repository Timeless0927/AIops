"""Strict untrusted model output to Gateway-owned Investigation results."""

import hashlib
import json

from aiops.contracts.dsh import canonical_json

from .chat_content_safety import redact
from .dsh_investigation_producers import (
    TEXT_DIGEST,
    FinalTextError,
    decode_final_text,
    model_fact_refs,
)
from .dsh_producer_versions import require_receipt_in
from .evidence_decisions import EvidenceDecisionError, prepare_diagnosis_facts_in


def project_model_result(native_result, *, conn, receipt, link, incident_id, evidence_steps, tool_facts=(), action_requirements_in=None, created_at=None):
    """Only Gateway-selected facts with existing Steps can support v2 judgment."""
    producer = require_receipt_in(conn, receipt, "publish")
    outcome = None
    if receipt["producer_digest"] == TEXT_DIGEST:
        if created_at is None:
            raise ValueError("Text semantic checks require the current publication time")
        outcome = decode_final_text(producer, native_result.get("text") if isinstance(native_result, dict) else None)
        if not outcome.parsed:
            raise FinalTextError(outcome)
        value, candidates = outcome.value, outcome.candidate_references
    else:
        value, candidates = model_fact_refs(native_result, producer=producer)

    errors = []

    def invalid(message, category="invalid_reference", pointer="/fact_refs"):
        if outcome is not None:
            errors.append((category, pointer))
        else:
            raise ValueError(message)

    facts = [*json.loads(receipt["fact_json"] or "[]"), *tool_facts]
    known = {fact["fact_id"]: fact for fact in facts}
    if not known:
        invalid("No frozen Gateway facts")
    if outcome is None and not set(candidates) <= known.keys():
        invalid("Model result references facts outside Gateway-selected material")
    prefix = receipt["input_id"]
    refs_to_steps = {}
    for step in evidence_steps:
        for fact_ref in step["evidence_references"]:
            if fact_ref in known:
                refs_to_steps[fact_ref] = step["id"]
    if set(refs_to_steps) != known.keys():
        invalid("Facts require their existing Gateway acquisition Steps")
    if outcome is not None:
        for pointer, refs in outcome.reference_checks:
            if not set(refs) <= known.keys():
                invalid("Unknown Gateway fact", pointer=pointer)
        for pointer, item in outcome.recommendation_checks:
            if item.get("action_reference") is None:
                continue
            # Only the original unambiguous fields enter the existing semantic
            # owner. No corrected model object is constructed or published.
            try:
                prepare_diagnosis_facts_in(conn, request_id=receipt["input_id"],
                    investigation_id=link["investigation_id"], created_at=created_at,
                    gateway_step_ids=[step["id"] for step in evidence_steps],
                    payload={"evidence_steps": evidence_steps, "diagnosis": {
                        "recommended_actions": [{key: item[key] for key in
                            ("summary", "change_intent", "safeguards", "action_reference") if key in item}],
                        **({"summary": value["summary"]} if value is not None else {}),
                    }})
            except EvidenceDecisionError as exc:
                if exc.code == "invalid_recommended_action":
                    invalid("Invalid registered action", "action_reference", pointer+"/action_reference")
                elif exc.code == "invalid_evidence_reference":
                    invalid("Invalid Gateway Steps")
                elif not outcome.error_category:
                    invalid("Invalid decision", "invalid_output", pointer)
            except UnicodeError:
                # The codec already reports every illegal decoded scalar.
                pass
            except ValueError:
                invalid("Invalid registered action", "action_reference", pointer+"/action_reference")
        outcome = outcome.with_errors(errors)
        if outcome.error_category:
            raise FinalTextError(outcome)
    anchor_ids = {ref["step_id"] for ref in json.loads(receipt["evidence_refs_json"] or "[]")}
    # Gateway conditions cite the independent preflight and ordinary UID anchor
    # even though the internal preflight is never supplied to the model.
    supplemental = anchor_ids | {step["id"] for step in evidence_steps
        if not set(step["evidence_references"]) & known.keys()}
    actions, conditions = [], []
    for index, item in enumerate(value["recommendations"], 1):
        ids = {refs_to_steps[ref] for ref in item["fact_refs"]} | supplemental
        selected = [step for step in evidence_steps if step["id"] in ids]
        try:
            condition = (action_requirements_in(item["action_reference"], selected) if action_requirements_in else
                         {"status": "incomplete", "reasons": ["尚未独立核实动作条件，需补充验证"]})
        except ValueError:
            if outcome is not None:
                raise FinalTextError(outcome.rejected("action_reference", f"/recommendations/{index-1}/action_reference")) from None
            raise
        conditions.append(condition)
        actions.append({"id": f"{prefix}:action:{index}", "summary": redact(item["summary"]),
            "change_intent": item["change_intent"], "safeguards": [redact(s) for s in item["safeguards"]],
            "evidence_step_ids": [step["id"] for step in selected], "action_reference": item["action_reference"]})
    missing = []
    for source in ("k8s", "prometheus", "loki"):
        selected = [step for step in evidence_steps if step["source"] == source]
        if not selected:
            missing.append({"source_type": source, "tool": "not_collected", "reason": f"缺少可用的 {source} 取证"})
        for step in selected:
            if step["state"] != "succeeded" or step["expires_at"] is None:
                missing.append({"source_type": source, "tool": step["id"], "reason": step["missing_guidance"] or "取证未完成"})
    if not conditions or any(item["status"] != "complete" for item in conditions):
        reasons = list(dict.fromkeys(reason for item in conditions for reason in item["reasons"]))
        missing.append({"source_type": "action_conditions", "tool": "gateway_requirements",
                        "reason": "；".join(reasons)[:4000] or "尚未独立核实动作条件，需补充验证"})
    complete = not missing
    return {
        "request_id": prefix, "incident_id": incident_id, "investigation_id": link["investigation_id"],
        "provider_revision": receipt["model_revision"], "status": "succeeded" if complete else "partial",
        "evidence_steps": evidence_steps, "missing_evidence": missing,
        "diagnosis": {
            "human_input_event_ids": [item["event_id"] for item in json.loads(receipt.get("input_json") or "{}").get("human_input", {}).get("items", [])],
            "summary": redact(value["summary"]), "next_verification": [redact(v) for v in value["next_verification"]],
            "recommended_actions": actions,
        },
        "hypothesis_state": {"goal": redact(value["summary"]), "candidates": [{
            "cause": redact(item["cause"]), "evidence_relations": [
                {"evidence_ref": ref, "relation": "supports"} for ref in item["fact_refs"]],
            "unknowns": [item["reason"] for item in missing], "next_checks": value["next_verification"],
        } for item in value["findings"]]},
        "completion_validation": {"status": "complete" if complete else "partial",
            "stopping_reason": "evidence_conditions_complete" if complete else "evidence_conditions_incomplete"},
    }


def native_terminal(native, *, receipt, link, health):
    """Exact operation/dispatch and terminal sequence; never infer from a label."""
    if (native.get("native_id") != link["native_id"] or native.get("runtime_epoch") != health["runtime_epoch"]
            or native.get("input_operation_id") != receipt["input_id"]
            or native.get("model_revision") != receipt["model_revision"]
            or receipt["capacity_class"] is None or native.get("capacity_class") != receipt["capacity_class"]
            or native.get("input_runtime_epoch") != receipt["runtime_epoch"]
            or native.get("input_profile_digest") != receipt["profile_digest"]
            or native.get("execution") not in {"completed", "failed", "interrupted"}):
        return None
    seq = [native.get(key) for key in ("input_seq", "turn_start_seq", "turn_end_seq")]
    if not all(type(value) is int and value >= 0 for value in seq) or seq[2] <= max(seq[:2]):
        return None
    return {key: native[key] for key in (
        "native_id", "input_operation_id", "input_runtime_epoch", "input_profile_digest", "model_revision",
        "capacity_class", "input_seq", "turn_start_seq", "turn_end_seq", "execution")}


def legacy_member_in(conn, receipt, link):
    # The first freeze owns the disposition. X retains a second complete snapshot
    # without reclassifying E's existing history or terminal proofs.
    row = conn.execute("""SELECT * FROM dsh_input_cutover_members WHERE input_id=?
        AND cutover_id IN ('e_gateway_attempt_v1','x_investigation_v2')
        ORDER BY CASE cutover_id WHEN 'e_gateway_attempt_v1' THEN 0 ELSE 1 END LIMIT 1""",
        (receipt["input_id"],)).fetchone()
    if row is None:
        return None
    member = dict(row)
    snapshot = json.loads(member["snapshot_json"])
    valid = (hashlib.sha256(member["snapshot_json"].encode()).hexdigest() == member["snapshot_digest"]
        and snapshot["investigation_id"] == receipt["investigation_id"] and snapshot["native_id"] == link["native_id"]
        and snapshot["request_hash"] == receipt["request_hash"]
        and all(snapshot[key] == receipt[key] for key in ("runtime_epoch", "model_revision", "profile_digest", "capacity_class"))
        and snapshot["input_digest"] == hashlib.sha256((receipt["input_json"] or "null").encode()).hexdigest()
        and snapshot["fact_digest"] == hashlib.sha256((receipt["fact_json"] or "null").encode()).hexdigest())
    member["format_proven"] = valid and member["expected_result_schema"] == "investigation.v1"
    return member


def _safe_terminal_text(native):
    text = native.get("result", {}).get("text") if isinstance(native.get("result"), dict) else None
    try:
        return text if isinstance(text, str) and text and len(text.encode("utf-8")) <= 16384 else None
    except UnicodeEncodeError:
        return None


def terminal_proof(terminal, receipt, native):
    text = _safe_terminal_text(native)
    text_digest = hashlib.sha256(text.encode()).hexdigest() if text is not None else None
    material = {"terminal": terminal, "request_hash": receipt["request_hash"], "text_digest": text_digest}
    return hashlib.sha256(canonical_json(material)).hexdigest(), text_digest, text


def reconcile_legacy_terminal_in(conn, *, link, receipt, member, native, health, now):
    """Only reconcile a frozen unpublished member; no validator/business projection."""
    from .gateway_audit import insert_admin_audit
    from .investigation_events import append_event, transition_investigation
    if not member["format_proven"] or receipt["projected"] or receipt["terminal_reconciled"]:
        return False
    terminal = native_terminal(native, receipt=receipt, link=link, health=health)
    if terminal is None:
        return False
    saved = canonical_json(terminal).decode()
    if receipt["terminal_record_json"] is not None and receipt["terminal_record_json"] != saved:
        return False
    proof, text_digest, _ = terminal_proof(terminal, receipt, native)
    rejected = member["publication"] == "rejected_history"
    execution = terminal["execution"]
    code = receipt["error_code"] if rejected else ("native_"+execution if execution != "completed" else None)
    conn.execute("""UPDATE dsh_investigation_inputs SET terminal_record_json=?,terminal_proof_digest=?,terminal_text_digest=?,
        terminal_reconciled=1,admission=CASE WHEN admission IN ('reserved','uncertain') THEN 'submitted' ELSE admission END,
        error_code=? WHERE input_id=?""", (saved, proof, text_digest, code, receipt["input_id"]))
    if not rejected:
        conn.execute("UPDATE dsh_investigations SET execution=?,cursor=?,error_code=? WHERE investigation_id=?",
                     (execution, native["cursor"], code, link["investigation_id"]))
        transition_investigation(conn, investigation_id=link["investigation_id"],
            to_status="completed" if execution == "completed" else "failed",
            allowed_from={"queued", "running", "paused", "failed"}, reason="legacy_result_withheld",
            idempotency_key="legacy-terminal:"+receipt["input_id"], created_at=now)
    append_event(conn, investigation_id=link["investigation_id"], event_type="diagnosis.execution",
        idempotency_key="legacy-execution:"+receipt["input_id"], created_at=now,
        payload={"engine": "dsh", "input_id": receipt["input_id"], "execution": execution,
                 "publication": receipt["publication"], "terminal_reconciled": True, "proof_digest": proof})
    insert_admin_audit(conn, actor_id=None, target_type="investigation_analysis", target_id=link["investigation_id"],
        action="legacy_terminal_reconciled", reason="legacy_result_withheld", before=None,
        after={"input_id": receipt["input_id"], "proof_digest": proof}, result="read_only",
        request_id=receipt["input_id"], clock=lambda: now)
    return True


def legacy_terminal_view(receipt, member, *, native=None, health=None, link=None):
    """A bounded safe Runtime view is display-only, bound to the saved text digest."""
    result = {"input_id": receipt["input_id"], "execution": "unknown", "publication": receipt["publication"],
        "reason": "legacy_result_withheld" if member["format_proven"] else "format_unproven",
        "proof_digest": receipt["terminal_proof_digest"], "result_text": None,
        "text_unavailable_reason": "terminal_unproven"}
    if not member["format_proven"] or not receipt["terminal_reconciled"]:
        return result
    saved = json.loads(receipt["terminal_record_json"])
    result["execution"] = saved["execution"]
    if native is None:
        result["text_unavailable_reason"] = "runtime_unavailable"
        return result
    terminal = native_terminal(native, receipt=receipt, link=link, health=health)
    if terminal != saved:
        result["text_unavailable_reason"] = "terminal_changed"
        return result
    proof, _, text = terminal_proof(terminal, receipt, native)
    if proof != receipt["terminal_proof_digest"]:
        result["text_unavailable_reason"] = "text_digest_changed"
        return result
    result.update(result_text=text, text_unavailable_reason=None if text is not None else "text_unavailable")
    return result
