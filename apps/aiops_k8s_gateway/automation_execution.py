"""Closed-by-default candidate evaluation; no dispatcher or production wiring.

Acquisition runs outside SQLite transactions. A concrete evidence owner supplies
acquire and transaction-local accepted_evidence_in; receipts are never facts.
Final authorization, quota and execution records belong to Actions.reserve_in.
"""
import json
from contextlib import closing

from aiops.contracts.dsh import canonical_json
from aiops.contracts.governed_action import AUTOMATION_EXECUTION_AVAILABLE, validate

from .gateway_audit import insert_admin_audit
from .gateway_db import register_migrations
from .governed_action_adapters import (
    conditions_met,
    freeze_action,
    instant,
    resource_key,
    timestamp,
)
from .resource_authorization import ResourceAuthorization
from .resource_targets import ResourceTargets
from .tool_registry import ToolRegistry

__all__ = ('AutomationExecution', 'evaluate_conditions', 'resource_key')

# Owned here so importing the unassembled module registers only its schema;
# neither import nor construction starts evaluation or external I/O.
register_migrations(((97, """
CREATE TABLE automation_evaluations (
    investigation_id TEXT NOT NULL REFERENCES investigations(id),
    recommended_action_id TEXT NOT NULL,
    version INTEGER NOT NULL CHECK(typeof(version)='integer' AND version>=1),
    policy_id TEXT REFERENCES remediation_policies(id),
    policy_revision INTEGER,
    policy_approval_id TEXT REFERENCES remediation_policy_approvals(id),
    evidence_gate_revision INTEGER,
    evidence_refs_json TEXT NOT NULL CHECK(json_valid(evidence_refs_json) AND json_type(evidence_refs_json)='array'),
    preflight_fact_ref TEXT,
    execution_id TEXT UNIQUE REFERENCES governed_executions(id),
    outcome TEXT NOT NULL CHECK(outcome IN ('reserved','no_match','ambiguous_policy','conditions_unmet',
        'evidence_failed','limit_exceeded','frozen','busy','denied')),
    reason TEXT NOT NULL CHECK(length(trim(reason))>0),
    request_id TEXT NOT NULL CHECK(length(trim(request_id)) BETWEEN 1 AND 200),
    created_at TEXT NOT NULL,
    PRIMARY KEY(investigation_id,recommended_action_id,version),
    FOREIGN KEY(investigation_id,recommended_action_id,version) REFERENCES recommended_actions(investigation_id,id,version),
    CHECK((outcome='reserved')=(execution_id IS NOT NULL)),
    CHECK((policy_id IS NULL AND policy_revision IS NULL AND policy_approval_id IS NULL)
       OR (policy_id IS NOT NULL AND policy_revision>=1 AND policy_approval_id IS NOT NULL))
);
CREATE TRIGGER automation_evaluations_no_update BEFORE UPDATE ON automation_evaluations
    BEGIN SELECT RAISE(ABORT,'immutable automation evaluation'); END;
CREATE TRIGGER automation_evaluations_no_delete BEFORE DELETE ON automation_evaluations
    BEGIN SELECT RAISE(ABORT,'retained automation evaluation'); END;
CREATE TRIGGER automation_evaluations_no_replace BEFORE INSERT ON automation_evaluations
    WHEN EXISTS(SELECT 1 FROM automation_evaluations WHERE investigation_id=NEW.investigation_id
        AND recommended_action_id=NEW.recommended_action_id AND version=NEW.version)
    BEGIN SELECT RAISE(ABORT,'retained automation evaluation identity'); END;
CREATE TABLE automation_candidate_cursor (
    id INTEGER PRIMARY KEY CHECK(id=1),
    after_event_id INTEGER NOT NULL CHECK(typeof(after_event_id)='integer' AND after_event_id>=0)
);
INSERT INTO automation_candidate_cursor VALUES(1,0);
CREATE TRIGGER automation_cursor_forward BEFORE UPDATE ON automation_candidate_cursor
    WHEN NEW.id!=OLD.id OR NEW.after_event_id<OLD.after_event_id
    BEGIN SELECT RAISE(ABORT,'automation cursor cannot rewind'); END;
CREATE TRIGGER automation_cursor_no_delete BEFORE DELETE ON automation_candidate_cursor
    BEGIN SELECT RAISE(ABORT,'retained automation cursor'); END;
CREATE TRIGGER automation_cursor_no_replace BEFORE INSERT ON automation_candidate_cursor
    WHEN EXISTS(SELECT 1 FROM automation_candidate_cursor WHERE id=NEW.id)
    BEGIN SELECT RAISE(ABORT,'retained automation cursor'); END;
"""),))


