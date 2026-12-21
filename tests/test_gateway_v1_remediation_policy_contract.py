"""Formal policy routes through real owners and in-memory HTTP only."""
from contextlib import closing
import json
from pathlib import Path
import re
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
import jsonschema

from aiops.contracts.governed_action import AUTOMATION_EXECUTION_AVAILABLE, validate
from apps.aiops_k8s_gateway.identity_http import IdentityHTTPAdapter
from apps.aiops_k8s_gateway.remediation_policy_http import RemediationPolicyHTTPAdapter
from apps.aiops_k8s_gateway import incident  # noqa: F401 - registered FK parent schema
from remediation_policy_fixtures import content, scene
from apps.aiops_k8s_gateway.resource_catalog import DiscoveryObservation

ROOT = Path(__file__).resolve().parents[1]
ADMIN = '/api/v1/admin/remediation-policies'
PUBLIC = '/api/v1/remediation-policies'


def contract(path, method, status, response, request):
    spec = json.loads((ROOT / 'api/openapi/gateway-v1.json').read_text())
    routes = [(template, item[method.lower()]) for template, item in spec['paths'].items()
              if 'remediation-policies' in template and method.lower() in item
              and re.fullmatch(re.sub(r'\{[^}]+\}', '[^/]+', template), urlsplit(path).path)]
    assert len(routes) == 1, (method, path)
    operation = routes[0][1]
    resolver = jsonschema.RefResolver.from_schema(spec)
    definition = operation['responses'][str(status)]
    if '$ref' in definition:
        definition = resolver.resolve(definition['$ref'])[1]
    schema = definition['content']['application/json']['schema']
    jsonschema.Draft202012Validator(schema, resolver=resolver).validate(response)
    if method == 'POST' and status == 200:
        schema = operation['requestBody']['content']['application/json']['schema']
        jsonschema.Draft202012Validator(schema, resolver=resolver).validate(request)


def error(code, message, request_id):
    return {'service': 'aiops-k8s-gateway', 'status': 'failed', 'request_id': request_id,
            'error': {'code': code, 'message': message}}


@pytest.fixture
def setup(tmp_path):
    state = scene(tmp_path)
    state.policy = state.create()
    state.fresh('approver')
    return state


def caller(state):
    def no_login(*args):
        raise AssertionError('approval must not log in')
    identity = IdentityHTTPAdapter(state.sessions, state.identity, state.audit, no_login,
                                   lambda h: 'http-policy', error)
    adapter = RemediationPolicyHTTPAdapter(state.owner, state.audit, identity.request_session,
        identity.csrf_valid, state.sessions.is_fresh, lambda h: 'http-policy', error,
        identity.require_admin_session, state.registry.get)

    def call(*, who='approver', cookie=False, csrf=True, body=None, path=None, method='POST', before_owner=None):
        results = []
        headers = {}
        if who:
            token = state.issued[who].token
            if cookie:
                headers['Cookie'] = 'aiops_session='+token
                csrf_result = []
                identity.dispatch(SimpleNamespace(command='GET', headers=headers,
                    write_json=lambda status, value: csrf_result.append((status, value))), '/auth/csrf')
                if csrf and csrf_result[0][0] == 200:
                    headers['X-CSRF-Token'] = csrf_result[0][1]['csrf_token']
            else:
                headers['Authorization'] = 'Bearer '+token
        if path is None:
            path = '/api/v1/remediation-policies/'+state.policy['id']+'/revisions/1/approvals'
        if body is None:
            body = {'content_hash': state.policy['revisions'][-1]['content_hash'],
                    'reason': 'approve policy', 'idempotency_key': 'http-key'}

        def read_body():
            if before_owner:
                before_owner()
            return body
        handler = SimpleNamespace(command=method, path=path, headers=headers, read_json_body=read_body,
                                  write_json=lambda status, value: results.append((status, value)))
        handled = adapter.dispatch(handler, urlsplit(path).path)
        assert len(results) == int(handled)
        if handled:
            contract(path, method, *results[0], body)
        return results[0] if handled else None
    return call


