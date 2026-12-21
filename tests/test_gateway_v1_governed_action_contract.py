"""Formal reads/dispositions with real owners and synthetic SQLite; no network."""
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import jsonschema
import pytest
from governed_action_fixtures import (
    TABLES,
    corrupt,
    historical,
    insert,
    records,
    snapshot,
    state,
)

from aiops.contracts.governed_action import (
    AUTOMATION_EXECUTION_AVAILABLE,
    SCHEMAS,
    action_hash,
)
from apps.aiops_k8s_gateway import main
from apps.aiops_k8s_gateway.connector_commands import ConnectorCommands
from apps.aiops_k8s_gateway.gateway_sessions import GatewaySessions
from apps.aiops_k8s_gateway.governed_action_adapters import timestamp
from apps.aiops_k8s_gateway.governed_action_http import GovernedActionHTTPAdapter
from apps.aiops_k8s_gateway.governed_actions import GovernedActionError, GovernedActions
from apps.aiops_k8s_gateway.identity_administration import IdentityAdministration
from apps.aiops_k8s_gateway.identity_http import IdentityHTTPAdapter
from apps.aiops_k8s_gateway.investigation_automation_evidence import (
    InvestigationAutomationEvidence,
)
from apps.aiops_k8s_gateway.resource_reads import ResourceReads

ROOT = Path(__file__).resolve().parents[1]
ROUTES = {
    '/api/v1/governed-executions': ('GovernedExecutionListResponse', 'governed_executions'),
    '/api/v1/governed-executions/gx-1': ('GovernedExecutionResponse', 'governed_execution'),
    '/api/v1/governed-resource-freezes': ('ResourceFreezeListResponse', 'resource_freezes'),
    '/api/v1/governed-resource-manual-gates': ('ManualDispositionGateListResponse', 'manual_gates'),
}


@pytest.fixture
def production_wiring(tmp_path, monkeypatch):
    """Only configuration/clock/database seams; every owner and factory is real."""
    setup = disposition_state(tmp_path, reader=False)
    for name in tuple(os.environ):
        if name.startswith('AIOPS_'):
            monkeypatch.delenv(name)
    monkeypatch.setenv('AIOPS_IDENTITY_DB', str(setup.database.db_path))
    monkeypatch.setenv('AIOPS_DSH_SIGNING_KEY_PATH', str(tmp_path / 'unconfigured-signing-key'))
    monkeypatch.setattr(main, 'time', SimpleNamespace(time=lambda: setup.now[0], monotonic=time.monotonic))
    monkeypatch.setattr(main, '_DATABASE', setup.database)
    monkeypatch.setattr(main, '_CONNECTOR_ENROLLMENTS', setup.enrollments)
    setup.commands = ConnectorCommands(setup.database, clock=lambda: setup.now[0],
        available_connector_in=setup.enrollments.require_available_connector_in,
        lease_identity_matches_in=setup.enrollments.lease_identity_matches_in)
    monkeypatch.setattr(main, '_CONNECTOR_COMMANDS', setup.commands)
    monkeypatch.setattr(main, '_REMEDIATION_POLICIES', setup.owner)
    main._dsh_tool_access.cache_clear()
    main._observability_runtime.cache_clear()
    setup.enrollments.register('owned-credential', 'connector', 'cluster', namespace_scope=['payments'],
        capabilities=['execute', 'execute_governed_action'], commands=setup.commands, request_id='production-register')
    setup.enrollments.heartbeat('owned-credential', 'connector', 'cluster', status='online',
        failure_summary='', request_id='production-heartbeat')
    while (verification := setup.commands.poll('connector', 'cluster', 0)) is not None:
        setup.commands.start(verification['id'], 'connector', 'cluster', verification['lease_id'])
        setup.commands.submit_result(verification['id'], 'connector', 'cluster', verification['lease_id'],
            {'status': 'succeeded', 'stdout': '{"apiVersion":"v1","kind":"PodList","items":[]}',
             'stderr': '', 'exit_code': 0, 'truncated': False, 'error_code': None, 'error_message': None},
            request_id='production-verification', result_handler=setup.enrollments.record_verification_result_in)
    setup.production_actions = main._governed_actions()
    try:
        yield setup
    finally:
        main._dsh_tool_access.cache_clear()
        main._observability_runtime.cache_clear()


