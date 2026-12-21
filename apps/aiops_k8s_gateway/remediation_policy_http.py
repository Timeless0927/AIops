"""Session-bound policy HTTP routes. Execution routes are not registered."""
from dataclasses import dataclass
import re
import sqlite3
from urllib.parse import unquote, urlsplit

from aiops.contracts.governed_action import AUTOMATION_EXECUTION_AVAILABLE
from aiops.domain.identity import IdentityError
from .remediation_policies import RemediationPolicyError
from .tool_registry import ToolRegistryError


@dataclass(frozen=True)
class RemediationPolicyHTTPAdapter:
    policies: object
    audit: object
    request_session: object
    csrf_valid: object
    is_fresh: object
    request_id_for: object
    error_payload: object
    require_admin_session: object
    tool_get: object

    def dispatch(self, handler, path):
        route = _route(handler.command, urlsplit(path).path)
        if route is None:
            return False
        operation, raw_id, raw_revision = route
        writing = handler.command == 'POST'
        request_id = self.request_id_for(handler)
        actor_id, identifier = None, None
        reason = 'unavailable_before_authorization'
        delegated = False
        audit_action = 'policy_revoke_approval' if operation == 'revoke' else 'policy_'+operation
        try:
            session, mode = self.request_session(handler)
            if session is None:
                raise RemediationPolicyError('unauthorized')
            actor_id = session.actor.actor_id
            if writing:
                if mode == 'cookie' and not self.csrf_valid(handler, session.token):
                    raise RemediationPolicyError('csrf_required')
                if operation in {'create', 'revise', 'transition'}:
                    session = self.require_admin_session(handler)
                if not self.is_fresh(session.token):
                    raise RemediationPolicyError('fresh_auth_required')
            if urlsplit(handler.path).query:
                raise RemediationPolicyError('invalid_request')
            identifier = _identifier(raw_id) if raw_id is not None else None
            revision = _revision(raw_revision) if raw_revision is not None else None
            if not writing:
                if operation == 'list':
                    policies = self.policies.list(session=session)
                    response = {'remediation_policies': policies}
                else:
                    policy = self.policies.get(identifier, session=session, revision=revision)
                    policies = [policy]
                    response = {'remediation_policy': policy}
                response['registered_actions'] = self._registered_actions(policies)
                response['automation'] = {
                    'execution_available': AUTOMATION_EXECUTION_AVAILABLE,
                    'platform_limits': None, 'usage': None, 'reason': 'automation_unavailable'}
            else:
                body = handler.read_json_body()
                fields = {
                    'create': {'content'}, 'revise': {'content', 'expected_revision', 'expected_seq'},
                    'transition': {'state', 'expected_seq'}, 'approve': {'content_hash'}, 'revoke': set(),
                }[operation] | {'reason', 'idempotency_key'}
                if (type(body) is not dict or set(body) != fields
                        or not _text(body['reason'], 1000)
                        or not _text(body['idempotency_key'], 200 if operation == 'approve' else 512)
                        or 'content' in body and type(body['content']) is not dict
                        or any(not _positive_int(body[k]) for k in ('expected_seq', 'expected_revision') if k in body)
                        or 'state' in body and body['state'] not in ('enabled', 'disabled', 'revoked')
                        or 'content_hash' in body and (type(body['content_hash']) is not str
                            or re.fullmatch(r'[0-9a-f]{64}', body['content_hash']) is None)):
                    raise RemediationPolicyError('invalid_request')
                reason = body['reason']
                context = dict(session=session, reason=reason, request_id=request_id,
                               idempotency_key=body['idempotency_key'])
                # Each owner writer rechecks current rights and atomically
                # commits its result, lifecycle event, audit and request key.
                delegated = True
                if operation == 'create':
                    value = self.policies.create(content=body['content'], **context)
                elif operation == 'revise':
                    value = self.policies.revise(identifier, content=body['content'],
                        expected_revision=body['expected_revision'], expected_seq=body['expected_seq'], **context)
                elif operation == 'transition':
                    value = self.policies.transition(identifier, state=body['state'], expected_seq=body['expected_seq'], **context)
                elif operation == 'approve':
                    value = self.policies.approve(identifier, revision, body['content_hash'], **context)
                else:
                    value = self.policies.revoke_approval(identifier, **context)
                key = 'remediation_policy_approval' if operation in {'approve', 'revoke'} else 'remediation_policy'
                response = {key: value}
        except (IdentityError, RemediationPolicyError, ToolRegistryError, ValueError, TypeError,
                sqlite3.Error, RecursionError, OverflowError) as exc:
            code = ('policy_write_failed' if writing else 'policy_read_failed') if isinstance(exc, sqlite3.Error) else getattr(exc, 'code', 'invalid_request')
            if isinstance(exc, ToolRegistryError):
                code = 'policy_read_failed'
            if writing and not delegated:
                self.audit.record_failure(actor_id=actor_id, target_type='remediation-policy',
                    target_id=None if operation == 'revoke' else identifier, action=audit_action,
                    reason=reason, result=code, request_id=request_id)
            status = (401 if code == 'unauthorized' else
                      403 if code in {'csrf_required', 'fresh_auth_required', 'forbidden', 'authority_required'} else
                      404 if code in {'policy_not_found', 'policy_approval_not_found'} else
                      409 if code in {'idempotency_conflict', 'policy_revision_changed', 'policy_revoked',
                                      'policy_approval_exists', 'policy_expired', 'policy_environment_changed',
                                      'automation_unavailable'} else
                      500 if code in {'policy_write_failed', 'policy_read_failed'} else 400)
            handler.write_json(status, self.error_payload(code, 'Policy request was rejected', request_id))
            return True
        # The owner exposes a durable record without a separate creation
        # flag. New writes and same-intent replays therefore both use 200.
        handler.write_json(200, {'request_id': request_id, **response})
        return True

    def _registered_actions(self, policies):
        actions = []
        for policy in policies:
            for revision in policy['revisions']:
                tool_revision = revision['content_json']['action']['tool_revision']
                tool = self.tool_get(tool_revision)
                spec = tool.get('governed_action')
                if (tool.get('risk') != 'mutate' or not isinstance(spec, dict)
                        or spec.get('reversible') is not False
                        or spec.get('rollback') != 'none'
                        or spec.get('post_check') != 'annotation_and_rollout'):
                    raise ToolRegistryError('invalid_tool', 'Policy action constraints unavailable')
                actions.append({'policy_id': policy['id'], 'revision': revision['revision'],
                    'tool_revision': tool_revision, 'action_display': tool['action_display'],
                    'constraints': {'risk': tool['risk'], **{key: spec[key]
                        for key in ('reversible', 'rollback', 'post_check')}}})
        return actions



