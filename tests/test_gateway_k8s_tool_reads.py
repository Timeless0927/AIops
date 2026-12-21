"""Public K8s read boundary: real isolated Command lifecycle, no external I/O."""
from copy import deepcopy
import json

import pytest

from aiops.contracts.dsh import canonical_json, validate
from aiops.k8s.workload_scope import select_event_targets
from apps.aiops_k8s_gateway.chat_content_safety import contains_sensitive, redact
from apps.aiops_k8s_gateway.gateway_audit import GatewayAudit
from apps.aiops_k8s_gateway.k8s_tool_facts import (
    K8sProjectionError, deployment_scope_parameters, project_deployment_scope,
)
from apps.aiops_k8s_gateway.resource_authorization import ResourceReadError
from apps.aiops_k8s_gateway.resource_reads import ResourceReads
from apps.aiops_k8s_gateway.resource_catalog import DiscoveryObservation
from dsh_gateway_fixtures import gateway_state
from k8s_read_fixtures import resource, workload


def bundle():
    deployment, replicasets, pods, service = workload()
    pods[0]['spec'] = {'nodeName': 'node-a', 'containers': [{'name': 'web', 'image': 'example/web:v1'}]}
    pods[0]['status']['phase'] = 'Running'
    pods[0]['status']['containerStatuses'] = [{'name': 'web', 'ready': False, 'restartCount': 2,
        'state': {'waiting': {'reason': 'BackOff', 'message': 'retry'}}, 'lastState': {}}]
    service['spec'].update(type='ClusterIP', clusterIP='10.0.0.2', sessionAffinity='None',
                           ports=[{'port': 80, 'targetPort': 'http', 'protocol': 'TCP'}])
    return {'kind': 'AIOpsDeploymentScopeBundle', 'version': 1, 'deployment': deployment,
            'replicasets': replicasets, 'pods': pods, 'service': service, 'events': [], 'event_targets': 0}


def event(target, number=0, *, type='Warning', timestamp='2026-10-30T01:00:00Z'):
    value = resource('Event', f'event-{number}')
    value.update(involvedObject={'kind': target['kind'], **{key: target['metadata'][key]
                 for key in ('namespace', 'name', 'uid')}}, type=type, reason='BackOff', message='retry', count=1,
                 firstTimestamp=timestamp, lastTimestamp=timestamp, source={'component': 'kubelet'})
    return value


def for_tool(raw, tool, arguments=None, *, service_name='checkout-service'):
    raw = deepcopy(raw)
    parameters = deployment_scope_parameters(tool, arguments or {}, name='checkout', service_name=service_name)
    for key in ('replicasets', 'pods', 'events'):
        if key not in parameters['include']:
            raw[key] = []
    if 'service' not in parameters['include']:
        raw['service'] = None
    if 'events' in parameters['include']:
        targets = select_event_targets(raw['deployment'], raw['replicasets'], raw['pods'], raw['service'],
                                       pod_name=parameters.get('event_pod_name'))
        raw['event_targets'] = len(targets)
    return raw, parameters


def project(raw, tool='k8s_pods', arguments=None):
    raw, parameters = for_tool(raw, tool, arguments)
    return project_deployment_scope(raw, namespace='shop', parameters=parameters, tool=tool,
                                   arguments=arguments or {}, redact=redact, contains_sensitive=contains_sensitive)


def bind_service(state, name='checkout-service'):
    state.catalog.refresh_discovery('cluster-test', [DiscoveryObservation(
        namespace='shop', workload_kind='Deployment', workload_name='checkout', service_name=name)])


def read(state, raw, *, tool='k8s_pods', arguments=None, after=None, result_change=None, hooks=None):
    scope = state.authorization.authorize_resource_read(state.session(), state.target_id, request_id='authorize')
    def finish(command_id):
        # A separate writer can enter here: ResourceReads waits outside its transaction.
        with state.database.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
        command = state.finish_read(command_id, data=raw)
        if after:
            after(command_id, scope)
        if result_change:
            result_change(command)
        return command
    reads = ResourceReads(state.database, state.authorization, state.commands,
                          clock=lambda: state.now[0], wait_for_result=finish)
    return reads.read_k8s(scope, 'scope-read', 'deployment_scope', tool=tool,
                          arguments=arguments or {}, **(hooks or {}))