def production_request(setup, path, body, *, connector=False):
    token = 'owned-credential' if connector else setup.issued['other'].token
    handler = SimpleNamespace(path=path, command='POST', headers={'Authorization': 'Bearer '+token},
        request_id=lambda: 'production-contract', read_json_body=lambda: body, response=None,
        write_not_found=lambda: pytest.fail('Production route was not handled'))
    handler.write_json = lambda status, value: setattr(handler, 'response', (int(status), value))
    handler._dispatch = lambda route: main.GatewayHandler._dispatch(handler, route)
    main.GatewayHandler.do_POST(handler)
    return handler.response


def test_production_assembly_injects_real_owner_readers_and_false_gate(production_wiring):
    s = production_wiring
    actions = s.production_actions
    # Assembly contract: readers are bound public owner methods, never lambdas
    # that duplicate cross-owner SQL or fabricate acceptance.
    assert actions._policies is s.owner and actions._commands is s.commands
    assert actions._enrollments is s.enrollments
    assert isinstance(actions._candidate_in.__self__, main.DshInvestigations)
    assert isinstance(actions._evidence_in.__self__, InvestigationAutomationEvidence)
    assert isinstance(actions._outcome_reader.__self__, ResourceReads)
    with s.database.connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        with pytest.raises(GovernedActionError, match='automation_unavailable'):
            actions.reserve_in(conn, {'id': 'closed-production'}, request_id='closed-production')
    assert AUTOMATION_EXECUTION_AVAILABLE is False
    status, payload = production_request(s, RELEASE, INTENT)
    assert status == 200 and payload['resource_freeze']['released_by'] == s.users['other']
    assert s.production_actions.get('gx-1', session=s.issued['other'])['manual_gates'][0]['resolved_at'] is None


def test_production_outcome_uses_actual_read_command_and_keeps_unknown_slot(production_wiring):
    from dsh_gateway_fixtures import deployment
    s = production_wiring
    before = s.production_actions.get('gx-1', session=s.issued['other'])
    raw = deployment()
    raw['metadata'].update(namespace='payments', uid='uid-1')
    raw['spec']['replicas'] = 2
    raw['spec']['template']['metadata'] = {'annotations': {'aiops.dev/restart-request-id': 'gx-1'}}
    raw['status'].update(readyReplicas=2, availableReplicas=2, unavailableReplicas=0)
    poll = '/api/v1/connectors/commands/'
    identity = {'connector_id': 'connector', 'cluster_id': 'cluster'}
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(production_request, s, CHECK, INTENT)
        deadline = time.monotonic()+10
        command = None
        while command is None and time.monotonic() < deadline:
            status, response = production_request(s, poll+'poll', {**identity, 'wait_seconds': 0}, connector=True)
            assert status == 200, response
            command = response['command']
            if pending.done():
                assert pending.result()[0] == 200, pending.result()
            if command is None:
                time.sleep(0.01)
        assert command is not None and command['action'] == 'get_resource'
        lease = {**identity, 'lease_id': command['lease_id']}
        assert production_request(s, poll+command['id']+'/start', lease, connector=True)[0] == 200
        value = {'status': 'succeeded', 'stdout': json.dumps(raw), 'stderr': '', 'exit_code': 0,
                 'truncated': False, 'error_code': None, 'error_message': None}
        assert production_request(s, poll+command['id']+'/result', {**lease, 'result': value}, connector=True)[0] == 200
        status, payload = pending.result(timeout=10)
    assert status == 200, payload
    check = payload['outcome_check']
    assert check['effect'] == 'observed' and check['cessation_json']['status'] == 'unproven'
    assert check['fact_refs_json'] == [command['id']]
    after = s.production_actions.get('gx-1', session=s.issued['other'])
    assert after['execution']['status'] == 'effect_observed'
    assert after['execution']['slot_released_at'] is None
    assert after['grant'] == before['grant'] and after['manual_gates'] == before['manual_gates']
    assert after['resource_freezes'] == before['resource_freezes']
    assert production_request(s, CHECK, INTENT) == (status, payload)
    rejected(production_request(s, ACCEPT, {**INTENT, 'idempotency_key': 'production-accept',
        'outcome_check_id': check['id'], 'outcome_check_hash': check['content_hash']}), 409, 'execution_still_possible')


