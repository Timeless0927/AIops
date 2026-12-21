"""O3-G public producer/caller checks with synthetic sources and owned SQLite.

Success proves offline issuance wiring only: no deployed issuer, trust or read route.
"""
import copy
import itertools
import json
import sqlite3
from dataclasses import replace
from functools import partial
from contextlib import contextmanager

import pytest

from apps.aiops_k8s_gateway.dsh_chat import DshChat
from apps.aiops_k8s_gateway.dsh_plugin_registry import DSHPluginRegistry
from apps.aiops_k8s_gateway.gateway_db import token_hash
from apps.aiops_k8s_gateway.mcp_registry import MCPRegistryError
from apps.aiops_k8s_gateway.resource_catalog import DiscoveryObservation
from apps.aiops_k8s_gateway.resource_reads import ResourceReads
from apps.aiops_k8s_gateway.skill_registry import SkillRegistry
from apps.aiops_k8s_gateway.tool_access import ToolAccess, ToolAccessError, ToolContext, ToolLimits, ToolPrincipal
from apps.aiops_k8s_gateway.tool_registry import ToolRegistry
from test_gateway_dsh_chat import start
from test_gateway_dsh_tool_access import scene as chat_state
from test_gateway_registry_source import scene as source_state, instant, NOW, TARGET
from test_gateway_registry_source import txn
from test_gateway_tool_registry import approve, context

HEALTHY = {'k8s_deployment_status', 'k8s_events', 'k8s_pods', 'k8s_service', 'status_echo'}


