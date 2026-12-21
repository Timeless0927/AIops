"""Bounded alert analysis using native dsh sessions; Gateway owns business receipts."""

from __future__ import annotations

import hashlib
import json
import math
import time
import uuid

from aiops.contracts.dsh import MAX_ANALYSIS_CONTENT_BYTES, DshContractError, canonical_json, decode_cursor, validate
from aiops.contracts.dsh_model_provider import MIN_CONTEXT_WINDOW_TOKENS, MAX_CONTEXT_WINDOW_TOKENS
from .chat_content_safety import redact
from .dsh_investigation_completion import DshInvestigationCompletion
from .dsh_producer_versions import active_in, require_receipt_in
from .dsh_investigation_results import (
    legacy_member_in, legacy_terminal_view,
)
from .dsh_runtime_client import DshRuntimeError
from .evidence_decisions import EvidenceDecisionError, project as evidence_projection
from .gateway_audit import insert_admin_audit
from .gateway_db import token_hash
from .gateway_sessions import GatewaySessions
from .identity_administration import IdentityAdministration
from .incident_cycles import read_cycle_in
from .investigation_events import (
    InvestigationEventError, append_event, effective_human_input_in, transition_investigation,
)
from .investigation_evidence import receipt_evidence_in, gateway_evidence_steps_in
from .investigation_action_evidence import InvestigationActionEvidence
from .resource_catalog import ResourceCatalog
from .resource_authorization import ResourceAuthorization, ResourceReadError
from .resource_targets import ResourceTargets
from .tool_access import ToolAccessError, ToolContext, ToolContextBinding, ToolPrincipal
from .investigation_candidates import InvestigationCandidates
from .investigation_routing import principal_in


class DshInvestigationError(ValueError):
    def __init__(self, code, message, *, submission=None):
        super().__init__(message)
        self.code, self.submission = code, submission