def error(code, message, request_id):
    return {'service': 'aiops-k8s-gateway', 'status': 'failed', 'request_id': request_id,
            'error': {'code': code, 'message': message}}


def validate_response(name, payload):
    spec = json.loads((ROOT / 'api/openapi/gateway-v1.json').read_text())
    resolver = jsonschema.RefResolver.from_schema(spec)
    jsonschema.Draft202012Validator(spec['components']['schemas'][name], resolver=resolver).validate(payload)


def caller(setup):
    def no_login(*args):
        raise AssertionError('GET must not log in')
    identity = IdentityHTTPAdapter(setup.sessions, setup.identity, setup.audit, no_login,
                                   lambda h: 'owned-request', error)
    adapter = GovernedActionHTTPAdapter(setup.actions, identity.request_session, lambda h: 'owned-request', error,
                                        identity.csrf_valid, setup.sessions.is_fresh, setup.audit)
    def call(path, *, who='other', method='GET', body=None, cookie=False, csrf=False):
        results = []
        token = setup.issued[who].token if who else ''
        headers = {'Cookie': 'aiops_session='+token} if cookie else {'Authorization': 'Bearer '+token}
        if csrf:
            csrf_results = []
            identity.dispatch(SimpleNamespace(command='GET', path='/auth/csrf', headers=headers,
                write_json=lambda status, payload: csrf_results.append((status, payload))), '/auth/csrf')
            headers['X-CSRF-Token'] = csrf_results[0][1]['csrf_token']
        handler = SimpleNamespace(command=method, path=path, headers=headers, read_json_body=lambda: body,
                                  write_json=lambda status, body: results.append((status, body)))
        handled = adapter.dispatch(handler, urlsplit(path).path)
        assert len(results) == int(handled)
        return results[0] if handled else None
    return call


def test_formal_get_routes_and_current_visibility(tmp_path):
    setup = state(tmp_path)
    call = caller(setup)
    assert call('/api/v1/governed-executions')[1]['governed_executions'] == []
    assert call('/api/v1/governed-executions', who=None)[0] == 401
    historical(setup)
    before = snapshot(setup)
    for path, (schema, key) in ROUTES.items():
        status, body = call(path)
        assert status == 200
        assert body[key]
        validate_response(schema, body)
        assert body['request_id'] == 'owned-request'
        for who in (None, 'outsider', 'admin', 'approver'):
            status, body = call(path, who=who)
            if who is None:
                assert status == 401 and body['error']['code'] == 'unauthorized'
            elif key == 'governed_execution':
                assert status == 404 and body['error']['code'] == 'not_found'
            else:
                assert status == 200 and body[key] == []
            validate_response('ErrorResponse' if status != 200 else schema, body)
    assert call('/api/v1/governed-executions?incident_id=incident-1&policy_id='+setup.policy['id'])[1]['governed_executions']
    assert call('/api/v1/governed-executions?incident_id=other')[1]['governed_executions'] == []
    assert call('/api/v1/governed-executions/%67x-1')[0] == 200
    for path in ('/api/v1/governed-executions?incident_id=%ff', '/api/v1/governed-executions?incident_id=%ZZ',
                 '/api/v1/governed-executions?unknown=1', '/api/v1/governed-executions?policy_id=',
                 '/api/v1/governed-executions?incident_id=a&incident_id=b', '/api/v1/governed-executions?bad',
                 '/api/v1/governed-resource-freezes?incident_id=a', '/api/v1/governed-executions/gx-1?policy_id=a',
                 '/api/v1/governed-executions/%2f', '/api/v1/governed-executions/%ZZ', '/api/v1/governed-executions/%ff'):
        status, body = call(path)
        assert status == 400 and body['error']['code'] == 'invalid_request'
        validate_response('ErrorResponse', body)
    assert snapshot(setup) == before
    corrupt(setup, 'governed_executions', 'frozen_action_json=?', ('{broken',))
    for path, (schema, key) in ROUTES.items():
        status, body = call(path)
        assert status == 500 and body['error']['code'] == 'governed_record_invalid'
        assert 'broken' not in json.dumps(body) and 'SQL' not in json.dumps(body)
        assert call(path, who='outsider')[0] == (404 if key == 'governed_execution' else 200)


