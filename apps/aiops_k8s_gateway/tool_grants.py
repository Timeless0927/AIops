"""Tool Access's grant preparation, durable session/grant lifecycle and audit.

Internal capability on the same assembled ToolAccess instance; no second store,
authorization path, transaction owner or external client is created here.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import math
import re

from aiops.contracts.dsh import canonical_json, validate
from aiops.contracts.dsh_tool_proxy import (
    GRANT_TTL_SECONDS, MAX_GLOBAL_IN_FLIGHT, MAX_GRANT_CALLS,
    MAX_GRANT_IN_FLIGHT, MAX_GRANT_RESULT_BYTES,
)
from .gateway_audit import insert_admin_audit
from .resource_authorization import AuthorizedReadScope, ResourceReadError
from .tool_grant_manifest import ManifestError, bounded_grant, select_in
from .tool_provider_policy import ToolAccessError


@dataclass(frozen=True)
class ToolPrincipal:
    kind: str
    actor_id: str
    session_hash: str | None = None
    alert_investigation_id: str | None = None

    def __post_init__(self):
        if not self.actor_id or self.kind not in {"user", "alert"}:
            raise ValueError("Invalid tool principal")
        if self.kind == "user":
            valid = (isinstance(self.session_hash, str) and re.fullmatch(r"[0-9a-f]{64}", self.session_hash)
                     and self.alert_investigation_id is None)
        else:
            valid = self.session_hash is None and bool(self.alert_investigation_id)
        if not valid:
            raise ValueError("Invalid tool principal authentication source")

@dataclass(frozen=True)
class ToolContext:
    context_kind: str
    context_id: str
    native_id: str
    actor_id: str
    deployment_target_id: str
    binding_fingerprint: str
    input_operation_id: str | None = None
    principal: ToolPrincipal | None = None
    automation_acquisition_id: str | None = None
    automation_call: dict | None = None


@dataclass(frozen=True)
class ToolContextBinding:
    """Fixed investigation owner, returned only by its trusted input checker."""
    principal_kind: str
    actor_id: str
    alert_investigation_id: str | None = None

    def __post_init__(self):
        if (self.principal_kind not in {"user", "alert"} or not self.actor_id
                or (self.principal_kind == "alert") != bool(self.alert_investigation_id)
                or self.principal_kind == "user" and self.alert_investigation_id is not None):
            raise ValueError("Invalid tool context binding")

@dataclass(frozen=True)
class ToolLimits:
    ttl_seconds: int = GRANT_TTL_SECONDS
    max_calls: int = MAX_GRANT_CALLS
    max_result_bytes: int = MAX_GRANT_RESULT_BYTES
    global_in_flight: int = MAX_GLOBAL_IN_FLIGHT
    grant_in_flight: int = MAX_GRANT_IN_FLIGHT

    def __post_init__(self):
        if any(type(value) is not int or value <= 0 for value in vars(self).values()):
            raise ValueError("Tool budgets must be positive integers")

@dataclass(frozen=True)
class StageSnapshot:
    profile_digest: str | None
    admission_snapshot: dict | None
    runtime_epoch: str | None
    runtime_profile_digest: str | None
    runtime_ready: bool


@dataclass(frozen=True)
class PhaseCheck:
    phase: str
    stage_snapshot: StageSnapshot
    source_check: object
    expected_request_digest: object
    captured_at: float
    captured_monotonic: float
    deadline: float


@dataclass(frozen=True)
class GrantPreparation:
    """Request-local issuance material, never persisted in a Provider binding."""
    stage: StageSnapshot
    providers: dict
    context_digest: str
    request_id: str
    started: float
    deadline: float
    captured_at: float
    captured_monotonic: float
    denial: str | None = None
    phase_check: PhaseCheck | None = None


# Preserve the public values' established import/pickle identity.
ToolPrincipal.__module__ = __package__ + ".tool_access"
ToolContext.__module__ = __package__ + ".tool_access"
ToolContextBinding.__module__ = __package__ + ".tool_access"
ToolLimits.__module__ = __package__ + ".tool_access"
StageSnapshot.__module__ = __package__ + ".tool_access"
PhaseCheck.__module__ = __package__ + ".tool_access"


class _ToolGrants:
    """Complete grant capability; assembled dependencies stay on ToolAccess."""

    def prepare_phase(self, phase, expected, deadline, *, source_check=None):
        """Observe external state before the caller opens a Gateway transaction."""
        started = self._monotonic()
        if (phase not in ('grant_issue', 'tx_a', 'ownership', 'main', 'lookup', 'tx_b', 'dispatch') or
                type(deadline) not in (int, float) or not math.isfinite(deadline) or
                not started < deadline <= started + 12):
            raise ToolAccessError('runtime_state_unknown')
        stage = self.stage_snapshot(deadline=deadline)
        captured, ticks = self._clock(), self._monotonic()
        if ticks >= deadline:
            raise ToolAccessError('runtime_state_unknown')
        return PhaseCheck(phase, stage, source_check, expected, captured, ticks, deadline)

    def check_phase_in(self, conn, check, *, phase, expected, now, monotonic_now):
        if (type(check) is not PhaseCheck or check.phase != phase or
                check.expected_request_digest != expected or
                not all(type(v) in (int, float) and math.isfinite(v) for v in
                        (now, monotonic_now, check.captured_at, check.captured_monotonic, check.deadline)) or
                now < check.captured_at or not check.captured_monotonic <= monotonic_now < check.deadline or
                check.deadline > check.captured_monotonic + 12):
            raise ToolAccessError('runtime_state_unknown')
        self._stage_matches_in(conn, check.stage_snapshot)

    def stage_snapshot(self, *, deadline=None) -> StageSnapshot:
        digest = snapshot = epoch = runtime_digest = None
        ready = False
        if deadline is not None and self._monotonic() >= deadline:
            return StageSnapshot(None, None, None, None, False)
        try:
            budget = {} if deadline is None else {"deadline": deadline, "monotonic": self._monotonic}
            digest, snapshot = self._read_manifest(**budget)
            if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest) or not isinstance(snapshot, dict):
                digest = snapshot = None
        except Exception:
            digest = snapshot = None
        try:
            if deadline is not None and self._monotonic() >= deadline:
                raise TimeoutError("Grant preparation deadline exceeded")
            health = validate("DshRuntimeHealth", self._runtime_health(**budget))
            epoch, runtime_digest, ready = health["runtime_epoch"], health["profile_digest"], health["ready"]
            ready = ready and health["tool_proxy"] not in {"stopped", "disabled"}
        except Exception:
            pass
        return StageSnapshot(digest, snapshot, epoch, runtime_digest, ready)

    def grant_snapshot(self, scope, *, actor_id, request_id, context_digest=None, deadline=None):
        return self._mcp.authorized_snapshot(self._providers.target(scope), actor_id=actor_id,
            request_id=request_id, context_digest=context_digest, deadline=deadline)

    def prepare_grant(self, *, principal, scope, context, issuing_input_id, request_id):
        """Authorize and acquire bounded explicit materials before the caller's transaction."""
        started = self._monotonic()
        deadline = started + 12
        context_digest = _grant_context(principal, scope, context, issuing_input_id, request_id)
        stage = StageSnapshot(None, None, None, None, False)
        providers, denial = {}, None
        try:
            if (context.actor_id != principal.actor_id or context.deployment_target_id != scope.deployment_target_id
                    or context.binding_fingerprint != scope.binding_fingerprint or not context.native_id
                    or not issuing_input_id or not request_id):
                raise ToolAccessError("scope_changed")
            with self._database.connect() as conn:
                current = self._principal_scope_in(conn, principal, scope.deployment_target_id)
                if _grant_context(principal, current, context, issuing_input_id, request_id) != context_digest:
                    raise ToolAccessError("scope_changed")
            phase = self.prepare_phase('grant_issue', None, deadline)
            stage = phase.stage_snapshot
            with self._database.connect() as conn:
                self._stage_matches_in(conn, stage)
            if self._monotonic() < deadline:
                providers = self.grant_snapshot(scope, actor_id=principal.actor_id, request_id=request_id,
                                               context_digest=context_digest, deadline=deadline)
        except (ToolAccessError, ResourceReadError) as exc:
            denial = exc.code
        phase = PhaseCheck('grant_issue', stage,
            None, None,
            self._clock(), self._monotonic(), deadline)
        return GrantPreparation(stage, providers, context_digest, request_id, started, deadline,
                                phase.captured_at, phase.captured_monotonic, denial, phase)

    def issue_grant_in(self, conn, stage: PhaseCheck, *, principal: ToolPrincipal,
                       scope: AuthorizedReadScope, context_kind: str, context_id: str, native_id: str,
                       issuing_input_id: str, tools: tuple[str, ...] | None = None, provider_snapshot=None, runtime_input=None,
                       session_limit: int | None = None, preparation: GrantPreparation | None = None,
                       request_id: str | None = None) -> dict | None:
        return self._issue_grant_in(conn, stage, principal=principal, scope=scope, context_kind=context_kind,
            context_id=context_id, native_id=native_id, issuing_input_id=issuing_input_id, tools=tools,
            provider_snapshot=provider_snapshot, runtime_input=runtime_input, session_limit=session_limit,
            preparation=preparation, request_id=request_id)

    def issue_automation_grant_in(self, conn, *, acquisition_id, context, principal, scope, preparation,
                                  tools, request_id, expires_at, max_calls, max_result_bytes):
        """Gateway-only new read grant; normal published-input admission stays closed."""
        if (not conn.in_transaction or context.automation_acquisition_id != acquisition_id
                or principal.kind != 'alert' or context.context_kind != 'investigation'
                or type(max_calls) is not int or not 1 <= max_calls <= self._limits.max_calls
                or type(max_result_bytes) is not int or not 1 <= max_result_bytes <= self._limits.max_result_bytes
                or type(expires_at) not in (int, float) or not math.isfinite(expires_at)
                or not self._clock() < expires_at <= self._clock()+120):
            raise ToolAccessError('capability_denied')
        return self._issue_grant_in(conn, preparation.phase_check, principal=principal, scope=scope,
            context_kind='investigation', context_id=context.context_id, native_id=context.native_id,
            issuing_input_id=context.input_operation_id, tools=tools, preparation=preparation, request_id=request_id,
            automation=(acquisition_id, expires_at, max_calls, max_result_bytes))

    def _issue_grant_in(self, conn, stage, *, principal, scope, context_kind, context_id, native_id,
                        issuing_input_id, tools=None, provider_snapshot=None, runtime_input=None,
                        session_limit=None, preparation=None, request_id=None, automation=None):
        if session_limit is not None and (type(session_limit) is not int or session_limit <= 0):
            raise ValueError("Session byte budget must be a positive integer")
        # The caller already owns the lock: sample after wait, before any changes.
        now, ticks = self._clock(), self._monotonic()
        phase = stage
        try:
            self.check_phase_in(conn, stage, phase='grant_issue', expected=None, now=now, monotonic_now=ticks)
        except ToolAccessError as exc:
            self._audit_in(conn, principal.actor_id, context_id, 'tool_grant_denied', exc.code, issuing_input_id)
            return None
        stage = stage.stage_snapshot
        context = ToolContext(context_kind, context_id, native_id, principal.actor_id,
                              scope.deployment_target_id, scope.binding_fingerprint,
                              automation_acquisition_id=automation[0] if automation else None)
        source_options = {"purpose": "grant_issue", "request_id": request_id,
            "context_digest": None, "now": datetime.fromtimestamp(now, timezone.utc).isoformat().replace("+00:00", "Z"),
            "actor_id": principal.actor_id}
        if preparation is not None:
            denial = None
            if (type(preparation) is not GrantPreparation or preparation.stage != stage
                    or preparation.phase_check != phase
                    or preparation.request_id != request_id or preparation.context_digest != _grant_context(
                        principal, scope, context, issuing_input_id, request_id)):
                denial = "capability_denied"
            elif (not all(type(v) in (int, float) and math.isfinite(v) for v in (now, ticks,
                    preparation.started, preparation.deadline, preparation.captured_at, preparation.captured_monotonic))
                    or not preparation.started <= preparation.captured_monotonic <= ticks < preparation.deadline
                    or preparation.deadline > preparation.started + 12 or now < preparation.captured_at):
                denial = "runtime_state_unknown"
            elif preparation.denial:
                denial = preparation.denial
            if denial:
                self._audit_in(conn, principal.actor_id, context_id, "tool_grant_denied", denial, issuing_input_id)
                return None
            provider_snapshot = preparation.providers
            source_options["context_digest"] = preparation.context_digest
        session = conn.execute("SELECT * FROM tool_sessions WHERE context_kind=? AND context_id=?",
                               (context_kind, context_id)).fetchone()
        try:
            context_binding = (self._check_context(conn, ToolContext(context_kind, context_id, native_id,
                principal.actor_id, scope.deployment_target_id, scope.binding_fingerprint,
                issuing_input_id, principal, automation[0] if automation else None)) if context_kind == "investigation" else None)
            input_bound = context_binding is not None
            if input_bound and conn.execute("""SELECT 1 FROM tool_grant_authorizations a
                    JOIN tool_grants g ON g.id=a.grant_id JOIN tool_sessions s ON s.id=g.tool_session_id
                    WHERE s.context_kind=? AND s.context_id=? AND g.issuing_input_id=?
                    AND (a.principal_kind<>? OR a.actor_id<>? OR a.alert_investigation_id IS NOT ?
                        OR g.session_hash IS NOT ?)""", (context_kind, context_id, issuing_input_id,
                        principal.kind, principal.actor_id, principal.alert_investigation_id, principal.session_hash)).fetchone():
                raise ToolAccessError("capability_denied")
            if context_binding is None:
                if session is not None and conn.execute("SELECT 1 FROM tool_grant_authorizations a "
                        "JOIN tool_grants g ON g.id=a.grant_id WHERE g.tool_session_id=? AND a.input_bound=1",
                        (session["id"],)).fetchone():
                    raise ToolAccessError("capability_denied")
                context_binding = ToolContextBinding(principal.kind, principal.actor_id, principal.alert_investigation_id)
        except ToolAccessError as exc:
            self._audit_in(conn, principal.actor_id, context_id, "tool_grant_denied", exc.code, issuing_input_id)
            if session is not None and exc.code == "context_inactive":
                self.revoke_session_in(conn, context_kind=context_kind, context_id=context_id, reason="context_ended")
            return None
        if session is not None:
            budget = self.budget_state_in(conn, context_kind=context_kind, context_id=context_id)
            if budget and budget["state"] == "session_budget_exhausted":
                self._audit_in(conn, principal.actor_id, session["id"], "tool_grant_denied",
                               "session_budget_exhausted", issuing_input_id)
                return None
            if session["state"] != "active":
                return None
            reason = None
            if (session["principal_kind"], session["actor_id"], session["alert_investigation_id"]) != (
                    context_binding.principal_kind, context_binding.actor_id, context_binding.alert_investigation_id):
                reason = "principal_changed"
            elif (session["deployment_target_id"], session["binding_fingerprint"]) != (
                    scope.deployment_target_id, scope.binding_fingerprint) or (
                    session["resource_type_revision"], session["environment"]) != (
                    scope.resource_type_revision, scope.environment):
                reason = "scope_changed"
            elif session["native_id"] != native_id:
                reason = "context_ended"
            if reason:
                self.revoke_session_in(conn, context_kind=context_kind, context_id=context_id, reason=reason)
                return None
        try:
            if tools is not None:
                tools = tuple(self._providers.manifest(tools))
            self._stage_matches_in(conn, stage)
            if preparation is not None and runtime_input is not None and (runtime_input.get("operation_id") != issuing_input_id
                    or runtime_input.get("runtime_epoch") != stage.runtime_epoch
                    or runtime_input.get("profile_digest") != stage.profile_digest):
                raise ToolAccessError("runtime_state_unknown")
            current = self._principal_scope_in(conn, principal, scope.deployment_target_id)
            if (current.actor_id != scope.actor_id or current.binding_fingerprint != scope.binding_fingerprint
                    or current.resource_type_revision != scope.resource_type_revision
                    or current.environment != scope.environment):
                raise ToolAccessError("scope_changed")
            if preparation is not None and _grant_context(principal, current, context, issuing_input_id,
                                                         request_id) != preparation.context_digest:
                raise ToolAccessError("scope_changed")
            if context_kind != "investigation":
                self._check_context(conn, context)
            registrations, frozen = (select_in(conn, scope=scope, snapshot=provider_snapshot) if tools is None
                                     else ([self._providers.registration_in(conn, revision) for revision in tools], None))
            if preparation is not None and frozen is None:
                _, frozen = select_in(conn, scope=scope, snapshot=provider_snapshot)
            tools = tuple(item["tool_revision"] for item in registrations)
            if not tools:
                return None
            self._providers.manifest(tools)
            bindings, eligible = {}, []
            for registration in registrations:
                self._providers.registration_scope(registration, scope)
                capability = registration["provider_ref"].get("capability")
                candidate = provider_snapshot.get(capability, {}) if isinstance(provider_snapshot, dict) else {}
                source_check = None
                try:
                    if capability in {"query_metrics","query_logs"} and preparation is None:
                        raise ToolAccessError("integration_unavailable",gap="integration_scope_unverified")
                    if self._providers.is_observation(registration):
                        registration = self._providers.registration_in(conn, registration["tool_revision"])
                        bindings.update(self._providers.observation_bindings_in(conn, scope, registration,
                            frozen=frozen, source_check=source_check, **source_options))
                    else:
                        binding = self._providers.binding_in(conn, stage, registration, scope, frozen=frozen,
                                                            source_check=source_check, **source_options)
                        if binding is not None:
                            bindings[registration["tool_revision"]] = binding
                except ToolAccessError as exc:
                    if (not self._providers.is_observation(registration) and capability not in {"query_metrics", "query_logs"}
                            or exc.code not in {"integration_unavailable", "integration_changed", "verification_changed"}):
                        raise
                    self._audit_in(conn, principal.actor_id, context_id, "tool_grant_denied", exc.code,
                                   issuing_input_id, {"tool_revision": registration["tool_revision"],
                                                      **({"gap": exc.gap} if exc.gap else {})})
                    continue
                eligible.append(registration)
            registrations = eligible
            tools = tuple(item["tool_revision"] for item in registrations)
            if not tools:
                return None
        except (ToolAccessError, ResourceReadError) as exc:
            self._audit_in(conn, principal.actor_id, context_id, "tool_grant_denied", exc.code, issuing_input_id,
                           {"reason": exc.reason} if getattr(exc, "reason", None) else None)
            if session is not None and exc.code in {"scope_changed", "context_inactive"}:
                self.revoke_session_in(conn, context_kind=context_kind, context_id=context_id,
                                       reason="scope_changed" if exc.code == "scope_changed" else "context_ended")
            return None
        now, handle = self._clock(), self._handle_factory()
        expiry = min(now + self._limits.ttl_seconds, automation[1]) if automation else now + self._limits.ttl_seconds
        max_calls = min(self._limits.max_calls, automation[2]) if automation else self._limits.max_calls
        max_bytes = self._providers.grant_bytes(registrations, self._limits.max_result_bytes)
        if automation:
            max_bytes = min(max_bytes, automation[3])
        try:
            grant = bounded_grant({
                "capability": handle, "expires_at": datetime.fromtimestamp(expiry, timezone.utc).isoformat().replace("+00:00", "Z"),
                "tools": [{"name": item["tool_id"], "version": item["version"],
                           "description": item["description"], "input_schema": item["input_schema"]}
                          for item in registrations], "skills": self._skills.dsh_skills_in(
                              conn, scope=self._providers.target(scope), provider_bindings=bindings) if self._skills else [],
                "max_calls": max_calls, "max_result_bytes": max_bytes,
            }, runtime_input=runtime_input)
        except ManifestError as exc:
            self._audit_in(conn, principal.actor_id, context_id, "tool_grant_denied", "tool_set_too_large",
                           issuing_input_id, {"reason": str(exc)})
            if str(exc) == "tool_name_collision":
                raise ToolAccessError("tool_set_too_large") from exc
            return None
        if preparation is not None:
            final_wall, final_ticks = self._clock(), self._monotonic()
            if (not all(type(v) in (int, float) and math.isfinite(v) for v in (final_wall, final_ticks))
                    or not preparation.captured_monotonic <= final_ticks < preparation.deadline
                    or final_wall < preparation.captured_at):
                self._audit_in(conn, principal.actor_id, context_id, "tool_grant_denied", "runtime_state_unknown", issuing_input_id)
                return None
            # Revalidate frozen Integration identities after projection, before rotation.
            source_options["now"] = datetime.fromtimestamp(final_wall, timezone.utc).isoformat().replace("+00:00", "Z")
            try:
                for registration in registrations:
                    capability = registration["provider_ref"].get("capability")
                    if capability in {"query_metrics", "query_logs"}:
                        self._providers.binding_in(conn, stage, registration, scope, frozen=bindings,
                            **source_options)
            except ToolAccessError as exc:
                self._audit_in(conn, principal.actor_id, context_id, "tool_grant_denied", exc.code, issuing_input_id)
                return None
        if session is None:
            session_id = self._id_factory()
            conn.execute("""INSERT INTO tool_sessions (id,context_kind,context_id,native_id,principal_kind,
                         actor_id,alert_investigation_id,deployment_target_id,binding_fingerprint,
                         resource_type_revision,environment,created_at,state)
                         VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'active')""",
                         (session_id, context_kind, context_id, native_id, context_binding.principal_kind, context_binding.actor_id,
                          context_binding.alert_investigation_id, scope.deployment_target_id, scope.binding_fingerprint,
                          scope.resource_type_revision, scope.environment, now))
            self._audit_in(conn, principal.actor_id, session_id, "tool_session_create", "created", issuing_input_id)
        else:
            session_id = session["id"]
        for old in conn.execute("SELECT id FROM tool_grants WHERE tool_session_id=? AND state='active'", (session_id,)).fetchall():
            self._revoke_grant_in(conn, old["id"], "superseded")
        grant_id = self._id_factory()
        conn.execute("""INSERT INTO tool_grants (id,tool_session_id,handle_sha256,issuing_input_id,session_hash,
                     authorizing_binding_ids_json,runtime_epoch,profile_digest,tool_revisions_json,
                     provider_bindings_json,skill_set_json,max_session_result_bytes,max_calls,
                     max_result_bytes,issued_at,expires_at,state)
                     VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'active')""",
                     (grant_id, session_id, _sha(handle), issuing_input_id, principal.session_hash,
                      canonical_json(list(current.authorizing_binding_ids)).decode(), stage.runtime_epoch, stage.profile_digest,
                      canonical_json(list(tools)).decode(), canonical_json(bindings).decode(), canonical_json(grant["skills"]).decode(), session_limit,
                      max_calls, max_bytes,
                      now, expiry))
        conn.execute("""INSERT INTO tool_grant_authorizations
            (grant_id,principal_kind,actor_id,alert_investigation_id,input_bound,automation_acquisition_id) VALUES (?,?,?,?,?,?)""",
            (grant_id, principal.kind, principal.actor_id, principal.alert_investigation_id, int(input_bound), automation[0] if automation else None))
        self._audit_in(conn, principal.actor_id, grant_id, "tool_grant_issue", "issued", issuing_input_id,
                       {"tool_session_id": session_id})
        return grant

    def reject_dispatch_in(self, conn, *, capability: str) -> None:
        row = conn.execute("SELECT id FROM tool_grants WHERE handle_sha256=? AND state='active'",
                           (_sha(capability),)).fetchone()
        if row is not None:
            self._revoke_grant_in(conn, row["id"], "dispatch_rejected")

    def accept_investigation_prefetch_in(self, conn, *, capability, context, principal, scope, fact, evidence, stage):
        """Bootstrap only the input that created this session, in its dispatch Tx.

        Context/acquisition reads use their owners' public Interfaces. This
        method owns the current grant, first-session rule and acceptance audit.
        """
        if not conn.in_transaction or context.context_kind != 'investigation':
            raise ToolAccessError('capability_denied')
        grant = self._grant_in(conn, _sha(capability))
        now = self._clock()
        if (grant is None or grant['state'] != 'active' or grant['session_state'] != 'active'
                or not grant['issued_at'] <= now < grant['expires_at'] or not grant['input_bound']
                or context.principal != principal or context.actor_id != principal.actor_id
                or any(grant[key] != value for key, value in (
                    ('context_kind', context.context_kind), ('context_id', context.context_id),
                    ('native_id', context.native_id), ('issuing_input_id', context.input_operation_id),
                    ('principal_kind', principal.kind), ('actor_id', principal.actor_id),
                    ('session_hash', principal.session_hash), ('alert_investigation_id', principal.alert_investigation_id),
                    ('deployment_target_id', context.deployment_target_id),
                    ('binding_fingerprint', context.binding_fingerprint)))):
            raise ToolAccessError('capability_denied')
        self._check_grant_context_in(conn, grant)
        self._stage_matches_in(conn, stage, grant)
        current = self._principal_scope_in(conn, principal, grant['deployment_target_id'])
        current = self._authorization.revalidate_in(conn, current)
        if (current.identity != scope.identity or current.actor_id != scope.actor_id
                or any(getattr(current, key) != grant[key] or getattr(scope, key) != grant[key]
                       for key in ('deployment_target_id', 'binding_fingerprint', 'resource_type_revision', 'environment'))
                or current.resource_type_revision != 'k8s.deployment@1'):
            raise ToolAccessError('scope_changed')
        # The owner-issued creation record is durable; a new grant on an old
        # session cannot turn an old input/snapshot into a bootstrap source.
        created = conn.execute("""SELECT 1 FROM admin_audit WHERE action='tool_session_create'
            AND target_type='tool_call' AND target_id=? AND request_id=? AND result='created'""",
            (grant['tool_session_id'], context.input_operation_id)).fetchone()
        outcome = self._facts.pin_investigation_prefetch_in(conn, grant=grant, scope=current, fact=fact,
                                                          evidence=evidence, allow_pin=created is not None)
        if outcome == 'conflict':
            self.revoke_session_in(conn, context_kind=context.context_kind,
                                   context_id=context.context_id, reason='scope_changed')
        if outcome != 'retained':
            self._audit_in(conn, principal.actor_id, grant['tool_session_id'], 'tool_prefetch_anchor_accept',
                outcome, context.input_operation_id, {'fact_id': fact['fact_id'], 'command_ref': fact['command_ref']})
        return 'scope_changed' if outcome == 'conflict' else outcome

    def revoke_session_in(self, conn, *, context_kind: str, context_id: str, reason: str) -> None:
        row = conn.execute("SELECT * FROM tool_sessions WHERE context_kind=? AND context_id=?", (context_kind, context_id)).fetchone()
        if row is None or row["state"] == "revoked":
            return
        conn.execute("UPDATE tool_sessions SET state='revoked',revoked_at=?,revoke_reason=? WHERE id=?",
                     (self._clock(), reason, row["id"]))
        for grant in conn.execute("SELECT id FROM tool_grants WHERE tool_session_id=? AND state='active'", (row["id"],)).fetchall():
            self._revoke_grant_in(conn, grant["id"], "session_revoked")
        self._audit_in(conn, row["actor_id"], row["id"], "tool_session_revoke", reason, context_id)

    @staticmethod
    def budget_state_in(conn, *, context_kind, context_id):
        """Project durable denials, never infer exhaustion from time or remaining."""
        grant = conn.execute("SELECT g.* FROM tool_grants g JOIN tool_sessions s ON s.id=g.tool_session_id "
            "WHERE s.context_kind=? AND s.context_id=? ORDER BY g.rowid DESC LIMIT 1",
            (context_kind, context_id)).fetchone()
        if grant is None:
            return None
        denied = {row[0] for row in conn.execute(
            "SELECT c.error_code FROM tool_calls c JOIN tool_grants g ON g.id=c.tool_grant_id "
            "WHERE g.tool_session_id=? AND c.state IN ('failed','withheld') "
            "AND (c.tool_grant_id=? OR c.error_code='session_budget_exhausted')",
            (grant["tool_session_id"], grant["id"]))}
        state = next((code for code in ("session_budget_exhausted", "grant_expired", "budget_exhausted")
                      if code in denied), "available")
        return {"state": state, "calls_used": grant["calls_used"], "max_calls": grant["max_calls"],
                "result_bytes_used": grant["result_bytes_used"], "max_result_bytes": grant["max_result_bytes"]}

    @staticmethod
    def _grant_in(conn, handle_sha256):
        return conn.execute("""SELECT g.*,s.context_kind,s.context_id,s.native_id,a.principal_kind,a.actor_id,
            a.alert_investigation_id,a.input_bound,a.automation_acquisition_id,s.principal_kind AS context_principal_kind,
            s.actor_id AS context_actor_id,s.alert_investigation_id AS context_alert_investigation_id,
            s.deployment_target_id,s.binding_fingerprint,
            s.resource_type_revision,s.environment,s.state AS session_state
            FROM tool_grants g JOIN tool_sessions s ON s.id=g.tool_session_id
            JOIN tool_grant_authorizations a ON a.grant_id=g.id WHERE g.handle_sha256=?""", (handle_sha256,)).fetchone()

    def _check_grant_context_in(self, conn, grant, call=None):
        principal = ToolPrincipal(grant["principal_kind"], grant["actor_id"], grant["session_hash"],
                                  grant["alert_investigation_id"])
        binding = self._check_context(conn, ToolContext(*(grant[key] for key in (
            "context_kind", "context_id", "native_id", "actor_id", "deployment_target_id", "binding_fingerprint")),
            grant["issuing_input_id"], principal, grant["automation_acquisition_id"],
            {k: call[k] for k in ("tool", "tool_version", "arguments", "request_id")} if call is not None else None))
        if binding is None:
            if grant["input_bound"] or conn.execute("SELECT 1 FROM tool_grant_authorizations a "
                    "JOIN tool_grants g ON g.id=a.grant_id WHERE g.tool_session_id=? AND a.input_bound=1",
                    (grant["tool_session_id"],)).fetchone():
                raise ToolAccessError("capability_denied")
            binding = ToolContextBinding(principal.kind, principal.actor_id, principal.alert_investigation_id)
        if (binding.principal_kind, binding.actor_id, binding.alert_investigation_id) != tuple(grant[key] for key in (
                "context_principal_kind", "context_actor_id", "context_alert_investigation_id")):
            raise ToolAccessError("capability_denied")

    def _revoke_grant_in(self, conn, grant_id, reason):
        changed = conn.execute("UPDATE tool_grants SET state='revoked',revoked_at=?,revoke_reason=? WHERE id=? AND state='active'",
                               (self._clock(), reason, grant_id)).rowcount
        if changed:
            self._audit_in(conn, None, grant_id, "tool_grant_revoke", reason, grant_id)

    def _audit_in(self, conn, actor, target_id, action, result, request_id, after=None):
        insert_admin_audit(conn, actor_id=actor, target_type="tool_call", target_id=target_id,
                           action=action, reason="session_scoped_tool_access", before=None, after=after,
                           result=result, request_id=request_id, clock=self._clock)

    @staticmethod
    def _budget_in(conn, grant_id):
        row = conn.execute("SELECT * FROM tool_grants WHERE id=?", (grant_id,)).fetchone()
        return {"calls_remaining": row["max_calls"] - row["calls_used"],
                "result_bytes_remaining": row["max_result_bytes"] - row["result_bytes_used"]}


def _sha(value):
    return hashlib.sha256(value.encode() if isinstance(value, str) else value).hexdigest()


def _grant_context(principal, scope, context, input_id, request_id):
    return _sha(canonical_json({"principal": vars(principal),
        "scope": {k: v for k, v in vars(scope).items() if not k.startswith("_")},
        "context": {key: getattr(context, key) for key in ("context_kind", "context_id", "native_id",
            "actor_id", "deployment_target_id", "binding_fingerprint")},
        "issuing_input_id": input_id, "request_id": request_id,
        **({"automation_acquisition_id": context.automation_acquisition_id} if context.automation_acquisition_id else {})}))