class DshInvestigations:
    def __init__(self, database, reads, runtime, admit_profile, *, authorization: ResourceAuthorization, process_epoch,
                 model_status, clock=time.time, id_factory=lambda: uuid.uuid4().hex,
                 automatic_investigation_enabled=False, tool_access=None):
        self.db, self.reads, self.authorization, self.runtime, self.admit_profile = database, reads, authorization, runtime, admit_profile
        self.epoch, self.model_status, self.clock, self.id_factory = process_epoch, model_status, clock, id_factory
        self.automatic_investigation_enabled = automatic_investigation_enabled is True
        self.tools = tool_access
        self.action_evidence = InvestigationActionEvidence(database, authorization=authorization,
            context_in=self.evidence_context_in, evidence_steps_in=gateway_evidence_steps_in, clock=clock)
        self.candidates = InvestigationCandidates(authorization=authorization,
            context_in=lambda conn, inv: (self._link_in(conn, inv), self._latest_in(conn, inv)),
            current_round_in=self.require_current_round_in, evidence_in=evidence_projection,
            receipt_steps_in=receipt_evidence_in, principal_in=principal_in,
            cycle_in=read_cycle_in, append_event_in=append_event)
        self.completion = DshInvestigationCompletion(database, runtime, process_epoch=process_epoch, clock=clock,
            link_in=self._link_in, latest_in=self._latest_in, require_targets_in=self._require_k8s_targets_in,
            principal_scope_in=self._principal_scope_in, tool_material_in=self._tool_material_in,
            publication_steps_in=self.action_evidence.publication_steps_in, record_error=self._error)

    def candidate_in(self, conn, investigation_id, action_id, version, *, now):
        return self.candidates.candidate_in(conn, investigation_id, action_id, version, now=now)

    def read_candidate_in(self, conn, investigation_id, action_id, version, *, now):
        return self.candidates.read_candidate_in(conn, investigation_id, action_id, version, now=now)

    def list_candidates_in(self, conn, after_event_id, limit, now):
        return self.candidates.list_candidates_in(conn, after_event_id, limit, now)

    @staticmethod
    def check_tool_context_in(conn, context):
        """Bind a real input's authorizer to its immutable Investigation owner."""
        from .investigation_routing import principal_in
        try:
            principal = context.principal
            if (context.context_kind != "investigation" or not isinstance(principal, ToolPrincipal)
                    or context.actor_id != principal.actor_id or principal.kind == "alert"
                    and principal.alert_investigation_id != context.context_id):
                raise ToolAccessError("capability_denied")
            DshInvestigations.evidence_context_in(conn, context.context_id, context.input_operation_id,
                native_id=context.native_id, grant_context={"actor_id": principal.actor_id,
                    "deployment_target_id": context.deployment_target_id,
                    "binding_fingerprint": context.binding_fingerprint, "session_hash": principal.session_hash})
            link = conn.execute("SELECT * FROM dsh_investigations WHERE investigation_id=?", (context.context_id,)).fetchone()
            receipt = conn.execute("SELECT * FROM dsh_investigation_inputs WHERE input_id=?", (context.input_operation_id,)).fetchone()
            require_receipt_in(conn, receipt, "tool")
            if receipt["publication"] != "pending":
                raise ToolAccessError("capability_denied")
            target = json.loads(link["target_snapshot_json"])
            if (ResourceCatalog.read_target_in(conn, context.deployment_target_id) != target
                    or json.loads(link["resource_snapshot_json"] or "null") != ResourceTargets.read_in(conn, context.deployment_target_id)):
                raise ToolAccessError("capability_denied")
            owner = principal_in(conn, context.context_id)
            return ToolContextBinding("user" if owner["user_id"] else "alert", owner["user_id"] or owner["principal_id"],
                                      None if owner["user_id"] else context.context_id)
        except (ResourceReadError, KeyError, TypeError, ValueError) as exc:
            raise ToolAccessError("capability_denied") from exc

    @staticmethod
    def evidence_context_in(conn, investigation_id, input_id, *, native_id=None, scope=None, grant_context=None):
        """Read the exact reserved/submitted input association for an acquisition sink.

        This is not tool admission: callers still own live read authorization.
        Unknown/historical or self-reported context cannot create an attempt.
        """
        row = conn.execute("""SELECT p.investigation_id,p.actor_id,p.admission,p.session_hash,
            d.native_id,d.target_snapshot_json,d.binding_fingerprint,r.principal_id,r.user_id
            FROM dsh_investigation_inputs p JOIN dsh_investigations d ON d.investigation_id=p.investigation_id
            JOIN investigation_principals r ON r.investigation_id=p.investigation_id
            WHERE p.input_id=? AND p.investigation_id=?""", (input_id, investigation_id)).fetchone()
        if row is None or row["admission"] not in {"reserved", "submitted"}:
            raise ResourceReadError("context_inactive", "No trusted active input association")
        DshInvestigations.require_current_round_in(conn, investigation_id)
        if native_id is not None and native_id != row["native_id"]:
            raise ResourceReadError("context_inactive", "Acquisition native association changed")
        target = json.loads(row["target_snapshot_json"] or "null")
        if target is None or row["user_id"] is not None and row["user_id"] != row["actor_id"]:
            raise ResourceReadError("context_inactive", "Acquisition principal or target is unknown")
        frozen = {key: target[key] for key in ("cluster_id", "namespace", "workload_kind", "workload_name")}
        actor = row["user_id"] or (row["actor_id"] if row["session_hash"] is not None else row["principal_id"])
        if grant_context is not None and grant_context != {
                "actor_id": actor, "deployment_target_id": target["deployment_target_id"],
                "binding_fingerprint": row["binding_fingerprint"], "session_hash": row["session_hash"]}:
            raise ResourceReadError("context_inactive", "Grant differs from its trusted input association")
        if scope is not None and (scope.deployment_target_id != target["deployment_target_id"]
                or scope.binding_fingerprint != row["binding_fingerprint"]
                or {key: getattr(scope, key) for key in frozen} != frozen
                or scope.actor_id != actor or scope.session_hash != row["session_hash"]):
            raise ResourceReadError("scope_changed", "Acquisition scope differs from its input")
        return {"principal_ref": row["principal_id"], "scope": frozen}

    @staticmethod
    def has_unresolved_in(conn, incident_id):
        """Any round's undecided dispatch blocks new work, regardless of business status."""
        return conn.execute("""SELECT 1 FROM investigations i
            JOIN dsh_investigations d ON d.investigation_id=i.id
            LEFT JOIN dsh_investigation_inputs p ON p.investigation_id=i.id
            WHERE i.incident_id=? AND (p.input_id IS NULL AND d.execution IN ('running','unknown')
                OR p.input_id IS NOT NULL AND p.terminal_reconciled=0 AND
                    (p.admission IN ('reserved','uncertain')
                     OR p.admission='submitted' AND p.terminal_record_json IS NULL
                     OR EXISTS (SELECT 1 FROM dsh_input_cutover_members m WHERE m.input_id=p.input_id
                                AND m.publication!='published_history'))) LIMIT 1""",
            (incident_id,)).fetchone() is not None

    @staticmethod
    def require_current_round_in(conn, investigation_id):
        row = conn.execute("""SELECT i.incident_id,i.cycle_id FROM investigations i WHERE i.id=? AND NOT EXISTS
            (SELECT 1 FROM investigations later WHERE later.incident_id=i.incident_id AND later.sequence>i.sequence)""",
            (investigation_id,)).fetchone()
        if row is None or row["cycle_id"] is None or row["cycle_id"] != read_cycle_in(conn, row["incident_id"]):
            raise ResourceReadError("scope_changed", "Investigation round or cycle changed or is unknown")
        return row["incident_id"]

    def _principal_scope_in(self, conn, link, *, actor_id=None, session=None, session_hash=None):
        """Revalidate original source/User and frozen target before I/O and publication."""
        from .investigation_routing import principal_in
        self.require_current_round_in(conn, link["investigation_id"])
        principal = principal_in(conn, link["investigation_id"])
        target = json.loads(link["target_snapshot_json"]) if link["target_snapshot_json"] else None
        resource = self.authorization.resource_target_in(conn, target["deployment_target_id"]) if target else None
        if (target is None or ResourceCatalog.read_target_in(conn, target["deployment_target_id"]) != target
                or link["resource_snapshot_json"] is None or json.loads(link["resource_snapshot_json"]) != resource):
            raise ResourceReadError("scope_changed", "Frozen target changed")
        if principal is not None and principal["user_id"] is None:
            original = self.authorization.authorize_alert_read_in(conn, link["investigation_id"])
            if actor_id is None:
                return original
        elif principal is not None and principal["user_id"] != actor_id:
            raise ResourceReadError("principal_changed", "Create a new Investigation for a different User")
        elif principal is None and link["start_policy"] != "explicit":
            raise ResourceReadError("untrusted_ingress", "Authenticated alert trigger is required")
        if session is not None:
            return self.authorization.authorize_resource_read_in(conn, session, target["deployment_target_id"])
        if session_hash is not None:
            return self.authorization.authorize_session_hash_in(conn, actor_id, session_hash, target["deployment_target_id"])
        raise ResourceReadError("unauthorized", "Current User authentication is required")

    def _link_in(self, conn, investigation_id):
        row = conn.execute("SELECT * FROM dsh_investigations WHERE investigation_id=?", (investigation_id,)).fetchone()
        return dict(row) if row else None

    def _latest_in(self, conn, investigation_id):
        row = conn.execute("""SELECT * FROM dsh_investigation_inputs WHERE investigation_id=?
                              ORDER BY rowid DESC LIMIT 1""", (investigation_id,)).fetchone()
        return dict(row) if row else None

    def _tool_material_in(self, conn, link, receipt, candidates, history_refs=()):
        """Select owner-authorized payloads, then resolve their existing Steps."""
        if self.tools is None:
            return [], [], []
        scope = self._principal_scope_in(conn, link, actor_id=receipt["actor_id"] if receipt["session_hash"] else None,
                                         session_hash=receipt["session_hash"])
        principal = (ToolPrincipal("user", scope.actor_id, receipt["session_hash"]) if receipt["session_hash"] else
                     ToolPrincipal("alert", scope.actor_id, alert_investigation_id=link["investigation_id"]))
        context = ToolContext("investigation", link["investigation_id"], link["native_id"], principal.actor_id,
                              scope.deployment_target_id, scope.binding_fingerprint)
        args = dict(context=context, principal=principal)
        verified = self.tools.verified_fact_refs_in(conn, input_operation_id=receipt["input_id"], candidates=candidates, **args)
        fresh = self.tools.accepted_facts_in(conn, input_operation_id=receipt["input_id"], fact_ids=candidates, **args)
        history = self.tools.historical_facts_in(conn, reference_input_id=receipt["input_id"], fact_ids=candidates, **args)
        allowed = {ref["fact_id"]: ref for ref in history_refs}
        refs = {ref["fact_id"]: ref for ref in history["fact_context"]["references"] if ref["relation"] == "same_input"
                and ref["fact_id"] in verified or ref["relation"] == "historical" and ref["fact_id"] in allowed
                and all(ref[key] == allowed[ref["fact_id"]][key] for key in ("origin_input_id", "observed_at"))}
        facts = {item["fact"]["fact_id"]: item["fact"] for item in fresh
                 if item["fact"]["fact_id"] in refs and item["fact"]["fact_id"] in verified}
        facts.update({item["fact"]["fact_id"]: item["fact"] for item in history["facts"]
                      if item["fact"]["fact_id"] in refs and refs[item["fact"]["fact_id"]]["relation"] == "historical"})
        projected = evidence_projection(conn, link["investigation_id"], now=self.clock())["evidence_steps"]
        steps = []
        for fact_id, fact in facts.items():
            matching = [step for step in projected if step["evidence_references"] == [fact_id]]
            if len(matching) != 1:
                raise EvidenceDecisionError("invalid_evidence_reference", "Tool fact requires one owned acquisition")
            steps.extend(receipt_evidence_in(conn, link["investigation_id"], {
                "fact_json": canonical_json([fact]).decode(), "evidence_refs_json": canonical_json([{
                    "fact_id": fact_id, "input_id": refs[fact_id]["origin_input_id"], "step_id": matching[0]["id"]}]).decode()}, now=self.clock()))
        return list(facts.values()), [refs[fact_id] for fact_id in facts], steps

    def _visible_in(self, conn, session, investigation_id):
        from aiops.domain.identity import AuthSession
        if (not isinstance(session, AuthSession) or not GatewaySessions.is_current_in(conn, session, now=self.clock())
                or not IdentityAdministration.user_active_in(conn, session.actor.actor_id)):
            raise DshInvestigationError("unauthorized", "Authentication required")
        row = conn.execute("""SELECT inc.* FROM investigations i JOIN incidents inc ON inc.id=i.incident_id
                              WHERE i.id=?""", (investigation_id,)).fetchone()
        if row is None:
            raise DshInvestigationError("not_found", "Investigation not found")
        roles = conn.execute("""SELECT role,scope_id FROM role_bindings WHERE user_id=? AND active=1""",
                             (session.actor.actor_id,)).fetchall()
        admin = any(r["role"] == "platform_administrator" for r in roles)
        team = conn.execute("SELECT team_id FROM resource_bindings WHERE id=?", (row["resource_binding_id"],)).fetchone()
        team_id = team[0] if team else row["team_id"]
        member = conn.execute("""SELECT 1 FROM role_bindings rb JOIN team_memberships tm
                              ON tm.user_id=rb.user_id AND tm.team_id=rb.scope_id AND tm.active=1
                              JOIN teams t ON t.id=tm.team_id AND t.active=1
                              WHERE rb.user_id=? AND rb.role='sre' AND rb.active=1 AND rb.scope_id=?""",
                              (session.actor.actor_id, team_id)).fetchone()
        if not admin and (not roles or team_id is not None and member is None):
            raise DshInvestigationError("not_found", "Investigation not found")
        self._require_k8s_targets_in(conn, investigation_id, self._link_in(conn, investigation_id), session=session)
        return dict(row)

    def _require_k8s_target_in(self, conn, target_id, *, session=None):
        target = conn.execute("SELECT resource_type FROM deployment_targets WHERE id=?", (target_id,)).fetchone()
        if target is not None and target["resource_type"] != "k8s.deployment@1":
            if session is not None:
                self.authorization.authorize_resource_read_in(conn, session, target_id)
            raise DshInvestigationError("resource_type_unsupported", "Investigations require a K8s target")

    def _require_k8s_targets_in(self, conn, investigation_id, link, *, session=None):
        incident = conn.execute("SELECT inc.deployment_target_id FROM investigations i "
                                "JOIN incidents inc ON inc.id=i.incident_id WHERE i.id=?", (investigation_id,)).fetchone()
        if incident is not None:
            self._require_k8s_target_in(conn, incident["deployment_target_id"], session=session)
        if link and link["target_snapshot_json"]:
            self._require_k8s_target_in(conn, json.loads(link["target_snapshot_json"])["deployment_target_id"], session=session)

    def _scope(self, link, session, request_id):
        if not link["target_snapshot_json"]:
            raise ResourceReadError("scope_changed", "Exact resource binding is unavailable")
        frozen = json.loads(link["target_snapshot_json"])
        scope = (self.authorization.authorize_alert_read(link["investigation_id"], request_id=request_id)
                 if session is None else self.authorization.authorize_resource_read(session, frozen["deployment_target_id"], request_id=request_id))
        if scope.resource_type_revision != "k8s.deployment@1":
            raise ResourceReadError("resource_type_unsupported", "Investigations require a K8s target")
        if scope.binding_fingerprint != link["binding_fingerprint"]:
            raise ResourceReadError("scope_changed", "Frozen resource binding changed")
        with self.db.connect() as conn:
            self._principal_scope_in(conn, link, actor_id=session.actor.actor_id if session else None, session=session)
            self.authorization.require_connector_in(conn, scope)
        return scope

    def _ready(self, link, request_id):
        if self.runtime is None:
            raise DshInvestigationError("runtime_unavailable", "Runtime is not configured")
        health = self.runtime.health()
        try:
            admitted = self.admit_profile()
        except ValueError as exc:
            raise DshInvestigationError("plugin_not_admitted", "Runtime profile is no longer admitted") from exc
        if admitted != health["profile_digest"] or link["profile_digest"] not in {None, health["profile_digest"]}:
            raise DshInvestigationError("profile_mismatch", "Approved runtime profile changed")
        status = self.model_status(request_id)
        revision = status.get("configuration_revision")
        window = status.get("context_window_tokens")
        active = status.get("runtime", {})
        if (status.get("readiness") != "ready" or not revision or active.get("state") != "ready"
                or self.tools is not None and (type(window) is not int
                    or not MIN_CONTEXT_WINDOW_TOKENS <= window <= MAX_CONTEXT_WINDOW_TOKENS)
                or active.get("active_model_revision") != revision or active.get("runtime_epoch") != health["runtime_epoch"]):
            raise DshInvestigationError("provider_not_ready", "Model provider is not ready")
        return health, revision, window * 7 // 4 if self.tools is not None else None

    @staticmethod
    def _receipt(row, conn):
        return {**DshInvestigationCompletion.submission_metadata_in(conn, row["input_id"]), **{key: row[key] for key in ("input_id", "investigation_id", "action", "admission", "error_code",
            "expected_result_schema", "evidence_generation", "producer_digest", "publication")}}

    def _error(self, investigation_id, code, *, input_id=None, uncertain=False, tool_grant=None):
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if tool_grant is not None and not uncertain:
                self.tools.reject_dispatch_in(conn, capability=tool_grant["capability"])
            conn.execute("UPDATE dsh_investigations SET execution=?,error_code=? WHERE investigation_id=?",
                         ("unknown" if uncertain else "failed", code, investigation_id))
            if input_id:
                conn.execute("UPDATE dsh_investigation_inputs SET admission=?,error_code=? WHERE input_id=?",
                             ("uncertain" if uncertain else "rejected", code, input_id))
            transition_investigation(conn, investigation_id=investigation_id, to_status="failed",
                                     allowed_from={"queued", "running", "paused"}, reason=code,
                                     idempotency_key=f"dsh-failure:{input_id or code}", created_at=self.clock())
            append_event(conn, investigation_id=investigation_id, event_type="diagnosis.execution",
                         idempotency_key=f"dsh-error:{input_id or code}", payload={"engine": "dsh", "error_code": code}, created_at=self.clock())

    def reconcile_due(self, *, limit=20, investigation_ids: frozenset[str] | None = None,
                      created_after: float | None = None, deployment_target_id: str | None = None):
        if (created_after is None) != (deployment_target_id is None) or created_after is not None and (
                type(created_after) not in {int, float} or not math.isfinite(created_after)
                or not isinstance(deployment_target_id, str) or not deployment_target_id.strip()):
            raise ValueError("Investigation boundary requires a finite cutoff and exact deployment target")
        if investigation_ids is not None and not investigation_ids:
            return 0
        scope_sql, scope_params = "", ()
        if investigation_ids is not None:
            scope_params = tuple(sorted(investigation_ids))
            scope_sql = " AND d.investigation_id IN (" + ",".join("?" for _ in scope_params) + ")"
        if created_after is not None:
            scope_sql += " AND d.created_at > ? AND json_extract(d.target_snapshot_json,'$.deployment_target_id') = ?"
            scope_params += (created_after, deployment_target_id)
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute("""SELECT d.investigation_id FROM dsh_investigations d
                LEFT JOIN dsh_investigation_inputs latest ON latest.rowid=(
                    SELECT MAX(rowid) FROM dsh_investigation_inputs WHERE investigation_id=d.investigation_id)
                WHERE ((latest.input_id IS NULL AND d.execution='not_started' AND d.start_policy='automatic_alert' AND ?=1) OR (latest.projected=0 AND latest.terminal_reconciled=0 AND latest.admission IN ('submitted','uncertain','reserved')
                    AND (latest.publication IN ('withheld_legacy_cutover','rejected_history') OR COALESCE(latest.error_code,'') NOT IN ('invalid_output','scope_changed','native_failed','native_interrupted','human_input_changed'))))"""
                + scope_sql + " ORDER BY d.reconcile_order,d.created_at,d.rowid LIMIT ?",
                (int(self.automatic_investigation_enabled), *scope_params, limit)).fetchall()
            if rows:
                for row in rows:
                    self._require_k8s_targets_in(conn, row[0], self._link_in(conn, row[0]))
                # Persist the batch's place before I/O, including unsuccessful native reads.
                order = conn.execute("SELECT MAX(reconcile_order)+1 FROM dsh_investigations").fetchone()[0]
                conn.executemany("UPDATE dsh_investigations SET reconcile_order=? WHERE investigation_id=?",
                                 ((order, row[0]) for row in rows))
        for row in rows:
            investigation_id = row[0]
            with self.db.connect() as conn:
                link, latest = self._link_in(conn, investigation_id), self._latest_in(conn, investigation_id)
            if latest is None:
                try:
                    self._submit(investigation_id, None, {"action": "start", "content": "分析此告警的 Deployment 状态",
                                 "idempotency_key": "automatic:first", "expected_cursor": None}, request_id=link["request_id"])
                except (ResourceReadError, DshInvestigationError) as exc:
                    self._error(investigation_id, exc.code)
            else:
                self.completion.reconcile(investigation_id)
        return len(rows)

    def submit_input(self, session, investigation_id, payload, *, request_id):
        value = validate("DshInvestigationInput", payload)
        with self.db.connect() as conn:
            self._visible_in(conn, session, investigation_id)
            link = self._link_in(conn, investigation_id)
            if link is None:
                raise DshInvestigationError("analysis_not_applicable", "This Investigation uses the legacy route")
        try:
            scope = self._scope(link, session, request_id)
        except ResourceReadError as exc:
            raise DshInvestigationError(exc.code, "Input is not authorized for the frozen target") from exc
        return self._submit(investigation_id, session, value, request_id=request_id, authorized_scope=scope)

    def _submit(self, investigation_id, session, value, *, request_id, authorized_scope=None):
        if session is None and not self.automatic_investigation_enabled:
            raise DshInvestigationError("runtime_unavailable", "Automatic investigation is disabled")
        capacity_class = "alert" if session is None else "interactive"
        request_hash = hashlib.sha256(canonical_json({"capacity_class": capacity_class, "input": value})).hexdigest()
        input_id, grant, preparation = self.id_factory(), None, None
        if self.tools is not None:
            with self.db.connect() as conn:
                link = self._link_in(conn, investigation_id)
                latest = self._latest_in(conn, investigation_id)
                duplicate = conn.execute("SELECT 1 FROM dsh_investigation_inputs WHERE investigation_id=? AND idempotency_key=?",
                                         (investigation_id, value["idempotency_key"])).fetchone()
                if not duplicate and link is not None:
                    active_in(conn)
                    if latest and latest["publication"] in {"withheld_legacy_cutover", "rejected_history"}:
                        raise DshInvestigationError("dsh_operation_not_supported", "Legacy input is read-only")
                    if self.has_unresolved_in(conn, self.require_current_round_in(conn, investigation_id)):
                        raise DshInvestigationError("input_in_progress", "Input cannot be replayed")
            if not duplicate and link is not None:
                prepared_model = self._ready(link, request_id)
                authorized_scope = authorized_scope or self._scope(link, session, request_id)
                principal = (ToolPrincipal("user", session.actor.actor_id, token_hash(session.token)) if session else
                    ToolPrincipal("alert", authorized_scope.actor_id, alert_investigation_id=investigation_id))
                preparation = self.tools.prepare_grant(principal=principal, scope=authorized_scope,
                    context=ToolContext("investigation", investigation_id, link["native_id"], principal.actor_id,
                        authorized_scope.deployment_target_id, authorized_scope.binding_fingerprint),
                    issuing_input_id=input_id, request_id=request_id)
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if session is not None:
                self._visible_in(conn, session, investigation_id)
                self.authorization.revalidate_in(conn, authorized_scope)
            link, latest = self._link_in(conn, investigation_id), self._latest_in(conn, investigation_id)
            if link is None or session is None and link["start_policy"] != "automatic_alert":
                raise DshInvestigationError("dsh_operation_not_supported", "Explicit Investigation requires a current user")
            self._require_k8s_targets_in(conn, investigation_id, link)
            existing = conn.execute("SELECT * FROM dsh_investigation_inputs WHERE investigation_id=? AND idempotency_key=?",
                                    (investigation_id, value["idempotency_key"])).fetchone()
            if existing:
                if existing["request_hash"] != request_hash or (session is not None and existing["actor_id"] != session.actor.actor_id):
                    raise DshInvestigationError("idempotency_conflict", "Input key has different content")
                return self._receipt(existing, conn), False
            producer_digest, producer = active_in(conn)
            if latest and latest["publication"] in {"withheld_legacy_cutover", "rejected_history"}:
                raise DshInvestigationError("dsh_operation_not_supported", "Legacy input is read-only; create an explicit new Investigation after a proven terminal")
            incident_id = self.require_current_round_in(conn, investigation_id)
            self._principal_scope_in(conn, link, actor_id=session.actor.actor_id if session else None, session=session)
            if self.has_unresolved_in(conn, incident_id):
                raise DshInvestigationError("input_in_progress", "Read current state; input cannot be replayed")
            if conn.execute("SELECT 1 FROM investigations WHERE incident_id=? AND id!=? "
                            "AND status IN ('queued','running','paused','human_led')", (incident_id, investigation_id)).fetchone():
                raise DshInvestigationError("input_in_progress", "Another Investigation is active")
            if session is not None:
                try:
                    human_input = effective_human_input_in(conn, investigation_id)
                except InvestigationEventError as exc:
                    raise DshInvestigationError(exc.code, exc.message) from exc
                context_content = _context_content(value["content"], human_input, producer["prompt"])
            else:
                # Preserve the alert automation prompt and its 4KiB analysis DTO.
                human_input = {"event_boundary": 0, "items": []}
                context_content = producer["prompt"] + redact(value["content"])
            from .investigation_routing import principal_in, bind_user_principal_in
            fixed_principal = principal_in(conn, investigation_id)
            if fixed_principal is None and session is not None:
                bind_user_principal_in(conn, investigation_id, session.actor.actor_id)
            # Legacy receipt display label conveys no authority; the immutable principal above does.
            actor_id = "system:alert_automation" if session is None else session.actor.actor_id
            conn.execute("""INSERT INTO dsh_investigation_inputs
                         (input_id,investigation_id,idempotency_key,request_hash,actor_id,action,admission,process_epoch,created_at,input_json,capacity_class,session_hash,
                          expected_result_schema,evidence_generation,producer_digest,publication)
                         VALUES (?,?,?,?,?,?,'reserved',?,?,?,?,?,?,?,?,'pending')""",
                         (input_id, investigation_id, value["idempotency_key"], request_hash, actor_id, value["action"], self.epoch, self.clock(),
                          canonical_json({"request": value, "human_input": human_input, "content": context_content}).decode(),
                          capacity_class, token_hash(session.token) if session else None,
                          producer["expected_result_schema"], producer["evidence_generation"], producer_digest))
            if preparation is not None:
                grant = self.tools.issue_grant_in(conn, preparation.phase_check, principal=principal, scope=authorized_scope,
                    context_kind="investigation", context_id=investigation_id, native_id=link["native_id"],
                    issuing_input_id=input_id, preparation=preparation, request_id=request_id,
                    session_limit=prepared_model[2])
        attempted = False
        try:
            scope = authorized_scope or self._scope(link, session, request_id)
            health, revision, session_limit = self._ready(link, request_id)
            if preparation is not None and prepared_model != (health, revision, session_limit):
                raise DshInvestigationError("model_revision_mismatch", "Model budget changed after grant preparation")
            native = self.runtime.view(link["native_id"], runtime_epoch=health["runtime_epoch"])
            if native["execution"] == "not_started":
                if value["expected_cursor"] is not None or value["action"] == "continue":
                    raise DshInvestigationError("stale_cursor", "No previous input to continue")
                native_action = "start"
            else:
                if native["execution"] not in {"completed", "interrupted", "failed"}:
                    raise DshInvestigationError("input_in_progress", "Native input is not terminal")
                if not value["expected_cursor"] or value["expected_cursor"] != native["cursor"]:
                    raise DshInvestigationError("stale_cursor", "Refresh the native cursor")
                decode_cursor(value["expected_cursor"], native_id=link["native_id"], runtime_epoch=health["runtime_epoch"])
                native_action = "continue"
            # Freeze accepted model/profile and logical input before Connector I/O.
            with self.db.connect() as conn:
                conn.execute("UPDATE dsh_investigation_inputs SET runtime_epoch=?,model_revision=?,profile_digest=? WHERE input_id=?",
                             (health["runtime_epoch"], revision, health["profile_digest"], input_id))
            if value["action"] in {"start", "confirm_query"}:
                def record_fact(conn, accepted):
                    refs = [{"step_id": "prefetch:"+input_id, "input_id": input_id, "fact_id": accepted["fact_id"]}]
                    conn.execute("UPDATE dsh_investigation_inputs SET fact_json=?,evidence_refs_json=? WHERE input_id=?",
                                 (canonical_json([accepted]).decode(), canonical_json(refs).decode(), input_id))
                fact = self.reads.read_deployment_status(scope, input_id, record_command_in=lambda conn, command: conn.execute(
                    "UPDATE dsh_investigation_inputs SET command_ref=? WHERE input_id=?", (command, input_id)),
                    evidence_context={"investigation_id": investigation_id, "input_id": input_id}, record_fact_in=record_fact)
                facts = [fact]
                self.action_evidence.collect_preflight(scope, reads=self.reads,
                    investigation_id=investigation_id, input_id=input_id, request_id=input_id)
            else:
                with self.db.connect() as conn:
                    snapshot = conn.execute("""SELECT * FROM dsh_investigation_inputs WHERE investigation_id=?
                                              AND fact_json IS NOT NULL AND evidence_generation=? ORDER BY rowid DESC LIMIT 1""",
                                              (investigation_id, producer["evidence_generation"])).fetchone()
                    if snapshot:
                        receipt_evidence_in(conn, investigation_id, snapshot, now=self.clock())
                        conn.execute("UPDATE dsh_investigation_inputs SET fact_json=?,evidence_refs_json=? WHERE input_id=?",
                                     (snapshot["fact_json"], snapshot["evidence_refs_json"], input_id))
                facts = json.loads(snapshot["fact_json"]) if snapshot else []
                if not facts:
                    raise DshInvestigationError("invalid_output", "No previous Gateway snapshot to reuse")
            if native_action == "start" and scope.resource_type_revision == "k8s.deployment@1":
                if len(facts) != 1:
                    raise DshInvestigationError("invalid_output", "K8s start requires exactly one Gateway fact")
                try:
                    validate("DshReadFact", facts[0])
                except DshContractError as exc:
                    raise DshInvestigationError("invalid_output", "K8s start requires one valid Gateway fact") from exc
            outbound = {"operation_id": input_id, "action": native_action,
                        "capacity_class": capacity_class, "purpose": "investigation",
                        "content": context_content, "facts": facts,
                        "expected_cursor": value["expected_cursor"], "runtime_epoch": health["runtime_epoch"],
                        "profile_digest": health["profile_digest"], "model_revision": revision}
            validate("DshRuntimeInput", outbound)
            again, current_revision, current_limit = self._ready(link, request_id)
            if again != health or current_revision != revision or current_limit != session_limit:
                raise DshInvestigationError("model_revision_mismatch", "Runtime configuration changed before dispatch")
            prefetch_scope_changed = False
            with self.db.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                if session is not None:
                    self._visible_in(conn, session, investigation_id)
                self._principal_scope_in(conn, link, actor_id=session.actor.actor_id if session else None, session=session)
                self.authorization.revalidate_in(conn, scope)
                self.authorization.require_connector_in(conn, scope)
                current = conn.execute("SELECT * FROM dsh_investigation_inputs WHERE input_id=?", (input_id,)).fetchone()
                require_receipt_in(conn, current, "dispatch")
                prefetch_evidence = receipt_evidence_in(conn, investigation_id, current, now=self.clock())
                if grant is not None and value['action'] in {'start', 'confirm_query'}:
                    anchor_result = self.tools.accept_investigation_prefetch_in(conn, capability=grant['capability'],
                        context=ToolContext('investigation', investigation_id, link['native_id'], principal.actor_id,
                            scope.deployment_target_id, scope.binding_fingerprint, input_id, principal),
                        principal=principal, scope=scope, fact=facts[0], evidence=prefetch_evidence,
                        stage=preparation.stage)
                    prefetch_scope_changed = anchor_result == 'scope_changed'
                if not prefetch_scope_changed:
                    tool_history = {"facts": [], "references": []}
                    if self.tools is not None:
                        old_refs = json.loads(latest["input_json"] or "{}").get("tool_fact_context", []) if latest else []
                        old_facts, old_refs, _ = self._tool_material_in(conn, link, current,
                            [ref["fact_id"] for ref in old_refs], old_refs)
                        supplement = "\nAuthorized tool results may supply additional fact IDs. Historical facts retain origin/time; never refresh them.\n"
                        history_text = canonical_json({"facts": old_facts, "references": old_refs}).decode()
                        if len((outbound["content"]+supplement+history_text).encode()) <= MAX_ANALYSIS_CONTENT_BYTES:
                            tool_history = {"facts": old_facts, "references": old_refs}
                            outbound["content"] += supplement+history_text
                        else:
                            outbound["content"] += "\nTool history omitted: input budget exceeded; its facts are unavailable to this input."
                        validate("DshRuntimeInput", outbound)
                    conn.execute("UPDATE dsh_investigation_inputs SET input_json=?,fact_json=? WHERE input_id=?",
                                 (canonical_json({"runtime_input": outbound, "human_input": human_input, "tool_history": tool_history}).decode(), canonical_json(facts).decode(), input_id))
                    conn.execute("UPDATE dsh_investigations SET profile_digest=?,execution='running',error_code=NULL WHERE investigation_id=?",
                                 (health["profile_digest"], investigation_id))
                    conn.execute("UPDATE recommended_actions SET stale=1 WHERE investigation_id=?", (investigation_id,))
                    conn.execute("UPDATE investigation_judgments SET valid=0 WHERE investigation_id=?", (investigation_id,))
                    transition_investigation(conn, investigation_id=investigation_id, to_status="running",
                                             allowed_from={"queued", "completed", "failed"}, reason="dsh_input",
                                             idempotency_key=f"dsh-input:{input_id}", created_at=self.clock(), actor_id=actor_id)
                    insert_admin_audit(conn, actor_id=actor_id, target_type="investigation_analysis", target_id=investigation_id,
                                       action="dsh_input_dispatch", reason=value["action"], before=None,
                                       after={"input_id": input_id, "model_revision": revision, "profile_digest": health["profile_digest"]},
                                       result="authorized", request_id=request_id, clock=self.clock)
            if prefetch_scope_changed:
                # Commit the owner revocation before rejecting dispatch.
                raise ToolAccessError('scope_changed')
            attempted = True
            receipt = (self.runtime.submit(link["native_id"], outbound, tool_grant=grant) if grant is not None
                       else self.runtime.submit(link["native_id"], outbound))
            if any(receipt.get(key) != expected for key, expected in (
                    ("operation_id", input_id), ("model_revision", revision), ("native_id", link["native_id"]),
                    ("runtime_epoch", health["runtime_epoch"]), ("capacity_class", capacity_class), ("accepted", True))):
                raise DshRuntimeError("invalid_runtime_response", "Input receipt mismatch", uncertain=True)
            with self.db.connect() as conn:
                conn.execute("UPDATE dsh_investigation_inputs SET admission='submitted' WHERE input_id=?", (input_id,))
        except Exception as exc:
            code = getattr(exc, "code", "dispatch_uncertain" if attempted else "runtime_unavailable")
            uncertain = getattr(exc, "uncertain", attempted and not isinstance(exc, DshRuntimeError))
            self._error(investigation_id, code, input_id=input_id, uncertain=uncertain, tool_grant=grant)
            with self.db.connect() as conn:
                row = conn.execute("SELECT * FROM dsh_investigation_inputs WHERE input_id=?", (input_id,)).fetchone()
                submission = self._receipt(row, conn)
            if session is not None:
                raise DshInvestigationError(code, "Analysis input was not completed", submission=submission) from exc
            return submission, True
        with self.db.connect() as conn:
            return self._receipt(self._latest_in(conn, investigation_id), conn), True

    def analysis(self, session, investigation_id, *, request_id):
        with self.db.connect() as conn:
            self._visible_in(conn, session, investigation_id)
            link = self._link_in(conn, investigation_id)
        from .investigation_routing import is_dsh_investigation_in
        if link is None:
            with self.db.connect() as conn:
                if is_dsh_investigation_in(conn, investigation_id):
                    raise DshInvestigationError("scope_changed", "Investigation association is unavailable")
        output = {"investigation_id": investigation_id, "applicable": link is not None,
                  "start_policy": link["start_policy"] if link else None,
                  "engine": "dsh" if link else "diagnosis", "execution": "not_started", "cursor": None,
                  "resource_target": None, "latest_submission": None, "allowed_actions": [], "error_code": None,
                  "result_projected": False, "legacy_terminal": None}
        if link is None:
            return validate("DshInvestigationAnalysis", output)
        self.completion.reconcile(investigation_id)
        with self.db.connect() as conn:
            self._visible_in(conn, session, investigation_id)
            link, latest = self._link_in(conn, investigation_id), self._latest_in(conn, investigation_id)
            submission = self._receipt(latest, conn) if latest else None
        output.update(execution=link["execution"], cursor=link["cursor"], error_code=link["error_code"],
                      latest_submission=submission,
                      result_projected=bool(latest and latest["projected"]))
        try:
            scope = self._scope(link, session, request_id)
            with self.db.connect() as conn:
                conn.execute("BEGIN")
                self._principal_scope_in(conn, link, actor_id=session.actor.actor_id, session=session)
                self.authorization.revalidate_in(conn, scope)
                output["resource_target"] = ResourceTargets.view_in(conn, scope.deployment_target_id)
                incident_id = self.require_current_round_in(conn, investigation_id)
                unresolved = self.has_unresolved_in(conn, incident_id)
            if not unresolved and latest is None and link["start_policy"] == "explicit" and link["execution"] == "not_started":
                output["allowed_actions"] = ["confirm_query"]
            if not unresolved and latest and latest["admission"] not in {"reserved", "uncertain"} and link["execution"] not in {"running", "unknown"}:
                if link["cursor"]:
                    output["allowed_actions"] = ["continue", "confirm_query"]
                elif link["execution"] == "failed":
                    output["allowed_actions"] = ["confirm_query"]
            if latest and latest["publication"] in {"withheld_legacy_cutover", "rejected_history"}:
                output["allowed_actions"] = []
                with self.db.connect() as conn:
                    member = legacy_member_in(conn, latest, link)
                output["legacy_terminal"] = legacy_terminal_view(latest, member)
                if latest["terminal_reconciled"] and self.runtime is not None:
                    try:
                        health = self.runtime.health(require_ready=False)
                        native = self.runtime.view(link["native_id"], runtime_epoch=health["runtime_epoch"])
                    except DshRuntimeError:
                        pass
                    else:
                        with self.db.connect() as conn:
                            self._visible_in(conn, session, investigation_id)
                            self.authorization.revalidate_in(conn, scope)
                        output["legacy_terminal"] = legacy_terminal_view(latest, member, native=native, health=health, link=link)
        except ResourceReadError as exc:
            output["error_code"] = exc.code
        return validate("DshInvestigationAnalysis", output)


def _context_content(question, snapshot, prompt):
    pieces = [prompt, "\nUser question (untrusted context):\n", redact(question),
              "\nHuman Input (untrusted assertions, not Evidence or authorization):\n"]
    for item in snapshot["items"]:
        pieces.extend([f"[#{item['event_id']} {item['role']}]\n", redact(item["content"]), "\n"])
    content = ''.join(pieces)
    if len(content.encode("utf-8")) > MAX_ANALYSIS_CONTENT_BYTES:
        raise DshInvestigationError("human_input_context_too_large", "Investigation context exceeds its encoded budget")
    return content
