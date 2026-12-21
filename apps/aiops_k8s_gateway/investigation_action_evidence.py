"""Accepted action facts and current, read-only action evidence requirements.

ResourceReads owns authorization, Command I/O and the atomic Evidence sink.
This owner retains the complete internal fact; it never sends it to the model.
Context and Evidence readers are injected public Interfaces to avoid an owner
cycle with the Investigation and Evidence decision modules.
"""
from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime

from aiops.contracts.dsh import canonical_json, validate as validate_dsh
from aiops.contracts.governed_action import validate
from . import investigation_action_evidence_schema  # noqa: F401
from .resource_authorization import ResourceAuthorization, ResourceReadError
from .tool_facts import ToolFacts
from .tool_registry import ToolRegistry, validate_arguments


def evaluate_action_requirements(*, action_reference, scope, preflight, facts, steps, now):
    """Pure restart conditions over owner-selected accepted material.

    This does not establish acceptance, current authorization or registration.
    The transaction reader must establish those before calling this rule; neither
    model output nor a Step alone can supply an accepted fact.
    """
    reasons, fact_refs, step_refs, expiries = [], [], [], []
    if action_reference != {"action_revision": "k8s_deployment_restart@1", "arguments": {}}:
        reasons.append("动作尚无受支持的只读条件规则")
    if type(now) not in (int, float) or not math.isfinite(now):
        raise ValueError("Invalid Action Evidence time")
    identity = dict(scope.identity)

    def observation(fact, source):
        matching = [step for step in steps if step["evidence_references"] == [fact["fact_id"]]]
        observed = datetime.fromisoformat(fact["observed_at"].replace("Z", "+00:00")).timestamp()
        if len(matching) != 1:
            return False
        step = matching[0]
        if (step["source"] != source or step["state"] != "succeeded" or step["scope"] != identity
                or step["observed_at"] != observed or step["expires_at"] is None
                or not 0 <= now - observed <= 300 or not now <= step["expires_at"] <= observed + 300
                or step["result"] != canonical_json(fact["data"]).decode() or fact.get("gaps")):
            return False
        fact_refs.append(fact["fact_id"])
        step_refs.append(step["id"])
        expiries.append(step["expires_at"])
        return True

    uid = None
    if preflight is None:
        reasons.append("缺少本输入的耐久动作前置事实")
    else:
        fact = preflight["fact"]
        validate("GovernedPreflightFact", fact)
        if (fact["target_id"] != scope.deployment_target_id or fact["identity"] != identity
                or fact["environment"] != scope.environment
                or fact["resource_type_revision"] != scope.resource_type_revision
                or fact["binding_fingerprint"] != scope.binding_fingerprint
                or not observation(fact, "k8s") or preflight["step_id"] not in step_refs):
            reasons.append("动作前置事实的目标、观测或 Step 不可用")
        else:
            data, uid = fact["data"], fact["data"]["uid"]
            desired = data["desired_replicas"]
            if (data["paused"] is not False or desired < 1
                    or data["observed_generation"] < data["generation"]
                    or any(data[key] != desired for key in ("updated_replicas", "ready_replicas", "available_replicas"))
                    or data["unavailable_replicas"] != 0):
                reasons.append("Deployment 暂停、无副本或 rollout 尚未稳定")

    sources, anchors = set(), set()
    for fact in facts:
        query = fact.get("query_type")
        source = {"k8s.deployment_status.v1": "k8s", "prometheus.metric.v1": "prometheus",
                  "loki.logs.v1": "loki"}.get(query)
        if query == "k8s.deployment_status.v1":
            validate_dsh("DshReadFact", fact)
        elif source in {"prometheus", "loki"}:
            validate_dsh("DshObservabilityToolFact", fact)
            if any(fact["scope"][key] != identity[field] for key, field in (
                    ("cluster_id", "cluster_id"), ("namespace", "namespace"), ("deployment", "workload_name"))):
                reasons.append("三源取证的完整目标不一致")
                continue
        elif (fact.get("tool_revision") == "k8s_deployment_status@1"
                and fact.get("source", {}).get("provider_kind") == "builtin"):
            validate_dsh("DshToolFact", fact)
            source = "k8s"
            if fact["resource_type"] != scope.resource_type_revision:
                reasons.append("K8s 取证的资源类型不一致")
                continue
        else:
            continue
        if ((fact.get("deployment_target_id") or fact.get("target_id")) != scope.deployment_target_id
                or fact["binding_fingerprint"] != scope.binding_fingerprint or not observation(fact, source)):
            reasons.append("三源取证存在缺口、过期或 Step 不一致")
            continue
        sources.add(source)
        if source == "k8s":
            anchors.add(fact["data"].get("uid"))
    if sources != {"k8s", "prometheus", "loki"}:
        reasons.append("缺少当前可用的 K8s、Prometheus 或 Loki 取证")
    if uid is None or anchors != {uid}:
        reasons.append("动作前置事实与可信 K8s UID anchor 不一致或缺失")
    reasons = list(dict.fromkeys(reasons))
    return {"status": "incomplete" if reasons else "complete", "reasons": reasons,
            "fact_refs": list(dict.fromkeys(fact_refs)), "step_refs": list(dict.fromkeys(step_refs)),
            "expires_at": min(expiries) if expiries else None,
            "fact_digests": {fact["fact_id"]: hashlib.sha256(canonical_json(fact)).hexdigest()
                             for fact in [*facts, *([preflight["fact"]] if preflight else [])]}}