def denial(state, result, status, code):
    assert result[0] == status and result[1]['error']['code'] == code
    assert result[1]['request_id'] == 'http-policy'
    rows = [row for row in state.audit.recent() if row['request_id'] == 'http-policy']
    assert len(rows) == 1 and rows[0]['result'] == code
    assert rows[0]['action'] == 'policy_approve'


@pytest.mark.parametrize('cookie', [False, True])
def test_approval_and_same_intent_replay_return_one_durable_record(setup, cookie):
    call = caller(setup)
    status, response = call(cookie=cookie)
    assert status == 200
    approval = response['remediation_policy_approval']
    validate('RemediationPolicyApproval', approval)
    assert approval['approver_id'] == setup.users['approver']
    assert approval['authority_ids_json'] == [setup.authority['id']]
    assert approval['content_hash'] == setup.policy['revisions'][-1]['content_hash']
    assert approval['fresh_auth_ref'] != setup.policy['revisions'][-1]['fresh_auth_ref']
    before = setup.owner.get(setup.policy['id'])
    audit_before = setup.audit.recent()
    assert call(cookie=cookie) == (status, response)
    assert setup.owner.get(setup.policy['id']) == before
    assert setup.audit.recent() == audit_before
    assert before['approvals'] == [approval]
    assert before['state'] == 'draft' and AUTOMATION_EXECUTION_AVAILABLE is False


@pytest.mark.parametrize('case,status,code', [
    ('session', 401, 'unauthorized'), ('csrf', 403, 'csrf_required'),
    ('fresh', 403, 'fresh_auth_required'), ('outsider', 403, 'authority_required'),
    ('admin', 403, 'authority_required'), ('hash', 409, 'policy_revision_changed'),
])
def test_approval_rejects_missing_security_chain_without_business_changes(setup, case, status, code):
    before = setup.owner.get(setup.policy['id'])
    options = {}
    if case == 'session':
        options['who'] = None
    elif case == 'csrf':
        options.update(cookie=True, csrf=False)
    elif case == 'fresh':
        setup.now[0] += 301
    elif case in {'outsider', 'admin'}:
        setup.fresh(case)
        options['who'] = case
    else:
        options['body'] = {'content_hash': 'b'*64, 'reason': 'approve policy', 'idempotency_key': 'http-key'}
    denial(setup, caller(setup)(**options), status, code)
    assert setup.owner.get(setup.policy['id']) == before


@pytest.mark.parametrize('loss,code,status', [
    ('session', 'unauthorized', 401), ('user', 'unauthorized', 401),
    ('fresh', 'fresh_auth_required', 403), ('authority', 'authority_required', 403),
])
def test_owner_rechecks_current_rights_after_http_gate_on_replay(setup, loss, code, status):
    call = caller(setup)
    assert call()[0] == 200
    before = setup.owner.get(setup.policy['id'])
    def revoke():
        if loss == 'session':
            setup.sessions.revoke(setup.issued['approver'].token)
        elif loss == 'user':
            setup.mutate('users', {'active': False}, setup.users['approver'])
        elif loss == 'fresh':
            setup.now[0] += 301
        else:
            setup.authorities.update(setup.authority['id'], active=False, actor_id=setup.users['admin'],
                reason='withdraw authority', request_id='withdraw')
    result = call(before_owner=revoke)
    assert result[0] == status and result[1]['error']['code'] == code
    assert setup.owner.get(setup.policy['id']) == before
    rows = [r for r in setup.audit.recent() if r['request_id'] == 'http-policy']
    assert sorted(r['result'] for r in rows) == sorted(['success', code])


def test_changed_intent_with_same_key_conflicts_without_new_approval(setup):
    call = caller(setup)
    assert call()[0] == 200
    before = setup.owner.get(setup.policy['id'])
    result = call(body={'content_hash': 'b'*64, 'reason': 'approve policy', 'idempotency_key': 'http-key'})
    assert result[0] == 409 and result[1]['error']['code'] == 'idempotency_conflict'
    assert setup.owner.get(setup.policy['id']) == before


