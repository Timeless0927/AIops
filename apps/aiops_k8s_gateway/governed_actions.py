"""Gateway-owned action aggregate, single-use grants and conservative disposition.

External owners enter through transaction readers and Command callbacks.
Missing acceptance, policy, outcome or cessation readers fail closed.
"""
import json
import sqlite3
from contextlib import closing, contextmanager

from aiops.contracts.dsh import DshContractError
from aiops.contracts.governed_action import (
    AUTOMATION_EXECUTION_AVAILABLE,
    SCHEMAS,
    action_hash,
    validate,
)
from aiops.domain.identity import AuthSession

from . import governed_action_schema  # noqa: F401 - owned migration registration
from .gateway_audit import insert_admin_audit
from .gateway_sessions import GatewaySessions
from .governed_action_adapters import (
    conditions_met,
    digest,
    freeze_action,
    instant,
    resource_key,
    timestamp,
)
from .resource_authorization import ResourceAuthorization, ResourceReadError
from .resource_targets import ResourceTargets
from .tool_registry import ToolRegistry


class GovernedActionError(ValueError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _require(condition, code='governed_record_invalid'):
    if not condition:
        raise GovernedActionError(code)


def _text(value):
    if type(value) is not str or not 1 <= len(value) <= 200 or not value.strip():
        raise GovernedActionError('invalid_request')
    return value


def _dto(name, row):
    _require(row is not None)
    value = dict(row)
    for key, schema in SCHEMAS[name]['properties'].items():
        schema = schema.get('oneOf', [schema])[0]
        if schema.get('type') in ('object', 'array') and value.get(key) is not None:
            value[key] = json.loads(value[key])
    return validate(name, value)


@contextmanager
def _atomic(conn):
    conn.execute('SAVEPOINT governed_reservation')
    try:
        yield
    except BaseException:
        conn.execute('ROLLBACK TO governed_reservation')
        conn.execute('RELEASE governed_reservation')
        raise
    conn.execute('RELEASE governed_reservation')


class GovernedActions:
    def __init__(self, database, *, authorize_resource_read_in, session_is_current_in,
                 user_active_in, clock, policies=None, commands=None, enrollments=None,
                 authorities=None, candidate_in=None, evidence_in=None,
                 outcome_reader=None, id_factory=None):
        self._database = database
        self._authorize_resource_read_in = authorize_resource_read_in
        self._session_is_current_in = session_is_current_in
        self._user_active_in = user_active_in
        self._clock = clock
        self._policies, self._commands = policies, commands
        self._enrollments, self._authorities = enrollments, authorities
        self._candidate_in, self._evidence_in = candidate_in, evidence_in
        self._outcome_reader, self._id_factory = outcome_reader, id_factory

    @contextmanager
    def _read(self, session):
        try:
            with closing(self._database.connect()) as conn, conn:
                conn.execute('BEGIN')
                if (not isinstance(session, AuthSession)
                        or not self._session_is_current_in(conn, session, now=self._clock())
                        or not self._user_active_in(conn, session.actor.actor_id)):
                    raise GovernedActionError('unauthorized')
                yield conn
        except (DshContractError, sqlite3.Error, KeyError, TypeError, ValueError,
                RecursionError, OverflowError) as exc:
            if isinstance(exc, GovernedActionError):
                raise
            raise GovernedActionError('governed_record_invalid') from exc

    def _visible(self, conn, session, target_id):
        try:
            self._authorize_resource_read_in(conn, session, target_id)
            return True
        except ResourceReadError as exc:
            if exc.code == 'unauthorized':
                raise GovernedActionError('unauthorized') from exc
            if exc.code in ('not_found', 'scope_changed', 'resource_target_not_found', 'resource_type_unavailable'):
                return False
            raise GovernedActionError('governed_record_invalid') from exc

    def get(self, execution_id, *, session):
        execution_id = _text(execution_id)
        with self._read(session) as conn:
            row = conn.execute('SELECT id,target_id FROM governed_executions WHERE id=?', (execution_id,)).fetchone()
            if row is None or not self._visible(conn, session, row['target_id']):
                raise GovernedActionError('not_found')
            return self._aggregate(conn, execution_id)

    def list(self, *, session, kind='executions', incident_id=None, policy_id=None):
        if kind not in ('executions', 'resource_freezes', 'manual_gates'):
            raise GovernedActionError('invalid_request')
        if kind != 'executions' and (incident_id is not None or policy_id is not None):
            raise GovernedActionError('invalid_request')
        filters, args = [], []
        for key, value in (('incident_id', incident_id), ('policy_id', policy_id)):
            if value is not None:
                filters.append(f'{key}=?')
                args.append(_text(value))
        with self._read(session) as conn:
            if kind == 'executions':
                query = 'SELECT id,target_id FROM governed_executions'
                if filters:
                    query += ' WHERE ' + ' AND '.join(filters)
                rows = conn.execute(query+' ORDER BY id', args).fetchall()
            else:
                table, link = ('governed_resource_freezes', 'execution_id') if kind == 'resource_freezes' else ('governed_manual_gates', 'failed_execution_id')
                rows = conn.execute(f'SELECT t.id,e.target_id,e.id AS execution_id FROM {table} t '
                                    f'JOIN governed_executions e ON e.id=t.{link} ORDER BY t.id').fetchall()
            result = []
            for row in rows:
                # No JSON decode or linked-record validation until current visibility.
                if not self._visible(conn, session, row['target_id']):
                    continue
                aggregate = self._aggregate(conn, row['id'] if kind == 'executions' else row['execution_id'])
                if kind == 'executions':
                    result.append(aggregate)
                else:
                    matches = [item for item in aggregate[kind] if item['id'] == row['id']]
                    _require(len(matches) == 1)
                    result.append(matches[0])
            return result

    @staticmethod
    def _aggregate(conn, execution_id):
        execution = _dto('GovernedExecution', conn.execute('SELECT * FROM governed_executions WHERE id=?', (execution_id,)).fetchone())
        approval = _dto('GovernedApproval', conn.execute('SELECT * FROM governed_approvals WHERE execution_id=?', (execution_id,)).fetchone())
        grant = _dto('GovernedGrant', conn.execute('SELECT * FROM governed_execution_grants WHERE execution_id=?', (execution_id,)).fetchone())
        events = [_dto('GovernedEvent', row) for row in conn.execute('SELECT * FROM governed_execution_events WHERE execution_id=? ORDER BY seq', (execution_id,))]
        freezes = [_dto('ResourceFreeze', row) for row in conn.execute('SELECT * FROM governed_resource_freezes WHERE execution_id=? ORDER BY id', (execution_id,))]
        checks = [_dto('OutcomeCheck', row) for row in conn.execute('SELECT * FROM governed_outcome_checks WHERE execution_id=? ORDER BY id', (execution_id,))]
        gates = [_dto('ManualDispositionGate', row) for row in conn.execute('SELECT * FROM governed_manual_gates WHERE failed_execution_id=? ORDER BY id', (execution_id,))]
        dispositions = [_dto('OutcomeDisposition', row) for row in conn.execute('SELECT * FROM governed_dispositions WHERE execution_id=?', (execution_id,))]
        frozen = execution['frozen_action_json']
        _require(execution['id'] == approval['execution_id'] == grant['execution_id'])
        _require(execution['approval_id'] == approval['id'] == grant['approval_id'])
        for key in ('policy_id', 'policy_revision', 'policy_approval_id', 'action_hash',
                    'recommended_action_id', 'recommended_action_version', 'evidence_gate_revision', 'evidence_refs_json'):
            _require(execution[key] == approval[key])
        _require(execution['action_hash'] == grant['action_hash'])
        _require(execution['connector_id'] == grant['connector_id'])
        _require(grant['cluster_id'] == frozen['target']['identity']['cluster_id'])
        _require(execution['target_id'] == frozen['target']['target_id'])
        _require(len(events) == execution['seq'])
        for seq, event in enumerate(events, 1):
            _require(event['seq'] == seq and event['execution_id'] == execution_id)
            _require(event['before_status'] == (events[seq-2]['after_status'] if seq > 1 else None))
            _require(seq != 1 or event['after_status'] == 'reserved')
            refs = event['refs_json']
            for key in ('policy_id', 'policy_revision', 'policy_approval_id', 'action_hash',
                        'recommended_action_id', 'recommended_action_version', 'evidence_gate_revision', 'evidence_refs_json', 'preflight_fact_ref'):
                _require(refs[key] == execution[key])
            _require(refs['grant_id'] in (None, grant['id']))
            _require(refs['command_id'] in (None, execution['command_id']))
        _require(events[-1]['after_status'] == execution['status'])
        for record in freezes + gates:
            _require(record['resource_key'] == execution['resource_key'])
        for check in checks:
            _require(check['action_hash'] == execution['action_hash'] and check['command_id'] == execution['command_id'])
            _require(check['cessation_json']['grant_id'] == grant['id'])
        _require(len(dispositions) <= 1)
        disposition = dispositions[0] if dispositions else None
        _require(execution['disposition_id'] == (disposition['id'] if disposition else None))
        if disposition:
            selected = [c for c in checks if c['id'] == disposition['outcome_check_id']]
            _require(len(selected) == 1)
            check = selected[0]
            _require(check['content_hash'] == disposition['outcome_check_hash'])
            _require(check['cessation_json']['status'] == 'proven')
            _require(check['cessation_json']['proof_refs'] == disposition['cessation_proof_refs_json'])
        return {'execution': execution, 'approval': approval, 'grant': grant, 'events': events,
                'resource_freezes': freezes, 'outcome_checks': checks, 'disposition': disposition,
                'manual_gates': gates}

    def _id(self, prefix):
        _require(self._id_factory is not None, 'execution_dependencies_unavailable')
        return _text(self._id_factory(prefix))

    @contextmanager
    def _transaction(self):
        with closing(self._database.connect()) as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            yield conn

    @contextmanager
    def _user_transaction(self, session, request, target):
        try:
            with self._transaction() as conn:
                yield conn
        except ValueError as exc:
            with self._transaction() as conn:
                actor = None
                if (isinstance(session, AuthSession)
                        and self._session_is_current_in(conn, session, now=self._clock())
                        and self._user_active_in(conn, session.actor.actor_id)):
                    actor = session.actor.actor_id
                insert_admin_audit(conn, actor_id=actor, target_type='governed-action', target_id=target,
                    action='governed_disposition_denied', reason=getattr(exc, 'code', 'invalid_request'),
                    before=None, after=None, result='denied', request_id=_text(request), clock=self._clock)
            raise

    @staticmethod
    def _insert(conn, table, schema, value):
        validate(schema, value)
        keys = list(value)
        conn.execute(f'INSERT INTO {table} ({",".join(keys)}) VALUES ({",".join("?" for _ in keys)})',
                     tuple(json.dumps(v, sort_keys=True, separators=(',', ':')) if isinstance(v, (dict, list))
                           else v for v in value.values()))

    def _audit(self, conn, execution, reason, request, actor=None, fresh=None):
        insert_admin_audit(conn, actor_id=actor, target_type='governed-action', target_id=execution['id'],
            action='governed_action', reason=reason, before=None,
            after={'status': execution['status'], 'seq': execution['seq'], 'action_hash': execution['action_hash'],
                   'fresh_auth_ref': fresh}, result='success', request_id=_text(request), clock=self._clock)

    def _event(self, conn, execution, kind, reason, request, *, now, status=None, actor=None,
               authority=(), fresh=None, **updates):
        old = execution['status']
        seq = execution['seq'] + 1
        updates.update(seq=seq, status=status or old)
        if 'quota_anchor_at' in updates:
            updates['quota_anchor_at'] = max((execution['quota_anchor_at'], updates['quota_anchor_at']), key=instant)
        current = {**execution, **updates}
        grant = conn.execute('SELECT id FROM governed_execution_grants WHERE execution_id=?', (execution['id'],)).fetchone()
        if not authority:
            # System terminal/denial events retain historical attribution; this
            # never substitutes for the explicit live checks before mutation.
            approval = conn.execute('SELECT approver_authority_ids_json FROM governed_approvals WHERE execution_id=?',
                                    (execution['id'],)).fetchone()
            authority = json.loads(approval[0])
        refs = {key: current[key] for key in ('policy_id', 'policy_revision', 'policy_approval_id',
            'recommended_action_id', 'recommended_action_version', 'evidence_gate_revision', 'evidence_refs_json',
            'action_hash', 'preflight_fact_ref', 'command_id')}
        refs.update(grant_id=grant['id'], lease_id=None,
                    current_environment=(ResourceTargets.read_in(conn, current['target_id'])['environment']
                                         if actor else current['frozen_action_json']['environment']),
                    authority_ids_json=list(authority),
                    post_check_refs=[], disposition_ref=current['disposition_id'],
                    denial_reason=reason if kind in ('revoked', 'expired') else None)
        self._insert(conn, 'governed_execution_events', 'GovernedEvent', {
            'execution_id': current['id'], 'seq': seq, 'event_type': kind,
            'before_status': old if seq > 1 else None, 'after_status': current['status'],
            'request_id': _text(request), 'actor_type': 'user' if actor else 'system', 'actor_id': actor,
            'reason': reason, 'created_at': timestamp(now), 'refs_json': refs})
        validate('GovernedExecution', current)
        if seq > 1:
            changed = conn.execute('UPDATE governed_executions SET '+','.join(key+'=?' for key in updates)
                +' WHERE id=? AND seq=?', (*updates.values(), execution['id'], execution['seq'])).rowcount
            _require(changed == 1, 'execution_changed')
        self._audit(conn, current, reason, request, actor, fresh)
        return current

    @staticmethod
    def resolution_blockers_in(conn, incident_id):
        """Closed automation still owns historical execution/disposition blockers."""
        _require(conn.in_transaction, 'transaction_required')
        for table in ('governed_executions', 'governed_outcome_checks', 'governed_manual_gates',
                      'governed_resource_freezes', 'governed_dispositions', 'governed_execution_grants'):
            conn.execute(f'SELECT * FROM {table} LIMIT 0')
        blockers = []
        for row in conn.execute('SELECT id FROM governed_executions WHERE incident_id=?', (incident_id,)).fetchall():
            aggregate = GovernedActions._aggregate(conn, row['id'])
            execution, grant = aggregate['execution'], aggregate['grant']
            status = execution['status']
            if execution['command_id'] is not None:
                command = conn.execute('SELECT status,result_json FROM connector_commands WHERE id=?',
                                       (execution['command_id'],)).fetchone()
                if command is None or command['status'] not in {'succeeded', 'failed', 'rejected'}:
                    blockers.append({'owner': 'governed_command', 'id': row['id'], 'reason': 'command_unverified'})
                elif status == 'succeeded':
                    result = json.loads(command['result_json']) if command['result_json'] else {}
                    checks = result.get('execution', {}).get('post_checks', [])
                    if not checks or any(item.get('status') != 'succeeded' for item in checks):
                        blockers.append({'owner': 'governed_post_check', 'id': row['id'], 'reason': 'post_check_unverified'})
            if status not in {'succeeded', 'failed', 'rejected', 'post_check_failed', 'revoked', 'cancelled', 'expired'}:
                blockers.append({'owner': 'governed_execution', 'id': row['id'], 'reason': status})
            if execution['slot_released_at'] is None:
                blockers.append({'owner': 'governed_execution', 'id': row['id'], 'reason': 'slot_unreleased'})
            if grant['consumed_at'] is None and grant['revoked_at'] is None:
                blockers.append({'owner': 'governed_grant', 'id': grant['id'], 'reason': 'grant_live'})
            for record in aggregate['manual_gates']:
                if record['resolved_at'] is None:
                    blockers.append({'owner': 'governed_manual_gate', 'id': record['id'], 'reason': 'manual_gate_open'})
            for record in aggregate['resource_freezes']:
                if record['released_at'] is None:
                    blockers.append({'owner': 'governed_freeze', 'id': record['id'], 'reason': 'freeze_unreleased'})
            if status in {'failed', 'rejected', 'post_check_failed'} and aggregate['disposition'] is None:
                blockers.append({'owner': 'governed_disposition', 'id': row['id'], 'reason': 'disposition_required'})
            for check in aggregate['outcome_checks']:
                if aggregate['disposition'] is None and check['cessation_json']['status'] != 'proven':
                    blockers.append({'owner': 'governed_outcome_check', 'id': check['id'], 'reason': 'cessation_unproven'})
        return blockers

    @staticmethod
    def active_lock_in(conn, resource_key):
        return conn.execute("SELECT id FROM governed_executions WHERE resource_key=? AND slot_released_at IS NULL "
            "AND status IN ('reserved','dispatched','started','unknown_outcome','effect_observed') LIMIT 1",
            (resource_key,)).fetchone() is not None

    @staticmethod
    def usage_in(conn, *, resource_key, policy_id, since):
        threshold = instant(since)
        rows = conn.execute('SELECT resource_key,policy_id,quota_anchor_at,slot_released_at,status FROM governed_executions').fetchall()
        active = lambda row: row['slot_released_at'] is None and row['status'] in (
            'reserved', 'dispatched', 'started', 'unknown_outcome', 'effect_observed')
        counted = [row for row in rows if active(row) or instant(row['quota_anchor_at']) >= threshold]
        return {'resource': sum(row['resource_key'] == resource_key for row in counted),
                'policy': sum(row['policy_id'] == policy_id for row in counted), 'global': len(counted),
                'concurrent': sum(active(row) for row in rows)}

    def _unblocked(self, conn, key):
        _require(conn.execute('SELECT 1 FROM governed_resource_freezes WHERE resource_key=? AND released_at IS NULL',
                             (key,)).fetchone() is None, 'resource_frozen')
        _require(conn.execute('SELECT 1 FROM governed_manual_gates WHERE resource_key=? AND resolved_at IS NULL',
                             (key,)).fetchone() is None, 'manual_disposition_required')

    def _target(self, conn, frozen):
        target = ResourceTargets.read_in(conn, frozen['target']['target_id'])
        _require(target is not None, 'resource_target_unavailable')
        _require(target['resource_type'] == frozen['resource_type_revision'], 'resource_type_changed')
        _require(target['identity'] == frozen['target']['identity'], 'binding_changed')
        _require(ResourceAuthorization.fingerprint_in(conn, target['target_id']) == frozen['binding_fingerprint'],
                 'binding_changed')
        return target

    def _authority(self, conn, target, actor):
        _require(self._authorities is not None and self._user_active_in(conn, actor), 'authority_revoked')
        identity = target['identity']
        ids = self._authorities.matching_ids_in(conn, actor_id=actor, environment=target['environment'],
            cluster_id=identity['cluster_id'], targets=[{'api_version': 'apps/v1', 'kind': identity['workload_kind'],
                'namespace': identity['namespace'], 'name': identity['workload_name']}])
        _require(bool(ids), 'authority_revoked')
        return ids

    def _context(self, conn, reservation, now, request):
        incident = conn.execute('SELECT status FROM incidents WHERE id=?', (reservation['incident_id'],)).fetchone()
        _require(incident is not None and incident['status'] == 'active', 'incident_resolved')
        _require(AUTOMATION_EXECUTION_AVAILABLE, 'automation_unavailable')
        _require(all(item is not None for item in (self._enrollments, self._policies, self._commands,
            self._candidate_in, self._evidence_in)), 'execution_dependencies_unavailable')
        candidate = self._candidate_in(conn, reservation['investigation_id'], reservation['recommended_action_id'],
                                       reservation['recommended_action_version'], now=now)
        _require(candidate is not None and candidate['origin'] == 'alert' and not candidate['stale']
                 and candidate['gate_status'] == 'complete', 'evidence_stale')
        _require(candidate['incident_id'] == reservation['incident_id']
                 and candidate['cycle_id'] == reservation['incident_cycle']
                 and candidate['gate_revision'] == reservation['evidence_gate_revision'], 'evidence_stale')
        material = self._evidence_in(conn, candidate, now=now)
        preflight, facts = material['preflight'], material['facts']
        _require(preflight['fact_id'] == reservation['preflight_fact_ref'], 'evidence_stale')
        refs = list(dict.fromkeys([preflight['fact_id'], *[item['fact']['fact_id'] for item in facts]]))
        _require(refs == reservation['evidence_refs_json'], 'evidence_stale')
        target = ResourceTargets.read_in(conn, candidate['target_id'])
        _require(target is not None, 'resource_target_unavailable')
        _require(target['resource_type'] == candidate['resource_type_revision'], 'resource_type_changed')
        _require(target['environment'] == candidate['environment'], 'environment_changed')
        _require(target['binding_id'] == candidate['binding_id'] and target['binding_revision'] == candidate['binding_revision']
                 and ResourceAuthorization.fingerprint_in(conn, target['target_id']) == candidate['binding_fingerprint'], 'binding_changed')
        identity = target['identity']
        self._enrollments.require_mutation_enabled_in(conn, identity['cluster_id'])
        connector = self._enrollments.execution_connector_in(conn, identity['cluster_id'])
        self._enrollments.require_available_connector_in(conn, identity['cluster_id'], now=now,
            connector_id=connector, capability='execute_governed_action')
        registration = ToolRegistry.get_in(conn, candidate['action_reference']['action_revision'])
        _require(registration['state'] == 'enabled' and registration['risk'] == 'mutate', 'action_unavailable')
        outcome = ToolRegistry.get_in(conn, registration['governed_action']['outcome_query'])
        _require(outcome['state'] == 'approved' and outcome['risk'] == 'read', 'outcome_tool_not_grantable')
        frozen = freeze_action(execution_id=reservation['id'], candidate=candidate, target=target,
                               preflight=preflight, registration=registration)
        if 'frozen_action_json' in reservation:
            _require(frozen == reservation['frozen_action_json'], 'stale_action')
        policy = self._policies.execution_policy_in(conn, reservation['policy_id'], reservation['policy_revision'])
        _require(isinstance(policy, dict) and policy['state'] == 'enabled', 'policy_not_enabled')
        approval = self._policies.current_approval_in(conn, reservation['policy_id'], reservation['policy_revision'])
        _require(isinstance(approval, dict), approval if isinstance(approval, str) else 'policy_approval_missing')
        _require(approval['id'] == reservation['policy_approval_id'] and approval['content_hash'] == policy['content_hash'], 'policy_revision_changed')
        _require(policy['policy_id'] == reservation['policy_id'] and policy['revision'] == reservation['policy_revision'],
                 'policy_revision_changed')
        match = self._policies.match_in(conn, {'request_id': request, 'resource_type': target['resource_type'],
            'identity': identity, 'environment': target['environment'], 'service_id': target['service_id'],
            'alert_source': {'source_id': candidate['source_id'], 'auth_revision': candidate['auth_revision']},
            'alertname': candidate['trigger']['alertname'], 'action': {
                'tool_revision': frozen['action_revision'], 'arguments': frozen['arguments']}})
        _require(not isinstance(match, str), match if isinstance(match, str) else 'no_match')
        _require((match.policy_id, match.revision, match.approval_id) == tuple(reservation[k] for k in
            ('policy_id', 'policy_revision', 'policy_approval_id')), 'policy_revision_changed')
        content = policy['content']
        _require(content['target_selector']['environment'] == target['environment'], 'environment_changed')
        ids = self._authority(conn, target, approval['approver_id'])
        max_age = content['evidence_max_age_seconds']
        _require(0 <= now - instant(preflight['observed_at']) <= max_age, 'evidence_stale')
        _require(conditions_met(content['conditions'], facts, fingerprint=frozen['binding_fingerprint'], now=now,
                                max_age=max_age), 'conditions_unmet')
        self._unblocked(conn, resource_key(identity))
        return frozen, candidate, policy, approval, connector, ids

    def reserve_in(self, conn, reservation, *, request_id):
        _require(conn.in_transaction, 'transaction_required')
        try:
            with _atomic(conn):
                now = self._clock()
                frozen, candidate, policy, approved, connector, ids = self._context(conn, reservation, now, request_id)
                key = resource_key(frozen['target']['identity'])
                trigger = digest([reservation['policy_id'], candidate['incident_id'], candidate['cycle_id'], key,
                                  frozen['action_revision'].rsplit('@', 1)[0]])
                _require(conn.execute('SELECT 1 FROM governed_approvals WHERE trigger_key=?', (trigger,)).fetchone() is None, 'duplicate')
                limits = policy['content']['limits']
                for window, maximum, counter in ((1800, 1, 'resource'), (3600, 3, 'global'),
                        (limits['per_resource']['window_seconds'], limits['per_resource']['max'], 'resource'),
                        (limits['per_policy']['window_seconds'], limits['per_policy']['max'], 'policy')):
                    usage = self.usage_in(conn, resource_key=key, policy_id=reservation['policy_id'], since=timestamp(now-window))
                    _require(usage[counter] < maximum and usage['concurrent'] < 1, 'limit_exceeded')
                stamp, approval_id, grant_id = timestamp(now), self._id('ga'), self._id('gg')
                shared = {k: reservation[k] for k in ('policy_id', 'policy_revision', 'policy_approval_id',
                    'recommended_action_id', 'recommended_action_version', 'evidence_gate_revision', 'evidence_refs_json')}
                execution = {**shared, **{k: reservation[k] for k in ('id', 'incident_id', 'incident_cycle',
                    'investigation_id', 'preflight_fact_ref')}, 'approval_id': approval_id, 'resource_key': key,
                    'target_id': frozen['target']['target_id'], 'frozen_action_json': frozen, 'action_hash': action_hash(frozen),
                    'connector_id': connector, 'command_id': None, 'status': 'reserved', 'seq': 1,
                    'reserved_at': stamp, 'dispatched_at': None, 'started_at': None, 'execution_expires_at': None,
                    'quota_anchor_at': stamp, 'slot_released_at': None, 'disposition_id': None}
                self._insert(conn, 'governed_approvals', 'GovernedApproval', {**shared, 'id': approval_id,
                    'execution_id': execution['id'], 'approval_source': 'preapproved_policy',
                    'approver_id': approved['approver_id'], 'approver_authority_ids_json': ids,
                    'initiator_type': 'alert', 'initiator_id': candidate['principal_id'], 'initiator_user_id': None,
                    'action_hash': execution['action_hash'], 'trigger_key': trigger, 'created_at': stamp,
                    'policy_content_hash': approved['content_hash']})
                self._insert(conn, 'governed_executions', 'GovernedExecution', execution)
                self._insert(conn, 'governed_execution_grants', 'GovernedGrant', {'id': grant_id,
                    'execution_id': execution['id'], 'approval_id': approval_id, 'action_hash': execution['action_hash'],
                    'connector_id': connector, 'cluster_id': frozen['target']['identity']['cluster_id'], 'issued_at': stamp,
                    'expires_at': timestamp(now+60), 'consumed_at': None, 'revoked_at': None, 'revoke_reason': None})
                self._event(conn, {**execution, 'seq': 0}, 'reserved', 'policy_reserved', request_id, now=now, authority=ids)
                return execution

        except ValueError as exc:
            # The caller owns the evaluation transaction: catch this denial and
            # commit its evaluation together with this audit, or roll both back.
            insert_admin_audit(conn, actor_id=None, target_type='governed-action',
                target_id=reservation.get('id'), action='governed_reservation_denied',
                reason=getattr(exc, 'code', 'invalid_request'), before=None, after=None,
                result='denied', request_id=_text(request_id), clock=self._clock)
            raise

    def dispatch_next(self, connector_id, cluster_id, *, request_id):
        with self._transaction() as conn:
            row = conn.execute("SELECT e.* FROM governed_executions e JOIN governed_execution_grants g "
                "ON g.execution_id=e.id WHERE e.status='reserved' AND e.connector_id=? AND g.cluster_id=? "
                "ORDER BY e.reserved_at,e.id LIMIT 1", (connector_id, cluster_id)).fetchone()
            if row is None:
                return None
            execution = _dto('GovernedExecution', row)
            grant = _dto('GovernedGrant', conn.execute('SELECT * FROM governed_execution_grants WHERE execution_id=?', (execution['id'],)).fetchone())
            now = self._clock()
            try:
                _require(AUTOMATION_EXECUTION_AVAILABLE, 'automation_unavailable')
                _require(instant(grant['expires_at']) > instant(timestamp(now)), 'execution_grant_expired')
                frozen, _, _, _, current, ids = self._context(conn, execution, now, request_id)
                _require(current == connector_id and frozen['target']['identity']['cluster_id'] == cluster_id, 'binding_changed')
            except (ValueError, KeyError, TypeError) as exc:
                reason = getattr(exc, 'code', str(exc) if str(exc) == 'evidence_failed' else 'execution_dependencies_unavailable')
                conn.execute('UPDATE governed_execution_grants SET revoked_at=?,revoke_reason=? WHERE id=? '
                    'AND consumed_at IS NULL AND revoked_at IS NULL', (timestamp(now), reason, grant['id']))
                self._event(conn, execution, 'revoked', reason, request_id, now=now,
                    status='expired' if reason == 'execution_grant_expired' else 'revoked',
                    quota_anchor_at=timestamp(now), slot_released_at=timestamp(now))
                return None
            changed = conn.execute('UPDATE governed_execution_grants SET consumed_at=? WHERE id=? AND execution_id=? '
                'AND action_hash=? AND expires_at=? AND consumed_at IS NULL AND revoked_at IS NULL',
                (timestamp(now), grant['id'], execution['id'], action_hash(frozen), grant['expires_at'])).rowcount
            _require(changed == 1, 'execution_changed')
            command = self._commands.lease_mutation_in(conn, command_id=self._id('gc'), connector_id=connector_id,
                cluster_id=cluster_id, namespace=frozen['target']['identity']['namespace'],
                parameters={'action': frozen, 'grant': {'id': grant['id'], 'execution_id': execution['id'],
                    'action_hash': execution['action_hash']}}, grant_id=grant['id'],
                grant_expires_at=float(instant(grant['expires_at'])), action_hash=execution['action_hash'],
                now=now, action='execute_governed_action')
            self._event(conn, execution, 'dispatched', 'policy_dispatched', request_id, now=now, status='dispatched',
                command_id=command['id'], dispatched_at=timestamp(now), quota_anchor_at=timestamp(now), authority=ids)
            return command

    @staticmethod
    def _execution(conn, *, execution_id=None, command_id=None):
        key, value = ('id', execution_id) if execution_id is not None else ('command_id', command_id)
        row = conn.execute(f'SELECT * FROM governed_executions WHERE {key}=?', (value,)).fetchone()
        _require(row is not None, 'not_found')
        return _dto('GovernedExecution', row)

    def record_started_in(self, conn, command_id, now):
        execution = self._execution(conn, command_id=command_id)
        _require(conn.in_transaction and execution['status'] == 'dispatched', 'execution_changed')
        _, _, _, _, connector, ids = self._context(conn, execution, now, 'start:'+command_id)
        _require(connector == execution['connector_id'], 'binding_changed')
        deadline = now + execution['frozen_action_json']['execution_timeout_seconds']
        self._event(conn, execution, 'started', 'connector_started', 'start:'+command_id, now=now, status='started',
            started_at=timestamp(now), execution_expires_at=timestamp(deadline), quota_anchor_at=timestamp(now), authority=ids)
        return deadline

    def _failed(self, conn, execution, status, reason, request, now):
        first = conn.execute('SELECT 1 FROM governed_manual_gates WHERE failed_execution_id=?', (execution['id'],)).fetchone() is None
        if first:
            self._insert(conn, 'governed_resource_freezes', 'ResourceFreeze', {'id': self._id('gf'),
                'resource_key': execution['resource_key'], 'execution_id': execution['id'], 'reason': status,
                'created_at': timestamp(now), **{k: None for k in ('released_at', 'released_by', 'fresh_auth_ref',
                                                               'release_reason', 'idempotency_key')}})
            self._insert(conn, 'governed_manual_gates', 'ManualDispositionGate', {'id': self._id('gm'),
                'resource_key': execution['resource_key'], 'failed_execution_id': execution['id'], 'reason': status,
                'opened_at': timestamp(now), **{k: None for k in ('resolved_at', 'resolved_by', 'fresh_auth_ref',
                'authority_ids_json', 'current_environment', 'new_approval_ref', 'completed_disposition_ref',
                'immutable_refs_hash', 'resolution_reason', 'idempotency_key')}})
            _require(self._policies is not None, 'execution_dependencies_unavailable')
            self._policies.disable_after_failure_in(conn, policy_id=execution['policy_id'], execution_id=execution['id'],
                reason='failure_budget_exhausted', now=now)
        updates = {'quota_anchor_at': timestamp(now)}
        if status not in ('unknown_outcome', 'effect_observed') and execution['slot_released_at'] is None:
            updates['slot_released_at'] = timestamp(now)
        return self._event(conn, execution, status, reason, request, now=now, status=status, **updates)

    def record_result_in(self, conn, command_id, result, now):
        _require(conn.in_transaction, 'transaction_required')
        execution = self._execution(conn, command_id=command_id)
        _require(execution['status'] in ('started', 'unknown_outcome', 'effect_observed'), 'execution_changed')
        # Called only inside Command's validated terminal/journal transaction.
        status = 'post_check_failed' if result.get('error_code') == 'post_check_failed' else result['status']
        _require(status in ('succeeded', 'failed', 'rejected', 'post_check_failed'), 'invalid_command_result')
        if status == 'succeeded':
            updates = {'quota_anchor_at': timestamp(now)}
            if execution['slot_released_at'] is None:
                updates['slot_released_at'] = timestamp(now)
            self._event(conn, execution, 'result', 'trusted_terminal', 'result:'+command_id, now=now, status=status, **updates)
        else:
            self._failed(conn, execution, status, result.get('error_code') or status, 'result:'+command_id, now)

    def reconcile_transport_failures(self, *, now, request_id):
        _require(self._commands is not None, 'execution_dependencies_unavailable')
        timestamp(now)
        self._commands.reconcile_unknown_outcomes(request_id=request_id)
        # Command's claim seam opens BEGIN IMMEDIATE itself, then leaves ownership here.
        with closing(self._database.connect()) as conn, conn:
            candidates = [(row['command_id'], row['status']) for row in conn.execute(
                "SELECT command_id,status FROM governed_executions WHERE status IN ('dispatched','started')")]
            failures = self._commands.claim_transport_failures_in(conn, candidates, now=now)
            for command, reason in failures:
                execution = self._execution(conn, command_id=command)
                if execution['status'] not in ('dispatched', 'started'):
                    continue
                self._failed(conn, execution, 'unknown_outcome' if reason == 'execution_outcome_unknown' else 'rejected',
                             reason, request_id, now)
            expired = conn.execute("SELECT e.*,g.expires_at AS grant_expiry FROM governed_executions e JOIN governed_execution_grants g "
                "ON g.execution_id=e.id WHERE e.status='reserved'").fetchall()
            expired = [dict(row) for row in expired if instant(row['grant_expiry']) <= instant(timestamp(now))]
            for row in expired:
                row.pop('grant_expiry')
                execution = _dto('GovernedExecution', row)
                conn.execute("UPDATE governed_execution_grants SET revoked_at=?,revoke_reason='execution_grant_expired' "
                    'WHERE execution_id=? AND consumed_at IS NULL AND revoked_at IS NULL', (timestamp(now), execution['id']))
                self._event(conn, execution, 'expired', 'execution_grant_expired', request_id, now=now, status='expired',
                            quota_anchor_at=timestamp(now), slot_released_at=timestamp(now))
            return len(failures) + len(expired)

    def _operator(self, conn, execution, session, now):
        _require(isinstance(session, AuthSession)
                 and self._session_is_current_in(conn, session, now=now)
                 and self._user_active_in(conn, session.actor.actor_id), 'unauthorized')
        fresh = GatewaySessions.fresh_auth_reference_in(conn, session, now=now)
        _require(fresh is not None, 'fresh_auth_required')
        target = self._target(conn, execution['frozen_action_json'])
        return session.actor.actor_id, fresh, self._authority(conn, target, session.actor.actor_id)

    @staticmethod
    def _replay(conn, actor, key, operation, execution, reason):
        _text(key)
        _require(type(reason) is str and 0 < len(reason.strip()) <= 1000, 'invalid_request')
        rows = conn.execute("SELECT * FROM governed_execution_events WHERE actor_id=? AND request_id=?",
                            (actor, 'idempotency:'+digest([actor, key]))).fetchall()
        if not rows:
            return False
        _require(len(rows) == 1 and rows[0]['execution_id'] == execution['id']
                 and rows[0]['event_type'] == operation and rows[0]['reason'] == reason, 'idempotency_conflict')
        return True

    def cancel(self, execution_id, *, session, reason, idempotency_key, request_id):
        with self._user_transaction(session, request_id, execution_id) as conn:
            execution = self._execution(conn, execution_id=execution_id)
            now = self._clock()
            actor, fresh, ids = self._operator(conn, execution, session, now)
            if self._replay(conn, actor, idempotency_key, 'cancelled', execution, reason):
                return self._aggregate(conn, execution_id)
            _require(execution['status'] == 'reserved', 'execution_in_flight')
            changed = conn.execute('UPDATE governed_execution_grants SET revoked_at=?,revoke_reason=? '
                'WHERE execution_id=? AND consumed_at IS NULL AND revoked_at IS NULL',
                (timestamp(now), 'cancelled', execution_id)).rowcount
            _require(changed == 1, 'execution_in_flight')
            self._event(conn, execution, 'cancelled', reason, 'idempotency:'+digest([actor, idempotency_key]), now=now,
                status='cancelled', actor=actor, authority=ids, fresh=fresh,
                slot_released_at=timestamp(now), quota_anchor_at=timestamp(now))
            self._audit(conn, {**execution, 'status': 'cancelled'}, reason, request_id, actor, fresh)
            return self._aggregate(conn, execution_id)

    def release_freeze(self, freeze_id, *, session, reason, idempotency_key, request_id):
        with self._user_transaction(session, request_id, freeze_id) as conn:
            row = conn.execute('SELECT * FROM governed_resource_freezes WHERE id=?', (freeze_id,)).fetchone()
            _require(row is not None, 'not_found')
            execution = self._execution(conn, execution_id=row['execution_id'])
            now = self._clock()
            actor, fresh, ids = self._operator(conn, execution, session, now)
            operation = 'freeze_released:'+freeze_id
            if self._replay(conn, actor, idempotency_key, operation, execution, reason):
                return _dto('ResourceFreeze', row)
            _require(row['released_at'] is None, 'freeze_already_released')
            conn.execute('UPDATE governed_resource_freezes SET released_at=?,released_by=?,fresh_auth_ref=?, '
                'release_reason=?,idempotency_key=? WHERE id=? AND released_at IS NULL',
                (timestamp(now), actor, fresh, reason, idempotency_key, freeze_id))
            self._event(conn, execution, operation, reason, 'idempotency:'+digest([actor, idempotency_key]), now=now,
                        actor=actor, authority=ids, fresh=fresh)
            self._audit(conn, execution, reason, request_id, actor, fresh)
            return _dto('ResourceFreeze', conn.execute('SELECT * FROM governed_resource_freezes WHERE id=?', (freeze_id,)).fetchone())

    @staticmethod
    def _outcome_registration(conn, execution):
        frozen = execution['frozen_action_json']
        registration = ToolRegistry.get_in(conn, frozen['action_revision'])
        spec = registration.get('governed_action')
        _require(spec is not None and registration['risk'] == 'mutate'
                 and registration['state'] == 'enabled', 'action_unavailable')
        outcome = ToolRegistry.get_in(conn, spec['outcome_query'])
        _require(outcome['state'] == 'approved' and outcome['risk'] == 'read'
                 and outcome['provider_kind'] == 'builtin'
                 and outcome['provider_ref'] == {'adapter': 'k8s.restart_outcome', 'adapter_version': 1},
                 'outcome_tool_not_grantable')

    def check_outcome(self, execution_id, *, session, reason, idempotency_key, request_id):
        # No write transaction spans external I/O; authorization is repeated after it.
        with self._user_transaction(session, request_id, execution_id) as conn:
            execution = self._execution(conn, execution_id=execution_id)
            actor, _, _ = self._operator(conn, execution, session, self._clock())
            if self._replay(conn, actor, idempotency_key, 'outcome_checked', execution, reason):
                return self._existing_check(conn, execution_id, actor, idempotency_key)
            _require(execution['status'] in ('unknown_outcome', 'effect_observed'), 'outcome_not_unknown')
            self._outcome_registration(conn, execution)
            _require(self._outcome_reader is not None, 'outcome_query_unavailable')
            scope = self._authorize_resource_read_in(conn, session, execution['target_id'])
        observed = self._outcome_reader(execution, authorized_scope=scope, request_id=request_id)
        with self._user_transaction(session, request_id, execution_id) as conn:
            current = self._execution(conn, execution_id=execution_id)
            now = self._clock()
            actor, fresh, ids = self._operator(conn, current, session, now)
            current_scope = self._authorize_resource_read_in(conn, session, current['target_id'])
            _require(current_scope.identity == scope.identity
                     and current_scope.environment == scope.environment
                     and current_scope.binding_fingerprint == scope.binding_fingerprint, 'binding_changed')
            if self._replay(conn, actor, idempotency_key, 'outcome_checked', current, reason):
                return self._existing_check(conn, execution_id, actor, idempotency_key)
            _require(current['status'] in ('unknown_outcome', 'effect_observed')
                     and current['seq'] == execution['seq'], 'execution_changed')
            self._outcome_registration(conn, current)
            frozen = current['frozen_action_json']
            _require(observed['execution_id'] == execution_id and observed['command_id'] == current['command_id']
                     and observed['action_hash'] == current['action_hash']
                     and observed['target_id'] == current['target_id']
                     and observed['binding_fingerprint'] == frozen['binding_fingerprint']
                     and 0 <= now-instant(observed['observed_at']) <= 300, 'invalid_outcome_observation')
            effect = (observed['uid'] == frozen['target']['anchor']['metadata']['uid']
                and observed['annotation'] == execution_id and observed['rollout_settled'] is True
                and bool(observed['fact_refs']) and not observed['gaps'])
            grant = conn.execute('SELECT id FROM governed_execution_grants WHERE execution_id=?', (execution_id,)).fetchone()
            check = {'id': 'gcx-'+digest([execution_id, actor, idempotency_key]), 'execution_id': execution_id, 'action_hash': current['action_hash'],
                'command_id': current['command_id'], 'checked_by': actor, 'current_environment': ResourceTargets.read_in(conn, current['target_id'])['environment'],
                'authority_ids_json': ids, 'observed_at': timestamp(now), 'command_receipt_ref': None,
                'fact_refs_json': observed['fact_refs'], 'effect': 'observed' if effect else 'unknown',
                'cessation_json': {'status': 'unproven', 'execution_id': execution_id, 'grant_id': grant['id'],
                    'command_id': current['command_id'], 'action_hash': current['action_hash'],
                    'executor_id': current['connector_id'], 'verified_at': None, 'proof_refs': [],
                    'summary': 'No verified cessation projection is available', 'basis': None}}
            check['content_hash'] = digest(check)
            self._insert(conn, 'governed_outcome_checks', 'OutcomeCheck', check)
            self._event(conn, current, 'outcome_checked', reason, 'idempotency:'+digest([actor, idempotency_key]), now=now,
                status='effect_observed' if effect else current['status'], actor=actor, authority=ids, fresh=fresh)
            self._audit(conn, current, reason, request_id, actor, fresh)
            return check

    @staticmethod
    def _existing_check(conn, execution_id, actor, key):
        check = conn.execute('SELECT * FROM governed_outcome_checks WHERE id=? AND execution_id=? AND checked_by=?',
            ('gcx-'+digest([execution_id, actor, key]), execution_id, actor)).fetchone()
        return _dto('OutcomeCheck', check)

    def accept_outcome(self, execution_id, *, outcome_check_id, outcome_check_hash, session, reason,
                       idempotency_key, request_id):
        with self._user_transaction(session, request_id, execution_id) as conn:
            execution = self._execution(conn, execution_id=execution_id)
            self._operator(conn, execution, session, self._clock())
            _text(reason), _text(idempotency_key), _text(request_id)
            check = conn.execute('SELECT * FROM governed_outcome_checks WHERE id=? AND execution_id=?',
                                 (outcome_check_id, execution_id)).fetchone()
            _require(check is not None and check['content_hash'] == outcome_check_hash, 'outcome_check_changed')
            # A syntactically proven historical DTO is not verified cessation.
            # No current public owner can prove all worker/request cessation.
            raise GovernedActionError('execution_still_possible')

    def resolve_manual_gate(self, gate_id, *, new_approval_ref, completed_disposition_ref,
                            session, reason, idempotency_key, request_id):
        with self._user_transaction(session, request_id, gate_id) as conn:
            gate = conn.execute('SELECT * FROM governed_manual_gates WHERE id=?', (gate_id,)).fetchone()
            _require(gate is not None, 'not_found')
            execution = self._execution(conn, execution_id=gate['failed_execution_id'])
            self._operator(conn, execution, session, self._clock())
            for value in (new_approval_ref, completed_disposition_ref, reason, idempotency_key, request_id):
                _text(value)
            # Phase review/for_phase cannot prove a new completed disposition's
            # explicit association with this failed execution, atomically.
            raise GovernedActionError('manual_disposition_required')