def test_no_mutation_routes_or_read_side_effects(tmp_path):
    setup = state(tmp_path)
    historical(setup)
    call = caller(setup)
    before = snapshot(setup)
    for path in ROUTES:
        for method in ('POST', 'PUT', 'PATCH', 'DELETE'):
            assert call(path, method=method) is None
    for path in ('/api/v1/governed-executions/gx-1/cancel', '/api/v1/remediation-policies'):
        assert call(path, method='POST') is None
    for path in ROUTES:
        assert call(path)[0] == 200
    assert snapshot(setup) == before


def test_main_assembly_and_openapi_match_shared_dtos():
    # Assembly is checked as text; no main import/startup or claim of runtime proof.
    main = (ROOT / 'apps/aiops_k8s_gateway/main.py').read_text()
    for needle in ('from .governed_actions import GovernedActions', 'from .governed_action_http import GovernedActionHTTPAdapter',
                   'actions = _governed_actions()',
                   'session_is_current_in=GatewaySessions.is_current_in',
                   'GovernedActionHTTPAdapter(actions, identity.request_session, _request_id, _error_payload,',
                   'identity.csrf_valid, sessions.is_fresh, audit)'):
        assert needle in main
    spec = json.loads((ROOT / 'api/openapi/gateway-v1.json').read_text())
    for name in TABLES:
        assert spec['components']['schemas'][name] == SCHEMAS[name]
    paths = {p: value for p, value in spec['paths'].items() if p.startswith('/api/v1/governed-')}
    assert set(paths) == {p.replace('/gx-1', '/{execution_id}') for p in ROUTES} | set(WRITE_SCHEMAS)
    assert all(set(paths[p]) == {'post'} for p in WRITE_SCHEMAS)
    assert AUTOMATION_EXECUTION_AVAILABLE is False
    assert 'evaluate_pending(' not in main and 'AutomationExecution(' not in main


def test_current_session_loss_is_not_an_empty_success(tmp_path):
    setup = state(tmp_path)
    call = caller(setup)
    historical(setup)
    setup.sessions.revoke(setup.issued['other'].token)
    for path in ROUTES:
        status, body = call(path)
        assert status == 401 and body['error']['code'] == 'unauthorized'


WRITE_SCHEMAS = {
    '/api/v1/governed-executions/{execution_id}/outcome-checks':
        ('GovernedOutcomeCheckRequest', 'GovernedOutcomeCheckResponse', 'outcome_check', 'OutcomeCheck'),
    '/api/v1/governed-executions/{execution_id}/outcome-acceptances':
        ('GovernedOutcomeAcceptanceRequest', 'GovernedOutcomeAcceptanceResponse', 'outcome_disposition', 'OutcomeDisposition'),
    '/api/v1/governed-resource-freezes/{freeze_id}/release':
        ('GovernedFreezeReleaseRequest', 'GovernedFreezeReleaseResponse', 'resource_freeze', 'ResourceFreeze'),
    '/api/v1/governed-resource-manual-gates/{gate_id}/resolutions':
        ('GovernedManualGateResolutionRequest', 'GovernedManualGateResolutionResponse', 'manual_gate', 'ManualDispositionGate'),
}
CHECK = '/api/v1/governed-executions/gx-1/outcome-checks'
ACCEPT = '/api/v1/governed-executions/gx-1/outcome-acceptances'
RELEASE = '/api/v1/governed-resource-freezes/freeze-1/release'
RESOLVE = '/api/v1/governed-resource-manual-gates/gate-1/resolutions'
INTENT = {'reason': 'independent human inspection', 'idempotency_key': 'http-disposition'}


