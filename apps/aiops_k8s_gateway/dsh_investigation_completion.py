"""Reconcile exact native terminals and publish Gateway-owned Investigation results."""

from __future__ import annotations

import hashlib
import json

from aiops.contracts.dsh import canonical_json

from . import investigation_dispatch
from .dsh_investigation_producers import (
    TEXT_DIGEST,
    FinalTextError,
    decode_final_text,
    model_fact_refs,
)
from .dsh_investigation_results import (
    legacy_member_in,
    project_model_result,
    reconcile_legacy_terminal_in,
)
from .dsh_producer_versions import require_receipt_in
from .dsh_runtime_client import DshRuntimeError
from .evidence_decisions import (
    EvidenceDecisionError,
    action_requirements_in,
    prepare_diagnosis_facts_in,
)
from .investigation_events import (
    InvestigationEventError,
    append_event,
    revalidate_human_input_in,
    transition_investigation,
)
from .investigation_evidence import receipt_evidence_in
from .investigation_results import record_result_in
from .resource_authorization import ResourceReadError


class DshInvestigationCompletion:
    """Own terminal association, frozen proof, revalidation and atomic publication.

    Shared input/context and acquisition rules remain with their existing owners;
    assembly supplies only the operations used by completion.
    """

    def __init__(self, database, runtime, *, process_epoch, clock, link_in, latest_in,
                 require_targets_in, principal_scope_in, tool_material_in, publication_steps_in, record_error):
        self.db, self.runtime, self.epoch, self.clock = database, runtime, process_epoch, clock
        self.link_in, self.latest_in = link_in, latest_in
        self.require_targets_in, self.principal_scope_in = require_targets_in, principal_scope_in
        self.tool_material_in, self.publication_steps_in = tool_material_in, publication_steps_in
        self.record_error = record_error

    def reconcile(self, investigation_id):
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            link, latest = self.link_in(conn, investigation_id), self.latest_in(conn, investigation_id)
            self.require_targets_in(conn, investigation_id, link)
            if latest is None:
                return
            member = legacy_member_in(conn, latest, link)
            if latest["projected"] or latest["terminal_reconciled"]:
                return
            if member is not None and not member["format_proven"]:
                return
            if member is None:
                if latest["error_code"] in {"invalid_output", "scope_changed", "native_failed", "native_interrupted", "human_input_changed"}:
                    return
                require_receipt_in(conn, latest, "parse")
            if latest["admission"] == "reserved" and latest["process_epoch"] != self.epoch:
                conn.execute("UPDATE dsh_investigation_inputs SET admission='uncertain',error_code='dispatch_uncertain' WHERE input_id=?",
                             (latest["input_id"],))
                conn.execute("UPDATE dsh_investigations SET execution='unknown',error_code='dispatch_uncertain' WHERE investigation_id=?",
                             (investigation_id,))
                latest["admission"] = "uncertain"
            if member is None and latest["admission"] not in {"submitted", "uncertain"}:
                return
        if self.runtime is None:
            return
        try:
            health = self.runtime.health(require_ready=False)
            native = self.runtime.view(link["native_id"], runtime_epoch=health["runtime_epoch"])
        except DshRuntimeError:
            return
        if member is not None:
            with self.db.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                current = self.latest_in(conn, investigation_id)
                if current["input_id"] == latest["input_id"]:
                    reconcile_legacy_terminal_in(conn, link=link, receipt=current,
                        member=legacy_member_in(conn, current, link), native=native, health=health, now=self.clock())
            return
        if (native.get("native_id") != link["native_id"] or native.get("runtime_epoch") != health["runtime_epoch"]
                or native.get("input_operation_id") != latest["input_id"]
                or native.get("model_revision") != latest["model_revision"]
                or latest["capacity_class"] is None or native.get("capacity_class") != latest["capacity_class"]
                or native.get("input_runtime_epoch") != latest["runtime_epoch"]
                or native.get("input_profile_digest") != latest["profile_digest"]):
            # An older completed turn, even on the same model, proves nothing.
            if latest["admission"] == "uncertain":
                return
            self.record_error(investigation_id, "dispatch_uncertain", input_id=latest["input_id"], uncertain=True)
            return
        execution = native["execution"]
        if execution in {"completed", "interrupted", "failed"} and not (
                native.get("input_seq", -1) >= 0 and native.get("turn_start_seq", -1) >= 0
                and native.get("turn_end_seq", -1) > max(native["input_seq"], native["turn_start_seq"])):
            self.record_error(investigation_id, "dispatch_uncertain", input_id=latest["input_id"], uncertain=True)
            return
        if execution == "unknown":
            self.record_error(investigation_id, "dispatch_uncertain", input_id=latest["input_id"], uncertain=True)
            return
        outcome = None
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = self.latest_in(conn, investigation_id)
            if current["input_id"] != latest["input_id"]:
                return
            if current["producer_digest"] == TEXT_DIGEST and (current["projected"] or current["error_code"] == "invalid_output"):
                return
            producer = require_receipt_in(conn, current, "publish")
            if execution in {"completed", "interrupted", "failed"}:
                terminal = canonical_json({key: native[key] for key in (
                    "native_id", "input_operation_id", "input_runtime_epoch", "input_profile_digest", "model_revision",
                    "capacity_class", "input_seq", "turn_start_seq", "turn_end_seq", "execution")}).decode()
                if current["terminal_record_json"] is not None and current["terminal_record_json"] != terminal:
                    return
                conn.execute("UPDATE dsh_investigation_inputs SET terminal_record_json=? WHERE input_id=?",
                             (terminal, latest["input_id"]))
            conn.execute("UPDATE dsh_investigations SET execution=?,cursor=? WHERE investigation_id=?",
                         (execution, native["cursor"], investigation_id))
            if current["projected"]:
                return
            if latest["admission"] == "uncertain" and execution in {"completed", "interrupted", "failed"}:
                conn.execute("UPDATE dsh_investigation_inputs SET admission='submitted',error_code=NULL WHERE input_id=?", (latest["input_id"],))
                conn.execute("UPDATE dsh_investigations SET error_code=NULL WHERE investigation_id=?", (investigation_id,))
            if execution != "completed":
                if execution in {"interrupted", "failed"}:
                    code = "native_interrupted" if execution == "interrupted" else "native_failed"
                    if native.get('stop_reason') in {'model_request_timeout', 'native_timeout',
                        'step_budget_exhausted', 'turn_budget_exhausted', 'budget_exhausted',
                        'session_budget_exhausted', 'grant_expired'}:
                        code = native['stop_reason']
                    conn.execute("UPDATE dsh_investigations SET error_code=? WHERE investigation_id=?", (code, investigation_id))
                    conn.execute("UPDATE dsh_investigation_inputs SET error_code=? WHERE input_id=?", (code, latest["input_id"]))
                    transition_investigation(conn, investigation_id=investigation_id, to_status="failed", allowed_from={"queued", "running"},
                                             reason=code, idempotency_key=f"dsh-terminal:{latest['input_id']}", created_at=self.clock())
                return
            # Rebinding or deletion invalidates publication as well as future input.
            try:
                self.principal_scope_in(conn, link,
                    actor_id=latest["actor_id"] if latest["session_hash"] else None,
                    session_hash=latest["session_hash"])
            except ResourceReadError as exc:
                conn.execute("UPDATE dsh_investigations SET execution='failed',error_code='scope_changed' WHERE investigation_id=?", (investigation_id,))
                conn.execute("UPDATE dsh_investigation_inputs SET error_code=? WHERE input_id=?", (exc.code, latest["input_id"]))
                transition_investigation(conn, investigation_id=investigation_id, to_status="failed", allowed_from={"running", "queued"},
                                         reason="scope_changed", idempotency_key=f"dsh-scope:{latest['input_id']}", created_at=self.clock())
                return
            try:
                conn.execute("SAVEPOINT publish_result")
                frozen_input = json.loads(current["input_json"] or "{}")
                human_input = frozen_input.get("human_input", {"event_boundary": 0, "items": []})
                try:
                    revalidate_human_input_in(conn, investigation_id, human_input)
                except InvestigationEventError:
                    conn.execute("ROLLBACK TO publish_result")
                    conn.execute("UPDATE dsh_investigations SET execution='failed',error_code='human_input_changed' WHERE investigation_id=?", (investigation_id,))
                    conn.execute("UPDATE dsh_investigation_inputs SET error_code='human_input_changed' WHERE input_id=?", (latest["input_id"],))
                    transition_investigation(conn, investigation_id=investigation_id, to_status="failed", allowed_from={"running", "queued"},
                                             reason="human_input_changed", idempotency_key=f"dsh-context:{latest['input_id']}", created_at=self.clock())
                    append_event(conn, investigation_id=investigation_id, event_type="diagnosis.execution",
                                 idempotency_key=f"dsh-context-rejected:{latest['input_id']}", created_at=self.clock(),
                                 payload={"engine": "dsh", "input_id": latest["input_id"], "error_code": "human_input_changed",
                                          "execution": execution, "publication": "rejected", "human_input_event_boundary": human_input["event_boundary"]})
                    return
                if current["producer_digest"] == TEXT_DIGEST:
                    source = native.get("result")
                    outcome = decode_final_text(producer, source.get("text") if isinstance(source, dict) else None)
                payload, tool_refs, steps = self._publication_material_in(
                    conn, current, link, native, producer, frozen_input, outcome)
                if outcome is not None:
                    try:
                        prepare_diagnosis_facts_in(conn, request_id=payload["request_id"],
                            investigation_id=investigation_id, payload=payload, created_at=self.clock(),
                            gateway_step_ids=[step["id"] for step in steps])
                    except EvidenceDecisionError:
                        raise
                    except ValueError:
                        # Frozen shape is already checked. Registry lookup and
                        # registered argument validation retain their own rules.
                        raise FinalTextError(outcome.rejected("action_reference", "/recommendations")) from None
                    self._record_output_check_in(conn, current, outcome, now=self.clock())
                conn.execute("UPDATE dsh_investigation_inputs SET input_json=? WHERE input_id=?",
                             (canonical_json({**frozen_input, "tool_fact_context": tool_refs}).decode(), latest["input_id"]))
                result = record_result_in(conn, payload, created_at=self.clock(), supersede=True,
                                          gateway_step_ids=[step["id"] for step in steps])
            except (ValueError, TypeError, KeyError, EvidenceDecisionError) as exc:
                # Roll back any partially written business projections, then publish only failure.
                conn.execute("ROLLBACK TO publish_result")
                if outcome is not None:
                    if isinstance(exc, FinalTextError):
                        outcome = exc.outcome
                    elif isinstance(exc, EvidenceDecisionError) and exc.code == "invalid_recommended_action":
                        outcome = outcome.rejected("action_reference", "/recommendations")
                    elif isinstance(exc, EvidenceDecisionError) and exc.code == "invalid_evidence_reference":
                        outcome = outcome.rejected("invalid_reference", "/fact_refs")
                    else:
                        outcome = outcome.rejected("invalid_output")
                    self._record_output_check_in(conn, current, outcome, now=self.clock())
                conn.execute("UPDATE dsh_investigations SET execution='failed',error_code='invalid_output' WHERE investigation_id=?", (investigation_id,))
                conn.execute("UPDATE dsh_investigation_inputs SET error_code='invalid_output' WHERE input_id=?", (latest["input_id"],))
                transition_investigation(conn, investigation_id=investigation_id, to_status="failed", allowed_from={"running", "queued"},
                                         reason="invalid_output", idempotency_key=f"dsh-invalid:{latest['input_id']}", created_at=self.clock())
                return
            conn.execute("UPDATE dsh_investigation_inputs SET projected=1,admission='submitted',error_code=NULL,publication='published' WHERE input_id=?", (latest["input_id"],))
            if link["request_id"] is not None:
                investigation_dispatch.store_dsh_result_in(
                    conn, request_id=link["request_id"], outcome=payload["status"],
                    result_json=canonical_json(result).decode(),
                    result_hash=hashlib.sha256(canonical_json(result)).hexdigest(), now=self.clock(),
                )
            conn.execute("UPDATE dsh_investigations SET error_code=NULL WHERE investigation_id=?", (investigation_id,))

    @staticmethod
    def _record_output_check_in(conn, receipt, outcome, *, now):
        terminal = conn.execute("SELECT terminal_record_json FROM dsh_investigation_inputs WHERE input_id=?",
                                (receipt["input_id"],)).fetchone()[0]
        values = (receipt["input_id"], receipt["producer_digest"], terminal,
                  outcome.output_unwrapped, outcome.output_sha256, outcome.error_category, outcome.error_pointer)
        existing = conn.execute("SELECT * FROM dsh_investigation_output_checks WHERE input_id=?", (receipt["input_id"],)).fetchone()
        if existing is not None:
            if tuple(existing)[:-1] != values:
                raise ValueError("Output check differs from its frozen input")
            return
        conn.execute("""INSERT INTO dsh_investigation_output_checks
            (input_id,producer_digest,terminal_record_json,output_unwrapped,output_sha256,error_category,error_pointer,checked_at)
            VALUES (?,?,?,?,?,?,?,?)""", (*values, now))

    @staticmethod
    def submission_metadata_in(conn, input_id):
        row = conn.execute("""SELECT c.output_unwrapped FROM dsh_investigation_output_checks c
            JOIN dsh_investigation_inputs p ON p.input_id=c.input_id
                AND p.producer_digest=c.producer_digest AND p.terminal_record_json=c.terminal_record_json
            WHERE c.input_id=?""", (input_id,)).fetchone()
        return {"output_unwrapped": bool(row[0])} if row is not None and row[0] is not None else {}

    def _publication_material_in(self, conn, current, link, native, producer, frozen_input, outcome):
        incident_id = conn.execute("SELECT incident_id FROM investigations WHERE id=?",
                                   (link["investigation_id"],)).fetchone()[0]
        investigation_id = link["investigation_id"]
        steps = receipt_evidence_in(conn, investigation_id, current, now=self.clock())
        if outcome is not None:
            candidates = outcome.candidate_references
        else:
            _, candidates = model_fact_refs(native.get("result"), producer=producer)
        tool_facts, tool_refs, tool_steps = self.tool_material_in(conn, link, current, candidates,
            frozen_input.get("tool_history", {}).get("references", []))
        steps = list({step["id"]: step for step in [*steps, *tool_steps]}.values())
        steps = self.publication_steps_in(conn, investigation_id=investigation_id,
            input_id=current["input_id"], steps=steps, now=self.clock())
        payload = project_model_result(native.get("result"), conn=conn, receipt=current, link=link, incident_id=incident_id,
            evidence_steps=steps, tool_facts=tool_facts, created_at=self.clock(), action_requirements_in=lambda reference, selected:
                action_requirements_in(conn, investigation_id=investigation_id,
                    input_id=current["input_id"], action_reference=reference,
                    target=json.loads(link["target_snapshot_json"]), steps=selected, now=self.clock()))
        return payload, tool_refs, steps
