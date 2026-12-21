"""Gateway-owned, atomic manual outcome confirmation for signal-free User Incidents."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing

from aiops.domain.identity import AuthSession

from .evidence_decisions import stale_incident_actions
from .gateway_sessions import GatewaySessions
from .resource_authorization import ResourceReadError
from .resource_targets import ResourceTargets


class UserIncidentResolutionError(ValueError):
    def __init__(self, code: str, status: int, message: str, *, blockers=None):
        super().__init__(message)
        self.code, self.status, self.message = code, status, message
        self.blockers = blockers or []


def _deny(code, status, message):
    raise UserIncidentResolutionError(code, status, message)


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


class UserIncidentResolution:
    def __init__(self, database, *, clock, id_factory, user_active_in, authorize_resource_read_in,
                 authorities, executions, governed_actions, phases, audit):
        self._database, self._clock, self._id = database, clock, id_factory
        self._user_active_in, self._authorize_read = user_active_in, authorize_resource_read_in
        self._authorities, self._executions = authorities, executions
        self._governed, self._phases, self._audit = governed_actions, phases, audit

    def resolve(self, session, incident_id, body, request_id):
        """Reauthorize even successful replays; commit every outcome write together."""
        try:
            body, key = _body(body)
            request_hash = hashlib.sha256(_json(body).encode()).hexdigest()
            with closing(self._database.connect()) as conn, conn:
                conn.execute('BEGIN IMMEDIATE')
                now = self._clock()
                incident, scope = self._authorize_in(conn, session, incident_id, now)
                replay = conn.execute('SELECT request_hash,response_json FROM manual_resolutions '
                    'WHERE actor_id=? AND incident_id=? AND idempotency_key=?',
                    (session.actor.actor_id, incident_id, key)).fetchone()
                if replay is not None:
                    if replay['request_hash'] != request_hash:
                        _deny('idempotency_conflict', 409, 'Key was used for another resolution body')
                    return json.loads(replay['response_json'])
                if incident['revision'] != body['expected_revision']:
                    _deny('revision_conflict', 409, 'Incident revision changed')
                if incident['status'] != 'active':
                    _deny('incident_not_active', 409, 'Incident is already resolved')
                if incident['origin'] != 'user' or conn.execute(
                        'SELECT 1 FROM alert_signals WHERE incident_id=? LIMIT 1', (incident_id,)).fetchone():
                    _deny('manual_resolution_ineligible', 409, 'Only User Incidents that never had Signals qualify')
                self._references_in(conn, incident_id, body['evidence_refs'])
                if any(owner is None for owner in (self._executions, self._governed, self._phases)):
                    _deny('resolution_owner_unavailable', 503, 'Resolution blocker owner unavailable')
                blockers = [*self._executions.resolution_blockers_in(conn, incident_id),
                            *self._governed.resolution_blockers_in(conn, incident_id)]
                if blockers:
                    raise UserIncidentResolutionError('resolution_blocked', 409,
                        'Execution or manual disposition remains unresolved', blockers=blockers)
                record_id, revision = self._id('manual-resolution'), incident['revision'] + 1
                result = {'incident_id': incident_id, 'status': 'resolved', 'lifecycle_state': 'resolved',
                    'manual_resolution_id': record_id, 'source_revision': incident['revision'],
                    'resolved_revision': revision, 'resolution_cycle': incident['cycle_id'], 'resolved_at': now}
                conn.execute('INSERT INTO manual_resolutions (id,incident_id,actor_id,reason,evidence_refs_json,'
                    'source_revision,resolved_revision,incident_cycle,idempotency_key,request_hash,response_json,created_at) '
                    'VALUES (?,?,?,?,?,?,?,?,?,?,?,?)', (record_id, incident_id, session.actor.actor_id,
                    body['reason'], _json(body['evidence_refs']), incident['revision'], revision, incident['cycle_id'],
                    key, request_hash, _json(result), now))
                conn.execute("UPDATE incidents SET status='resolved',lifecycle_state='resolved',resolved_at=?,"
                    'updated_at=?,revision=?,manual_resolution_id=?,resolution_revision=?,resolution_cycle=? WHERE id=?',
                    (now, now, revision, record_id, revision, incident['cycle_id'], incident_id))
                stale_incident_actions(conn, incident_id)
                self._phases.expire_unstarted_for_incident_in(conn, incident_id, now=now)
                self._audit.insert_in(conn, actor_id=session.actor.actor_id, target_type='incident', target_id=incident_id,
                    action='incident_manual_resolution', reason=body['reason'],
                    before={'status': incident['status'], 'revision': incident['revision']},
                    after={**result, **scope, 'evidence_refs': body['evidence_refs']},
                    result='success', request_id=request_id)
                return result
        except UserIncidentResolutionError as exc:
            failure = exc
        except ResourceReadError as exc:
            failure = UserIncidentResolutionError('unauthorized' if exc.code == 'unauthorized' else 'not_found',
                401 if exc.code == 'unauthorized' else 404, 'Incident scope is unavailable')
        except (sqlite3.Error, KeyError, TypeError, ValueError, AttributeError, RuntimeError):
            failure = UserIncidentResolutionError('resolution_owner_unavailable', 503,
                'Resolution was not committed; required state or owner is unavailable')
        if self._audit is not None:
            self._audit.record_failure(actor_id=session.actor.actor_id if isinstance(session, AuthSession) else None,
                target_type='incident', target_id=incident_id, action='incident_manual_resolution',
                reason=failure.code, result='denied' if failure.status < 500 else 'failed', request_id=request_id)
        raise failure from None

    def _authorize_in(self, conn, session, incident_id, now):
        if (not isinstance(session, AuthSession) or not GatewaySessions.is_current_in(conn, session, now=now)
                or not self._user_active_in(conn, session.actor.actor_id)):
            _deny('unauthorized', 401, 'Current active User Session required')
        fresh = GatewaySessions.fresh_auth_reference_in(conn, session, now=now)
        if fresh is None:
            _deny('fresh_auth_required', 403, 'Authentication within five minutes required')
        incident = conn.execute('SELECT * FROM incidents WHERE id=?', (incident_id,)).fetchone()
        if incident is None:
            _deny('not_found', 404, 'Incident not found')
        if not GatewaySessions.actor_view_in(conn, session.actor)['is_platform_administrator']:
            self._authorize_read(conn, session, incident['deployment_target_id'])
        target = ResourceTargets.read_in(conn, incident['deployment_target_id'])
        if target is None or target['resource_type'] != 'k8s.deployment@1' or incident['binding_status'] != 'bound':
            _deny('scope_changed', 403, 'Current bound Kubernetes target required')
        pairs = {'target_id': 'deployment_target_id', 'binding_id': 'resource_binding_id',
                 'binding_revision': 'binding_revision', 'team_id': 'team_id', 'service_id': 'service_id'}
        identity = {key: incident[key] for key in ('cluster_id', 'namespace', 'workload_kind', 'workload_name')}
        if any(target[key] != incident[column] for key, column in pairs.items()) or target['identity'] != identity:
            _deny('scope_changed', 403, 'Incident resource identity or binding changed')
        if any(not isinstance(value, str) or not value for value in identity.values()):
            _deny('scope_changed', 403, 'Exact nonempty Kubernetes identity required')
        targets = [{'api_version': 'apps/v1', 'kind': identity['workload_kind'],
                    'namespace': identity['namespace'], 'name': identity['workload_name']}]
        if self._authorities is None:
            _deny('resolution_owner_unavailable', 503, 'Authority owner unavailable')
        authority = self._authorities.matching_ids_in(conn, actor_id=session.actor.actor_id,
            environment=target['environment'], cluster_id=identity['cluster_id'], targets=targets)
        if not authority or len(authority) != len(targets):
            _deny('authority_required', 403, 'Current Authority must cover every exact target')
        return incident, {'fresh_auth_ref': fresh, 'authority_ids': authority, 'scope': target}

    @staticmethod
    def _references_in(conn, incident_id, refs):
        for reference in refs:
            step = conn.execute('SELECT 1 FROM evidence_steps s JOIN investigations i ON i.id=s.investigation_id '
                'WHERE s.id=? AND i.incident_id=?', (reference, incident_id)).fetchone()
            fact = conn.execute('SELECT 1 FROM tool_fact_payloads f JOIN investigations i ON i.id=f.investigation_id '
                'WHERE f.fact_id=? AND i.incident_id=?', (reference, incident_id)).fetchone()
            if not step and not fact:
                _deny('invalid_evidence_reference', 400, 'Reference must be an existing Step or Fact of this Incident')


def _body(value):
    if (type(value) is not dict or set(value) - {'reason', 'expected_revision', 'idempotency_key', 'evidence_refs'}
            or not {'reason', 'expected_revision', 'idempotency_key'} <= value.keys()):
        _deny('invalid_request', 400, 'Expected reason, expected_revision, idempotency_key and optional evidence_refs')
    reason, revision, key = value['reason'], value['expected_revision'], value['idempotency_key']
    refs = value.get('evidence_refs', [])
    if (type(reason) is not str or not reason.strip() or len(reason) > 2000
            or type(revision) is not int or revision < 1 or type(key) is not str or not 1 <= len(key) <= 200
            or not key.strip() or type(refs) is not list or len(refs) > 100
            or any(type(ref) is not str or not ref.strip() or len(ref) > 200 for ref in refs)):
        _deny('invalid_request', 400, 'Invalid manual resolution body')
    return {'reason': reason.strip(), 'expected_revision': revision, 'evidence_refs': sorted(set(refs))}, key