def disposition_state(tmp_path, *, reader=True):
    """Seed explicit unknown history; no automatic reserve/dispatch/worker ran."""
    setup = state(tmp_path)
    setup.now[0] += 600  # Disposition happens after the synthetic freeze opened.
    values = records(setup)
    frozen = values['GovernedExecution']['frozen_action_json']
    with closing(setup.database.connect()) as conn:
        fingerprint = setup.authorization.fingerprint_in(conn, setup.target_id)
        command_id = conn.execute("SELECT id FROM connector_commands WHERE action='get_resource' LIMIT 1").fetchone()[0]
    frozen['binding_fingerprint'] = fingerprint
    hashed = action_hash(frozen)
    for name in ('GovernedApproval', 'GovernedExecution', 'GovernedGrant'):
        values[name]['action_hash'] = hashed
    values['GovernedEvent']['refs_json']['action_hash'] = hashed
    historical(setup, values)
    # The read Command is only a synthetic FK identity, not execution evidence.
    with closing(setup.database.connect()) as conn, conn:
        for seq, status in ((2, 'dispatched'), (3, 'started'), (4, 'unknown_outcome')):
            event = deepcopy(values['GovernedEvent'])
            event.update(seq=seq, before_status='reserved' if seq == 2 else ('dispatched' if seq == 3 else 'started'),
                         after_status=status, event_type='synthetic_history')
            event['refs_json']['command_id'] = command_id
            insert(conn, TABLES['GovernedEvent'], event)
            conn.execute('UPDATE governed_executions SET seq=?,status=?,command_id=?,dispatched_at=?,started_at=?, '
                'execution_expires_at=?,quota_anchor_at=? WHERE id=?', (seq, status, command_id, timestamp(setup.now[0]),
                None if seq == 2 else timestamp(setup.now[0]),
                None if seq == 2 else timestamp(setup.now[0]+frozen['execution_timeout_seconds']),
                timestamp(setup.now[0]), 'gx-1'))
    setup.outcome_calls = []
    def outcome(execution, *, authorized_scope, request_id):
        assert authorized_scope.actor_id == setup.users['other']
        setup.outcome_calls.append(request_id)
        return {'execution_id': execution['id'], 'command_id': execution['command_id'],
            'action_hash': execution['action_hash'], 'target_id': execution['target_id'],
            'binding_fingerprint': fingerprint, 'observed_at': timestamp(setup.now[0]),
            'uid': frozen['target']['anchor']['metadata']['uid'], 'annotation': execution['id'],
            'rollout_settled': True, 'fact_refs': ['synthetic-controlled-observation'], 'gaps': []}
    setup.actions = GovernedActions(setup.database,
        authorize_resource_read_in=setup.authorization.authorize_resource_read_in,
        session_is_current_in=GatewaySessions.is_current_in, user_active_in=IdentityAdministration.user_active_in,
        clock=lambda: setup.now[0], authorities=setup.authorities, outcome_reader=outcome if reader else None)
    registration = setup.registry.get('k8s_deployment_restart@1')
    setup.registry.transition(registration['tool_revision'], state='enabled', expected_seq=registration['seq'],
        session=setup.fresh(), reason='synthetic observation registration', request_id='http-tool')
    setup.operator_authority = setup.grant('other')
    setup.fresh('other')
    return setup


def post(call, path, body=None, **kwargs):
    return call(path, method='POST', body=INTENT if body is None else body, **kwargs)


def rejected(response, status, code):
    assert response[0] == status and response[1]['error']['code'] == code
    validate_response('ErrorResponse', response[1])


def audits(setup):
    with closing(setup.database.connect()) as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM admin_audit WHERE target_type='governed-action' ORDER BY id")]