def assert_denied(state, code):
    rows = [row for row in GatewayAudit(state.database).recent() if row['request_id'] == 'scope-read']
    assert any(row['action'] == 'resource_read_denied' and row['result'] == code for row in rows)
    assert not any(row['action'] == 'resource_read_deliver' for row in rows)


@pytest.mark.parametrize('tool,arguments,include', [
    ('k8s_pods', {'only_unready': True}, ['pods', 'replicasets']),
    ('k8s_events', {'object': 'pods', 'limit': 1, 'warning_only': False}, ['events', 'pods', 'replicasets', 'service']),
    ('k8s_service', {}, ['service']),
])
def test_read_k8s_uses_exact_bundle_command_and_provider_contract(tmp_path, tool, arguments, include):
    state = gateway_state(tmp_path)
    bind_service(state)
    raw, _ = for_tool(bundle(), tool, arguments)
    if tool == 'k8s_events':
        raw['events'] = [event(raw['pods'][0])]
    recorded = []
    def record(conn, command_id):
        assert conn.in_transaction
        recorded.append(command_id)
    fact = read(state, raw, tool=tool, arguments=arguments, hooks={'record_command_in': record})
    validate('DshProviderResult', fact)
    assert fact['target_id'] == state.target_id and fact['anchor'] == {'metadata': {'uid': 'uid-checkout'}}
    assert len(recorded) == 1
    command = state.commands.get(recorded[0])
    assert (command['cluster_id'], command['namespace']) == ('cluster-test', 'shop')
    assert command['parameters']['include'] == include
    assert not {'object', 'limit', 'only_unready', 'selector', 'uid', 'namespace', 'argv'} & command['parameters'].keys()
    if tool != 'k8s_pods':
        assert command['parameters']['service_name'] == 'checkout-service'
    session = state.session()
    with state.database.connect() as conn:
        assert ResourceReads.scope_snapshot_matches_in(conn, state.authorization.authorize_resource_read_in(
            conn, session, state.target_id), recorded[0])
    assert any(row['action'] == 'resource_read_deliver' for row in GatewayAudit(state.database).recent())


@pytest.mark.parametrize('tool,args', [('k8s_pods', {'namespace': 'other'}), ('k8s_pods', {'selector': 'x=y'}),
    ('k8s_events', {'uid': 'other'}), ('k8s_events', {'argv': []}), ('k8s_events', {'include': ['service']}),
    ('k8s_service', {'service_name': 'other'}), ('k8s_events', {'limit': True}), ('k8s_events', {'limit': 51}),
    ('k8s_pods', {'pod_name': 'checkout\n'}), ('k8s_events', {'warning_only': 1})])
def test_model_cannot_choose_scope_or_invalid_filters(tmp_path, tool, args):
    state = gateway_state(tmp_path)
    with pytest.raises(ResourceReadError) as error:
        read(state, bundle(), tool=tool, arguments=args)
    assert error.value.code == 'invalid_request' and error.value.command_ref is None
    assert_denied(state, 'invalid_request')
    with state.database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM connector_commands WHERE json_extract(parameters_json,'$.resource_kind')='deployment_scope'").fetchone()[0] == 0