def scene(tmp_path, *, assembly='ready', metrics=True, alias=False):
    app = chat_state(tmp_path)
    s = source_state(tmp_path, assembly=assembly)
    state = app.state
    state.now[0] = NOW
    s.now = state.now
    app.session = state.session()
    state.enrollments.heartbeat('connector-test-secret', 'connector-test', 'cluster-test',
        status='online', failure_summary='', request_id='offline-heartbeat')
    candidate = state.catalog.refresh_discovery('cluster-test', [DiscoveryObservation(
        namespace='test', workload_kind='Deployment', workload_name='checkout')])[0]
    binding = state.catalog.confirm_binding(candidate_id=candidate['id'], service_id=state.service_id,
        actor_id='setup', reason='offline target', request_id='target-test')
    target_id = binding['deployment_target_id']
    ids = itertools.count(1)
    tools = ToolRegistry(state.database, adapters={}, mcp=s.registry, clock=lambda: state.now[0])
    tools.test_state = state
    state.registry_session, state.registry_auth_phase = state.session('admin'), 'draft'
    names = [('query_logs', 'query_logs'), ('status_echo', 'get_status')]
    if metrics:
        names.append(('query_metrics', 'query_metrics'))
    if alias:
        names.append(('metrics_alias', 'query_metrics'))
    for name, capability in names:
        item = approve(tools, {'tool_id': name, 'version': 1, 'provider_kind': 'mcp',
            'provider_ref': {'capability': capability, 'capability_version': '1'},
            'input_schema': {'type': 'object', 'additionalProperties': False, 'properties': {}},
            'output_schema': {'type': 'object', 'additionalProperties': False, 'properties': {}},
            'risk': 'read', 'resource_types': ['k8s.deployment@1'], 'max_result_bytes': 32768,
            'timeout_seconds': 12, 'description': 'Offline source wiring',
            'display': {'title': name, 'sections': []}})
        tools.transition(item['tool_revision'], state='enabled', expected_seq=2, **context(tools))
    f = app
    f.s, f.tools, f.stages, f.materials, f.after_prepare = s, tools, [], [], None
    f.handle_hook = None
    skills = SkillRegistry(state.database, clock=lambda: state.now[0], id_factory=lambda: 'skill-'+str(next(ids)))
    f.skills = skills
    for capability in ('query_metrics', 'query_logs', 'get_status', None):
        item = skills.create(name=capability or 'healthy', instruction='Offline fixture only', workflow=[],
            scopes=[{'resource_type': TARGET['resource_type'], 'match': TARGET['identity']}],
            required_mcp=[{'integration_id': 'prom-test', 'integration_revision': 'registry-revision:one',
                'name': capability, 'version': '1'}] if capability else [],
            actor_id='operator-test', reason='offline skill', request_id='create-skill')
        skills.set_enabled(item['id'], version=1, expected_active_version=None, mcp_integrations=s.registry.list(),
            actor_id='operator-test', reason='offline skill', request_id='enable-skill')
    def external(stage, budget):
        with txn(state.database):
            pass  # A second writer must succeed during manifest/runtime preparation.
        if budget:
            assert budget['monotonic']() < budget['deadline']
            f.stages.append((stage, budget['deadline'], s.ticks[0]))
            s.ticks[0] += 0.25
    def manifest(**budget):
        external('manifest', budget)
        return app.admission.read_manifest(**budget)
    def health(**budget):
        external('health', budget)
        return {**app.runtime.health(), 'tool_proxy': 'alive'}
    class Access(ToolAccess):
        def prepare_grant(self, **kwargs):
            value = super().prepare_grant(**kwargs)
            f.materials.append(value)
            return f.after_prepare(value) if f.after_prepare else value
    def handle():
        if f.handle_hook:
            f.handle_hook()
        return 'cap-'+str(next(ids)).zfill(39)
    f.access = Access(state.database, state.reads, DSHPluginRegistry(state.database),
        manifest, health, {'chat': partial(DshChat.check_tool_context_in, chats=app.chats)},
        authorization=state.authorization, chats=app.chats, mcp=s.registry, skills=skills,
        clock=lambda: state.now[0], monotonic=lambda: s.ticks[0],
        handle_factory=handle,
        id_factory=lambda: 'grant-'+str(next(ids)), limits=ToolLimits())
    # Controlled Connector result for this exact frozen target; no Kubernetes I/O.
    from dsh_gateway_fixtures import deployment
    def finish(command_id):
        data = deployment()
        data['metadata']['namespace'] = 'test'
        return state.finish_read(command_id, data=data)
    reads = ResourceReads(state.database, state.authorization, state.commands,
        clock=lambda: state.now[0], wait_for_result=finish)
    f.chat_core = DshChat(state.database, app.chats, reads, app.runtime, app.admission,
        authorization=state.authorization, process_epoch='o3-offline', tool_access=f.access,
        clock=lambda: state.now[0], model_status=lambda _: {'readiness': 'ready', 'context_window_tokens': 65536,
            'configuration_revision': app.runtime.model_revision, 'runtime': {'state': 'ready',
                'active_model_revision': app.runtime.model_revision, 'runtime_epoch': app.runtime.epoch}})
    f.submit = lambda request='issue-test', chat=None: f.chat_core.submit_input(app.session,
        chat or app.chat_id, start(target_id), request_id=request)
    f.new_chat = lambda key: app.chats.create(app.session.actor.actor_id, engine='dsh', idempotency_key=key)['id']
    return f


def rows(f, table):
    with f.state.database.connect() as conn:
        return [dict(r) for r in conn.execute('SELECT * FROM '+table)]


def grant(f):
    return f.runtime.grants[-1]


def names(f):
    return {item['name'] for item in grant(f)['tools']}


def test_caller_freezes_full_context_and_only_stable_refs_with_one_budget(tmp_path):
    f = scene(tmp_path, metrics=False, alias=True)
    f.submit()
    assert names(f) == HEALTHY | {'query_logs', 'metrics_alias'}
    row = rows(f, 'tool_grants')[-1]
    bindings = json.loads(row['provider_bindings_json'])
    assert set(bindings) == {'query_logs@1', 'metrics_alias@1', 'status_echo@1'}
    logs = bindings['query_logs@1']
    assert logs['capability']=='query_logs' and logs['ownership_source']['capability']=='query_metrics'
    assert logs['mcp_path']=='/query_logs' and logs['ownership_source']['mcp_path']=='/query_metrics'
    assert 'source_check' not in row['provider_bindings_json'] and 'permit' not in row['provider_bindings_json']
    material = f.materials[0]
    assert [(stage, deadline) for stage, deadline, _ in f.stages] == [('manifest', 12), ('health', 12)]
    assert all(deadline == 12 for _, deadline in f.s.calls)
    assert material.captured_monotonic == 0.5 and len(material.context_digest) == 64
    assert row['issuing_input_id'] == f.runtime.calls[-1]['operation_id']
    assert row['session_hash'] == token_hash(f.session.token)
    assert {s['description'] for s in grant(f)['skills']} == {'healthy', 'get_status', 'query_logs', 'query_metrics'}
    # The alias freezes its own metrics binding; the hidden dependency grants no tool.
    assert 'source_check' not in material.providers['query_logs'] and 'source_policy' not in logs


