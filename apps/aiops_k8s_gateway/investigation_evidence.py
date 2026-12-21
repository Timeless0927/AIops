"""Trusted acquisition attempts and their durable Investigation Evidence.

Only Gateway read adapters call this Interface, after validating the context.
The caller owns authorization, the transaction, external I/O and fact delivery.
This owner never accepts model Evidence payloads or performs external reads.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import asdict, dataclass
from datetime import datetime

from aiops.contracts.dsh import canonical_json
from aiops.contracts.governed_action import validate as validate_governed
from .evidence_decisions import EvidenceDecisionError, canonical_evidence_step, evidence_target_in, project
from .gateway_audit import insert_admin_audit
from .investigation_events import append_event
from .resource_authorization import ResourceReadError
from .tool_provider_policy import observation_source


@dataclass(frozen=True)
class GatewayAcquisition:
    attempt_id: str
    input_id: str
    principal_ref: str
    tool_revision: str
    purpose: str
    source: str
    scope: dict
    target_digest: str
    started_at: float


def record_gateway_evidence_step_in(
    conn: sqlite3.Connection, investigation_id: str, acquisition: GatewayAcquisition, *,
    now: float, state: str = "running", fact: dict | None = None,
    reason: str | None = None, command_or_call_ref: str | None = None,
) -> str:
    """Record running before I/O; monotonically finish in the delivery transaction.

    A trusted fact must already have passed its read owner's acceptance checks.
    Failures here must prevent the caller from delivering facts or bytes.
    """
    if not conn.in_transaction:
        raise EvidenceDecisionError("transaction_required", "Evidence requires a caller-owned transaction")
    if type(acquisition) is not GatewayAcquisition:
        raise EvidenceDecisionError("invalid_acquisition", "Expected trusted Gateway acquisition")
    target = evidence_target_in(conn, investigation_id)
    if acquisition.scope != {key: target[key] for key in ("cluster_id", "namespace", "workload_kind", "workload_name")}:
        raise EvidenceDecisionError("invalid_acquisition", "Acquisition scope differs from the Investigation target")
    metadata = asdict(acquisition)
    for field in ("attempt_id", "input_id", "principal_ref", "tool_revision", "purpose"):
        if not isinstance(metadata[field], str) or not 1 <= len(metadata[field]) <= 4000:
            raise EvidenceDecisionError("invalid_acquisition", f"Invalid {field}")
    target_digest = hashlib.sha256(canonical_json(acquisition.scope)).hexdigest()
    if acquisition.target_digest != target_digest:
        raise EvidenceDecisionError("invalid_acquisition", "Acquisition target digest mismatch")
    previous = conn.execute("SELECT * FROM investigation_evidence_attempts WHERE attempt_id=?",
                            (acquisition.attempt_id,)).fetchone()
    if previous is not None and (previous["metadata_json"] != canonical_json(metadata).decode()
                                or previous["investigation_id"] != investigation_id):
        raise EvidenceDecisionError("idempotency_conflict", "Attempt identity or purpose changed")
    if previous is None and state != "running":
        raise EvidenceDecisionError("invalid_acquisition", "A durable running attempt must precede its terminal state")
    current = next((step for step in project(conn, investigation_id, now=now)["evidence_steps"]
                    if step["id"] == acquisition.attempt_id), None)
    sequence = current["sequence"] if current else conn.execute(
        "SELECT COALESCE(MAX(sequence),0)+1 FROM evidence_steps WHERE investigation_id=?", (investigation_id,)
    ).fetchone()[0]
    observed = expires = result = None
    references = []
    if fact is not None:
        if state not in {"succeeded", "partial"} or not isinstance(fact, dict):
            raise EvidenceDecisionError("invalid_acquisition", "Only accepted observations may succeed")
        fact_id = fact.get("fact_id")
        if not isinstance(fact_id, str) or not fact_id:
            raise EvidenceDecisionError("invalid_acquisition", "Accepted fact requires its owner ID")
        if acquisition.tool_revision == "k8s.deployment_preflight@1":
            validate_governed("GovernedPreflightFact", fact)
            if (acquisition.source != "k8s" or fact["identity"] != acquisition.scope
                    or fact["target_id"] != target["deployment_target_id"]
                    or fact["command_ref"] != command_or_call_ref):
                raise EvidenceDecisionError("invalid_acquisition", "Preflight fact differs from its acquisition")
        try:
            parsed = datetime.fromisoformat(fact["observed_at"].replace("Z", "+00:00"))
            if parsed.utcoffset() is None:
                raise ValueError("Observation must have an explicit timezone")
            observed = parsed.timestamp()
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
            raise EvidenceDecisionError("invalid_acquisition", "Accepted fact requires its original observation time") from exc
        fact_source = fact.get("source", acquisition.source)
        if isinstance(fact_source, dict) and "query_type" in fact:
            expected = {"prometheus.metric.v1": "prometheus", "loki.logs.v1": "loki"}.get(fact["query_type"])
            source_matches = (expected is not None and expected == acquisition.source
                and observation_source(acquisition.tool_revision) == expected
                and all(isinstance(fact_source.get(key), str) and fact_source[key]
                        for key in ("integration_id", "integration_revision", "capability_version")))
        elif isinstance(fact_source, dict):
            expected_kind = "builtin" if acquisition.source == "k8s" else "mcp"
            source_matches = (fact_source.get("provider_kind") == expected_kind
                and fact.get("tool_revision") == acquisition.tool_revision and bool(fact_source.get("ref")))
        else:
            source_matches = fact_source == acquisition.source
        if not source_matches:
            raise EvidenceDecisionError("invalid_acquisition", "Accepted fact source mismatch")
        expires = observed + 300
        result = canonical_json(fact.get("data", fact)).decode()
        references = [fact_id]
    elif state in {"succeeded", "partial"}:
        raise EvidenceDecisionError("invalid_acquisition", "No accepted observation")
    step = canonical_evidence_step({
        "id": acquisition.attempt_id, "purpose": acquisition.purpose, "source": acquisition.source,
        "scope": acquisition.scope, "state": state, "result": result,
        "impact": "Gateway 取证尝试；模型判断不改变观测时间或结果",
        "evidence_references": references,
        "missing_guidance": reason or ("取证在途，尚无观测" if state == "running" else None),
        "observed_at": observed, "expires_at": expires,
        "attempt_started_at": acquisition.started_at,
        "attempt_finished_at": None if state == "running" else (
            current["attempt_finished_at"] if current is not None and current["state"] != "running" else now),
    }, sequence, now=now, require_attempt=True)
    if current is not None:
        if current == step:
            if (previous["fact_digest"] != (hashlib.sha256(canonical_json(fact)).hexdigest() if fact is not None else None)
                    or previous["command_or_call_ref"] != command_or_call_ref):
                raise EvidenceDecisionError("idempotency_conflict", "Attempt provenance changed")
            return acquisition.attempt_id
        if current["state"] != "running" or state == "running":
            raise EvidenceDecisionError("idempotency_conflict", "Attempt already has a different outcome")
    conn.execute("SAVEPOINT evidence_attempt")
    try:
        if current is None:
            conn.execute("""INSERT INTO evidence_steps
                (id,investigation_id,sequence,purpose,source,scope_json,state,result,impact,
                 evidence_references_json,missing_guidance,observed_at,expires_at,attempt_started_at,attempt_finished_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
                step["id"], investigation_id, sequence, step["purpose"], step["source"],
                canonical_json(step["scope"]).decode(), state, result, step["impact"], canonical_json(references).decode(),
                step["missing_guidance"], observed, expires, acquisition.started_at, step["attempt_finished_at"]))
            conn.execute("""INSERT INTO investigation_evidence_attempts
                (attempt_id,investigation_id,input_id,principal_ref,metadata_json,command_or_call_ref)
                VALUES (?,?,?,?,?,?)""", (acquisition.attempt_id, investigation_id, acquisition.input_id,
                acquisition.principal_ref, canonical_json(metadata).decode(), command_or_call_ref))
        else:
            conn.execute("""UPDATE evidence_steps SET state=?,result=?,evidence_references_json=?,
                missing_guidance=?,observed_at=?,expires_at=?,attempt_finished_at=?
                WHERE investigation_id=? AND id=? AND state='running'""", (state, result,
                canonical_json(references).decode(), step["missing_guidance"], observed, expires,
                step["attempt_finished_at"], investigation_id, acquisition.attempt_id))
            conn.execute("""UPDATE investigation_evidence_attempts SET fact_digest=?,command_or_call_ref=?
                WHERE attempt_id=?""", (hashlib.sha256(canonical_json(fact)).hexdigest() if fact is not None else None,
                                       command_or_call_ref, acquisition.attempt_id))
        append_event(conn, investigation_id=investigation_id, event_type="evidence_step.changed",
                     idempotency_key=f"acquisition:{acquisition.attempt_id}:{state}", payload=step, created_at=now)
        append_event(conn, investigation_id=investigation_id, event_type="tool.activity",
                     idempotency_key=f"acquisition-activity:{acquisition.attempt_id}:{state}", created_at=now,
                     payload={"tool": acquisition.tool_revision, "purpose": acquisition.purpose, "status": state,
                              "duration_ms": None if state == "running" else (now-acquisition.started_at)*1000,
                              "summary": reason, "evidence_ref": references[0] if references else None})
        insert_admin_audit(conn, actor_id=None, target_type="investigation", target_id=investigation_id,
                           action="evidence_attempt", reason=reason or state, before=None,
                           after={"attempt_id": acquisition.attempt_id, "input_id": acquisition.input_id,
                                  "principal_ref": acquisition.principal_ref, "state": state,
                                  "command_or_call_ref": command_or_call_ref},
                           result=state, request_id=acquisition.attempt_id, clock=lambda: now)
    except BaseException:
        conn.execute("ROLLBACK TO evidence_attempt")
        conn.execute("RELEASE evidence_attempt")
        raise
    conn.execute("RELEASE evidence_attempt")
    return acquisition.attempt_id