@pytest.mark.parametrize('part,field,value', [
    ('deployment', 'name', 'other'), ('deployment', 'namespace', 'other'),
    ('replicasets', 'namespace', 'other'), ('pods', 'namespace', 'other'),
    ('replicasets', 'uid', 'uid-other'), ('pods', 'uid', 'uid-other'),
])
def test_invalid_identity_or_owner_never_delivers(tmp_path, part, field, value):
    state = gateway_state(tmp_path)
    raw, _ = for_tool(bundle(), 'k8s_pods')
    item = raw[part][0] if isinstance(raw[part], list) else raw[part]
    if field == 'uid':
        item['metadata']['ownerReferences'][0]['uid'] = value
    else:
        item['metadata'][field] = value
    with pytest.raises(ResourceReadError) as error:
        read(state, raw)
    assert error.value.code == 'connector_read_failed' and error.value.gap == 'invalid_response'
    assert not error.value.pending
    assert_denied(state, 'connector_read_failed')


@pytest.mark.parametrize('change', ['uid', 'name', 'namespace', 'kind', 'outside_selection', 'targets', 'normal'])
def test_invalid_events_are_verified_before_model_filter(tmp_path, change):
    state = gateway_state(tmp_path)
    bind_service(state)
    raw, _ = for_tool(bundle(), 'k8s_events')
    raw['events'] = [event(raw['pods'][0])]
    if change in {'uid', 'name', 'namespace', 'kind'}:
        raw['events'][0]['involvedObject'][change] = 'other'
    elif change == 'targets':
        raw['event_targets'] += 1
    elif change == 'normal':
        raw['events'][0]['type'] = 'Normal'
    else:
        raw['pods'] += [resource('Pod', f'extra-{i}', owner='checkout-rs') for i in range(5)]
        raw['event_targets'] = 8
        raw['events'][0] = event(raw['pods'][-1])
    with pytest.raises(ResourceReadError) as error:
        read(state, raw, tool='k8s_events', arguments={'object': 'deployment'})
    assert error.value.gap == 'invalid_response'
    assert_denied(state, 'connector_read_failed')


def test_pod_not_in_scope_has_identical_gap_for_foreign_and_absent_name():
    outcomes = []
    for name in ['foreign-pod', 'absent-pod']:
        with pytest.raises(K8sProjectionError) as error:
            project(bundle(), arguments={'pod_name': name})
        outcomes.append(canonical_json({'code': error.value.code, 'gap': error.value.gap, 'message': str(error.value)}))
    assert outcomes[0] == outcomes[1]


def test_pods_sort_filter_limit_omitted_and_replicaset_revision():
    raw = bundle()
    raw['replicasets'] += [resource('ReplicaSet', f'rs-{i}', owner='checkout', revision=i) for i in range(3, 9)]
    raw['pods'] = [resource('Pod', f'pod-{i:03}', owner='checkout-rs', ready=i % 2 == 0) for i in range(65)]
    result = project(raw)['data']
    assert [row['revision'] for row in result['replicasets']] == [8, 7, 6, 5, 4]
    assert [row['name'] for row in result['pods']] == [f'pod-{i:03}' for i in range(1, 60, 2)]
    assert result['omitted_pods'] == 35
    unready = project(raw, arguments={'only_unready': True})['data']
    assert unready['omitted_pods'] == 2 and all(not row['ready'] for row in unready['pods'])
    exact = project(raw, arguments={'pod_name': 'pod-064'})['data']
    assert len(exact['pods']) == 1 and exact['omitted_pods'] == 0


def test_events_sort_filter_limit_and_omitted_are_from_verified_objects():
    raw = bundle()
    raw['events'] = [event(raw['pods'][0], i, timestamp=f'2026-10-30T01:{i:02}:00Z') for i in range(40)]
    raw['events'] += [event(raw['deployment'], 50)]
    result = project(raw, 'k8s_events', {'object': 'pods', 'limit': 3})['data']
    assert result['event_targets'] == 4 and result['omitted_events'] == 37
    assert [row['last_timestamp'] for row in result['events']] == [f'2026-10-30T01:{i:02}:00Z' for i in (39, 38, 37)]


@pytest.mark.parametrize('selector,gap', [(None, 'service_selector_mismatch'), ({}, 'service_selector_mismatch'),
    ({'app': 'other'}, 'service_selector_mismatch'), ({'bad/key/again': 'a'}, 'service_selector_mismatch'),
    ({f'key{i}': 'a' for i in range(101)}, 'output_truncated')])
