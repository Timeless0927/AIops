"""Owner of preapproved policy metadata. No action execution or HTTP surface."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass

from aiops.contracts.dsh import canonical_json
from aiops.contracts.governed_action import AUTOMATION_EXECUTION_AVAILABLE, validate
from aiops.domain.identity import IdentityError

from . import remediation_policy_schema  # noqa: F401 - owner schema registration
from .gateway_sessions import GatewaySessions
from .identity_administration import IdentityAdministration
from .remediation_policy_content import (
    RemediationPolicyError,
    _instant,
    _now,
    _require,
    validate_policy_content,
)
from .resource_authorization import ResourceAuthorization, ResourceReadError
from .resource_scope import entries_cover_target
from .resource_targets import ResourceTargets
from .resource_types import ResourceTypes

_TRUSTED_READ = object()


@dataclass(frozen=True)
class Match:
    policy_id: str
    revision: int
    approval_id: str


def _text(value, maximum=512):
    _require(type(value) is str and 0 < len(value) <= maximum and bool(value.strip()), 'invalid_request')
    return value


def _integer(value):
    _require(type(value) is int and value >= 1, 'invalid_request')
    return value


def _approval(row):
    result = dict(row)
    result['authority_ids_json'] = json.loads(result['authority_ids_json'])
    return validate('RemediationPolicyApproval', result)


class RemediationPolicies:
    def __init__(self, database, *, matching_namespace_ids_in, cluster_environment_in,
                 tool_get_in, type_get_in, evidence_readers, audit, clock, id_factory):
        self._database = database
        self._matching_namespace_ids_in = matching_namespace_ids_in
        self._cluster_environment_in = cluster_environment_in
        self._tool_get_in = tool_get_in
        self._type_get_in = type_get_in
        self._evidence_readers = frozenset(evidence_readers)
        self._audit = audit
        self._clock = clock
        self._id_factory = id_factory

    @contextmanager
    def _write(self, session, reason, request_id, policy_id, action, *, admin=False):
        actor, why = None, 'unavailable_before_authorization'
        request = request_id if type(request_id) is str and request_id.strip() else 'invalid-request'
        try:
            with closing(self._database.connect()) as conn, conn:
                conn.execute('BEGIN IMMEDIATE')
                now = self._clock()
                fresh = self._user_in(conn, session, now, admin=admin)
                actor = session.actor.actor_id
                why, request = _text(reason, 1000), _text(request_id)
                _, stamp = _now(now)
                yield conn, actor, fresh, now, stamp
        except (ValueError, sqlite3.Error) as exc:
            code = getattr(exc, 'code', 'policy_write_failed' if isinstance(exc, sqlite3.Error) else 'invalid_request')
            self._audit.record_failure(actor_id=actor, target_type='remediation-policy', target_id=policy_id,
                                       action=action, reason=why, result=code, request_id=request)
            raise

    @staticmethod
    def _user_in(conn, session, now, *, admin=False):
        if session is None or not hasattr(session, 'actor') or not hasattr(session, 'token'):
            raise IdentityError('unauthorized', 'Current authentication is required')
        if admin:
            return IdentityAdministration.require_admin_in(conn, session, now=now)
        if (not GatewaySessions.is_current_in(conn, session, now=now)
                or not IdentityAdministration.user_active_in(conn, session.actor.actor_id)):
            raise IdentityError('unauthorized', 'Current authentication is required')
        fresh = GatewaySessions.fresh_auth_reference_in(conn, session, now=now)
        if fresh is None:
            raise IdentityError('fresh_auth_required', 'Fresh authentication is required')
        return fresh

    def _content_in(self, conn, content):
        try:
            action = self._tool_get_in(conn, content['action']['tool_revision'])
            references = {item['evidence']['tool_revision'] for item in content['conditions']}
            references.add(action.get('governed_action', {}).get('outcome_query'))
            evidence = {key: self._tool_get_in(conn, key) for key in references if key is not None}
            return validate_policy_content(content,
                resource_type=self._type_get_in(conn, content['target_selector']['resource_type']),
                action_registration=action, evidence_registrations=evidence, evidence_readers=self._evidence_readers)
        except RemediationPolicyError:
            raise
        except (ValueError, KeyError, TypeError, RecursionError) as exc:
            raise RemediationPolicyError('invalid_policy_content') from exc

    def _authority_in(self, conn, content, actor):
        selector = content['target_selector']
        match = selector['match']
        environment = self._cluster_environment_in(conn, match['cluster_id'])
        _require(environment is not None and environment == selector['environment'], 'policy_environment_changed')
        ids = self._matching_namespace_ids_in(conn, actor_id=actor, environment=environment,
                                               cluster_id=match['cluster_id'], namespace=match['namespace'])
        _require(bool(ids), 'authority_required')
        return ids

    @staticmethod
    def _get_in(conn, policy_id):
        row = conn.execute('SELECT * FROM remediation_policies WHERE id=?', (policy_id,)).fetchone()
        _require(row is not None, 'policy_not_found')
        revisions = []
        for row_revision in conn.execute('SELECT * FROM remediation_policy_revisions WHERE policy_id=? ORDER BY revision', (policy_id,)):
            revision = dict(row_revision)
            revision['content_json'] = json.loads(revision['content_json'])
            revisions.append(validate('RemediationPolicyRevision', revision))
        events = []
        for row_event in conn.execute('SELECT * FROM remediation_policy_events WHERE policy_id=? ORDER BY seq', (policy_id,)):
            event = dict(row_event)
            event.pop('execution_id')
            events.append(validate('RemediationPolicyEvent', event))
        approvals = [_approval(item) for item in conn.execute(
            'SELECT * FROM remediation_policy_approvals WHERE policy_id=? ORDER BY approved_at,id', (policy_id,))]
        return {**dict(row), 'state': events[-1]['state'], 'seq': events[-1]['seq'],
                'revision': events[-1]['revision'], 'revisions': revisions, 'events': events, 'approvals': approvals}

    def get(self, policy_id, *, session=_TRUSTED_READ, revision=None):
        """Trusted internal read, or an explicitly session-authorized HTTP view.

        Passing session=None is never an internal read. Historical revisions
        require their own selector visibility, independent of today's selector.
        """
        with closing(self._database.connect()) as conn, conn:
            conn.execute('BEGIN')
            if session is not _TRUSTED_READ:
                self._reader_in(conn, session)
            policy = self._get_in(conn, _text(policy_id))
            if revision is not None:
                _integer(revision)
                _require(any(r['revision'] == revision for r in policy['revisions']), 'policy_not_found')
            return (policy if session is _TRUSTED_READ else
                    self._view_in(conn, session, policy, revision=revision))

    def list(self, *, session=_TRUSTED_READ):
        with closing(self._database.connect()) as conn, conn:
            conn.execute('BEGIN')
            if session is not _TRUSTED_READ:
                self._reader_in(conn, session)
            result = []
            for row in conn.execute('SELECT id FROM remediation_policies ORDER BY id'):
                policy = self._get_in(conn, row[0])
                try:
                    result.append(policy if session is _TRUSTED_READ else self._view_in(conn, session, policy))
                except RemediationPolicyError as exc:
                    if exc.code != 'policy_not_found':
                        raise
            return result

    def _reader_in(self, conn, session):
        if (session is None or not hasattr(session, 'actor') or not hasattr(session, 'token')
                or not GatewaySessions.is_current_in(conn, session, now=self._clock())
                or not IdentityAdministration.user_active_in(conn, session.actor.actor_id)):
            raise IdentityError('unauthorized', 'Current authentication is required')

    def _view_in(self, conn, session, policy, *, revision=None):
        admin = GatewaySessions.actor_view_in(conn, session.actor)['is_platform_administrator']
        targets = [] if admin else ResourceTargets.list_in(conn)
        visible = []
        for item in policy['revisions']:
            selector = item['content_json']['target_selector']
            allowed = admin
            for target in targets:
                if (target['resource_type'] != selector['resource_type']
                        or target['environment'] != selector['environment']
                        or any(value is not None and target['identity'].get(key) != value
                               for key, value in selector['match'].items())):
                    continue
                try:
                    ResourceAuthorization.authorize_user_read_in(conn, session, target['target_id'], now=self._clock())
                    allowed = True
                    break
                except ResourceReadError as exc:
                    if exc.code == 'unauthorized':
                        raise IdentityError('unauthorized', 'Current authentication is required') from exc
                    if exc.code not in {'not_found', 'scope_changed', 'resource_target_not_found', 'resource_type_unavailable'}:
                        raise
            if allowed:
                visible.append(item['revision'])
        selected = revision or policy['revision']
        _require(selected in visible, 'policy_not_found')
        permitted = {selected} if revision is not None else set(visible)
        return {**policy, 'revision': selected,
                'revisions': [r for r in policy['revisions'] if r['revision'] in permitted],
                'events': [e for e in policy['events'] if e['revision'] in permitted],
                'approvals': [a for a in policy['approvals'] if a['revision'] in permitted]}

    @staticmethod
    def _request_in(conn, actor, key, operation, target, intent):
        # Existing trusted owner callers can omit a key. HTTP writes must
        # always supply one; successful keyed writes persist their exact reply.
        if key is None:
            return None, None
        _text(key)
        digest = hashlib.sha256(canonical_json([operation, target, intent])).hexdigest()
        row = conn.execute('SELECT * FROM remediation_policy_requests WHERE actor_id=? AND idempotency_key=?',
                           (actor, key)).fetchone()
        if row is not None:
            _require((row['operation'], row['target_id'], row['request_hash']) == (operation, target, digest),
                     'idempotency_conflict')
            return digest, json.loads(row['response_json'])
        # Migration90 does not rewrite historical approval records. Their
        # actor/key reservation still excludes all other operations.
        if operation != 'approve':
            _require(conn.execute('SELECT 1 FROM remediation_policy_approvals WHERE approver_id=? AND idempotency_key=?',
                                  (actor, key)).fetchone() is None, 'idempotency_conflict')
        return digest, None

    @staticmethod
    def _save_request_in(conn, actor, key, operation, target, digest, result):
        if key is not None:
            conn.execute('INSERT INTO remediation_policy_requests VALUES (?,?,?,?,?,?)',
                         (actor, key, operation, target, digest, canonical_json(result).decode()))

    @staticmethod
    def _revision(policy, revision=None):
        return next(item for item in policy['revisions'] if item['revision'] == (revision or policy['revision']))

    @staticmethod
    def _event_in(conn, policy, state, actor, fresh, reason, stamp, execution_id=None):
        conn.execute('INSERT INTO remediation_policy_events VALUES (?,?,?,?,?,?,?,?,?,?)',
                     (policy['id'], policy['seq'] + 1, state, policy['revision'],
                      'system' if actor is None else 'user', actor, fresh, reason, stamp, execution_id))

    def _audit_in(self, conn, actor, policy_id, action, reason, request, before, after, *, result='success'):
        self._audit.insert_in(conn, actor_id=actor, target_type='remediation-policy', target_id=policy_id,
                              action=action, reason=reason, request_id=request, before=before, after=after, result=result)

    def _revision_in(self, conn, policy_id, revision, content, actor, fresh, reason, stamp):
        content = self._content_in(conn, content)
        digest = hashlib.sha256(canonical_json(content)).hexdigest()
        conn.execute('INSERT INTO remediation_policy_revisions VALUES (?,?,?,?,?,?,?,?)',
                     (policy_id, revision, canonical_json(content).decode(), digest, actor, fresh, reason, stamp))

    def create(self, *, content, session, reason, request_id, idempotency_key=None):
        with self._write(session, reason, request_id, None, 'policy_create', admin=True) as (conn, actor, fresh, _, stamp):
            digest, previous = self._request_in(conn, actor, idempotency_key, 'create', None, [content, reason])
            if previous is not None:
                return previous
            policy_id = _text(self._id_factory('rp'))
            conn.execute('INSERT INTO remediation_policies VALUES (?,?,?)', (policy_id, actor, stamp))
            self._revision_in(conn, policy_id, 1, content, actor, fresh, reason, stamp)
            self._event_in(conn, {'id': policy_id, 'seq': 0, 'revision': 1}, 'draft', actor, fresh, reason, stamp)
            result = self._get_in(conn, policy_id)
            self._audit_in(conn, actor, policy_id, 'policy_create', reason, request_id, None, result)
            self._save_request_in(conn, actor, idempotency_key, 'create', None, digest, result)
        return result

    def revise(self, policy_id, *, content, expected_revision, expected_seq, session, reason, request_id, idempotency_key=None):
        with self._write(session, reason, request_id, policy_id, 'policy_revise', admin=True) as (conn, actor, fresh, _, stamp):
            digest, previous = self._request_in(conn, actor, idempotency_key, 'revise', policy_id,
                                               [content, expected_revision, expected_seq, reason])
            if previous is not None:
                return previous
            before = self._get_in(conn, _text(policy_id))
            _require(before['state'] != 'revoked', 'policy_revoked')
            _require(_integer(expected_revision) == before['revision'] and _integer(expected_seq) == before['seq'], 'policy_revision_changed')
            revision = before['revision'] + 1
            self._revision_in(conn, policy_id, revision, content, actor, fresh, reason, stamp)
            state = 'disabled' if before['state'] == 'enabled' else before['state']
            self._event_in(conn, {**before, 'revision': revision}, state, actor, fresh, reason, stamp)
            result = self._get_in(conn, policy_id)
            self._audit_in(conn, actor, policy_id, 'policy_revise', reason, request_id, before, result)
            self._save_request_in(conn, actor, idempotency_key, 'revise', policy_id, digest, result)
        return result

    def approve(self, policy_id, revision, content_hash, *, idempotency_key, session, reason, request_id):
        with self._write(session, reason, request_id, policy_id, 'policy_approve') as (conn, actor, fresh, now, stamp):
            _text(policy_id)
            _integer(revision)
            _text(content_hash, 64)
            key = _text(idempotency_key)
            digest, _ = self._request_in(conn, actor, key, 'approve', policy_id, [revision, content_hash, reason])
            existing = conn.execute('SELECT * FROM remediation_policy_approvals WHERE approver_id=? AND idempotency_key=?',
                                    (actor, key)).fetchone()
            if existing is not None:
                _require((existing['policy_id'], existing['revision'], existing['content_hash'], existing['reason'])
                         == (policy_id, revision, content_hash, reason), 'idempotency_conflict')
            before = self._get_in(conn, policy_id)
            _require(before['state'] != 'revoked', 'policy_revoked')
            if existing is not None:
                original = self._revision(before, revision)
                self._content_in(conn, original['content_json'])
                self._authority_in(conn, original['content_json'], actor)
                # Approval is a durable identity with one-way revocation;
                # replay must retain its current revoked projection.
                return _approval(existing)
            _require(before['revision'] == revision, 'policy_revision_changed')
            drafted = self._revision(before)
            _require(drafted['content_hash'] == content_hash, 'policy_revision_changed')
            content = self._content_in(conn, drafted['content_json'])
            _require(fresh != drafted['fresh_auth_ref'], 'fresh_auth_required')
            ids = self._authority_in(conn, content, actor)
            _require(_now(now)[0] < _instant(content['expires_at']), 'policy_expired')
            _require(not any(item['revision'] == revision and item['revoked_at'] is None for item in before['approvals']),
                     'policy_approval_exists')
            result = validate('RemediationPolicyApproval', {
                'id': _text(self._id_factory('rpa')), 'policy_id': policy_id, 'revision': revision,
                'content_hash': content_hash, 'approver_id': actor, 'authority_ids_json': ids,
                'fresh_auth_ref': fresh, 'idempotency_key': key, 'reason': reason, 'approved_at': stamp,
                'valid_from': content['valid_from'], 'expires_at': content['expires_at'],
                'revoked_at': None, 'revoked_by': None, 'revoke_reason': None})
            stored = {**result, 'authority_ids_json': canonical_json(ids).decode()}
            conn.execute('INSERT INTO remediation_policy_approvals VALUES (' + ','.join('?' for _ in stored) + ')', tuple(stored.values()))
            self._event_in(conn, before, before['state'], actor, fresh, reason, stamp)
            self._audit_in(conn, actor, policy_id, 'policy_approve', reason, request_id, before, self._get_in(conn, policy_id))
            self._save_request_in(conn, actor, key, 'approve', policy_id, digest, result)
        return result

    def revoke_approval(self, approval_id, *, session, reason, request_id, idempotency_key=None):
        with self._write(session, reason, request_id, None, 'policy_revoke_approval') as (conn, actor, fresh, now, stamp):
            digest, previous = self._request_in(conn, actor, idempotency_key, 'revoke', approval_id, [reason])
            row = conn.execute('SELECT * FROM remediation_policy_approvals WHERE id=?', (_text(approval_id),)).fetchone()
            _require(row is not None, 'policy_approval_not_found')
            approval = _approval(row)
            before = self._get_in(conn, approval['policy_id'])
            is_admin = GatewaySessions.actor_view_in(conn, session.actor)['is_platform_administrator']
            if actor != approval['approver_id'] and not is_admin:
                self._authority_in(conn, self._revision(before, approval['revision'])['content_json'], actor)
            if previous is not None:
                return previous
            if approval['revoked_at'] is not None:
                if idempotency_key is not None:
                    self._audit_in(conn, actor, before['id'], 'policy_revoke_approval', reason, request_id,
                                   before, {**before, 'fresh_auth_ref': fresh})
                    self._save_request_in(conn, actor, idempotency_key, 'revoke', approval_id, digest, approval)
                return approval
            _require(_now(now)[0] >= _instant(approval['approved_at']), 'invalid_request')
            conn.execute('UPDATE remediation_policy_approvals SET revoked_at=?,revoked_by=?,revoke_reason=? WHERE id=?',
                         (stamp, actor, reason, approval_id))
            state = 'disabled' if before['state'] == 'enabled' else before['state']
            self._event_in(conn, before, state, actor, fresh, reason, stamp)
            result = _approval(conn.execute('SELECT * FROM remediation_policy_approvals WHERE id=?', (approval_id,)).fetchone())
            self._audit_in(conn, actor, before['id'], 'policy_revoke_approval', reason, request_id, before, self._get_in(conn, before['id']))
            self._save_request_in(conn, actor, idempotency_key, 'revoke', approval_id, digest, result)
        return result

    def transition(self, policy_id, *, state, expected_seq, session, reason, request_id, idempotency_key=None):
        with self._write(session, reason, request_id, policy_id, 'policy_transition', admin=True) as (conn, actor, fresh, _, stamp):
            digest, previous = self._request_in(conn, actor, idempotency_key, 'transition', policy_id, [state, expected_seq, reason])
            if previous is not None:
                return previous
            before = self._get_in(conn, _text(policy_id))
            _require(_integer(expected_seq) == before['seq'], 'policy_revision_changed')
            _require(type(state) is str and state in {'enabled', 'disabled', 'revoked'}, 'invalid_request')
            if state == 'enabled':
                _require(AUTOMATION_EXECUTION_AVAILABLE, 'automation_unavailable')
                approval = self.current_approval_in(conn, policy_id, before['revision'])
                _require(isinstance(approval, dict), approval if isinstance(approval, str) else 'policy_approval_required')
            _require(before['state'] != 'revoked' or state == 'revoked', 'policy_revoked')
            if state == before['state']:
                if idempotency_key is not None:
                    self._audit_in(conn, actor, policy_id, 'policy_transition', reason, request_id,
                                   before, {**before, 'fresh_auth_ref': fresh})
                    self._save_request_in(conn, actor, idempotency_key, 'transition', policy_id, digest, before)
                return before
            self._event_in(conn, before, state, actor, fresh, reason, stamp)
            result = self._get_in(conn, policy_id)
            self._audit_in(conn, actor, policy_id, 'policy_transition', reason, request_id, before, result)
            self._save_request_in(conn, actor, idempotency_key, 'transition', policy_id, digest, result)
        return result

    def execution_policy_in(self, conn, policy_id, revision):
        """Current revision facts in the caller's transaction; grants no authority.

        The caller must separately match, require enabled state and revalidate
        current Approval/Authority. This read neither enables nor writes policy.
        """
        _require(conn.in_transaction, 'transaction_required')
        _integer(revision)
        policy = self._get_in(conn, _text(policy_id))
        _require(policy['revision'] == revision, 'policy_revision_changed')
        current = self._revision(policy)
        return {'policy_id': policy['id'], 'revision': policy['revision'], 'state': policy['state'],
                'content': current['content_json'], 'content_hash': current['content_hash']}

    def current_approval_in(self, conn, policy_id, revision):
        """Revalidate live dependencies; never authorize dispatch or require an old Session."""
        try:
            _require(conn.in_transaction, 'transaction_required')
            _integer(revision)
            policy = self._get_in(conn, _text(policy_id))
            _require(policy['state'] != 'revoked', 'policy_revoked')
            _require(policy['revision'] == revision, 'policy_revision_changed')
            current = self._revision(policy)
            content = self._content_in(conn, current['content_json'])
            approval = next((item for item in policy['approvals'] if item['revision'] == revision and item['revoked_at'] is None), None)
            _require(approval is not None, 'policy_approval_required')
            _require(approval['content_hash'] == current['content_hash']
                     and approval['valid_from'] == content['valid_from'] and approval['expires_at'] == content['expires_at'],
                     'policy_revision_changed')
            now = _now(self._clock())[0]
            _require(_instant(approval['approved_at']) <= now
                     and _instant(approval['valid_from']) <= now < _instant(approval['expires_at']), 'policy_not_current')
            _require(IdentityAdministration.user_active_in(conn, approval['approver_id']), 'authority_required')
            self._authority_in(conn, content, approval['approver_id'])
            return approval
        except ValueError as exc:
            return getattr(exc, 'code', 'invalid_policy_content')

    def match_in(self, conn, candidate):
        """Match trusted caller metadata, not S4 state or evidence facts."""
        _require(conn.in_transaction, 'transaction_required')
        fields = {'request_id', 'resource_type', 'identity', 'environment', 'service_id', 'alert_source', 'alertname', 'action'}
        _require(type(candidate) is dict and set(candidate) == fields, 'invalid_request')
        for key in ('request_id', 'resource_type', 'environment', 'alertname'):
            _text(candidate[key])
        _require(candidate['service_id'] is None or type(candidate['service_id']) is str, 'invalid_request')
        if candidate['service_id'] is not None:
            _text(candidate['service_id'])
        source = candidate['alert_source']
        _require(type(source) is dict and set(source) == {'source_id', 'auth_revision'}, 'invalid_request')
        _text(source['source_id'])
        _integer(source['auth_revision'])
        action = candidate['action']
        _require(type(action) is dict and set(action) == {'tool_revision', 'arguments'} and type(action['arguments']) is dict,
                 'invalid_request')
        _text(action['tool_revision'])
        registration = self._type_get_in(conn, candidate['resource_type'])
        _require(registration['state'] == 'enabled' and candidate['resource_type'] == 'k8s.deployment@1', 'invalid_request')
        ResourceTypes.validate_identity(registration, candidate['identity'])
        found = []
        for row in conn.execute('SELECT id FROM remediation_policies ORDER BY id'):
            policy = self._get_in(conn, row[0])
            if policy['state'] != 'enabled':
                continue
            content = self._revision(policy)['content_json']
            selector, trigger = content['target_selector'], content['trigger']
            if (selector['resource_type'] != candidate['resource_type'] or selector['environment'] != candidate['environment']
                    or source not in trigger['alert_sources'] or candidate['alertname'] not in trigger['alertnames']
                    or 'service_ids' in trigger and candidate['service_id'] not in trigger['service_ids']
                    or canonical_json(action) != canonical_json(content['action'])):
                continue
            entry = {'resource_type': selector['resource_type'], 'match': selector['match']}
            target = {'resource_type': candidate['resource_type'], 'identity': candidate['identity']}
            if not entries_cover_target([entry], target, identity_keys={registration['type_revision']: registration['identity_key']}):
                continue
            approval = self.current_approval_in(conn, policy['id'], policy['revision'])
            if isinstance(approval, dict):
                found.append(Match(policy['id'], policy['revision'], approval['id']))
        if len(found) > 1:
            _require(conn.in_transaction, 'transaction_required')
            self._audit_in(conn, None, None, 'policy_match', 'ambiguous_policy', candidate['request_id'],
                           None, {'policy_ids': [item.policy_id for item in found]}, result='ambiguous_policy')
            return 'ambiguous_policy'
        return found[0] if found else 'no_match'

    def disable_after_failure_in(self, conn, *, policy_id, execution_id, reason, now):
        """Consume one trusted failure receipt in the caller's atomic transaction."""
        _require(conn.in_transaction, 'transaction_required')
        _text(execution_id)
        _require(reason == 'failure_budget_exhausted', 'invalid_request')
        before = self._get_in(conn, _text(policy_id))
        receipt = conn.execute('SELECT 1 FROM remediation_policy_events WHERE policy_id=? AND execution_id=?',
                               (policy_id, execution_id)).fetchone()
        if receipt is not None or before['state'] == 'revoked':
            return before
        _require(before['state'] in {'enabled', 'disabled'}, 'invalid_transition')
        _, stamp = _now(now)
        self._event_in(conn, before, 'disabled', None, None, reason, stamp, execution_id)
        after = self._get_in(conn, policy_id)
        self._audit_in(conn, None, policy_id, 'policy_failure', reason, 'execution:' + execution_id,
                       before, {**after, 'failure_execution_id': execution_id})
        return after