def test_hidden_metrics_member_is_not_a_metrics_tool_or_skill_authorization(tmp_path):
    f = scene(tmp_path, metrics=False)
    f.submit()
    assert 'query_metrics' not in names(f)
    bindings = json.loads(rows(f, 'tool_grants')[-1]['provider_bindings_json'])
    assert 'query_metrics@1' not in bindings and 'ownership_source' in bindings['query_logs@1']
    assert {s['description'] for s in grant(f)['skills']} == {'healthy', 'get_status', 'query_logs'}


@pytest.mark.parametrize('mutation',['request','context','deadline','clock','runtime','revision','ownership'])
def test_after_preparation_changes_fail_closed_at_short_local_transaction(tmp_path,mutation):
    f=scene(tmp_path)
    def change(p):
        if mutation=='request':return replace(p,request_id='wrong')
        if mutation=='context':return replace(p,context_digest='c'*64)
        if mutation=='runtime':return replace(p,stage=replace(p.stage,runtime_epoch='other'))
        if mutation=='deadline':f.s.ticks[0]=p.deadline
        elif mutation=='clock':f.s.now[0]-=1
        elif mutation=='revision':
            current=f.s.registry.get('prom-test')
            f.s.registry.update('prom-test',name='changed',endpoint=current['endpoint'],credential=None,
                capabilities=current['capabilities'],scopes=[{"resource_type": "k8s.deployment@1", "match": {**entry, "workload_kind": None, "workload_name": None}} for entry in [{'cluster_id':'cluster-test','namespace':'test'}]],
                enabled=True,expected_revision=current['revision'],actor_id='operator',reason='revoke',request_id='revoke')
        else:
            p=copy.deepcopy(p);p.providers['query_logs']['ownership_source']['verification_id']='other'
        return p
    f.after_prepare=change;f.submit()
    if mutation=='ownership':assert names(f)==HEALTHY | {'query_metrics'}
    else:assert grant(f) is None and not rows(f,'tool_grants')
    assert any(r['action']=='tool_grant_denied' for r in rows(f,'admin_audit'))


@pytest.mark.parametrize('field', ['issuing_input_id', 'native_id', 'context_id'])
def test_material_cannot_issue_for_another_frozen_input_native_or_context(tmp_path, field):
    f = scene(tmp_path)
    f.submit()
    original = rows(f, 'tool_grants')
    session = rows(f, 'tool_sessions')[-1]
    scope = f.state.authorization.authorize_resource_read(f.session, session['deployment_target_id'], request_id='check')
    kwargs = dict(principal=ToolPrincipal('user', f.session.actor.actor_id, token_hash(f.session.token)),
        scope=scope, context_kind='chat', context_id=f.chat_id, native_id=session['native_id'],
        issuing_input_id=original[-1]['issuing_input_id'], preparation=f.materials[0], request_id='issue-test')
    kwargs[field] = 'different-'+field
    with txn(f.state.database) as conn:
        assert f.access.issue_grant_in(conn, f.materials[0].phase_check, **kwargs) is None
    assert rows(f, 'tool_grants') == original
    assert rows(f, 'tool_sessions')[-1]['state'] == 'active'
    assert rows(f, 'admin_audit')[-1]['result'] == 'capability_denied'