def gateway_evidence_steps_in(conn: sqlite3.Connection, investigation_id: str, *, input_id: str, step_ids: list[str], now: float) -> list[dict]:
    """Resolve only this input's accepted ledger references, never model Step data."""
    if not step_ids or len(step_ids)>100 or len(set(step_ids)) != len(step_ids):
        raise EvidenceDecisionError("invalid_evidence_reference", "Expected bounded unique Step references")
    owned = {row[0] for row in conn.execute("""SELECT attempt_id FROM investigation_evidence_attempts
        WHERE investigation_id=? AND input_id=?""", (investigation_id, input_id))}
    if not set(step_ids) <= owned:
        raise EvidenceDecisionError("invalid_evidence_reference", "Evidence belongs to another input")
    by_id = {step["id"]: step for step in project(conn, investigation_id, now=now)["evidence_steps"]}
    return [by_id[step_id] for step_id in step_ids]


def evidence_for_action_in(conn: sqlite3.Connection, action_id: str, *, now: float) -> dict:
    """Read the current scoped Gate; reading cannot acquire or refresh Evidence."""
    rows = conn.execute("SELECT DISTINCT investigation_id FROM recommended_actions WHERE id=?", (action_id,)).fetchall()
    if len(rows) != 1:
        raise EvidenceDecisionError("action_not_found", "Expected an unambiguous Recommended Action")
    action = next(item for item in project(conn, rows[0][0], now=now)["recommended_actions"] if item["id"] == action_id)
    return {"target": action["target"], "evidence_step_ids": action["evidence_step_ids"],
            "gate": action["gate"], "expires_at": action["expires_at"]}


