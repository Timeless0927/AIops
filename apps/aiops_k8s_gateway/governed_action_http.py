"""Session-bound Governed Actions reads and explicit human dispositions."""
import re
import sqlite3
from dataclasses import dataclass
from urllib.parse import parse_qs, unquote, urlsplit

from aiops.domain.identity import IdentityError

from .governed_actions import GovernedActionError

_COLLECTIONS = {
    '/api/v1/governed-executions': ('executions', 'governed_executions'),
    '/api/v1/governed-resource-freezes': ('resource_freezes', 'resource_freezes'),
    '/api/v1/governed-resource-manual-gates': ('manual_gates', 'manual_gates'),
}
_WRITES = {
    ('governed-executions', 'outcome-checks'): ('check_outcome', 'outcome_check'),
    ('governed-executions', 'outcome-acceptances'): ('accept_outcome', 'outcome_disposition'),
    ('governed-resource-freezes', 'release'): ('release_freeze', 'resource_freeze'),
    ('governed-resource-manual-gates', 'resolutions'): ('resolve_manual_gate', 'manual_gate'),
}
_FIELDS = {
    'check_outcome': set(), 'release_freeze': set(),
    'accept_outcome': {'outcome_check_id', 'outcome_check_hash'},
    'resolve_manual_gate': {'new_approval_ref', 'completed_disposition_ref'},
}


@dataclass(frozen=True)
class GovernedActionHTTPAdapter:
    actions: object
    request_session: object
    request_id_for: object
    error_payload: object
    csrf_valid: object
    is_fresh: object
    audit: object

    def dispatch(self, handler, path):
        route = _route(handler.command, urlsplit(path).path)
        if route is None:
            return False
        operation, key, raw_id = route
        writing = handler.command == 'POST'
        request_id = self.request_id_for(handler)
        actor_id, identifier = None, None
        delegated = False
        try:
            session, mode = self.request_session(handler)
            if session is None:
                raise GovernedActionError('unauthorized')
            actor_id = session.actor.actor_id
            if writing:
                if mode == 'cookie' and not self.csrf_valid(handler, session.token):
                    raise GovernedActionError('csrf_required')
                if not self.is_fresh(session.token):
                    raise GovernedActionError('fresh_auth_required')
            identifier = _identifier(raw_id) if raw_id is not None else None
            # main passes a path without its query; keep the original URL.
            query = urlsplit(handler.path).query
            if re.search(r'%(?![0-9A-Fa-f]{2})', query):
                raise GovernedActionError('invalid_request')
            parsed = parse_qs(query, keep_blank_values=True, strict_parsing=True, errors='strict')
            allowed = {'incident_id', 'policy_id'} if operation == 'executions' and identifier is None else set()
            if (writing and query or set(parsed) - allowed
                    or any(len(v) != 1 or not _text(v[0], 200) for v in parsed.values())):
                raise GovernedActionError('invalid_request')
            if writing:
                body = handler.read_json_body()
                fields = _FIELDS[operation] | {'reason', 'idempotency_key'}
                if (type(body) is not dict or set(body) != fields
                        or any(not _text(body[k], 1000 if k == 'reason' else 200) for k in fields)
                        or 'outcome_check_hash' in body and re.fullmatch(r'[0-9a-f]{64}', body['outcome_check_hash']) is None):
                    raise GovernedActionError('invalid_request')
                # Current identity, Authority, idempotency and atomic audit belong
                # to the public owner. No request can supply actor or cessation.
                delegated = True
                value = getattr(self.actions, operation)(identifier, session=session, request_id=request_id, **body)
            else:
                value = (self.actions.get(identifier, session=session) if identifier is not None else
                         self.actions.list(session=session, kind=operation, **{k: v[0] for k, v in parsed.items()}))
        except (GovernedActionError, IdentityError, ValueError, TypeError, sqlite3.Error,
                RecursionError, OverflowError) as exc:
            code = ('governed_write_failed' if writing else 'governed_record_invalid') if isinstance(exc, sqlite3.Error) else getattr(exc, 'code', 'invalid_request')
            if writing and not delegated:
                try:
                    self.audit.record(actor_id=actor_id, target_type='governed-action', target_id=identifier,
                        action='governed_disposition_denied', reason=code, before=None, after=None,
                        result='denied', request_id=request_id)
                except sqlite3.Error:
                    code = 'governed_write_failed'
            status = (401 if code == 'unauthorized' else
                      403 if code in {'csrf_required', 'fresh_auth_required', 'authority_revoked', 'forbidden'} else
                      404 if code == 'not_found' else
                      500 if code in {'governed_write_failed', 'governed_record_invalid'} else
                      503 if code in {'outcome_query_unavailable', 'execution_dependencies_unavailable'} else
                      409 if code in {'idempotency_conflict', 'execution_changed', 'outcome_check_changed',
                                      'execution_still_possible', 'manual_disposition_required', 'freeze_already_released',
                                      'outcome_not_unknown', 'action_unavailable', 'outcome_tool_not_grantable',
                                      'resource_target_unavailable', 'resource_type_changed', 'binding_changed'} else 400)
            handler.write_json(status, self.error_payload(code, 'Governed action request was rejected', request_id))
            return True
        handler.write_json(200, {'request_id': request_id, key: value})
        return True


def _route(method, path):
    if method == 'GET':
        if path in _COLLECTIONS:
            operation, key = _COLLECTIONS[path]
            return operation, key, None
        prefix = '/api/v1/governed-executions/'
        if path.startswith(prefix) and '/' not in path[len(prefix):]:
            return 'executions', 'governed_execution', path[len(prefix):]
    if method == 'POST' and path.startswith('/api/v1/'):
        parts = path[len('/api/v1/'):].split('/')
        if len(parts) == 3 and (parts[0], parts[2]) in _WRITES:
            operation, key = _WRITES[parts[0], parts[2]]
            return operation, key, parts[1]
    return None


def _text(value, maximum):
    return type(value) is str and 0 < len(value) <= maximum and bool(value.strip())


def _identifier(value):
    if re.search(r'%(?![0-9A-Fa-f]{2})', value):
        raise GovernedActionError('invalid_request')
    value = unquote(value, errors='strict')
    if not _text(value, 200) or '/' in value or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise GovernedActionError('invalid_request')
    return value