def test_service_original_selector_is_verified_and_never_silently_truncated(selector, gap):
    raw = bundle()
    raw['service']['spec']['selector'] = selector
    if selector and len(selector) > 100:
        raw['deployment']['spec']['template']['metadata']['labels'].update(selector)
    with pytest.raises(K8sProjectionError) as error:
        project(raw, 'k8s_service')
    assert error.value.gap == gap


def test_service_complete_sorted_selector_preserves_empty_values():
    raw = bundle()
    selector = {'tier': 'api', 'app': 'checkout', 'example.com/empty': ''}
    raw['service']['spec']['selector'] = selector
    raw['deployment']['spec']['template']['metadata']['labels'].update(selector)
    assert project(raw, 'k8s_service')['data']['selector'] == [
        {'key': key, 'value': value} for key, value in sorted(selector.items())]


def test_redaction_whitelist_applies_to_all_display_text_before_delivery():
    raw = bundle()
    pod = raw['pods'][0]
    pod['spec'].update(env={'secret': 'MUST-NOT-LEAK'}, command=['MUST-NOT-LEAK'], args=['MUST-NOT-LEAK'])
    pod['metadata']['annotations'] = {'a': 'MUST-NOT-LEAK'}
    pod['spec']['containers'][0].update(image='password=image-private', env=[{'value': 'MUST-NOT-LEAK'}])
    pod['status']['containerStatuses'][0]['state']['waiting']['message'] = 'Bearer private-container-token'
    pod['status']['conditions'][0].update(message='secret=private-condition', reason='x' * 300)
    data = project(raw)['data']
    container = data['pods'][0]['containers'][0]
    assert container['image'] == '[REDACTED]' and container['state']['message'] == '[REDACTED]'
    assert data['pods'][0]['conditions'][0]['message'] == '[REDACTED]'
    assert len(data['pods'][0]['conditions'][0]['reason']) == 256
    encoded = json.dumps(data)
    assert all(value not in encoded for value in ['MUST-NOT-LEAK', 'image-private', 'private-container-token', 'private-condition'])
    raw['events'] = [event(raw['pods'][0])]
    raw['events'][0].update(message='token=private-event', reason='Bearer private-reason', source={'component': 'secret=private-source'})
    assert set(project(raw, 'k8s_events')['data']['events'][0][key] for key in ('message', 'reason', 'source')) == {'[REDACTED]'}


@pytest.mark.parametrize('before,after_name', [('checkout-service', 'new-service'), (None, 'checkout-service'),
                                            ('checkout-service', None)])
def test_service_catalog_snapshot_change_is_withheld_by_public_interface(tmp_path, before, after_name):
    state = gateway_state(tmp_path)
    bind_service(state, before)
    raw, _ = for_tool(bundle(), 'k8s_events', service_name=before)
    def change(command_id, scope):
        with state.database.connect() as conn:
            assert ResourceReads.scope_snapshot_matches_in(conn, scope, command_id)
        bind_service(state, after_name)
        with state.database.connect() as conn:
            # service_name intentionally stays out of the authorization fingerprint.
            assert state.authorization.revalidate_in(conn, scope).binding_fingerprint == scope.binding_fingerprint
            assert not ResourceReads.scope_snapshot_matches_in(conn, scope, command_id)
    with pytest.raises(ResourceReadError) as error:
        read(state, raw, tool='k8s_events', after=change)
    assert error.value.code == 'scope_changed' and error.value.command_ref and not error.value.pending
    assert_denied(state, 'scope_changed')


def test_service_unresolved_has_no_command_and_events_can_read_without_service(tmp_path):
    state = gateway_state(tmp_path)
    with pytest.raises(ResourceReadError) as error:
        read(state, bundle(), tool='k8s_service')
    assert error.value.gap == 'service_unresolved' and error.value.command_ref is None
    raw, _ = for_tool(bundle(), 'k8s_events', service_name=None)
    result = read(state, raw, tool='k8s_events')
    assert result['data']['event_targets'] == 3 and result['gaps'] == ['service_unresolved']