@pytest.mark.parametrize('body', [[], {}, {'content_hash': 'b'*64, 'reason': 'ok',
    'idempotency_key': 'k', 'actor_id': 'fake'}, {'content_hash': 'b'*64, 'reason': ' ',
    'idempotency_key': 'k'}, {'content_hash': 'b'*64, 'reason': 'ok', 'idempotency_key': ''},
    {'content_hash': 'b'*64, 'reason': 'ok', 'idempotency_key': 'k'*201}])
def test_exact_request_fields_are_validated_before_owner(setup, body):
    before = setup.owner.get(setup.policy['id'])
    denial(setup, caller(setup)(body=body), 400, 'invalid_request')
    assert setup.owner.get(setup.policy['id']) == before


def test_route_input_validation_and_unowned_routes_are_not_registered(setup):
    call = caller(setup)
    before = setup.owner.get(setup.policy['id'])
    for raw in ('%ZZ', '%ff', '%2f', ' '):
        result = call(path='/api/v1/remediation-policies/'+raw+'/revisions/1/approvals')
        assert result[0] == 400 and result[1]['error']['code'] == 'invalid_request'
    for revision in ('0', '-1', '01', 'true', '2147483648', '9'*100):
        result = call(path='/api/v1/remediation-policies/p/revisions/'+revision+'/approvals')
        assert result[0] == 400
    assert call(path='/api/v1/remediation-policies/p/revisions/1/approvals?actor_id=admin')[0] == 400
    for path in ('/api/v1/governed-executions/g/cancel', '/api/v1/governed-executions/g/outcome-checks',
                 '/api/v1/governed-resource-freezes/f/release', '/api/v1/governed-resource-manual-gates/m/resolutions',
                 '/api/v1/remediation-policies',
                 '/api/v1/remediation-policies/p/approvals/a/revoke'):
        assert call(path=path) is None
    assert call(method='GET') is None
    assert setup.owner.get(setup.policy['id']) == before


def test_success_audit_failure_rolls_back_approval_and_event(setup):
    before = setup.owner.get(setup.policy['id'])
    with closing(setup.database.connect()) as conn, conn:
        conn.execute("CREATE TRIGGER fail_policy_success BEFORE INSERT ON admin_audit "
                     "WHEN NEW.action='policy_approve' AND NEW.result='success' "
                     "BEGIN SELECT RAISE(ABORT,'controlled audit failure'); END")
    denial(setup, caller(setup)(), 500, 'policy_write_failed')
    assert setup.owner.get(setup.policy['id']) == before


def test_failed_denial_audit_never_turns_rejection_into_success(setup):
    before = setup.owner.get(setup.policy['id'])
    with closing(setup.database.connect()) as conn, conn:
        conn.execute("CREATE TRIGGER fail_all_audits BEFORE INSERT ON admin_audit "
                     "BEGIN SELECT RAISE(ABORT,'controlled audit failure'); END")
    result = caller(setup)(who=None)
    assert result[0] == 401 and result[1]['error']['code'] == 'unauthorized'
    assert setup.owner.get(setup.policy['id']) == before


def write_case(setup, operation):
    common = {'reason': 'manage policy', 'idempotency_key': 'management-key'}
    if operation == 'create':
        return ADMIN, {'content': content(), **common}
    if operation == 'revise':
        return ADMIN+'/'+setup.policy['id']+'/revisions', {
            'content': content(), 'expected_revision': 1, 'expected_seq': 1, **common}
    if operation == 'transition':
        return ADMIN+'/'+setup.policy['id']+'/transitions', {'state': 'disabled', 'expected_seq': 1, **common}
    approval = setup.approve(setup.policy)
    return PUBLIC+'/approvals/'+approval['id']+'/revoke', common