class AutomationExecutionError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _require(condition, code):
    if not condition:
        raise AutomationExecutionError(code)


def evaluate_conditions(conditions, facts, *, fingerprint, now, max_age):
    """Pure shared condition semantics; malformed/unaccepted facts fail closed."""
    try:
        timestamp(now)
        canonical_json([conditions, facts])  # Reject non-finite/unserializable observations.
        if any(not {'fact_id', 'observed_at', 'gaps', 'binding_fingerprint', 'data'} <= item['fact'].keys()
               or not isinstance(item['fact']['gaps'], list) for item in facts):
            return False
        return conditions_met(conditions, facts, fingerprint=fingerprint, now=now, max_age=max_age)
    except (KeyError, TypeError, ValueError, OverflowError, AttributeError):
        return False


def _reason(exc):
    return getattr(exc, 'code', str(exc) if str(exc) in ('evidence_failed', 'conditions_unmet') else 'evidence_failed')


def _outcome(reason):
    if reason in ('no_match', 'ambiguous_policy', 'conditions_unmet', 'evidence_failed', 'limit_exceeded'):
        return reason
    if reason in ('resource_frozen', 'manual_disposition_required'):
        return 'frozen'
    return 'denied'


class AutomationExecution:
    def __init__(self, database, *, clock, actions=None, policies=None, list_candidates_in=None,
                 candidate_in=None, evidence=None, acquire_evidence=None, evidence_in=None, id_factory=None):
        # Explicit callback seams remain useful for isolated rule/failure fixtures.
        # Formal wiring binds both operations to the same accepted-evidence owner.
        _require(evidence is None or acquire_evidence is None and evidence_in is None,
                 'conflicting_evidence_dependencies')
        self._database, self._clock = database, clock
        self._actions, self._policies = actions, policies
        self._list_candidates_in, self._candidate_in = list_candidates_in, candidate_in
        self._acquire_evidence = evidence.acquire if evidence is not None else acquire_evidence
        self._evidence_in = evidence.accepted_evidence_in if evidence is not None else evidence_in
        self._id_factory = id_factory

    def _audit(self, conn, reason, request, now, evaluation=None):
        insert_admin_audit(conn, actor_id=None, target_type='automation',
            target_id=evaluation['recommended_action_id'] if evaluation else None,
            action='automation_evaluation', reason=reason, before=None, after=evaluation,
            result='success' if evaluation and evaluation['outcome']=='reserved' else 'denied',
            request_id=request, clock=lambda: now)

    @staticmethod
    def _existing(conn, key):
        row = conn.execute('SELECT * FROM automation_evaluations WHERE investigation_id=? '
                           'AND recommended_action_id=? AND version=?', key).fetchone()
        if row is None:
            return None
        result = dict(row)
        result['evidence_refs_json'] = json.loads(result['evidence_refs_json'])
        return result

    @staticmethod
    def _advance(conn, event_id):
        conn.execute('UPDATE automation_candidate_cursor SET after_event_id=max(after_event_id,?) WHERE id=1',
                     (event_id,))

    def _candidate(self, conn, key, now):
        candidate = self._candidate_in(conn, *key, now=now)
        _require(candidate is not None and candidate['origin']=='alert' and candidate['stale'] is False
                 and candidate['gate_status']=='complete', 'candidate_unavailable')
        _require((candidate['investigation_id'], candidate['id'], candidate['version'])==key, 'candidate_changed')
        return candidate

    def _match(self, conn, candidate, request):
        target = ResourceTargets.read_in(conn, candidate['target_id'])
        _require(target is not None, 'resource_target_unavailable')
        _require(target['environment']==candidate['environment'], 'environment_changed')
        _require(target['resource_type']==candidate['resource_type_revision'], 'resource_type_changed')
        _require(target['binding_id']==candidate['binding_id'] and target['binding_revision']==candidate['binding_revision']
                 and ResourceAuthorization.fingerprint_in(conn, target['target_id'])==candidate['binding_fingerprint'],
                 'binding_changed')
        reference = candidate['action_reference']
        match = self._policies.match_in(conn, {'request_id': request, 'resource_type': target['resource_type'],
            'identity': target['identity'], 'environment': target['environment'], 'service_id': target['service_id'],
            'alert_source': {'source_id': candidate['source_id'], 'auth_revision': candidate['auth_revision']},
            'alertname': candidate['trigger']['alertname'],
            'action': {'tool_revision': reference['action_revision'], 'arguments': reference['arguments']}})
        _require(not isinstance(match, str), match if isinstance(match, str) else 'no_match')
        policy = self._policies.execution_policy_in(conn, match.policy_id, match.revision)
        _require(policy['state']=='enabled', 'policy_not_enabled')
        return target, match, policy

    def _record(self, conn, key, *, match, candidate, material, execution, reason, request, now):
        evaluation = dict(zip(('investigation_id', 'recommended_action_id', 'version'), key))
        evaluation.update(policy_id=match.policy_id if match else None,
            policy_revision=match.revision if match else None, policy_approval_id=match.approval_id if match else None,
            evidence_gate_revision=candidate['gate_revision'] if candidate else None,
            evidence_refs_json=material['refs'] if material else [],
            preflight_fact_ref=material['preflight']['fact_id'] if material else None,
            execution_id=execution['id'] if execution else None,
            outcome='reserved' if execution else _outcome(reason), reason=reason,
            request_id=request, created_at=timestamp(now))
        conn.execute('INSERT INTO automation_evaluations ('+','.join(evaluation)+') VALUES ('
            +','.join('?' for _ in evaluation)+')',
            tuple(canonical_json(value).decode() if isinstance(value, list) else value for value in evaluation.values()))
        self._audit(conn, reason, request, now, evaluation)
        return evaluation

    def _evaluate(self, key, event_id, *, now, request):
        # Matching before acquisition avoids reads for unmatched/ambiguous policy.
        match, candidate, material, execution, failure = None, None, None, None, None
        with closing(self._database.connect()) as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            existing = self._existing(conn, key)
            if existing:
                self._advance(conn, event_id)
                return existing
            try:
                candidate = self._candidate(conn, key, now)
                _, match, policy = self._match(conn, candidate, request)
            except (ValueError, KeyError, TypeError) as exc:
                failure = _reason(exc)
            if failure:
                result = self._record(conn, key, match=match, candidate=candidate, material=None,
                    execution=None, reason=failure, request=request, now=now)
                self._advance(conn, event_id)
                return result
        try:
            # This injected operation must authorize reads and durably accept
            # Evidence through its owners; its return value is never trusted.
            self._acquire_evidence(candidate, policy['content']['conditions'], request_id=request)
        except (ValueError, OSError, TimeoutError) as exc:
            failure = _reason(exc)
        with closing(self._database.connect()) as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            existing = self._existing(conn, key)
            if existing:
                self._advance(conn, event_id)
                return existing
            final_now = self._clock()
            timestamp(final_now)
            try:
                _require(AUTOMATION_EXECUTION_AVAILABLE, 'automation_unavailable')
                current = self._candidate(conn, key, final_now)
                _require(current==candidate, 'candidate_changed')
                target, current_match, current_policy = self._match(conn, current, request)
                _require(current_match==match and current_policy==policy, 'policy_revision_changed')
                if failure:
                    raise AutomationExecutionError(failure)
                accepted = self._evidence_in(conn, current, now=final_now)
                preflight, facts = accepted['preflight'], accepted['facts']
                validate('GovernedPreflightFact', preflight)
                refs = list(dict.fromkeys([preflight['fact_id'], *[item['fact']['fact_id'] for item in facts]]))
                material = {'preflight': preflight, 'refs': refs}
                maximum = policy['content']['evidence_max_age_seconds']
                _require(0 <= final_now-instant(preflight['observed_at']) <= maximum, 'evidence_failed')
                _require(evaluate_conditions(policy['content']['conditions'], facts,
                    fingerprint=candidate['binding_fingerprint'], now=final_now, max_age=maximum), 'conditions_unmet')
                execution_id = self._id_factory('gx')
                registration = ToolRegistry.get_in(conn, current['action_reference']['action_revision'])
                freeze_action(execution_id=execution_id, candidate=current, target=target,
                              preflight=preflight, registration=registration)
                reservation = {'id': execution_id, 'incident_id': current['incident_id'],
                    'incident_cycle': current['cycle_id'], 'investigation_id': key[0], 'recommended_action_id': key[1],
                    'recommended_action_version': key[2], 'evidence_gate_revision': current['gate_revision'],
                    'evidence_refs_json': refs, 'preflight_fact_ref': preflight['fact_id'],
                    'policy_id': match.policy_id, 'policy_revision': match.revision, 'policy_approval_id': match.approval_id}
                execution = self._actions.reserve_in(conn, reservation, request_id=request)
                reason = 'policy_reserved'
            except (ValueError, KeyError, TypeError) as exc:
                reason = _reason(exc)
            result = self._record(conn, key, match=match, candidate=candidate, material=material,
                                  execution=execution, reason=reason, request=request, now=final_now)
            self._advance(conn, event_id)
            return result

    def evaluate_pending(self, *, now, request_id):
        timestamp(now)
        _require(type(request_id) is str and 1<=len(request_id)<=200 and request_id.strip(), 'invalid_request')
        with closing(self._database.connect()) as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            if not AUTOMATION_EXECUTION_AVAILABLE:
                self._audit(conn, 'automation_unavailable', request_id, now)
                return {'reason': 'automation_unavailable', 'evaluations': [], 'after_event_id': None, 'has_more': False}
            _require(all(item is not None for item in (self._actions, self._policies, self._list_candidates_in,
                self._candidate_in, self._acquire_evidence, self._evidence_in, self._id_factory)),
                'execution_dependencies_unavailable')
            cursor = conn.execute('SELECT after_event_id FROM automation_candidate_cursor WHERE id=1').fetchone()[0]
            page = self._list_candidates_in(conn, cursor, 100, now)
        evaluations = []
        previous = cursor
        for event in page['items']:
            event_id = event['event_id']
            _require(type(event_id) is int and event_id>previous, 'invalid_candidate_feed')
            key = (event['investigation_id'], event['id'], event['version'])
            if event['state']=='eligible':
                evaluations.append(self._evaluate(key, event_id, now=now, request=request_id))
            else:
                with closing(self._database.connect()) as conn, conn:
                    conn.execute('BEGIN IMMEDIATE')
                    self._advance(conn, event_id)
            previous = event_id
        _require(page['next_after_event_id']==previous, 'invalid_candidate_feed')
        return {'reason': None, 'evaluations': evaluations, 'after_event_id': previous, 'has_more': page['has_more']}