def receipt_evidence_in(conn, investigation_id, receipt, *, now):
    """Resolve an explicit current/reused snapshot without duplicating its Step."""
    refs = json.loads(receipt["evidence_refs_json"] or "[]")
    facts = {fact["fact_id"]: fact for fact in json.loads(receipt["fact_json"] or "[]")}
    if not refs or len(refs) > 100 or len(refs) != len(facts):
        raise EvidenceDecisionError("invalid_evidence_reference", "Snapshot requires exact acquisition references")
    result = []
    seen = set()
    for ref in refs:
        if set(ref) != {"step_id", "input_id", "fact_id"} or ref["fact_id"] not in facts or ref["fact_id"] in seen:
            raise EvidenceDecisionError("invalid_evidence_reference", "Invalid snapshot reference")
        seen.add(ref["fact_id"])
        step = gateway_evidence_steps_in(conn, investigation_id, input_id=ref["input_id"],
                                        step_ids=[ref["step_id"]], now=now)[0]
        row = conn.execute("SELECT fact_digest FROM investigation_evidence_attempts WHERE attempt_id=?", (ref["step_id"],)).fetchone()
        if (step["state"] not in {"succeeded", "partial"} or step["evidence_references"] != [ref["fact_id"]]
                or row[0] != hashlib.sha256(canonical_json(facts[ref["fact_id"]])).hexdigest()):
            raise EvidenceDecisionError("invalid_evidence_reference", "Fact differs from its accepted acquisition")
        result.append(step)
    return result