def test_check_release_dtos_idempotency_and_independent_guards(tmp_path):
    setup = disposition_state(tmp_path)
    call = caller(setup)
    before = setup.actions.get('gx-1', session=setup.issued['other'])
    status, payload = post(call, CHECK, cookie=True, csrf=True)
    assert status == 200
    validate_response('GovernedOutcomeCheckResponse', payload)
    check = payload['outcome_check']
    assert check['checked_by'] == setup.users['other'] and check['cessation_json']['status'] == 'unproven'
    assert check['current_environment'] == 'test'
    assert post(call, CHECK)[1] == payload and len(setup.outcome_calls) == 1
    rejected(post(call, CHECK, {**INTENT, 'reason': 'different intent'}), 409, 'idempotency_conflict')
    observed = setup.actions.get('gx-1', session=setup.issued['other'])
    assert observed['execution']['status'] == 'effect_observed'
    for field in ('slot_released_at', 'quota_anchor_at', 'disposition_id'):
        assert observed['execution'][field] == before['execution'][field]
    assert observed['grant'] == before['grant'] and observed['resource_freezes'] == before['resource_freezes']
    assert observed['manual_gates'] == before['manual_gates']
    acceptance = {**INTENT, 'idempotency_key': 'accept', 'outcome_check_id': check['id'], 'outcome_check_hash': check['content_hash']}
    rejected(post(call, ACCEPT, acceptance), 409, 'execution_still_possible')
    rejected(post(call, ACCEPT, {**acceptance, 'outcome_check_hash': '0'*64}), 409, 'outcome_check_changed')
    rejected(post(call, RESOLVE, {**INTENT, 'new_approval_ref': 'claimed-approval',
                                'completed_disposition_ref': 'claimed-completed-phase'}), 409, 'manual_disposition_required')
    # Another currently authorized User can dispose after the original approver leaves.
    setup.authorities.update(setup.authority['id'], active=False, actor_id=setup.users['admin'],
                             reason='departed', request_id='departed')
    release = {**INTENT, 'idempotency_key': 'release'}
    status, payload = post(call, RELEASE, release)
    assert status == 200
    validate_response('GovernedFreezeReleaseResponse', payload)
    assert payload['resource_freeze']['released_by'] == setup.users['other']
    audit_count = len(audits(setup))
    assert post(call, RELEASE, release)[1] == payload and len(audits(setup)) == audit_count
    rejected(post(call, RELEASE, {**release, 'reason': 'changed'}), 409, 'idempotency_conflict')
    final = setup.actions.get('gx-1', session=setup.issued['other'])
    assert {k: v for k, v in final['execution'].items() if k != 'seq'} == {
        k: v for k, v in observed['execution'].items() if k != 'seq'}
    assert final['grant'] == before['grant']
    assert final['manual_gates'] == before['manual_gates'] and final['disposition'] is None
    assert all(row['actor_id'] == setup.users['other'] for row in audits(setup))
    assert final['events'][-1]['refs_json']['authority_ids_json'] == [setup.operator_authority['id']]
    assert AUTOMATION_EXECUTION_AVAILABLE is False


def test_real_session_csrf_fresh_authority_revocation_and_current_environment(tmp_path):
    setup = disposition_state(tmp_path)
    call = caller(setup)
    before = snapshot(setup)
    rejected(post(call, RELEASE, who=None), 401, 'unauthorized')
    rejected(post(call, RELEASE, cookie=True), 403, 'csrf_required')
    for who in ('admin', 'outsider'):
        setup.fresh(who)
        rejected(post(call, RELEASE, who=who), 403, 'authority_revoked')
    setup.now[0] += 301
    rejected(post(call, RELEASE), 403, 'fresh_auth_required')
    setup.fresh('other')
    setup.authorities.update(setup.operator_authority['id'], active=False, actor_id=setup.users['admin'],
                             reason='revoke', request_id='revoke')
    rejected(post(call, RELEASE), 403, 'authority_revoked')
    setup.authorities.update(setup.operator_authority['id'], active=True, actor_id=setup.users['admin'],
                             reason='restore test authority', request_id='restore')
    setup.enrollments.update_cluster('cluster', payload={'environment': 'prod', 'mutation_enabled': False},
        actor_id=setup.users['admin'], reason='move environment', request_id='environment')
    rejected(post(call, RELEASE), 403, 'authority_revoked')
    authority = setup.authorities.create(user_id=setup.users['other'], environment='prod', scope_type='namespace',
        scope={'cluster_id': 'cluster', 'namespace': 'payments'}, actor_id=setup.users['admin'],
        reason='current operator', request_id='prod-authority')
    assert snapshot(setup) == before
    status, _ = post(call, RELEASE)
    assert status == 200
    event = setup.actions.get('gx-1', session=setup.issued['other'])['events'][-1]
    assert event['refs_json']['current_environment'] == 'prod'
    assert event['refs_json']['authority_ids_json'] == [authority['id']]
    setup.sessions.revoke(setup.issued['other'].token)
    rejected(post(call, RELEASE), 401, 'unauthorized')
    assert any(row['reason'] == 'csrf_required' for row in audits(setup))