@pytest.mark.parametrize('stage,sql,code', [
    ('before', "UPDATE team_memberships SET active=0", 'not_found'),
    ('before', "UPDATE clusters SET last_heartbeat=0", 'cluster_not_ready'),
    ('before', "UPDATE connector_read_verifications SET status='failed'", 'cluster_not_ready'),
    ('after', "UPDATE role_bindings SET active=0 WHERE role='sre'", 'not_found'),
    ('after', "UPDATE resource_bindings SET revision=revision+1", 'scope_changed'),
    ('after', "UPDATE clusters SET last_heartbeat=0", 'cluster_not_ready'),
])
def test_authorization_and_connector_rechecked_at_both_boundaries(tmp_path, stage, sql, code):
    state = gateway_state(tmp_path)
    scope = state.authorization.authorize_resource_read(state.session(), state.target_id, request_id='authorize')
    raw, _ = for_tool(bundle(), 'k8s_pods')
    def mutate():
        with state.database.connect() as conn:
            conn.execute(sql)
    def finish(command_id):
        command = state.finish_read(command_id, data=raw)
        mutate()
        return command
    reads = ResourceReads(state.database, state.authorization, state.commands,
                          clock=lambda: state.now[0], wait_for_result=finish)
    if stage == 'before':
        mutate()
    with pytest.raises(ResourceReadError) as error:
        reads.read_k8s(scope, 'scope-read', 'deployment_scope', tool='k8s_pods', arguments={})
    assert error.value.code == code
    assert (error.value.command_ref is None) == (stage == 'before')
    assert_denied(state, code)


@pytest.mark.parametrize('stage', ['queued', 'leased', 'started'])
def test_pending_keeps_real_command_and_denial_audit_without_delivering(tmp_path, stage):
    state = gateway_state(tmp_path)
    scope = state.authorization.authorize_resource_read(state.session(), state.target_id, request_id='authorize')
    def wait(command_id):
        if stage != 'queued':
            command = state.commands.poll('connector-test', 'cluster-test', 0)
            assert command['id'] == command_id
            if stage == 'started':
                state.commands.start(command_id, 'connector-test', 'cluster-test', command['lease_id'])
        raise ResourceReadError('resource_read_failed', 'Synthetic wait timeout')
    reads = ResourceReads(state.database, state.authorization, state.commands, wait_for_result=wait)
    with pytest.raises(ResourceReadError) as error:
        reads.read_k8s(scope, 'scope-read', 'deployment_scope', tool='k8s_pods', arguments={})
    assert error.value.code == 'connector_read_failed' and error.value.pending
    assert state.commands.get(error.value.command_ref)['status'] == stage
    assert_denied(state, 'connector_read_failed')


@pytest.mark.parametrize('change,gap', [
    ({'exit_code': False}, 'invalid_response'), ({'truncated': True}, 'output_truncated'),
    ({'stdout': ' ' * (1024 * 1024 + 1)}, 'output_truncated'), ({'stdout': 'not json'}, 'invalid_response'),
    ({'status': 'failed'}, 'invalid_response'), ({'stdout': None}, 'invalid_response'),
    ({'stdout': chr(0xd800)}, 'invalid_response'), ({'status': 'failed', 'error_code': []}, 'invalid_response'),
    ({'status': 'failed', 'error_code': 'subread_failed'}, 'subread_failed'),
    ({'status': 'failed', 'error_code': 'output_truncated'}, 'output_truncated'),
    ({'status': 'failed', 'error_code': 'command_rejected'}, 'invalid_response'),
])
def test_invalid_result_envelope_and_bundle_failure_mapping(tmp_path, change, gap):
    state = gateway_state(tmp_path)
    raw, _ = for_tool(bundle(), 'k8s_pods')
    with pytest.raises(ResourceReadError) as error:
        read(state, raw, result_change=lambda command: command['result'].update(change))
    assert error.value.code == 'connector_read_failed' and error.value.gap == gap
    assert not error.value.pending and error.value.command_ref
    assert_denied(state, 'connector_read_failed')