class InvestigationActionEvidence:
    def __init__(self, database, *, authorization, context_in, evidence_steps_in, clock):
        self.db, self.authorization, self.clock = database, authorization, clock
        self.context_in, self.evidence_steps_in = context_in, evidence_steps_in

    @staticmethod
    def _transaction(conn, now):
        if not conn.in_transaction:
            raise ResourceReadError("transaction_required", "Action Evidence requires a caller transaction")
        if type(now) not in (float, int) or not math.isfinite(now):
            raise ResourceReadError("invalid_acquisition", "Invalid Action Evidence time")

    def _context(self, conn, scope, investigation_id, input_id):
        scope = self.authorization.revalidate_in(conn, scope)
        self.context_in(conn, investigation_id, input_id, scope=scope)
        return scope

    @staticmethod
    def _fact_scope(fact, scope, now):
        validate("GovernedPreflightFact", fact)
        if (fact["target_id"] != scope.deployment_target_id
                or fact["resource_type_revision"] != scope.resource_type_revision
                or fact["identity"] != dict(scope.identity) or fact["environment"] != scope.environment
                or fact["binding_fingerprint"] != scope.binding_fingerprint):
            raise ResourceReadError("scope_changed", "Preflight differs from the authorized target")
        observed = datetime.fromisoformat(fact["observed_at"].replace("Z", "+00:00")).timestamp()
        if not 0 <= now - observed <= 300:
            raise ResourceReadError("evidence_expired", "Preflight has no current observation")

    def publication_steps_in(self, conn, *, investigation_id, input_id, steps, now):
        """Add the input's existing preflight Step, never acquire or create one."""
        row = conn.execute("SELECT step_id FROM investigation_action_preflights WHERE investigation_id=? AND input_id=?",
                           (investigation_id, input_id)).fetchone()
        if row is None or row[0] in {step["id"] for step in steps}:
            return steps
        extra = self.evidence_steps_in(conn, investigation_id, input_id=input_id, step_ids=[row[0]], now=now)
        return [*steps, *extra]

    @staticmethod
    def action_requirements_in(conn, *, investigation_id, input_id, action_reference, target, steps, now):
        """Rejudge retained facts under current original authority, without I/O.

        Evidence supplies its persisted Steps. The same reader is used before
        publication and by every current projection; no success flag is input.
        """
        conn.execute("SAVEPOINT action_requirements")
        try:
            scope = ResourceAuthorization.authorize_evidence_read_in(conn,
                investigation_id=investigation_id, input_id=input_id, now=now)
            if action_reference is None:
                raise ResourceReadError("action_unsupported", "普通指导没有受支持的动作条件")
            registration = ToolRegistry.get_in(conn, action_reference["action_revision"])
            if (registration["state"] != "enabled" or registration["risk"] != "mutate"
                    or not registration.get("governed_action")
                    or scope.resource_type_revision not in registration["resource_types"]):
                raise ResourceReadError("action_unavailable", "动作登记当前不可用")
            validate_arguments(registration, action_reference["arguments"])
            if (target["deployment_target_id"] != scope.deployment_target_id or any(
                    target[key] != value for key, value in scope.identity.items())):
                raise ResourceReadError("scope_changed", "动作目标与当前完整授权目标不一致")
            row = conn.execute("SELECT * FROM investigation_action_preflights WHERE investigation_id=? AND input_id=?",
                               (investigation_id, input_id)).fetchone()
            preflight = None
            if row is not None:
                if hashlib.sha256(row["fact_json"].encode()).hexdigest() != row["fact_digest"]:
                    raise ResourceReadError("invalid_evidence_reference", "动作前置事实摘要不一致")
                fact = json.loads(row["fact_json"])
                InvestigationActionEvidence._fact_scope(fact, scope, now)
                preflight = {"fact": fact, "step_id": row["step_id"]}
            receipt = conn.execute("SELECT fact_json,evidence_refs_json FROM dsh_investigation_inputs WHERE input_id=? AND investigation_id=?",
                                   (input_id, investigation_id)).fetchone()
            snapshots = json.loads(receipt["fact_json"] or "[]")
            refs = json.loads(receipt["evidence_refs_json"] or "[]")
            by_id = {step["id"]: step for step in steps}
            facts = [fact for fact in snapshots if any(ref["fact_id"] == fact["fact_id"]
                and ref["step_id"] in by_id and by_id[ref["step_id"]]["evidence_references"] == [fact["fact_id"]] for ref in refs)]
            selected = {ref for step in steps for ref in step["evidence_references"]}
            tool_ids = sorted(selected - {fact["fact_id"] for fact in snapshots}
                              - ({preflight["fact"]["fact_id"]} if preflight else set()))
            accepted = ToolFacts.accepted_evidence_in(conn, investigation_id=investigation_id,
                input_id=input_id, fact_ids=tool_ids, now=now)
            if {item["fact"]["fact_id"] for item in accepted} != set(tool_ids):
                raise ResourceReadError("evidence_unavailable", "原输入的已接受取证或来源登记当前不可用")
            facts.extend(item["fact"] for item in accepted)
            return evaluate_action_requirements(action_reference=action_reference, scope=scope,
                preflight=preflight, facts=facts, steps=steps, now=now)
        except (ResourceReadError, ValueError, KeyError, TypeError) as exc:
            return {"status": "incomplete", "reasons": [str(exc)], "fact_refs": [], "step_refs": [], "expires_at": None}
        finally:
            conn.execute("RELEASE action_requirements")

    def record_preflight_in(self, conn, *, scope, investigation_id, input_id, step_id, fact, now):
        """Only the successful ResourceReads delivery transaction calls this seam."""
        self._transaction(conn, now)
        scope = self._context(conn, scope, investigation_id, input_id)
        self._fact_scope(fact, scope, now)
        step = self.evidence_steps_in(conn, investigation_id, input_id=input_id, step_ids=[step_id], now=now)[0]
        if (step["source"] != "k8s" or step["state"] not in {"succeeded", "partial"}
                or step["evidence_references"] != [fact["fact_id"]]
                or step["result"] != canonical_json(fact["data"]).decode()):
            raise ResourceReadError("invalid_evidence_reference", "Preflight requires its accepted Step")
        payload = canonical_json(fact).decode()
        material = (investigation_id, step_id, fact["fact_id"], fact["command_ref"], payload,
                    hashlib.sha256(payload.encode()).hexdigest())
        old = conn.execute("""SELECT investigation_id,step_id,fact_id,command_ref,fact_json,fact_digest
            FROM investigation_action_preflights WHERE input_id=?""", (input_id,)).fetchone()
        if old is not None:
            if tuple(old) != material:
                raise ResourceReadError("idempotency_conflict", "Preflight identity or fact changed")
            return
        conn.execute("""INSERT INTO investigation_action_preflights
            (input_id,investigation_id,step_id,fact_id,command_ref,fact_json,fact_digest,created_at)
            VALUES (?,?,?,?,?,?,?,?)""", (input_id, *material, now))

    def collect_preflight(self, scope, *, reads, investigation_id, input_id, request_id):
        """One explicit input may try once; unavailable reads do not prevent advice.

        This is called only by input submission, never a GET or reconciler.
        Storage/sink errors propagate rather than being reported as accepted facts.
        """
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._context(conn, scope, investigation_id, input_id)
        try:
            return reads.read_action_preflight(scope, request_id,
                evidence_context={"investigation_id": investigation_id, "input_id": input_id},
                record_fact_in=lambda conn, fact: self.record_preflight_in(conn, scope=scope,
                    investigation_id=investigation_id, input_id=input_id, step_id="preflight:"+request_id,
                    fact=fact, now=self.clock()))
        except ResourceReadError as exc:
            if exc.code not in {"resource_read_failed", "cluster_not_ready", "resource_type_unsupported"}:
                raise
            return None

    def accepted_preflight_in(self, conn, *, scope, investigation_id, input_id, now):
        """Return the exact current accepted fact and its original durable refs.

        Reading cannot acquire a fact, refresh its time, or grant execution.
        An input without a successful acquisition returns None.
        """
        self._transaction(conn, now)
        scope = self._context(conn, scope, investigation_id, input_id)
        row = conn.execute("SELECT * FROM investigation_action_preflights WHERE input_id=? AND investigation_id=?",
                           (input_id, investigation_id)).fetchone()
        if row is None:
            return None
        if hashlib.sha256(row["fact_json"].encode()).hexdigest() != row["fact_digest"]:
            raise ResourceReadError("invalid_evidence_reference", "Preflight digest changed")
        fact = json.loads(row["fact_json"])
        self._fact_scope(fact, scope, now)
        step = self.evidence_steps_in(conn, investigation_id, input_id=input_id, step_ids=[row["step_id"]], now=now)[0]
        if (step["state"] not in {"succeeded", "partial"} or step["evidence_references"] != [fact["fact_id"]]
                or step["result"] != canonical_json(fact["data"]).decode()
                or step["observed_at"] != datetime.fromisoformat(fact["observed_at"].replace("Z", "+00:00")).timestamp()
                or step["expires_at"] is None or step["expires_at"] < now):
            raise ResourceReadError("invalid_evidence_reference", "Preflight Step no longer matches")
        return {"fact": fact, "step_id": row["step_id"], "input_id": input_id,
                "fact_digest": row["fact_digest"], "expires_at": step["expires_at"]}