@pytest.mark.parametrize('path,body', [
    (CHECK, None), (CHECK, []), (CHECK, {**INTENT, 'actor_id': 'claimed-user'}),
    (CHECK, {**INTENT, 'cessation': True}), (CHECK, {**INTENT, 'reason': ' '}),
    (RELEASE, {**INTENT, 'idempotency_key': 'x'*201}),
    (ACCEPT, {**INTENT, 'outcome_check_id': 'check', 'outcome_check_hash': 'not-a-hash'}),
    (RESOLVE, {**INTENT, 'new_approval_ref': 'approval'}),
    (RELEASE+'?unexpected=1', INTENT), (RELEASE+'?', {**INTENT, 'authority': True}),
    (RELEASE.replace('freeze-1', '%2f'), INTENT), (RELEASE.replace('freeze-1', '%ZZ'), INTENT),
    (RELEASE.replace('freeze-1', '%ff'), INTENT), (RELEASE.replace('freeze-1', '%00'), INTENT),
    (RELEASE.replace('freeze-1', 'x'*201), INTENT), (RELEASE.replace('freeze-1', ''), INTENT),
])
def test_write_input_rejected_before_owner_without_side_effects(tmp_path, path, body):
    setup = disposition_state(tmp_path)
    before = snapshot(setup)
    rejected(caller(setup)(path, method='POST', body=body), 400, 'invalid_request')
    assert snapshot(setup) == before and setup.outcome_calls == []
    assert audits(setup)[-1]['result'] == 'denied'


def test_method_surface_openapi_requests_and_generated_consumers(tmp_path):
    setup = disposition_state(tmp_path)
    call = caller(setup)
    before = snapshot(setup)
    for path in (CHECK, ACCEPT, RELEASE, RESOLVE):
        for method in ('GET', 'PUT', 'PATCH', 'DELETE'):
            assert call(path, method=method) is None
    assert post(call, '/api/v1/governed-executions/gx-1/cancel') is None
    assert snapshot(setup) == before
    spec = json.loads((ROOT / 'api/openapi/gateway-v1.json').read_text())
    generated = (ROOT / 'apps/aiops_console_web/src/api/schema.d.ts').read_text()
    for path, (request, response, key, dto) in WRITE_SCHEMAS.items():
        operation = spec['paths'][path]['post']
        assert operation['requestBody']['content']['application/json']['schema']['$ref'].endswith('/'+request)
        assert operation['responses']['200']['content']['application/json']['schema']['$ref'].endswith('/'+response)
        assert spec['components']['schemas'][response]['properties'][key] == {'$ref': '#/components/schemas/'+dto}
        assert path in generated and operation['operationId'] in generated
        assert {400, 401, 403, 404, 409, 500, 503} <= {int(k) for k in operation['responses']}
        example = {**INTENT}
        if 'Acceptance' in request:
            example.update(outcome_check_id='check', outcome_check_hash='a'*64)
        if 'Resolution' in request:
            example.update(new_approval_ref='approval', completed_disposition_ref='completed')
        validate_response(request, example)
        with pytest.raises(jsonschema.ValidationError):
            validate_response(request, {**example, 'cessation': True})


def test_missing_reader_and_audit_failure_are_not_success(tmp_path):
    setup = disposition_state(tmp_path, reader=False)
    call = caller(setup)
    before = snapshot(setup)
    rejected(post(call, CHECK), 503, 'outcome_query_unavailable')
    assert snapshot(setup) == before
    # Audit is part of the owner transaction. A failed audit rolls back release
    # and its event; no grant, quota, freeze or manual gate change survives.
    with closing(setup.database.connect()) as conn, conn:
        conn.execute("CREATE TRIGGER reject_http_audit BEFORE INSERT ON admin_audit "
                     "BEGIN SELECT RAISE(ABORT,'synthetic HTTP audit failure'); END")
    rejected(post(call, RELEASE), 500, 'governed_write_failed')
    rejected(post(call, RELEASE, cookie=True), 500, 'governed_write_failed')
    assert snapshot(setup) == before
    assert 'synthetic HTTP audit failure' not in json.dumps(post(call, RELEASE)[1])