def _route(method, path):
    admin = '/api/v1/admin/remediation-policies'
    public = '/api/v1/remediation-policies'
    if method == 'POST' and path == admin:
        return 'create', None, None
    if method == 'POST' and path.startswith(admin+'/'):
        parts = path[len(admin)+1:].split('/')
        if len(parts) == 2 and parts[1] in {'revisions', 'transitions'}:
            return ('revise' if parts[1] == 'revisions' else 'transition'), parts[0], None
    if method == 'GET' and path == public:
        return 'list', None, None
    if not path.startswith(public+'/'):
        return None
    parts = path[len(public)+1:].split('/')
    if method == 'GET':
        if len(parts) == 1:
            return 'get', parts[0], None
        if len(parts) == 3 and parts[1] == 'revisions':
            return 'get', parts[0], parts[2]
    if method == 'POST':
        if len(parts) == 4 and parts[1] == 'revisions' and parts[3] == 'approvals':
            return 'approve', parts[0], parts[2]
        if len(parts) == 3 and parts[0] == 'approvals' and parts[2] == 'revoke':
            return 'revoke', parts[1], None
    return None


def _identifier(value):
    if re.search(r'%(?![0-9a-fA-F]{2})', value):
        raise RemediationPolicyError('invalid_request')
    value = unquote(value, errors='strict')
    if not _text(value, 512) or '/' in value:
        raise RemediationPolicyError('invalid_request')
    return value


def _revision(value):
    if re.fullmatch(r'[1-9][0-9]{0,9}', value) is None or not _positive_int(int(value)):
        raise RemediationPolicyError('invalid_request')
    return int(value)


def _positive_int(value):
    return type(value) is int and 1 <= value <= 2147483647


def _text(value, maximum):
    return type(value) is str and 0 < len(value) <= maximum and bool(value.strip())