class InvestigationEvidenceSink:
    """Injected transaction seam from read owners to the Evidence owner.

    The input owner resolves the association. This sink neither authorizes tools
    nor imports a read owner, runtime client or source-internal implementation.
    """

    def __init__(self, resolve_context_in):
        self._resolve_context_in = resolve_context_in

    def start_in(self, conn, *, context_kind, context_id, input_id, attempt_id, tool_revision,
                 source, now, scope=None, native_id=None, grant_context=None, purpose="获取调查事实"):
        if context_kind != "investigation":
            return None
        context = self._resolve_context_in(conn, context_id, input_id, native_id=native_id, scope=scope,
                                           grant_context=grant_context)
        if conn.execute("SELECT 1 FROM investigation_evidence_attempts WHERE attempt_id=?", (attempt_id,)).fetchone():
            raise ResourceReadError("request_replayed", "An acquisition attempt cannot be dispatched twice")
        acquisition = GatewayAcquisition(attempt_id, input_id, context["principal_ref"], tool_revision,
            purpose, source, context["scope"], hashlib.sha256(canonical_json(context["scope"])).hexdigest(), now)
        record_gateway_evidence_step_in(conn, context_id, acquisition, now=now)
        return context_id, acquisition

    def finish_in(self, conn, handle, *, now, fact, command_or_call_ref=None):
        if handle is None:
            return
        investigation_id, acquisition = handle
        gaps = fact.get("gaps", [])
        record_gateway_evidence_step_in(conn, investigation_id, acquisition, now=now,
            state="partial" if gaps else "succeeded", fact=fact,
            reason="受控读取存在缺口" if gaps else None, command_or_call_ref=command_or_call_ref)

    def record_command_in(self, conn, handle, *, command_ref):
        """Bind an in-flight preflight to its committed Command, without an observation."""
        if handle is None:
            return
        if not conn.in_transaction:
            raise ResourceReadError("transaction_required", "Command association requires its queue transaction")
        investigation_id, acquisition = handle
        row = conn.execute("""SELECT command_or_call_ref FROM investigation_evidence_attempts
            WHERE attempt_id=? AND investigation_id=? AND input_id=?""",
            (acquisition.attempt_id, investigation_id, acquisition.input_id)).fetchone()
        if row is None or row[0] not in {None, command_ref}:
            raise ResourceReadError("idempotency_conflict", "Acquisition Command association changed")
        conn.execute("UPDATE investigation_evidence_attempts SET command_or_call_ref=? WHERE attempt_id=?",
                     (command_ref, acquisition.attempt_id))

    def fail_in(self, conn, handle, *, now, reason, command_or_call_ref=None, skipped=False):
        if handle is None:
            return
        investigation_id, acquisition = handle
        row = conn.execute("SELECT state FROM evidence_steps WHERE investigation_id=? AND id=?",
                           (investigation_id, acquisition.attempt_id)).fetchone()
        if row is not None and row[0] == "running":
            record_gateway_evidence_step_in(conn, investigation_id, acquisition, now=now,
                state="skipped" if skipped else "failed", reason=reason, command_or_call_ref=command_or_call_ref)
