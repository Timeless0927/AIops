"""One durable, freshly authorized acquisition for a published alert proposal.

ResourceReads and ToolAccess own real delivery. This owner retains their new
receipts, exact association and one-shot admission; it never evaluates policy
conditions, calls a model, creates an input, or grants mutation authority.
"""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3

from aiops.contracts.dsh import canonical_json
from aiops.contracts.governed_action import validate

from . import investigation_automation_evidence_schema as _schema  # noqa: F401
from .gateway_audit import insert_admin_audit
from .investigation_evidence import receipt_evidence_in
from .resource_authorization import ResourceReadError
from .tool_access import ToolContextBinding
from .tool_registry import ToolRegistry, validate_arguments


class AutomationEvidenceError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _require(value, code='evidence_unavailable'):
    if not value:
        raise AutomationEvidenceError(code)


def _text(value, maximum):
    return isinstance(value, str) and 1 <= len(value) <= maximum


def _digest(value):
    return hashlib.sha256(canonical_json(value)).hexdigest()


class InvestigationAutomationEvidence:
    def __init__(self, database, *, investigations, reads, tools, authorization, clock, id_factory,
                 max_result_bytes=96*1024):
        _require(type(max_result_bytes) is int and 1 <= max_result_bytes <= 96*1024, 'invalid_request')
        self.db, self.investigations, self.reads, self.tools = database, investigations, reads, tools
        self.authorization, self.clock, self.id_factory = authorization, clock, id_factory
        self.max_result_bytes = max_result_bytes

    @staticmethod
    def _transaction(conn, now):
        _require(conn.in_transaction, 'transaction_required')
        _require(type(now) in (int, float) and math.isfinite(now), 'invalid_request')

    def _candidate_in(self, conn, candidate, now):
        self._transaction(conn, now)
        _require(isinstance(candidate, dict) and _text(candidate.get('investigation_id'), 200)
            and _text(candidate.get('id'), 200) and type(candidate.get('version')) is int, 'invalid_request')
        current = self.investigations.read_candidate_in(conn, candidate['investigation_id'],
            candidate['id'], candidate['version'], now=now)
        _require(current is not None and current['origin'] == 'alert', 'candidate_unavailable')
        return current

    @staticmethod
    def _claim_in(conn, acquisition_id):
        row = conn.execute('SELECT * FROM investigation_automation_acquisitions WHERE id=?', (acquisition_id,)).fetchone()
        _require(row is not None)
        return row

    def _authorize_in(self, conn, claim, *, now, acquiring=False):
        current = self._candidate_in(conn, json.loads(claim['candidate_json']), now)
        _require(canonical_json(current).decode() == claim['candidate_json'], 'candidate_changed')
        if acquiring:
            _require(claim['started_at'] <= now < claim['expires_at'], 'acquisition_expired')
            _require(conn.execute('SELECT 1 FROM investigation_automation_receipts WHERE acquisition_id=?',
                                 (claim['id'],)).fetchone() is None, 'acquisition_closed')
        scope = self.authorization.authorize_alert_read_in(conn, claim['investigation_id'])
        _require(scope.actor_id == current['principal_id'] and scope.session_hash is None
            and scope.deployment_target_id == current['target_id']
            and scope.binding_fingerprint == current['binding_fingerprint']
            and scope.environment == current['environment'], 'scope_changed')
        return scope

    def check_tool_context_in(self, conn, context):
        """Injected ToolAccess authority seam, never a model admission checker."""
        try:
            claim = self._claim_in(conn, context.automation_acquisition_id)
            scope = self._authorize_in(conn, claim, now=self.clock(), acquiring=True)
            _require(context.context_kind == 'investigation' and context.context_id == claim['investigation_id']
                and context.input_operation_id == claim['input_id'] and context.actor_id == scope.actor_id
                and context.deployment_target_id == scope.deployment_target_id
                and context.binding_fingerprint == scope.binding_fingerprint
                and context.principal.kind == 'alert' and context.principal.actor_id == scope.actor_id
                and context.principal.alert_investigation_id == claim['investigation_id'])
            if context.automation_call is not None:
                call = context.automation_call
                _require(any(spec['tool_revision'] == f"{call['tool']}@{call['tool_version']}"
                    and spec['request_id'] == call['request_id']
                    and canonical_json(spec['arguments']) == canonical_json(call['arguments'])
                    for spec in json.loads(claim['specs_json'])), 'tool_not_allowed')
            # A5's public owner resolves the real input/native/principal association.
            self.investigations.evidence_context_in(conn, claim['investigation_id'], claim['input_id'],
                native_id=context.native_id, scope=scope)
            return ToolContextBinding('alert', scope.actor_id, claim['investigation_id'])
        except (AutomationEvidenceError, ResourceReadError, ValueError, AttributeError, KeyError, TypeError):
            from .tool_access import ToolAccessError
            raise ToolAccessError('capability_denied') from None

    def _audit_in(self, conn, claim, outcome, reason, now):
        insert_admin_audit(conn, actor_id=None, target_type='investigation', target_id=claim['investigation_id'],
            action='automation_evidence', reason=reason, before=None,
            after={'acquisition_id': claim['id'], 'input_id': claim['input_id'], 'outcome': outcome},
            result=outcome, request_id=claim['request_id'], clock=lambda: now)

    def _start(self, candidate, conditions, request_id):
        _require(_text(request_id, 200) and isinstance(conditions, list) and 1 <= len(conditions) <= 8, 'invalid_request')
        with self.db.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            now = self.clock()
            current = self._candidate_in(conn, candidate, now)
            previous = conn.execute('SELECT * FROM investigation_automation_acquisitions '
                'WHERE investigation_id=? AND action_id=? AND version=?',
                (current['investigation_id'], current['id'], current['version'])).fetchone()
            if previous is not None:
                return dict(previous), False
            acquisition_id = self.id_factory()
            _require(_text(acquisition_id, 100), 'invalid_request')
            specs, seen = [], set()
            for condition in conditions:
                evidence = condition.get('evidence') if isinstance(condition, dict) else None
                _require(isinstance(evidence, dict) and set(evidence) == {'tool_revision', 'arguments'}, 'invalid_request')
                registration = ToolRegistry.get_in(conn, evidence['tool_revision'])
                _require(registration['state'] == 'enabled' and registration['risk'] == 'read'
                    and current['resource_type_revision'] in registration['resource_types'], 'tool_not_allowed')
                validate_arguments(registration, evidence['arguments'])
                # Only actual existing Gateway adapters; never generic model-defined tools.
                _require(registration['provider_kind'] == 'builtin' or evidence['tool_revision'] in
                         ('query_metrics@1', 'query_logs@1'), 'tool_not_allowed')
                digest = _digest(evidence)
                if digest not in seen:
                    seen.add(digest)
                    specs.append({**json.loads(canonical_json(evidence)),
                                  'request_id': _digest([acquisition_id, len(specs)])[:32]})
            material = canonical_json(current).decode()
            conn.execute('INSERT INTO investigation_automation_acquisitions '
                '(id,investigation_id,action_id,version,input_id,candidate_json,candidate_digest,specs_json,'
                'request_id,started_at,expires_at,max_calls,max_result_bytes) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (acquisition_id, current['investigation_id'], current['id'], current['version'], current['input_id'],
                 material, _digest(current), canonical_json(specs).decode(), request_id, now, now+120, len(specs), self.max_result_bytes))
            claim = dict(self._claim_in(conn, acquisition_id))
            self._authorize_in(conn, claim, now=now, acquiring=True)
            self._audit_in(conn, claim, 'claimed', 'new_published_acquisition', now)
            return claim, True

    def _record_preflight_in(self, conn, claim, fact):
        now = self.clock()
        scope = self._authorize_in(conn, claim, now=now, acquiring=True)
        self._fact_scope(fact, scope, json.loads(claim['candidate_json']), now, preflight=True)
        step_id = 'preflight:automation:'+claim['id']
        receipt = {'fact_json': canonical_json([fact]).decode(), 'evidence_refs_json': canonical_json([
            {'step_id': step_id, 'input_id': claim['input_id'], 'fact_id': fact['fact_id']}]).decode()}
        # This is the real ResourceReads delivery callback, not a preview receipt.
        receipt_evidence_in(conn, claim['investigation_id'], receipt, now=now)
        conn.execute('INSERT INTO investigation_automation_preflights '
            '(acquisition_id,investigation_id,input_id,step_id,command_ref,fact_id,fact_json,fact_digest) '
            'VALUES(?,?,?,?,?,?,?,?)', (claim['id'], claim['investigation_id'], claim['input_id'], step_id,
                                      fact['command_ref'], fact['fact_id'], canonical_json(fact).decode(), _digest(fact)))

    @staticmethod
    def _fact_scope(fact, scope, candidate, now, *, preflight=False):
        from datetime import datetime
        observed = datetime.fromisoformat(fact['observed_at'])
        _require(observed.utcoffset() is not None and 0 <= now-observed.timestamp() <= 300, 'evidence_stale')
        _require(not fact['gaps'] and fact['binding_fingerprint'] == scope.binding_fingerprint, 'evidence_failed')
        if preflight:
            validate('GovernedPreflightFact', fact)
            _require(fact['target_id'] == scope.deployment_target_id and fact['identity'] == scope.identity
                and fact['environment'] == scope.environment and fact['resource_type_revision'] == scope.resource_type_revision
                and fact['data']['uid'] == candidate['anchor']['metadata']['uid'], 'scope_changed')

    def _material_in(self, conn, claim, now):
        scope = self._authorize_in(conn, claim, now=now)
        preflight = conn.execute('SELECT * FROM investigation_automation_preflights WHERE acquisition_id=?',
                                 (claim['id'],)).fetchone()
        _require(preflight is not None)
        fact = json.loads(preflight['fact_json'])
        _require(_digest(fact) == preflight['fact_digest'])
        self._fact_scope(fact, scope, json.loads(claim['candidate_json']), now, preflight=True)
        facts = self.tools.accepted_automation_facts_in(conn, acquisition_id=claim['id'],
            investigation_id=claim['investigation_id'], input_id=claim['input_id'],
            specs=json.loads(claim['specs_json']), now=now)
        snapshots = [fact]
        refs = [{'step_id': preflight['step_id'], 'input_id': claim['input_id'], 'fact_id': fact['fact_id']}]
        for item in facts:
            self._fact_scope(item['fact'], scope, json.loads(claim['candidate_json']), now)
            snapshots.append(item['fact'])
            refs.append({'step_id': item['step_id'], 'input_id': claim['input_id'], 'fact_id': item['fact']['fact_id']})
        receipt = {'fact_json': canonical_json(snapshots).decode(), 'evidence_refs_json': canonical_json(refs).decode()}
        steps = receipt_evidence_in(conn, claim['investigation_id'], receipt, now=now)
        _require(all(step['state'] == 'succeeded' and step['attempt_started_at'] >= claim['started_at']
                     and step['observed_at'] <= now <= step['expires_at'] for step in steps))
        associations = [{k: item[k] for k in ('evidence', 'call_ref', 'command_ref', 'request_id', 'step_id', 'result_bytes')}
                        for item in facts]
        return {'preflight': fact, 'facts': facts, 'acquisition_id': claim['id'],
                'input_id': claim['input_id'], 'preflight_step_id': preflight['step_id'],
                'receipt': receipt, 'associations': associations,
                'result_bytes': sum(item['result_bytes'] for item in facts)}

    def _finish(self, claim):
        with self.db.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            now = self.clock()
            self._authorize_in(conn, claim, now=now, acquiring=True)
            material = self._material_in(conn, claim, now)
            self._terminal_in(conn, claim, 'accepted', 'owner_delivery_accepted', now, material)
            # Recheck after the audit; commit failure cannot return an accepted receipt.
            self._material_in(conn, claim, self.clock())

    def _terminal_in(self, conn, claim, outcome, reason, now, material=None):
        receipt = material['receipt'] if material else {'fact_json': '[]', 'evidence_refs_json': '[]'}
        conn.execute('INSERT INTO investigation_automation_receipts '
            '(acquisition_id,outcome,reason,fact_json,evidence_refs_json,associations_json,result_bytes,finished_at) '
            'VALUES(?,?,?,?,?,?,?,?)', (claim['id'], outcome, reason[:200], receipt['fact_json'],
                receipt['evidence_refs_json'], canonical_json(material['associations'] if material else []).decode(),
                material['result_bytes'] if material else 0, now))
        self._audit_in(conn, claim, outcome, reason, now)

    def acquire(self, candidate, conditions, *, request_id):
        """One-shot external acquisition. Return only a durable association/status."""
        claim, fresh = self._start(candidate, conditions, request_id)
        if fresh:
            try:
                with self.db.connect() as conn:
                    conn.execute('BEGIN IMMEDIATE')
                    scope = self._authorize_in(conn, claim, now=self.clock(), acquiring=True)
                    context = self.tools.automation_context_in(conn, investigation_id=claim['investigation_id'],
                        input_id=claim['input_id'], acquisition_id=claim['id'])
                self.reads.read_action_preflight(scope, 'automation:'+claim['id'],
                    pre_queue_in=lambda conn: self._pre_queue_in(conn, claim),
                    evidence_context={'investigation_id': claim['investigation_id'], 'input_id': claim['input_id']},
                    record_fact_in=lambda conn, fact: self._record_preflight_in(conn, claim, fact))
                preparation = self.tools.prepare_grant(principal=context.principal, scope=scope, context=context,
                    issuing_input_id=claim['input_id'], request_id=claim['request_id'])
                specs = json.loads(claim['specs_json'])
                with self.db.connect() as conn:
                    conn.execute('BEGIN IMMEDIATE')
                    self._authorize_in(conn, claim, now=self.clock(), acquiring=True)
                    grant = self.tools.issue_automation_grant_in(conn, acquisition_id=claim['id'], context=context,
                        principal=context.principal, scope=scope, preparation=preparation,
                        tools=tuple(dict.fromkeys(spec['tool_revision'] for spec in specs)), request_id=claim['request_id'],
                        expires_at=claim['expires_at'], max_calls=claim['max_calls'], max_result_bytes=claim['max_result_bytes'])
                    _require(grant is not None, 'grant_denied')
                for spec in specs:
                    tool, version = spec['tool_revision'].rsplit('@', 1)
                    self.tools.invoke_automation({'capability': grant['capability'], 'native_id': context.native_id,
                        'input_operation_id': claim['input_id'], 'request_id': spec['request_id'],
                        'tool_call_id': spec['request_id'], 'tool': tool, 'tool_version': int(version),
                        'arguments': spec['arguments']}, acquisition_id=claim['id'],
                        transport_epoch=preparation.stage.runtime_epoch, request_id=claim['request_id'])
                self._finish(claim)
            except Exception as exc:
                with self.db.connect() as conn:
                    conn.execute('BEGIN IMMEDIATE')
                    if conn.execute('SELECT 1 FROM investigation_automation_receipts WHERE acquisition_id=?',
                                    (claim['id'],)).fetchone() is None:
                        unknown = isinstance(exc, (sqlite3.Error, TimeoutError)) or not hasattr(exc, 'code')
                        self._terminal_in(conn, claim, 'unknown' if unknown else 'failed',
                                          getattr(exc, 'code', 'delivery_unknown'), self.clock())
                raise
        with self.db.connect() as conn:
            row = conn.execute('SELECT outcome,reason FROM investigation_automation_receipts WHERE acquisition_id=?',
                               (claim['id'],)).fetchone()
            return {'acquisition_id': claim['id'], 'input_id': claim['input_id'],
                    'status': row['outcome'] if row else 'unknown', 'reason': row['reason'] if row else 'delivery_unknown'}

    def _pre_queue_in(self, conn, claim):
        self._authorize_in(conn, claim, now=self.clock(), acquiring=True)

    def accepted_evidence_in(self, conn, candidate, *, now):
        """Read complete new durable receipts with current authority; no I/O/writes."""
        current = self._candidate_in(conn, candidate, now)
        row = conn.execute('SELECT * FROM investigation_automation_acquisitions '
            'WHERE investigation_id=? AND action_id=? AND version=?',
            (current['investigation_id'], current['id'], current['version'])).fetchone()
        _require(row is not None)
        receipt = conn.execute('SELECT * FROM investigation_automation_receipts WHERE acquisition_id=?',
                               (row['id'],)).fetchone()
        _require(receipt is not None and receipt['outcome'] == 'accepted')
        material = self._material_in(conn, row, now)
        _require(all(receipt[key] == value for key, value in material['receipt'].items())
            and receipt['associations_json'] == canonical_json(material['associations']).decode()
            and receipt['result_bytes'] == material['result_bytes'])
        return material