def test_stage_and_historical_snapshot_cannot_substitute_for_explicit_preparation(tmp_path):
    f = scene(tmp_path)
    f.submit()
    session = rows(f, 'tool_sessions')[-1]
    scope = f.state.authorization.authorize_resource_read(f.session, session['deployment_target_id'], request_id='legacy')
    with txn(f.state.database) as conn:
        value = f.access.issue_grant_in(conn, f.materials[0].phase_check,
            principal=ToolPrincipal('user', f.session.actor.actor_id, token_hash(f.session.token)), scope=scope,
            context_kind='chat', context_id=f.chat_id, native_id=session['native_id'], issuing_input_id='legacy',
            provider_snapshot=f.materials[0].providers)
    assert {t['name'] for t in value['tools']} == HEALTHY
    assert json.loads(rows(f, 'tool_grants')[-1]['provider_bindings_json']).keys() == {'status_echo@1'}
    assert any(r['action'] == 'tool_grant_denied' for r in rows(f, 'admin_audit'))


def test_actual_lock_acquisition_consumes_deadline_before_local_issue(tmp_path, monkeypatch):
    f = scene(tmp_path)
    connect = f.state.database.connect
    def after_prepare(p):
        @contextmanager
        def delayed_connect():
            with connect() as conn:
                class LockedConnection:
                    def __getattr__(self, name):
                        return getattr(conn, name)
                    def execute(self, sql, *args):
                        result = conn.execute(sql, *args)
                        if sql == 'BEGIN IMMEDIATE':
                            f.s.ticks[0] = p.deadline
                            monkeypatch.setattr(f.state.database, 'connect', connect)
                        return result
                yield LockedConnection()
        monkeypatch.setattr(f.state.database, 'connect', delayed_connect)
        return p
    f.after_prepare = after_prepare
    f.submit()
    assert grant(f) is None and not rows(f, 'tool_grants')
    assert any(r['action'] == 'tool_grant_denied' and r['result'] == 'runtime_state_unknown'
               for r in rows(f, 'admin_audit'))


def test_local_manifest_projection_cannot_issue_after_deadline(tmp_path, monkeypatch):
    f = scene(tmp_path)
    project = f.skills.dsh_skills_in
    def slow_projection(*args, **kwargs):
        result = project(*args, **kwargs)
        f.s.ticks[0] = 12
        return result
    monkeypatch.setattr(f.skills, 'dsh_skills_in', slow_projection)
    f.submit()
    assert grant(f) is None and not rows(f, 'tool_grants')
    assert not rows(f, 'tool_sessions')


@pytest.mark.parametrize('wall_delta,audit_abort', [(1, False), (21, False), (21, True)])
def test_b2_final_source_check_after_projection_preserves_old_grant(tmp_path, wall_delta, audit_abort):
    f = scene(tmp_path, alias=True)
    f.submit()
    session = rows(f, 'tool_sessions')[-1]
    scope = f.state.authorization.authorize_resource_read(f.session, session['deployment_target_id'], request_id='b2')
    principal = ToolPrincipal('user', f.session.actor.actor_id, token_hash(f.session.token))
    context = ToolContext('chat', f.chat_id, session['native_id'], principal.actor_id,
                          scope.deployment_target_id, scope.binding_fingerprint)
    p = f.access.prepare_grant(principal=principal, scope=scope, context=context,
                              issuing_input_id='b2-input', request_id='b2-request')
    io_before = (len(f.stages), len(f.s.calls))
    before = {table: rows(f, table) for table in ('tool_sessions', 'tool_grants', 'admin_audit')}
    def project_elapsed():
        f.s.now[0] += wall_delta
        f.s.ticks[0] += 1
        if wall_delta==21:
            issue_conn[0].execute("UPDATE mcp_integrations SET revision='changed-during-projection' WHERE id='prom-test'")
    issue_conn=[None]
    f.handle_hook = project_elapsed
    if audit_abort:
        with f.state.database.connect() as conn:
            conn.execute("CREATE TRIGGER refuse_b2_denial BEFORE INSERT ON admin_audit "
                         "WHEN NEW.action='tool_grant_denied' BEGIN SELECT RAISE(ABORT,'b2 audit'); END")
    def issue():
        with txn(f.state.database) as conn:
            issue_conn[0]=conn
            return f.access.issue_grant_in(conn, p.phase_check, principal=principal, scope=scope,
                context_kind='chat', context_id=f.chat_id, native_id=session['native_id'],
                issuing_input_id='b2-input', preparation=p, request_id='b2-request')
    if audit_abort:
        with pytest.raises(sqlite3.IntegrityError, match='b2 audit'):
            issue()
        assert {table: rows(f, table) for table in before} == before
    elif wall_delta == 21:
        assert issue() is None
        assert rows(f, 'tool_grants') == before['tool_grants']
        assert rows(f, 'tool_sessions') == before['tool_sessions']
        assert rows(f, 'admin_audit')[-1]['action'] == 'tool_grant_denied'
    else:
        assert issue() is not None
        assert len(rows(f, 'tool_grants')) == len(before['tool_grants']) + 1
        assert rows(f, 'tool_grants')[-2]['revoke_reason'] == 'superseded'
    assert f.s.ticks[0] < p.deadline
    assert (len(f.stages), len(f.s.calls)) == io_before