@pytest.mark.parametrize('cookie', [False, True])
def test_management_lifecycle_and_persistent_replays_through_http(setup, cookie):
    call = caller(setup)
    body = {'content': content(), 'reason': 'draft through HTTP', 'idempotency_key': 'draft-key'}
    first = call(path=ADMIN, who='admin', cookie=cookie, body=body)
    assert first[0] == 200
    assert call(path=ADMIN, who='admin', cookie=cookie, body=body) == first
    policy = first[1]['remediation_policy']
    assert policy['revisions'][0]['content_json']['target_selector']['match']['workload_name'] is None
    changed = content()
    changed['trigger']['alertnames'] = ['AnotherAlert']
    revision_body = {'content': changed, 'expected_revision': 1, 'expected_seq': 1,
                     'reason': 'revise through HTTP', 'idempotency_key': 'revise-key'}
    path = ADMIN+'/'+policy['id']+'/revisions'
    revised = call(path=path, who='admin', cookie=cookie, body=revision_body)
    assert revised[0] == 200 and revised[1]['remediation_policy']['revision'] == 2
    assert call(path=path, who='admin', cookie=cookie, body=revision_body) == revised
    stale = call(path=path, who='admin', body={**revision_body, 'idempotency_key': 'stale-key'})
    assert stale[0] == 409 and stale[1]['error']['code'] == 'policy_revision_changed'
    path = ADMIN+'/'+policy['id']+'/transitions'
    body = {'state': 'disabled', 'expected_seq': 2, 'reason': 'disable', 'idempotency_key': 'disable-key'}
    disabled = call(path=path, who='admin', cookie=cookie, body=body)
    assert disabled[0] == 200 and disabled[1]['remediation_policy']['state'] == 'disabled'
    assert call(path=path, who='admin', cookie=cookie, body=body) == disabled
    enabling = call(path=path, who='admin', body={**body, 'state': 'enabled', 'expected_seq': 3,
                                               'idempotency_key': 'enable-key'})
    assert enabling[0] == 409 and enabling[1]['error']['code'] == 'automation_unavailable'
    revoked = call(path=path, who='admin', body={**body, 'state': 'revoked', 'expected_seq': 3,
                                              'idempotency_key': 'revoke-policy-key'})
    assert revoked[0] == 200 and revoked[1]['remediation_policy']['state'] == 'revoked'
    rejected = call(path=path, who='admin', body={**body, 'expected_seq': 4, 'idempotency_key': 'revive-key'})
    assert rejected[0] == 409 and rejected[1]['error']['code'] == 'policy_revoked'
    assert AUTOMATION_EXECUTION_AVAILABLE is False


@pytest.mark.parametrize('operation', ['create', 'revise', 'transition'])
@pytest.mark.parametrize('case,status,code', [('session', 401, 'unauthorized'), ('csrf', 403, 'csrf_required'),
    ('fresh', 403, 'fresh_auth_required'), ('nonadmin', 403, 'forbidden')])
def test_management_requires_session_csrf_fresh_and_current_admin(setup, operation, case, status, code):
    path, body = write_case(setup, operation)
    before = setup.owner.list()
    options = dict(path=path, body=body, who='admin')
    if case == 'session':
        options['who'] = None
    elif case == 'csrf':
        options.update(cookie=True, csrf=False)
    elif case == 'fresh':
        setup.now[0] += 301
    else:
        options['who'] = 'approver'
    result = caller(setup)(**options)
    assert result[0] == status and result[1]['error']['code'] == code
    assert setup.owner.list() == before
    rows = [r for r in setup.audit.recent() if r['request_id'] == 'http-policy']
    assert len(rows) == 1 and rows[0]['result'] == code


@pytest.mark.parametrize('operation', ['create', 'revise', 'transition', 'revoke'])
def test_all_management_and_revoke_requests_require_key_and_exact_fields(setup, operation):
    path, body = write_case(setup, operation)
    before = setup.owner.list()
    for invalid in ({k: v for k, v in body.items() if k != 'idempotency_key'},
                    {**body, 'idempotency_key': ''}, {**body, 'actor_id': 'forged'},
                    {**body, 'reason': ' '}):
        result = caller(setup)(path=path, body=invalid, who='admin')
        assert result[0] == 400 and result[1]['error']['code'] == 'invalid_request'
    assert setup.owner.list() == before


