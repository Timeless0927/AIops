"""Session-scoped read capabilities; durable authorization around bounded I/O.

Only this Module owns tool sessions, grants and call audit. Context owners and
ResourceAuthorization supply current business facts on the caller's transaction.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
import json
import re
import sqlite3
import threading
import time

from aiops.contracts.dsh import DshContractError, canonical_json, validate
from aiops.contracts.dsh_tool_proxy import (
    ERRORS, TOOL_ERROR_GAPS,
)
from . import investigation_automation_evidence_schema as _automation_schema  # noqa: F401
from . import tool_access_schema as _schema  # noqa: F401 - register owned migration
from .dsh_plugin_registry import DSHPluginRegistry
from .resource_authorization import AuthorizedReadScope, ResourceAuthorization, ResourceReadError
from .resource_reads import ResourceReads, ResourceSnapshotChanged
from .mcp_registry import MCPRegistryError
from .tool_registry import validate_arguments
from .resource_types import ResourceTypes
from .tool_provider_results import provider_request, provider_source, accepted_result
from .tool_facts import ToolFacts
from .observability_reads import PreparedObservation, ObservationReadError
from aiops.contracts.observability_source import digest
from datetime import datetime, timezone
from .tool_builtin_adapters import builtin_adapters
from .tool_provider_policy import ToolAccessError, ToolProviderPolicy, observation_source
from .tool_grants import (
    ToolPrincipal as ToolPrincipal, ToolContext as ToolContext, ToolContextBinding as ToolContextBinding,
    ToolLimits as ToolLimits,
    StageSnapshot as StageSnapshot, GrantPreparation as GrantPreparation, PhaseCheck as PhaseCheck, _ToolGrants, _sha,
)


class ToolAccess(_ToolGrants):
    def __init__(self, database, reads: ResourceReads, registry: DSHPluginRegistry,
                 read_manifest: Callable[..., tuple[str, dict]], runtime_health: Callable[..., dict],
                 context_checks: Mapping[str, Callable[[sqlite3.Connection, ToolContext], ToolContextBinding | None]],
                 *, authorization: ResourceAuthorization, chats, mcp, clock, handle_factory, id_factory, limits: ToolLimits,
                 adapters=None, skills=None, observability_reads=None, monotonic=time.monotonic, acquisition_sink=None):
        self._database, self._authorization, self._registry = database, authorization, registry
        self._providers = ToolProviderPolicy(
            adapters=builtin_adapters(reads) if adapters is None else dict(adapters), mcp=mcp)
        self._mcp, self._skills = mcp, skills
        self._observability = observability_reads
        self._acquisition_sink = acquisition_sink
        self._facts = ToolFacts(database, authorization=authorization, chats=chats, clock=clock,
                                check_context=self._check_context)
        self._read_manifest, self._runtime_health = read_manifest, runtime_health
        self._context_checks = dict(context_checks)
        self._clock, self._handle_factory, self._id_factory, self._limits = clock, handle_factory, id_factory, limits
        self._monotonic = monotonic
        self._capacity_lock = threading.Lock()
        self._in_flight = 0
        self._by_grant = {}

    def invoke(self, call: dict, *, transport_key_id: str, transport_epoch: str, http_request_id: str) -> dict:
        return self._invoke(call, transport_key_id=transport_key_id, transport_epoch=transport_epoch,
                            http_request_id=http_request_id)

    def invoke_automation(self, call, *, acquisition_id, transport_epoch, request_id):
        """Trusted Gateway caller only; never exposed by the Runtime HTTP adapter."""
        return self._invoke(call, transport_key_id='gateway-automation', transport_epoch=transport_epoch,
                            http_request_id=request_id, automation_id=acquisition_id)

    def _invoke(self, call, *, transport_key_id, transport_epoch, http_request_id, automation_id=None):
        acquired = False
        admission_started = False
        call_id = None
        acquisition = None
        try:
            try:
                validate("DshToolCallRequest", call)
            except (DshContractError, TypeError, ValueError):
                self._denied(call, None, "invalid_request", transport_key_id, http_request_id)
                raise ToolAccessError("invalid_request") from None
            call = {**call, "_automation_id": automation_id}
            key = _sha(call["capability"])
            acquired = self._acquire(key)
            if not acquired:
                self._denied(call, None, "tool_busy", transport_key_id, http_request_id)
                raise ToolAccessError("tool_busy")
            deadline = self._monotonic() + 12
            with self._database.connect() as conn:
                conn.execute('BEGIN IMMEDIATE')
                grant = self._grant_in(conn, key)
                if grant is not None and grant['automation_acquisition_id'] != automation_id:
                    raise ToolAccessError('capability_denied')
                if self._acquisition_sink is not None and grant is not None and grant['context_kind'] == 'investigation':
                    if (grant['state'] != 'active' or grant['session_state'] != 'active'
                            or grant['native_id'] != call['native_id'] or grant['runtime_epoch'] != transport_epoch
                            or grant['issuing_input_id'] != call['input_operation_id']):
                        raise ToolAccessError('capability_denied')
                    self._check_grant_context_in(conn, grant, call)
                    if conn.execute('SELECT 1 FROM tool_calls WHERE request_id=?', (call['request_id'],)).fetchone():
                        raise ToolAccessError('request_replayed')
                    source = {'query_metrics': 'prometheus', 'query_logs': 'loki',
                              'get_service_topology': 'topology'}.get(call['tool'], 'k8s')
                    acquisition = self._acquisition_sink.start_in(conn,
                        context_kind=grant['context_kind'], context_id=grant['context_id'], native_id=grant['native_id'],
                        input_id=call['input_operation_id'], attempt_id='tool:'+call['request_id'],
                        tool_revision=_revision(call), source=source, now=self._clock(),
                        grant_context={field: grant[field] for field in (
                            'actor_id', 'deployment_target_id', 'binding_fingerprint', 'session_hash')})
            with self._database.connect() as conn:
                conn.execute('BEGIN IMMEDIATE')
                grant = self._grant_in(conn, key)
                scope = self._authorized_in(conn, None, grant, call, transport_epoch,
                    now=self._clock(), local_only=True)
                if conn.execute('SELECT 1 FROM tool_calls WHERE request_id=?', (call['request_id'],)).fetchone():
                    raise ToolAccessError('request_replayed')
                if grant['calls_used'] >= grant['max_calls']:
                    raise ToolAccessError('budget_exhausted')
                registration = self._providers.registration_in(conn, _revision(call))
                anchor = self._facts.anchor_in(conn, grant['tool_session_id'])
                pinned = conn.execute('SELECT deployment_created_at FROM tool_session_anchors WHERE tool_session_id=?',
                                      (grant['tool_session_id'],)).fetchone()
                created = pinned[0] if pinned else None
                frozen = json.loads(grant['provider_bindings_json'])
                context_digest = self._observation_context(call, grant, scope, anchor)
            observation = self._providers.is_observation(registration)
            plan = None
            if observation:
                if self._observability is None:
                    raise ToolAccessError('integration_unavailable')
                plan = self._observability.prepare(scope, call['tool'], call['arguments'], frozen, created,
                    call['request_id'], anchor=anchor, tool_revision=_revision(call),
                    context_digest=context_digest, deadline=deadline)
            expected_a = digest(json.loads(plan.ownership_request)) if plan is not None else None
            phase_a = self.prepare_phase('tx_a', expected_a, deadline,
                source_check=plan.material if plan is not None else None)
            admission_started = True
            call_id, scope, registration, binding, anchor_path, anchor, created = self._admit(
                call, phase_a, transport_epoch, transport_key_id, http_request_id, plan=plan, acquisition=acquisition)
            phase_q = None if observation else self.prepare_phase('dispatch', None, deadline)
            dispatch_error = None
            def pre_queue(conn, *, phase_check=None, phase='dispatch', expected=None, now=None, monotonic_now=None):
                nonlocal dispatch_error
                current = self._grant_in(conn, key)
                try:
                    self._require_admitted_in(conn, call_id)
                    check = phase_check if observation else phase_q
                    moment = self._clock() if now is None else now
                    ticks = self._monotonic() if monotonic_now is None else monotonic_now
                    self.check_phase_in(conn, check, phase=phase, expected=expected, now=moment, monotonic_now=ticks)
                    self._authorized_in(conn, check.stage_snapshot, current, call, transport_epoch,
                        now=moment, material=check.source_check)
                except ToolAccessError as exc:
                    dispatch_error = exc
                    self._invalidate_in(conn, current, exc.code, call=call)
                    self._end_call_in(conn, call_id, "failed", exc.code)
                    self._denied_in(conn, call, current, exc.code, transport_key_id, http_request_id,
                                    reason=exc.reason, gap=exc.gap, diagnostic=exc.diagnostic)
                    self._fail_acquisition_in(conn, acquisition, exc.code, call_id)
                    return exc.code
                return None
            def record_command(conn, command_id):
                conn.execute("UPDATE tool_calls SET command_ref=?,updated_at=? WHERE id=? AND state='admitted'",
                             (command_id, self._clock(), call_id))
            try:
                if self._providers.is_observation(registration):
                    if self._observability is None:
                        raise ToolAccessError("integration_unavailable")
                    result = self._observability.read(scope, call["tool"], call["arguments"],
                        {registration["tool_id"]: binding[registration["tool_revision"]]},
                        created, call["request_id"], pre_dispatch_in=pre_queue, plan=plan, call_id=call_id,
                        prepare_phase=self.prepare_phase)
                    if type(result) is not PreparedObservation:
                        raise ToolAccessError('integration_unavailable')
                    fact = result.fact
                    self._providers.observation_result(scope, registration, fact, binding)
                    prepared = fact, result.fact_bytes, anchor, result
                else:
                    prepared = self._dispatch_generic(call, scope, registration, binding, anchor_path,
                                                      anchor, pre_queue, record_command)
            except (ResourceReadError, MCPRegistryError, ToolAccessError) as exc:
                if dispatch_error is not None and exc.code == dispatch_error.code:
                    exc = dispatch_error
                return self._read_failure(call_id, call, exc, transport_epoch, transport_key_id, http_request_id, deadline=deadline, acquisition=acquisition)
            observation_result = prepared[3] if len(prepared) == 4 else None
            try:
                phase_b = self.prepare_phase('tx_b', observation_result.expected if observation_result else None, deadline,
                    source_check=plan.material if plan is not None else None)
            except ToolAccessError as exc:
                return self._read_failure(call_id, call, exc, transport_epoch, transport_key_id, http_request_id, deadline=deadline, acquisition=acquisition)
            return self._deliver(call_id, call, phase_b, prepared, transport_epoch, transport_key_id, http_request_id, acquisition=acquisition)
        except (ToolAccessError, ResourceReadError, MCPRegistryError) as exc:
            if acquired and not admission_started:
                self._preparation_denied(call, exc, transport_key_id, http_request_id, acquisition=acquisition)
            elif acquisition is not None:
                with self._database.connect() as conn:
                    conn.execute('BEGIN IMMEDIATE')
                    self._fail_acquisition_in(conn, acquisition, exc.code, call_id)
            raise ToolAccessError(exc.code, gap=getattr(exc, 'gap', None), reason=getattr(exc, 'reason', None)) from None
        except sqlite3.Error:
            raise ToolAccessError("audit_unavailable") from None
        finally:
            if acquired:
                self._release(key)

    def _dispatch_generic(self, call, scope, registration, binding, anchor_path, anchor, pre_queue, record_command):
        request = provider_request(call, scope, registration, anchor=anchor, now=self._clock())
        if registration["provider_kind"] == "builtin":
            adapter = self._providers.adapter(registration)
            raw = adapter.dispatch(scope, request["arguments"], request_id=call["request_id"],
                                   pre_dispatch_in=pre_queue, record_in=record_command)
            fact_id = self._id_factory()
        else:
            with self._database.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                denial = pre_queue(conn)
            if denial:
                raise ResourceReadError(denial, "Provider dispatch denied")
            bound = self._mcp.invoke_bound(binding, request, target=self._providers.target(scope),
                actor_id=scope.actor_id, request_id=call["request_id"], timeout=registration["timeout_seconds"])
            raw, fact_id = bound["result"], self._id_factory()
        return accepted_result(registration, scope, raw, source=provider_source(registration, binding),
                               anchor_path=anchor_path, fact_id=fact_id)

    def _fail_acquisition_in(self, conn, acquisition, code, call_id=None):
        if acquisition is not None:
            self._acquisition_sink.fail_in(conn, acquisition, now=self._clock(), reason=code,
                command_or_call_ref=call_id, skipped=code == 'tool_not_allowed')

    def _preparation_denied(self, call, exc, transport, request_id, *, acquisition=None):
        with self._database.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            grant = self._grant_in(conn, _sha(call['capability']))
            registered = conn.execute('SELECT 1 FROM tool_registrations WHERE tool_revision=?', (_revision(call),)).fetchone()
            replay = conn.execute('SELECT 1 FROM tool_calls WHERE request_id=?', (call['request_id'],)).fetchone()
            if grant is not None and registered and not replay:
                now = self._clock()
                conn.execute('INSERT INTO tool_calls(id,tool_grant_id,request_id,tool_call_id,tool_revision,'
                    'arguments_sha256,transport_key_id,state,error_code,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                    (self._id_factory(),grant['id'],call['request_id'],call['tool_call_id'],_revision(call),
                     _sha(canonical_json(call['arguments'])),transport,'failed',exc.code,now,now))
            self._invalidate_in(conn, grant, exc.code, call=call)
            self._denied_in(conn, call, grant, exc.code, transport, request_id,
                            gap=getattr(exc,'gap',None), reason=getattr(exc,'reason',None),
                            diagnostic=exc.diagnostic if isinstance(exc, (ToolAccessError, ObservationReadError)) else None)
            self._fail_acquisition_in(conn, acquisition, exc.code)

    def verified_fact_refs_in(self, conn, *, context, principal, input_operation_id: str,
                              candidates: Iterable[str]) -> set[str]:
        if not isinstance(input_operation_id, str) or not 1 <= len(input_operation_id) <= 200:
            raise ValueError("An exact input operation is required")
        selected = self._facts.historical_in(conn, context=context, fact_ids=candidates, principal=principal,
                                            reference_input_id=input_operation_id)
        return {ref["fact_id"] for ref in selected["fact_context"]["references"]
                if ref["relation"] == "same_input"}

    def _admit(self, call, stage, epoch, transport, request_id, *, plan=None, acquisition=None):
        error = scope = None
        with self._database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            grant = self._grant_in(conn, _sha(call["capability"]))
            registration = conn.execute("SELECT * FROM tool_registrations WHERE tool_revision=?", (_revision(call),)).fetchone()
            replay = conn.execute("SELECT 1 FROM tool_calls WHERE request_id=?", (call["request_id"],)).fetchone()
            representable = grant is not None and registration is not None and not replay
            try:
                now, ticks = self._clock(), self._monotonic()
                expected = digest(json.loads(plan.ownership_request)) if plan is not None else None
                self.check_phase_in(conn, stage, phase='tx_a', expected=expected, now=now, monotonic_now=ticks)
                self._providers.call_gate(call, grant)
                if replay:
                    raise ToolAccessError("request_replayed")
                scope = self._authorized_in(conn, stage.stage_snapshot, grant, call, epoch,
                                            now=now, material=stage.source_check)
                if grant["calls_used"] >= grant["max_calls"]:
                    raise ToolAccessError("budget_exhausted")
            except ToolAccessError as exc:
                error = exc
                representable = representable and exc.code != "invalid_request"
                self._invalidate_in(conn, grant, exc.code, call=call)
            if error is None:
                registration = self._providers.registration_in(conn, _revision(call))
                binding = json.loads(grant["provider_bindings_json"]).get(_revision(call))
                created = None
                if self._providers.is_observation(registration):
                    binding = self._providers.observation_bindings_in(conn, scope, registration,
                        frozen=json.loads(grant["provider_bindings_json"]),
                        source_check=stage.source_check, purpose='read',
                        request_id=call['request_id'], context_digest=self._observation_context(call, grant, scope,
                            self._facts.anchor_in(conn, grant['tool_session_id'])), now=_utc(now))
                    pinned = conn.execute("SELECT deployment_created_at FROM tool_session_anchors WHERE tool_session_id=?",
                                          (grant["tool_session_id"],)).fetchone()
                    created = pinned[0] if pinned else None
                anchor_path = ResourceTypes.get_in(conn, scope.resource_type_revision)["instance_anchor"]
                anchor = self._facts.anchor_in(conn, grant["tool_session_id"])
            call_id = self._id_factory()
            if representable:
                now = self._clock()
                conn.execute("""INSERT INTO tool_calls (id,tool_grant_id,request_id,tool_call_id,tool_revision,
                    arguments_sha256,transport_key_id,state,error_code,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (call_id, grant["id"], call["request_id"], call["tool_call_id"], _revision(call),
                     _sha(canonical_json(call["arguments"])), transport, "failed" if error else "admitted",
                     error.code if error else None, now, now))
            if error:
                self._denied_in(conn, call, grant, error.code, transport, request_id,
                                reason=error.reason, gap=error.gap, diagnostic=error.diagnostic)
                self._fail_acquisition_in(conn, acquisition, error.code, call_id)
            else:
                conn.execute("UPDATE tool_grants SET calls_used=calls_used+1 WHERE id=?", (grant["id"],))
                self._audit_in(conn, grant["actor_id"], call_id, "tool_call_admit", "authorized", request_id,
                    {"tool_grant_id": grant["id"], "tool_session_id": grant["tool_session_id"],
                     **({'ownership_executed_request_digest':expected} if plan is not None else {})})
        if error:
            raise error
        return call_id, scope, registration, binding, anchor_path, anchor, created

    def _deliver(self, call_id, call, phase, prepared, epoch, transport, request_id, *, acquisition=None):
        tool_fact, payload, anchor = prepared[:3]
        observation = prepared[3] if len(prepared) == 4 else None
        error = None
        with self._database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            grant = self._grant_in(conn, _sha(call["capability"]))
            row = self._require_admitted_in(conn, call_id)
            conn.execute('SAVEPOINT tool_delivery')
            try:
                now, ticks = self._clock(), self._monotonic()
                expected = observation.expected if observation is not None else None
                self.check_phase_in(conn, phase, phase='tx_b', expected=expected, now=now, monotonic_now=ticks)
                scope = self._authorized_in(conn, phase.stage_snapshot, grant, call, epoch,
                                            now=now, material=phase.source_check)
                metadata = self._facts.context_metadata_in(conn, grant["context_kind"], grant["context_id"], grant["actor_id"])
                pinned = self._facts.anchor_in(conn, grant["tool_session_id"])
                if pinned is not None and canonical_json(pinned) != canonical_json(anchor):
                    raise ToolAccessError("scope_changed")
                registration = self._providers.registration_in(conn, _revision(call))
                if self._providers.is_observation(registration):
                    self._providers.observation_result(scope, registration, tool_fact,
                                                      json.loads(grant["provider_bindings_json"]))
                    if type(observation) is not PreparedObservation or payload != canonical_json(tool_fact):
                        raise ToolAccessError('integration_unavailable')
                if registration["provider_kind"] == "builtin":
                    revalidate = getattr(self._providers.adapter(registration), "revalidate_delivery_in", None)
                    if revalidate is not None:
                        revalidate(conn, scope, row["command_ref"])
                size = len(payload)
                used = conn.execute("SELECT coalesce(sum(c.result_bytes),0) FROM tool_calls c "
                    "JOIN tool_grants g ON g.id=c.tool_grant_id WHERE g.tool_session_id=? AND c.state='fetched'",
                    (grant["tool_session_id"],)).fetchone()[0]
                if grant['max_session_result_bytes'] is not None and used + size > grant['max_session_result_bytes']:
                    raise ToolAccessError('session_budget_exhausted')
                if size + grant['result_bytes_used'] > grant['max_result_bytes']:
                    raise ToolAccessError('budget_exhausted')
                if observation is not None:
                    self._observability.accept_in(conn, observation, scope=scope, call_id=call_id,
                                                  request_id=call['request_id'], now=_utc(now))
                self._facts.persist_in(conn, grant, call_id, tool_fact, payload, anchor, metadata)
                conn.execute("UPDATE tool_grants SET result_bytes_used=result_bytes_used+? WHERE id=?", (size, grant['id']))
                conn.execute("UPDATE tool_calls SET state='fetched',fact_id=?,result_bytes=?,updated_at=? WHERE id=?",
                             (tool_fact['fact_id'], size, now, call_id))
                if acquisition is not None:
                    self._acquisition_sink.finish_in(conn, acquisition, now=now, fact=tool_fact, command_or_call_ref=call_id)
                self._audit_in(conn, grant['actor_id'], call_id, 'tool_call_fetched', 'fetched', request_id,
                    dict(fact_id=tool_fact['fact_id'], tool_revision=registration['tool_revision'],
                         source=tool_fact['source'], command_ref=row['command_ref'],
                         **({'read_evidence_digest':observation.acceptance_digest,
                             'expected_executed_request_digests':dict(observation.expected),
                             **({'main_skipped':observation.main_skipped} if observation.main_skipped else {})}
                            if observation is not None else {})))
                final_now = self._clock()
                self.check_phase_in(conn, phase, phase='tx_b', expected=expected,
                                    now=final_now, monotonic_now=self._monotonic())
                self._authorized_in(conn, phase.stage_snapshot, self._grant_in(conn, _sha(call['capability'])),
                                    call, epoch, now=final_now, material=phase.source_check)
            except (ToolAccessError, ResourceReadError) as exc:
                conn.execute('ROLLBACK TO tool_delivery')
                conn.execute('RELEASE tool_delivery')
                if not isinstance(exc, ResourceSnapshotChanged):
                    self._invalidate_in(conn, grant, exc.code, call=call)
                budget_error = exc.code in {'session_budget_exhausted','grant_expired','budget_exhausted'}
                self._end_call_in(conn, call_id, 'failed' if budget_error and exc.code != 'grant_expired' else 'withheld', exc.code)
                self._denied_in(conn, call, grant, exc.code, transport, request_id,
                    gap=getattr(exc,'gap',None), reason=getattr(exc,'reason',None),
                    diagnostic=exc.diagnostic if isinstance(exc, (ToolAccessError, ObservationReadError)) else None)
                self._fail_acquisition_in(conn, acquisition, exc.code, call_id)
                error = ToolAccessError(exc.code if budget_error else 'result_withheld', gap=getattr(exc,'gap',None))
            else:
                conn.execute('RELEASE tool_delivery')
            budget = self._budget_in(conn, grant['id'])
        if error:
            raise error
        return validate('DshToolCallResult', {'status':'fetched', **_result_ids(call), 'fact':tool_fact, 'budget':budget})

    def accepted_facts_in(self, conn, *, context, fact_ids, principal, input_operation_id):
        return self._facts.accepted_in(conn, context=context, fact_ids=fact_ids, principal=principal,
                                       input_operation_id=input_operation_id)

    def accepted_automation_facts_in(self, conn, *, acquisition_id, investigation_id, input_id, specs, now):
        """Current owner-accepted payloads with exact internal call/spec association.

        No dispatch, grant renewal, commit or observation-time refresh occurs.
        The acquisition owner separately verifies its receipt and trusted Steps.
        """
        if not conn.in_transaction or not 1 <= len(specs) <= 8:
            raise ToolAccessError('capability_denied')
        rows = conn.execute("""SELECT c.*,g.issuing_input_id,s.context_id,a.automation_acquisition_id
            FROM tool_calls c JOIN tool_grants g ON g.id=c.tool_grant_id
            JOIN tool_sessions s ON s.id=g.tool_session_id
            JOIN tool_grant_authorizations a ON a.grant_id=g.id
            WHERE a.automation_acquisition_id=? ORDER BY c.created_at,c.id""", (acquisition_id,)).fetchall()
        if len(rows) != len(specs):
            raise ToolAccessError('result_withheld')
        by_request = {row['request_id']: row for row in rows}
        result = []
        for spec in specs:
            row = by_request.get(spec['request_id'])
            if (row is None or row['state'] != 'fetched' or row['issuing_input_id'] != input_id
                    or row['context_id'] != investigation_id or row['tool_revision'] != spec['tool_revision']
                    or row['arguments_sha256'] != _sha(canonical_json(spec['arguments']))):
                raise ToolAccessError('result_withheld')
            accepted = ToolFacts.accepted_evidence_in(conn, investigation_id=investigation_id,
                input_id=input_id, fact_ids=[row['fact_id']], now=now)
            if len(accepted) != 1:
                raise ToolAccessError('result_withheld')
            result.append({'evidence': {k: spec[k] for k in ('tool_revision', 'arguments')},
                'fact': accepted[0]['fact'], 'call_ref': row['id'], 'command_ref': row['command_ref'],
                'request_id': row['request_id'], 'step_id': 'tool:'+row['request_id'],
                'result_bytes': row['result_bytes']})
        return result

    @staticmethod
    def automation_context_in(conn, *, investigation_id, input_id, acquisition_id):
        """Locate the real existing tool session; this does not authorize a read."""
        row = conn.execute("SELECT * FROM tool_sessions WHERE context_kind='investigation' AND context_id=?",
                           (investigation_id,)).fetchone()
        if row is None or row['state'] != 'active' or row['principal_kind'] != 'alert':
            raise ToolAccessError('capability_denied')
        principal = ToolPrincipal('alert', row['actor_id'], alert_investigation_id=investigation_id)
        return ToolContext('investigation', investigation_id, row['native_id'], row['actor_id'],
            row['deployment_target_id'], row['binding_fingerprint'], input_id, principal, acquisition_id)

    def historical_facts_in(self, conn, *, context, fact_ids, principal, reference_input_id):
        return self._facts.historical_in(conn, context=context, fact_ids=fact_ids, principal=principal,
                                         reference_input_id=reference_input_id)

    def purge_expired_payloads(self, now, *, limit=500):
        return self._facts.purge_expired(now, limit=limit)

    def _read_failure(self, call_id, call, exc, epoch, transport, request_id, *, deadline, acquisition=None):
        stage = self.stage_snapshot(deadline=deadline) if isinstance(exc, ResourceSnapshotChanged) else None
        code = ("principal_revoked" if exc.code in {"unauthorized", "not_found", "untrusted_ingress"}
                else exc.code if exc.code in ERRORS else "connector_read_failed")
        if observation_source(_revision(call)) is not None and code == "verification_changed":
            code = "integration_unavailable"
        pending = bool(getattr(exc, "pending", False)) and observation_source(_revision(call)) is None
        gap = getattr(exc, "gap", None)
        gap = gap if gap in TOOL_ERROR_GAPS else None
        with self._database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            grant = self._grant_in(conn, _sha(call["capability"]))
            row = conn.execute("SELECT * FROM tool_calls WHERE id=?", (call_id,)).fetchone()
            if isinstance(exc, ResourceSnapshotChanged):
                try:
                    self._authorized_in(conn, stage, grant, call, epoch, now=self._clock())
                    pinned = self._facts.anchor_in(conn, grant["tool_session_id"])
                    if pinned is not None and canonical_json(pinned) != canonical_json(exc.verified_anchor):
                        raise ToolAccessError("scope_changed")
                except (ToolAccessError, ResourceReadError) as current:
                    exc, code = current, current.code
            withheld = row["command_ref"] is not None and code in {
                "principal_revoked", "scope_changed", "context_inactive", "admission_revoked",
                "stale_epoch", "capability_denied", "runtime_state_unknown", "tool_not_allowed",
            }
            if row["state"] == "admitted":
                if not isinstance(exc, ResourceSnapshotChanged):
                    self._invalidate_in(conn, grant, code, call=call)
                self._end_call_in(conn, call_id, "withheld" if withheld else "pending" if pending else "failed",
                                  None if pending else code)
                if not pending:
                    self._denied_in(conn, call, grant, code, transport, request_id, gap=gap,
                                    reason="read_snapshot_changed" if isinstance(exc, ResourceSnapshotChanged) else getattr(exc, "reason", None),
                                    diagnostic=exc.diagnostic if isinstance(exc, (ToolAccessError, ObservationReadError)) else None)
                else:
                    self._audit_in(conn, grant["actor_id"], call_id, "tool_call_pending", "pending", request_id,
                                   {"command_ref": row["command_ref"]})
            budget = self._budget_in(conn, grant["id"])
            if not pending:
                self._fail_acquisition_in(conn, acquisition, code, call_id)
        if pending:
            return validate("DshToolCallResult", {"status": "pending", **_result_ids(call),
                                                 "command_ref": row["command_ref"], "budget": budget})
        raise ToolAccessError("result_withheld" if withheld else code, gap=gap)

    @staticmethod
    def _observation_context(call, grant, scope, anchor):
        return digest(dict(grant_id=grant['id'], session_id=grant['tool_session_id'],
            request_id=call['request_id'], input_operation_id=call['input_operation_id'],
            native_id=call['native_id'], tool_revision=_revision(call), arguments=call['arguments'],
            binding_fingerprint=scope.binding_fingerprint, anchor=anchor))

    def source_record_denial_in(self, conn, *, record, now, phase_check=None):
        """Revalidate an externally prepared lookup on Registry's transaction; no Runtime I/O."""
        try:
            self.check_phase_in(conn, phase_check, phase='lookup', expected=digest(record['expected_request']),
                                now=now, monotonic_now=self._monotonic())
            row = conn.execute('SELECT c.*,g.handle_sha256 FROM tool_calls c JOIN tool_grants g '
                               'ON g.id=c.tool_grant_id WHERE c.id=?', (record['call_id'],)).fetchone()
            if row is None or row['state'] != 'admitted':
                return 'call_inactive'
            grant = self._grant_in(conn, row['handle_sha256'])
            read = record['read_scope']
            tool, version = row['tool_revision'].rsplit('@', 1)
            call = dict(tool=tool, tool_version=int(version), arguments=read['arguments'],
                request_id=row['request_id'], native_id=grant['native_id'],
                input_operation_id=grant['issuing_input_id'], _automation_id=grant['automation_acquisition_id'])
            if (row['request_id'] != record['record_key']['request_id'] or
                    row['arguments_sha256'] != digest(read['arguments']) or
                    row['tool_revision'] != read['spec']['tool_revision']):
                return 'call_evidence_mismatch'
            self._stage_matches_in(conn, phase_check.stage_snapshot, grant)
            scope = self._authorized_in(conn, None, grant, call, grant['runtime_epoch'],
                                        now=now, local_only=True)
            anchor = self._facts.anchor_in(conn, grant['tool_session_id'])
            if (anchor != read['anchor'] or digest(anchor) != read['spec']['anchor_digest'] or
                    self._providers.target(scope) != read['target'] or
                    self._observation_context(call, grant, scope, anchor) != record['context']['tool_context_digest']):
                return 'scope_changed'
            return None
        except (ToolAccessError, ResourceReadError) as exc:
            return exc.code
        except (KeyError, TypeError, ValueError, AttributeError):
            return 'invalid_record'

    def _authorized_in(self, conn, stage, grant, call, epoch, *, now, material=None, local_only=False):
        self._providers.call_gate(call, grant)
        if grant is not None and grant["automation_acquisition_id"] != call.get("_automation_id"):
            raise ToolAccessError("capability_denied")
        if (grant is None or grant["state"] != "active" or grant["session_state"] != "active"
                or grant["native_id"] != call["native_id"]
                or grant["issuing_input_id"] != call["input_operation_id"]):
            raise ToolAccessError("capability_denied")
        if not local_only:
            self._stage_matches_in(conn, stage, grant)
        if epoch != grant["runtime_epoch"]:
            raise ToolAccessError("stale_epoch")
        self._check_grant_context_in(conn, grant, call)
        principal = ToolPrincipal(grant["principal_kind"], grant["actor_id"], grant["session_hash"], grant["alert_investigation_id"])
        try:
            scope = self._principal_scope_in(conn, principal, grant["deployment_target_id"])
            scope = self._authorization.revalidate_in(conn, scope)
        except ResourceReadError as exc:
            code = "scope_changed" if exc.code == "scope_changed" or (exc.code == "not_found" and
                self._authorization.resource_target_in(conn, grant["deployment_target_id"]) is None) else "principal_revoked"
            raise ToolAccessError(code) from None
        if (scope.binding_fingerprint != grant["binding_fingerprint"]
                or scope.resource_type_revision != grant["resource_type_revision"]
                or scope.environment != grant["environment"]):
            raise ToolAccessError("scope_changed")
        if _revision(call) not in json.loads(grant["tool_revisions_json"]):
            raise ToolAccessError("tool_not_allowed")
        registration = self._providers.registration_in(conn, _revision(call))
        self._providers.registration_scope(registration, scope)
        frozen = json.loads(grant["provider_bindings_json"])
        if self._providers.is_observation(registration):
            check = material
            self._providers.observation_bindings_in(conn, scope, registration, frozen=frozen, source_check=check,
                purpose='read', request_id=call['request_id'], context_digest=self._observation_context(call, grant,
                    scope, self._facts.anchor_in(conn, grant['tool_session_id'])), now=_utc(now), local_identity=local_only)
        elif not local_only:
            self._providers.binding_in(conn, stage, registration, scope, frozen=frozen)
        try:
            validate_arguments(registration, call["arguments"])
        except (ValueError, TypeError, RecursionError):
            raise ToolAccessError("invalid_request", diagnostic=(
                {'stage': "registration_schema", 'predicate': "arguments_rejected", 'field': None}
                if self._providers.is_observation(registration) else None)) from None
        try:
            if self._providers.is_observation(registration):
                validate("DshQueryMetricsInput" if registration["tool_id"] == "query_metrics" else "DshQueryLogsInput",
                         call["arguments"])
        except (ValueError, TypeError, RecursionError):
            raise ToolAccessError("invalid_request", diagnostic=
                {'stage': "input_dto", 'predicate': "arguments_rejected", 'field': None}) from None
        budget = self.budget_state_in(conn, context_kind=grant["context_kind"], context_id=grant["context_id"])
        if budget["state"] == "session_budget_exhausted":
            raise ToolAccessError("session_budget_exhausted")
        if grant["expires_at"] <= now:
            raise ToolAccessError("grant_expired")
        if budget["state"] in {"grant_expired", "budget_exhausted"}:
            raise ToolAccessError(budget["state"])
        return scope

    def _principal_scope_in(self, conn, principal, target_id):
        scope = (self._authorization.authorize_session_hash_in(conn, principal.actor_id, principal.session_hash, target_id)
                 if principal.kind == "user" else self._authorization.authorize_alert_read_in(conn, principal.alert_investigation_id))
        if scope.actor_id != principal.actor_id or scope.deployment_target_id != target_id:
            raise ToolAccessError("scope_changed")
        return scope

    def _stage_matches_in(self, conn, stage, grant=None):
        if (not stage.runtime_ready or stage.runtime_epoch is None or stage.profile_digest is None
                or stage.runtime_profile_digest is None or stage.admission_snapshot is None
                or stage.profile_digest != stage.runtime_profile_digest):
            raise ToolAccessError("runtime_state_unknown")
        if grant is not None and stage.runtime_epoch != grant["runtime_epoch"]:
            raise ToolAccessError("stale_epoch")
        if grant is not None and stage.profile_digest != grant["profile_digest"]:
            raise ToolAccessError("admission_revoked")
        try:
            if self._registry.revalidate_admission_in(conn, stage.admission_snapshot) != stage.admission_snapshot:
                raise ValueError("Changed admission")
        except (ValueError, TypeError, KeyError):
            raise ToolAccessError("admission_revoked") from None

    def _check_context(self, conn, context: ToolContext):
        try:
            kind = "investigation_automation" if context.automation_acquisition_id else context.context_kind
            binding = self._context_checks[kind](conn, context)
            if binding is not None and (type(binding) is not ToolContextBinding
                    or context.context_kind != "investigation" or type(context.principal) is not ToolPrincipal
                    or context.actor_id != context.principal.actor_id
                    or binding.principal_kind == "alert" and binding.alert_investigation_id != context.context_id
                    or not isinstance(context.input_operation_id, str)
                    or not 1 <= len(context.input_operation_id) <= 200):
                raise ToolAccessError("capability_denied")
            return binding
        except ToolAccessError as exc:
            if exc.code in {"context_inactive", "capability_denied"}:
                raise
            raise ToolAccessError("runtime_state_unknown") from None
        except Exception:
            raise ToolAccessError("runtime_state_unknown") from None

    def _invalidate_in(self, conn, grant, code, *, call=None):
        if grant is None:
            return
        frozen = json.loads(grant["provider_bindings_json"]).get(_revision(call), {}) if call is not None else {}
        if (call is not None and (observation_source(_revision(call)) is not None
                or frozen.get("capability") in {"query_metrics", "query_logs"})
                and code in {"integration_unavailable", "integration_changed", "verification_changed"}):
            return
        session_reason = {"context_inactive": "context_ended", "scope_changed": "scope_changed"}.get(code)
        if session_reason:
            self.revoke_session_in(conn, context_kind=grant["context_kind"], context_id=grant["context_id"], reason=session_reason)
        else:
            reason = {"stale_epoch": "runtime_epoch_changed", "principal_revoked": "principal_revoked",
                      "admission_revoked": "admission_revoked", "tool_not_allowed": "admission_revoked",
                      "integration_changed": "admission_revoked", "verification_changed": "admission_revoked",
                      "integration_unavailable": "admission_revoked"}.get(code)
            if reason:
                self._revoke_grant_in(conn, grant["id"], reason)

    def _denied(self, call, grant, code, transport, request_id):
        with self._database.connect() as conn:
            self._denied_in(conn, call, grant, code, transport, request_id)

    def _denied_in(self, conn, call, grant, code, transport, request_id, *, gap=None, reason=None, diagnostic=None):
        after = {"transport_key_id": transport}
        if diagnostic is not None:
            after["diagnostic"] = diagnostic
        if gap in TOOL_ERROR_GAPS:
            after["gap"] = gap
        if reason is not None:
            after["reason"] = reason
        if isinstance(call, dict) and grant is not None:
            row = conn.execute("SELECT id,command_ref FROM tool_calls WHERE tool_grant_id=? AND request_id=?",
                               (grant["id"], call.get("request_id"))).fetchone()
            if row is not None:
                after.update(tool_call_id=row["id"], command_ref=row["command_ref"])
        if grant is not None:
            after.update(tool_grant_id=grant["id"], tool_session_id=grant["tool_session_id"])
        if isinstance(call, dict) and isinstance(call.get("tool"), str) and re.fullmatch(r"[a-z][a-z0-9_]{0,99}", call["tool"]):
            after["tool"] = call["tool"]
            after["tool_revision"] = _revision(call) if type(call.get("tool_version")) is int else call["tool"]
            if code == "tool_not_allowed" and reason is None:
                registered = conn.execute("SELECT 1 FROM tool_registrations WHERE tool_revision=?",
                                          (after["tool_revision"],)).fetchone()
                try:
                    listed = grant is not None and after["tool_revision"] in json.loads(grant["tool_revisions_json"])
                except (TypeError, ValueError):
                    listed = False
                after["reason"] = "not_allowed" if registered and listed else "unregistered"
        self._audit_in(conn, grant["actor_id"] if grant else None, None, "tool_call_denied", code, request_id, after)

    @staticmethod
    def _require_admitted_in(conn, call_id):
        row = conn.execute("SELECT * FROM tool_calls WHERE id=? AND state='admitted'", (call_id,)).fetchone()
        if row is None:
            raise ToolAccessError("capability_denied")
        return row

    def _end_call_in(self, conn, call_id, state, code):
        conn.execute("UPDATE tool_calls SET state=?,error_code=?,updated_at=? WHERE id=? AND state='admitted'",
                     (state, code, self._clock(), call_id))

    def _acquire(self, key):
        with self._capacity_lock:
            if self._in_flight >= self._limits.global_in_flight or self._by_grant.get(key, 0) >= self._limits.grant_in_flight:
                return False
            self._in_flight += 1
            self._by_grant[key] = self._by_grant.get(key, 0) + 1
            return True

    def _release(self, key):
        with self._capacity_lock:
            self._in_flight -= 1
            self._by_grant[key] -= 1
            if not self._by_grant[key]:
                del self._by_grant[key]


def _revision(call):
    return f"{call['tool']}@{call['tool_version']}"


def _utc(now):
    return datetime.fromtimestamp(now, timezone.utc).isoformat().replace('+00:00', 'Z')


def _result_ids(call):
    return {key: call[key] for key in ("request_id", "tool_call_id")}