def test_wrong_command_id_and_unrequested_bundle_objects_fail_closed(tmp_path):
    state = gateway_state(tmp_path)
    raw, _ = for_tool(bundle(), 'k8s_pods')
    with pytest.raises(ResourceReadError) as error:
        read(state, raw, result_change=lambda command: command.update(id='other-command'))
    assert error.value.gap == 'invalid_response'
    raw['service'] = bundle()['service']
    with pytest.raises(ResourceReadError) as error:
        read(state, raw)
    assert error.value.gap == 'invalid_response'


def test_hooks_keep_single_command_atomic_and_denial_audit_durable(tmp_path):
    state = gateway_state(tmp_path)
    raw, _ = for_tool(bundle(), 'k8s_pods')
    def admit(conn):
        conn.execute("INSERT INTO admin_audit (target_type,action,reason,result,request_id,created_at) "
                     "VALUES ('tool_call','hook-marker','test','ok','hook-test',0)")
    def fail(conn, command_id):
        assert conn.in_transaction
        assert conn.execute('SELECT id FROM connector_commands WHERE id=?', (command_id,)).fetchone()
        raise RuntimeError('Synthetic caller record failed')
    with pytest.raises(RuntimeError):
        read(state, raw, hooks={'pre_queue_in': admit, 'record_command_in': fail})
    with state.database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM admin_audit WHERE request_id='hook-test'").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM connector_commands WHERE json_extract(parameters_json,'$.resource_kind')='deployment_scope'").fetchone()[0] == 0
    def deny(conn):
        admit(conn)
        return 'capability_denied'
    with pytest.raises(ResourceReadError) as error:
        read(state, raw, hooks={'pre_queue_in': deny})
    assert error.value.code == 'capability_denied' and error.value.command_ref is None
    with state.database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM admin_audit WHERE request_id='hook-test'").fetchone()[0] == 1
    assert_denied(state, 'capability_denied')


def test_projection_single_result_size_fails_instead_of_silent_data_loss():
    raw = bundle()
    raw['pods'] = [deepcopy(raw['pods'][0]) for _ in range(30)]
    for i, pod in enumerate(raw['pods']):
        pod['metadata'].update(name=f'pod-{i}', uid=f'uid-pod-{i}')
        pod['status']['conditions'][0]['message'] = 'x' * 256
        pod['spec']['containers'][0]['image'] = 'i' * 512
        pod['status']['containerStatuses'][0]['state']['waiting']['message'] = 'm' * 256
    with pytest.raises(K8sProjectionError) as error:
        project(raw)
    assert error.value.gap == 'output_truncated'


@pytest.mark.parametrize('change,gap', [('absent', 'deployment_absent'), ('selector', 'selector_unsupported'),
                                      ('too_many', 'too_many_objects'), ('duplicate', 'invalid_response')])
def test_bundle_anchor_and_quantity_bounds_before_projection(change, gap):
    raw = bundle()
    if change == 'absent':
        raw.update(deployment=None, replicasets=[], pods=[], service=None)
    elif change == 'selector':
        raw['deployment']['spec']['selector']['matchExpressions'] = []
    elif change == 'too_many':
        raw['pods'] = [resource('Pod', f'pod-{i}', owner='checkout-rs') for i in range(201)]
    else:
        raw['pods'] *= 2
    with pytest.raises(K8sProjectionError) as error:
        project(raw)
    assert error.value.gap == gap