def test_management_rechecks_session_after_http_gate(setup):
    setup.mutate('role-bindings', {'user_id': setup.users['other'], 'role': 'platform_administrator', 'scope_type': 'platform'})
    role = next(r for r in setup.identity.state()['role_bindings'] if r['user_id'] == setup.users['admin'])
    path, body = write_case(setup, 'create')
    before = setup.owner.list()
    result = caller(setup)(path=path, body=body, who='admin', before_owner=lambda:
        setup.mutate('role-bindings', {'active': False}, role['id']))
    assert result[0] == 401 and result[1]['error']['code'] == 'unauthorized'
    assert setup.owner.list() == before


def reader_target(setup):
    team = setup.mutate('teams', {'name': 'HTTP Readers'})
    member = setup.mutate('team-memberships', {'user_id': setup.users['other'], 'team_id': team['id']})
    setup.mutate('role-bindings', {'user_id': setup.users['other'], 'role': 'sre', 'scope_type': 'team', 'scope_id': team['id']})
    candidate = setup.catalog.refresh_discovery('cluster', [DiscoveryObservation(
        namespace='payments', workload_kind='Deployment', workload_name='checkout')])[0]
    service = setup.catalog.create_service(team_id=team['id'], name='HTTP Target', description='',
        actor_id=setup.users['admin'], reason='fixture', request_id='service')
    setup.catalog.confirm_binding(candidate_id=candidate['id'], service_id=service['id'],
        actor_id=setup.users['admin'], reason='fixture', request_id='binding')
    return member


def test_get_list_and_revision_use_live_visibility_and_only_visible_action_displays(setup):
    membership = reader_target(setup)
    call = caller(setup)
    before = setup.owner.list()
    audits = setup.audit.recent()
    setup.now[0] += 301
    for path in (PUBLIC, PUBLIC+'/'+setup.policy['id'], PUBLIC+'/'+setup.policy['id']+'/revisions/1'):
        status, response = call(path=path, method='GET', who='other', cookie=True, csrf=False)
        assert status == 200
        assert response['automation'] == {'execution_available': False, 'platform_limits': None,
                                          'usage': None, 'reason': 'automation_unavailable'}
        assert response['registered_actions'] == [{'policy_id': setup.policy['id'], 'revision': 1,
            'tool_revision': 'k8s_deployment_restart@1',
            'action_display': setup.registry.get('k8s_deployment_restart@1')['action_display'],
            'constraints': {'risk': 'mutate', 'reversible': False, 'rollback': 'none',
                            'post_check': 'annotation_and_rollout'}}]
        assert call(path=path, method='GET', who=None)[0] == 401
        assert call(path=path, method='GET', who='admin')[0] == 200
        denied = call(path=path, method='GET', who='outsider')
        if path == PUBLIC:
            assert denied[0] == 200 and denied[1]['remediation_policies'] == [] and denied[1]['registered_actions'] == []
        else:
            assert denied[0] == 404
    assert setup.owner.list() == before and setup.audit.recent() == audits
    setup.fresh()
    changed = content()
    changed['target_selector']['match']['namespace'] = 'another-namespace'
    path = ADMIN+'/'+setup.policy['id']+'/revisions'
    assert call(path=path, who='admin', body={'content': changed, 'expected_revision': 1, 'expected_seq': 1,
        'reason': 'change selector', 'idempotency_key': 'new-selector'})[0] == 200
    assert call(path=PUBLIC+'/'+setup.policy['id'], method='GET', who='other')[0] == 404
    old_path = PUBLIC+'/'+setup.policy['id']+'/revisions/1'
    historical = call(path=old_path, method='GET', who='other')
    assert historical[0] == 200
    assert [r['revision'] for r in historical[1]['remediation_policy']['revisions']] == [1]
    assert [r['revision'] for r in historical[1]['registered_actions']] == [1]
    setup.mutate('team-memberships', {'active': False}, membership['id'])
    assert call(path=old_path, method='GET', who='other')[0] == 401
    setup.issued['other'] = setup.sessions.issue(setup.issued['other'].actor)
    assert call(path=old_path, method='GET', who='other')[0] == 404