def test_missing_read_route_does_not_revoke_a_current_grant(tmp_path):
    f = scene(tmp_path, alias=True)
    f.submit()
    original = rows(f, 'tool_grants')[-1]
    f.s.now[0] += 21
    call = {'capability': grant(f)['capability'], 'input_operation_id': original['issuing_input_id'],
        'native_id': f.runtime.native_ids[-1], 'request_id': 'e'*32, 'tool_call_id': 'call_1',
        'tool': 'metrics_alias', 'tool_version': 1, 'arguments': {}}
    with pytest.raises(ToolAccessError) as rejected:
        f.access.invoke(call, transport_key_id='offline', transport_epoch=f.runtime.epoch, http_request_id='read-closed')
    assert rejected.value.code == 'integration_unavailable'  # Ordinary dispatch cannot open the source read route.
    assert rows(f, 'tool_grants')[-1]['state'] == 'active'
    native = f.runtime.native_ids[-1]
    cursor = f.runtime.view(native, runtime_epoch=f.runtime.epoch)['cursor']
    f.chat_core.submit_input(f.session, f.chat_id, {'action': 'continue', 'content': 'continue',
        'idempotency_key': 'renew', 'expected_cursor': cursor}, request_id='next-grant')
    renewed = rows(f, 'tool_grants')[-1]
    assert renewed['tool_session_id'] == original['tool_session_id']
    assert rows(f, 'tool_sessions')[-1]['state'] == 'active'
    assert json.loads(renewed['provider_bindings_json']) == json.loads(original['provider_bindings_json'])
    assert 'source_check' not in f.materials[-1].providers['query_logs']


@pytest.mark.parametrize('action', ['mcp_integration_use','tool_grant_denied','tool_grant_issue'])
def test_source_and_grant_audit_failure_leave_no_partial_chat_or_grant(tmp_path, action):
    f = scene(tmp_path)
    if action == 'tool_grant_denied':
        def missing_check(p):
            p.providers['query_logs']['verification_id']='changed'
            return p
        f.after_prepare = missing_check
    with f.state.database.connect() as conn:
        conn.execute("CREATE TRIGGER refuse_o3_audit BEFORE INSERT ON admin_audit WHEN NEW.action='"+action+
                     "' BEGIN SELECT RAISE(ABORT,'offline audit'); END")
    with pytest.raises((sqlite3.IntegrityError, MCPRegistryError)):
        f.submit()
    assert not rows(f, 'tool_grants') and not rows(f, 'tool_sessions')
    assert not rows(f, 'dsh_chat_links') and not rows(f, 'dsh_chat_inputs')
    assert not f.runtime.calls
    if action=='mcp_integration_use':
        assert not rows(f, 'source_evidence_sets')
        assert not rows(f, 'source_evidence_set_members')
        assert all(r['consumed_set_id'] is None for r in rows(f, 'source_evidence_challenges'))