def test_actual_connector_bundle_is_consumed_by_production_read_path(tmp_path):
    from apps.cluster_connector.kubernetes_read_adapter import execute_deployment_scope_command
    from apps.cluster_connector.kubectl_executor import RawReadResult
    from apps.aiops_k8s_gateway.tool_provider_results import accepted_result
    from aiops.k8s.tool_contract import TOOL_DEFINITIONS

    state = gateway_state(tmp_path)
    bind_service(state)
    raw = bundle()
    raw['events'] = [event(raw['pods'][0])]
    seen = []
    def execute(envelope, **_):
        argv = list(envelope.argv)
        seen.append(argv)
        kind = argv[2]
        value = {'deployments': raw['deployment'], 'services': raw['service']}.get(kind)
        if value is None:
            items = raw[kind]
            if kind == 'events':
                uid = argv[argv.index('--field-selector') + 1].split(',')[0].split('=')[1]
                items = [item for item in items if item['involvedObject']['uid'] == uid]
            value = {'kind': 'List', 'apiVersion': 'v1', 'items': items}
        return RawReadResult('succeeded', json.dumps(value), '', 0, False)
    scope = state.authorization.authorize_resource_read(state.session(), state.target_id, request_id='authorize')
    def finish(command_id):
        result = execute_deployment_scope_command(state.commands.get(command_id), connector_id='connector-test',
            connector_cluster_id='cluster-test', allowed_namespaces={'shop'}, execute=execute, monotonic=lambda: 0)
        return state.finish_read(command_id, result=result)
    reads = ResourceReads(state.database, state.authorization, state.commands,
                          clock=lambda: state.now[0], wait_for_result=finish)
    result = reads.read_k8s(scope, 'roundtrip', 'deployment_scope', tool='k8s_events', arguments={})
    assert len(result['data']['events']) == 1 and result['data']['event_targets'] == 4
    assert {argv[2] for argv in seen} == {'deployments', 'replicasets', 'pods', 'services', 'events'}
    definition = TOOL_DEFINITIONS['k8s_events']
    fact, _, _ = accepted_result({**definition, 'tool_revision': 'k8s_events@1'}, scope, result,
        source={'provider_kind': 'builtin', 'ref': 'synthetic@1'}, anchor_path='metadata.uid', fact_id='fact-roundtrip')
    validate('DshAcceptedFact', {'tool_revision': 'k8s_events@1', 'fact': fact, 'display': definition['display']})


@pytest.mark.parametrize('part,field,value', [
    ('deployment', 'kind', 'Secret'), ('deployment', 'apiVersion', 'v1'),
    ('replicasets', 'kind', 'Deployment'), ('pods', 'apiVersion', 'apps/v1'),
    ('service', 'kind', 'Pod'), ('service', 'name', 'other-service'), ('service', 'namespace', 'other'),
])
def test_original_bundle_kind_version_and_catalog_service_identity_are_exact(part, field, value):
    raw = bundle()
    target = raw[part][0] if isinstance(raw[part], list) else raw[part]
    (target['metadata'] if field in {'name', 'namespace'} else target)[field] = value
    with pytest.raises(K8sProjectionError) as error:
        project(raw, 'k8s_events')
    assert error.value.gap == 'invalid_response'


def test_event_timestamps_use_instants_and_bundle_permutation_does_not_change_output():
    raw = bundle()
    raw['events'] = [event(raw['pods'][0], 0, timestamp='2026-10-30T01:00:00Z'),
                     event(raw['pods'][0], 1, timestamp='2026-10-30T01:00:00.100Z')]
    first = project(raw, 'k8s_events')
    assert first['data']['events'][0]['last_timestamp'] == '2026-10-30T01:00:00.100Z'
    raw['events'].reverse()
    assert project(raw, 'k8s_events') == first


def test_pod_only_does_not_depend_on_service_name_snapshot(tmp_path):
    state = gateway_state(tmp_path)
    bind_service(state)
    raw, _ = for_tool(bundle(), 'k8s_pods')
    def change(command_id, scope):
        bind_service(state, 'new-service')
        with state.database.connect() as conn:
            assert ResourceReads.scope_snapshot_matches_in(conn, scope, command_id)
    assert read(state, raw, after=change)['data']['pods'][0]['name'] == 'checkout-pod'