@pytest.mark.parametrize('who', ['approver', 'admin', 'other', 'outsider'])
def test_revoke_approval_uses_actual_operator_and_idempotency(setup, who):
    path, body = write_case(setup, 'revoke')
    if who == 'other':
        setup.grant('other')
    setup.fresh(who)
    before = setup.owner.list()
    call = caller(setup)
    first = call(path=path, body=body, who=who, cookie=True)
    if who == 'outsider':
        assert first[0] == 403 and first[1]['error']['code'] == 'authority_required'
        assert setup.owner.list() == before
        return
    assert first[0] == 200
    assert first[1]['remediation_policy_approval']['revoked_by'] == setup.users[who]
    after = setup.owner.list()
    assert call(path=path, body=body, who=who) == first
    assert setup.owner.list() == after
    conflict = call(path=path, body={**body, 'reason': 'changed intent'}, who=who)
    assert conflict[0] == 409 and conflict[1]['error']['code'] == 'idempotency_conflict'


@pytest.mark.parametrize('operation', ['create', 'revise', 'transition', 'revoke'])
def test_management_and_revoke_success_audit_failure_rolls_back(setup, operation):
    path, body = write_case(setup, operation)
    before = setup.owner.list()
    with closing(setup.database.connect()) as conn, conn:
        conn.execute("CREATE TRIGGER fail_policy_management BEFORE INSERT ON admin_audit "
                     "WHEN NEW.target_type='remediation-policy' AND NEW.result='success' "
                     "BEGIN SELECT RAISE(ABORT,'controlled audit failure'); END")
    result = caller(setup)(path=path, body=body, who='admin')
    assert result[0] == 500 and result[1]['error']['code'] == 'policy_write_failed'
    assert setup.owner.list() == before


def test_policy_routes_reject_queries_bad_sequences_and_unknown_records(setup):
    call = caller(setup)
    assert call(path=PUBLIC+'?actor_id=admin', method='GET', who='admin')[0] == 400
    assert call(path=PUBLIC+'/missing', method='GET', who='admin')[0] == 404
    assert call(path=PUBLIC+'/'+setup.policy['id']+'/revisions/99', method='GET', who='admin')[0] == 404
    path, body = write_case(setup, 'transition')
    for invalid in ({**body, 'expected_seq': True}, {**body, 'expected_seq': 0}, {**body, 'state': []}):
        assert call(path=path, body=invalid, who='admin')[0] == 400
    assert call(path=PUBLIC+'/approvals/missing/revoke', body={'reason': 'revoke', 'idempotency_key': 'missing'}, who='admin')[0] == 404


def test_revoke_requires_session_cookie_csrf_and_fresh_auth_before_owner(setup):
    path, body = write_case(setup, 'revoke')
    before = setup.owner.list()
    call = caller(setup)
    for options, status, code in (({'who': None}, 401, 'unauthorized'),
            ({'who': 'approver', 'cookie': True, 'csrf': False}, 403, 'csrf_required')):
        result = call(path=path, body=body, **options)
        assert result[0] == status and result[1]['error']['code'] == code
    setup.now[0] += 301
    result = call(path=path, body=body, who='approver')
    assert result[0] == 403 and result[1]['error']['code'] == 'fresh_auth_required'
    assert setup.owner.list() == before


@pytest.mark.parametrize('missing', ['risk', 'governed_action', 'reversible', 'rollback', 'post_check'])
def test_get_rejects_missing_registered_constraints_without_leaking_registry(setup, monkeypatch, missing):
    original = setup.registry.get
    def incomplete(tool_revision):
        tool = original(tool_revision)
        if missing in {'risk', 'governed_action'}:
            tool.pop(missing)
        else:
            tool['governed_action'].pop(missing)
        return tool
    monkeypatch.setattr(setup.registry, 'get', incomplete)
    before, audits = setup.owner.list(), setup.audit.recent()
    for path in (PUBLIC, PUBLIC+'/'+setup.policy['id'], PUBLIC+'/'+setup.policy['id']+'/revisions/1'):
        status, response = caller(setup)(path=path, method='GET', who='admin')
        assert status == 500 and response['error']['code'] == 'policy_read_failed'
        assert 'registered_actions' not in response
    assert setup.owner.list() == before and setup.audit.recent() == audits
