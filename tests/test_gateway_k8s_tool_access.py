"""K8s builtin public Tool Access behaviour using actual isolated owners."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from tool_access_fixtures import issuing_input
import json
import threading

import pytest

from aiops.contracts.dsh import validate
from aiops.k8s.tool_contract import TOOL_DEFINITIONS
from apps.aiops_k8s_gateway.gateway_audit import GatewayAudit
from apps.aiops_k8s_gateway.resource_reads import ResourceReads
from apps.aiops_k8s_gateway.tool_access import ToolAccessError, ToolContext, ToolLimits
from apps.aiops_k8s_gateway.tool_registry import ToolRegistry
from test_gateway_k8s_tool_reads import bind_service, bundle, for_tool
from tool_access_fixtures import tool_state, rows, change


def k8s_state(tmp_path, *, service='checkout-service'):
    f = tool_state(tmp_path, limits=ToolLimits(max_calls=8, max_result_bytes=131072))
    bind_service(f.state, service)
    f.raw, f.after_read, f.after_wait = bundle(), None, None
    f.mutate_result = None
    f.raw_for_command = None
    def wait(command_id):
        command = f.state.commands.get(command_id)
        parameters = command['parameters']
        if parameters['resource_kind'] == 'deployments':
            raw = deepcopy(f.raw['deployment'])
            raw['metadata']['resourceVersion'] = '1'
        else:
            tool = 'k8s_events' if 'events' in parameters['include'] else (
                'k8s_service' if parameters['include'] == ['service'] else 'k8s_pods')
            raw, _ = for_tool(f.raw, tool, service_name=parameters.get('service_name'))
        if f.raw_for_command:
            raw = f.raw_for_command(command, raw)
        result = f.state.finish_read(command_id, data=raw)
        if f.after_wait:
            f.after_wait()
        if f.mutate_result:
            f.mutate_result(result)
        return result
    reads = ResourceReads(f.state.database, f.state.authorization, f.state.commands,
                          clock=lambda: f.state.now[0], wait_for_result=wait)
    original = reads.read_k8s
    def read(*args, **kwargs):
        value = original(*args, **kwargs)
        if f.after_read:
            f.after_read()
        return value
    reads.read_k8s = read
    f.core = f.build(reads=reads)
    stage = f.core.prepare_phase('grant_issue', None, __import__('time').monotonic() + 12)
    with f.state.database.connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        f.grant = f.core.issue_grant_in(conn, stage, principal=f.principal, scope=f.scope,
            context_kind='chat', context_id='chat-1', native_id='native-1', issuing_input_id='dynamic')
    f.invoke_tool = lambda tool='k8s_pods', arguments=None: f.invoke(f.call(
        tool=tool, arguments=arguments or {}))
    return f


def denial(f):
    return [row for row in GatewayAudit(f.state.database).recent() if row['action'] == 'tool_call_denied'][0]


@pytest.mark.parametrize('tool', list(TOOL_DEFINITIONS))
def test_real_seed_manifest_dispatch_and_accepted_display(tmp_path, tool):
    f = k8s_state(tmp_path)
    manifest = {item['name']: item for item in f.grant['tools']}
    assert set(manifest) == {'k8s_deployment_status', *TOOL_DEFINITIONS}
    assert (f.grant['max_calls'], f.grant['max_result_bytes']) == (8, 131072)
    registration = ToolRegistry(f.state.database, adapters={}, mcp=None).get(tool + '@1')
    for key in ('input_schema', 'input_limits', 'output_schema', 'display', 'max_result_bytes'):
        assert registration[key] == TOOL_DEFINITIONS[tool][key]
    assert registration['state'] == 'enabled' and registration['provider_kind'] == 'builtin'
    result = f.invoke_tool(tool)
    validate('DshToolCallResult', result)
    call = rows(f, 'tool_calls')[-1]
    assert result['fact']['tool_revision'] == tool + '@1' and call['command_ref']
    assert result['fact']['source']['ref'] == registration['provider_ref']['adapter'] + '@1'
    assert json.loads(rows(f, 'tool_session_anchors')[0]['anchor_json']) == {'metadata': {'uid': 'uid-checkout'}}
    context = ToolContext('chat', 'chat-1', 'native-1', f.scope.actor_id,
                          f.scope.deployment_target_id, f.scope.binding_fingerprint)
    with f.state.database.connect() as conn:
        accepted = f.core.accepted_facts_in(conn, context=context, fact_ids=[result['fact']['fact_id']], principal=f.principal, input_operation_id=issuing_input(f, f.grant))
    assert accepted == [{'tool_revision': tool + '@1', 'fact': result['fact'], 'display': TOOL_DEFINITIONS[tool]['display']}]


@pytest.mark.parametrize('tool,args', [
    ('k8s_pods', {'target_id': 'elsewhere'}), ('k8s_pods', {'namespace': 'other'}),
    ('k8s_pods', {'pod_name': 'bad/name'}), ('k8s_events', {'limit': 51}),
    ('k8s_events', {'limit': True}), ('k8s_events', {'selector': 'x=y'}),
    ('k8s_service', {'uid': 'other'}),
])
def test_arguments_rejected_before_command(tmp_path, tool, args):
    f = k8s_state(tmp_path)
    before = rows(f, 'connector_commands')
    with pytest.raises(ToolAccessError) as exc:
        f.invoke_tool(tool, args)
    assert exc.value.code == 'invalid_request'
    assert rows(f, 'connector_commands') == before
    assert rows(f, 'tool_session_anchors') == []


@pytest.mark.parametrize('tool,old,new', [
    ('k8s_service', 'checkout-service', 'renamed'), ('k8s_service', 'checkout-service', None),
    ('k8s_events', 'checkout-service', 'renamed'), ('k8s_events', 'checkout-service', None),
    ('k8s_events', None, 'checkout-service'),
])
@pytest.mark.parametrize('stage', ['read_delivery', 'final_tx_b'])
def test_service_snapshot_withheld_without_session_revocation(tmp_path, tool, old, new, stage):
    f = k8s_state(tmp_path, service=old)
    mutate = lambda: bind_service(f.state, new)
    if stage == 'read_delivery':
        f.after_wait = mutate
    else:
        f.after_read = mutate
    with pytest.raises(ToolAccessError) as exc:
        f.invoke_tool(tool)
    assert exc.value.code == 'result_withheld'
    call = rows(f, 'tool_calls')[-1]
    assert (call['state'], call['error_code']) == ('withheld', 'scope_changed')
    assert rows(f, 'tool_sessions')[0]['state'] == 'active'
    assert rows(f, 'tool_grants')[-1]['state'] == 'active'
    assert rows(f, 'tool_session_anchors') == rows(f, 'tool_fact_payloads') == []
    audit = denial(f)
    assert audit['after']['command_ref'] == call['command_ref']
    assert audit['after']['reason'] == 'read_snapshot_changed'
    f.after_read = f.after_wait = None
    assert f.invoke_tool('k8s_pods')['status'] == 'fetched'


def test_pod_only_ignores_service_drift_at_final_delivery(tmp_path):
    f = k8s_state(tmp_path)
    f.after_read = lambda: bind_service(f.state, None)
    assert f.invoke_tool()['status'] == 'fetched'
    command = f.state.commands.get(rows(f, 'tool_calls')[-1]['command_ref'])
    assert command['parameters']['include'] == ['pods', 'replicasets']
    assert 'service_name' not in command['parameters']


def test_cross_tool_anchor_status_first_and_uid_replacement_revokes(tmp_path):
    f = k8s_state(tmp_path)
    assert f.invoke_tool('k8s_deployment_status')['status'] == 'fetched'
    assert f.invoke_tool('k8s_events')['status'] == 'fetched'
    f.raw['deployment']['metadata']['uid'] = 'replacement'
    with pytest.raises(ToolAccessError) as exc:
        f.invoke_tool('k8s_service')
    assert exc.value.code == 'result_withheld'
    assert rows(f, 'tool_sessions')[0]['state'] == 'revoked'
    assert rows(f, 'tool_calls')[-1]['error_code'] == 'scope_changed'
    assert json.loads(rows(f, 'tool_session_anchors')[0]['anchor_json'])['metadata']['uid'] == 'uid-checkout'
    assert f.issue() is None


@pytest.mark.parametrize('drift', ['uid', 'binding'])
def test_service_snapshot_drift_cannot_mask_uid_or_binding_revocation(tmp_path, drift):
    f = k8s_state(tmp_path)
    assert f.invoke_tool()['status'] == 'fetched'
    if drift == 'uid':
        f.raw['deployment']['metadata']['uid'] = 'replacement'
    def change_snapshot():
        bind_service(f.state, 'renamed')
        if drift == 'binding':
            binding = rows(f, 'resource_bindings')[0]
            f.state.catalog.correct_binding(binding_id=binding['id'], service_id=binding['service_id'],
                actor_id='admin', reason='binding changed', request_id='concurrent-binding')
    f.after_wait = change_snapshot
    with pytest.raises(ToolAccessError) as exc:
        f.invoke_tool('k8s_service')
    assert exc.value.code == 'result_withheld'
    assert rows(f, 'tool_sessions')[0]['state'] == 'revoked'
    assert rows(f, 'tool_calls')[-1]['error_code'] == 'scope_changed'
    assert len(rows(f, 'tool_fact_payloads')) == 1
    assert denial(f)['after'].get('reason') != 'read_snapshot_changed'


@pytest.mark.parametrize('mode,gap', [('ownership', 'invalid_response'), ('oversize', 'output_truncated')])
def test_bundle_failure_and_single_limit_have_gap_real_command_and_no_anchor(tmp_path, mode, gap):
    f = k8s_state(tmp_path)
    if mode == 'ownership':
        f.raw['pods'][0]['metadata']['ownerReferences'][0]['uid'] = 'other-replicaset'
    else:
        # Raw bundle limit is enforced before untrusted JSON reaches projection.
        f.mutate_result = lambda result: result['result'].update(stdout='x' * (1024 * 1024 + 1))
    with pytest.raises(ToolAccessError) as exc:
        f.invoke_tool()
    assert (exc.value.code, exc.value.gap) == ('connector_read_failed', gap)
    call = rows(f, 'tool_calls')[-1]
    assert call['state'] == 'failed' and call['command_ref']
    audit = denial(f)['after']
    assert (audit['command_ref'], audit['gap']) == (call['command_ref'], gap)
    assert rows(f, 'tool_session_anchors') == rows(f, 'tool_fact_payloads') == []
    assert rows(f, 'tool_grants')[-1]['result_bytes_used'] == 0
    f.raw, f.mutate_result = bundle(), None
    f.raw['deployment']['metadata']['uid'] = 'new-after-failure'
    assert f.invoke_tool('k8s_service')['status'] == 'fetched'


@pytest.mark.parametrize('point', ['payload', 'anchor', 'audit'])
def test_tx_b_failure_rolls_back_fact_anchor_bytes_and_fetch(tmp_path, point):
    f = k8s_state(tmp_path)
    table, condition = {'payload': ('tool_fact_payloads', '1'), 'anchor': ('tool_session_anchors', '1'),
                        'audit': ('admin_audit', "NEW.action='tool_call_fetched'")}[point]
    change(f, 'CREATE TRIGGER reject_delivery BEFORE INSERT ON ' + table + ' WHEN ' + condition
           + " BEGIN SELECT RAISE(ABORT,'unavailable'); END")
    with pytest.raises(ToolAccessError) as exc:
        f.invoke_tool()
    assert exc.value.code == 'audit_unavailable'
    assert rows(f, 'tool_session_anchors') == rows(f, 'tool_fact_payloads') == []
    assert rows(f, 'tool_calls')[-1]['state'] == 'admitted'
    assert rows(f, 'tool_grants')[-1]['result_bytes_used'] == 0
    assert not any(row['action'] == 'tool_call_fetched' for row in GatewayAudit(f.state.database).recent())


@pytest.mark.parametrize('drift', ['user', 'binding'])
def test_final_delivery_revalidates_rights_and_binding(tmp_path, drift):
    f = k8s_state(tmp_path)
    def mutate():
        if drift == 'user':
            change(f, "UPDATE users SET disabled=1 WHERE id='" + f.scope.actor_id + "'")
        else:
            binding = rows(f, 'resource_bindings')[0]
            f.state.catalog.correct_binding(binding_id=binding['id'], service_id=binding['service_id'],
                actor_id='admin', reason='binding revision', request_id='binding-change')
    f.after_read = mutate
    with pytest.raises(ToolAccessError) as exc:
        f.invoke_tool()
    assert exc.value.code == 'result_withheld'
    assert rows(f, 'tool_calls')[-1]['state'] == 'withheld'
    assert rows(f, 'tool_fact_payloads') == rows(f, 'tool_session_anchors') == []
    assert denial(f)['after']['command_ref'] == rows(f, 'tool_calls')[-1]['command_ref']
    assert rows(f, 'tool_grants')[-1]['state'] == 'revoked'


@pytest.mark.parametrize('different', [False, True])
def test_concurrent_first_results_pin_only_first_accepted_uid(tmp_path, different):
    f = k8s_state(tmp_path)
    ready = threading.Barrier(2)
    def before_delivery():
        ready.wait(timeout=5)
    f.after_read = before_delivery
    if different:
        def replace_uid(command, raw):
            if command['parameters']['include'] == ['service']:
                raw['deployment']['metadata']['uid'] = 'replacement'
            return raw
        f.raw_for_command = replace_uid
    def invoke(tool):
        try:
            return f.invoke_tool(tool)
        except ToolAccessError as exc:
            return exc.code
    # Both complete original-bundle verification before either final transaction.
    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(invoke, 'k8s_service')
        b = pool.submit(invoke, 'k8s_events')
        results = [a.result(timeout=15), b.result(timeout=15)]
    fetched = [result for result in results if isinstance(result, dict)]
    assert len(fetched) == (1 if different else 2)
    if different:
        assert 'result_withheld' in results
        assert rows(f, 'tool_sessions')[0]['state'] == 'revoked'
    assert len(rows(f, 'tool_session_anchors')) == 1
    assert len(rows(f, 'tool_fact_payloads')) == len(fetched)


def test_pending_preserves_durable_command_and_audit(tmp_path):
    f = k8s_state(tmp_path)
    from apps.aiops_k8s_gateway.resource_authorization import ResourceReadError
    reads = ResourceReads(f.state.database, f.state.authorization, f.state.commands,
        clock=lambda: f.state.now[0], wait_for_result=lambda _: (_ for _ in ()).throw(
            ResourceReadError('resource_read_failed', 'untrusted timeout text')))
    f.core = f.build(reads=reads)
    result = f.invoke_tool()
    call = rows(f, 'tool_calls')[-1]
    assert result['status'] == call['state'] == 'pending'
    assert result['command_ref'] == call['command_ref']
    audit = [item for item in GatewayAudit(f.state.database).recent() if item['action'] == 'tool_call_pending'][0]
    assert audit['after']['command_ref'] == call['command_ref']
    assert rows(f, 'tool_fact_payloads') == rows(f, 'tool_session_anchors') == []


def test_named_tool_limit_rejects_valid_but_large_payload_without_budget_exhaustion(tmp_path):
    from test_gateway_k8s_tool_reads import event
    f = k8s_state(tmp_path)
    f.raw['events'] = [event(f.raw['deployment'], i) for i in range(50)]
    for item in f.raw['events']:
        item['message'] = 'ordinary message ' * 16
    with pytest.raises(ToolAccessError) as exc:
        f.invoke_tool('k8s_events', {'limit': 50})
    assert (exc.value.code, exc.value.gap) == ('connector_read_failed', 'output_truncated')
    assert rows(f, 'tool_grants')[-1]['result_bytes_used'] == 0
    assert rows(f, 'tool_sessions')[0]['state'] == 'active'
    assert rows(f, 'tool_session_anchors') == []


def test_builtin_fact_envelope_limit_is_not_mcp_budget_semantics(tmp_path):
    from apps.aiops_k8s_gateway.tool_provider_results import accepted_result
    from apps.aiops_k8s_gateway.resource_authorization import ResourceReadError
    f = k8s_state(tmp_path)
    raw = {'target_id': f.scope.deployment_target_id, 'anchor': {'metadata': {'uid': 'uid-checkout'}},
        'observed_at': '2026-11-01T00:00:00Z', 'data': {}, 'gaps': []}
    for kind, expected in [('builtin', 'connector_read_failed'), ('mcp', 'budget_exhausted')]:
        with pytest.raises(ResourceReadError) as exc:
            accepted_result({'provider_kind': kind, 'max_result_bytes': 1}, f.scope, raw,
                source={}, anchor_path='metadata.uid', fact_id='not-delivered')
        assert exc.value.code == expected
        assert getattr(exc.value, 'gap', None) == ('output_truncated' if kind == 'builtin' else None)


def test_rejection_audit_failure_rolls_back_call_terminal_state(tmp_path):
    f = k8s_state(tmp_path)
    f.raw['pods'][0]['metadata']['ownerReferences'][0]['uid'] = 'other'
    change(f, "CREATE TRIGGER reject_tool_denial BEFORE INSERT ON admin_audit "
           "WHEN NEW.action='tool_call_denied' BEGIN SELECT RAISE(ABORT,'unavailable'); END")
    with pytest.raises(ToolAccessError) as exc:
        f.invoke_tool()
    assert exc.value.code == 'audit_unavailable'
    call = rows(f, 'tool_calls')[-1]
    assert call['state'] == 'admitted' and call['command_ref']
    assert rows(f, 'tool_fact_payloads') == rows(f, 'tool_session_anchors') == []
