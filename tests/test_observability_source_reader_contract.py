"""G offline production chain. Only external I/O and synthetic authority vary.

The frozen authorization records below are a test-only independent channel from
real E/ToolFacts owner output, never an HTTP-body registration mechanism.
"""
import copy
import hashlib
import io
import itertools
import json
from dataclasses import asdict, replace
from email.message import Message
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from aiops.contracts.observability_source import canonical_json, digest, parse
from aiops.contracts.observability_transport import MEDIA_TYPE, decode_source_transport
from apps import internal_auth, observability_http
from apps.aiops_k8s_gateway.chat_sessions import ChatSessions
from apps.aiops_k8s_gateway.gateway_audit import GatewayAudit
from apps.aiops_k8s_gateway.mcp_read_transport import (
    MCPReadTransport, MCPExchangeResponse, ReadAuthentication, ReadRouteProfile,
)
from apps.aiops_k8s_gateway.observability_reads import (
    ObservabilityReads, executed_request, ownership_snapshot, render_query,
)
from apps.aiops_k8s_gateway.observability_read_results import facade_data, owner_rows
from apps.aiops_k8s_gateway.tool_access import ToolAccess, ToolAccessError, ToolContext, ToolLimits
from apps.aiops_k8s_gateway.tool_facts import ToolFacts
from apps.mcp_prometheus.facade import query_metrics
from apps.mcp_loki.facade import query_logs
from apps.observability_source import BackendResponse, SourceRoute, SourceRouteResolution
from dsh_gateway_fixtures import gateway_state
from observability_read_fixtures import (
    ANCHOR, signed_source, phase_profiles, register_observations, owner_envelope, metric_envelope, logs_envelope,
)
from test_gateway_tool_access_anchors import with_creation
from test_gateway_tool_read_phases import no_delivery
from apps.observability_source import InboundPeer
CALLER="system:serviceaccount:offline:aiops-gateway"
PEER=InboundPeer("gateway-test-peer","offline-channel","1",True)
from tool_access_fixtures import tool_state, rows, change


def wire_state(tmp_path, monkeypatch):
    state = gateway_state(tmp_path)
    state.now[0] = 1793578501
    state.enrollments.heartbeat('connector-test-secret', 'connector-test', 'cluster-test',
        status='online', failure_summary='', request_id='wire-heartbeat')
    f = tool_state(tmp_path, state=state)
    with_creation(f, ANCHOR)
    f.generic = f.invoke()['fact']
    transport = MCPReadTransport(monotonic=lambda: e.ticks[0])
    e = signed_source(tmp_path, database=state.database, scope=f.scope, read_transport=transport,
                      anchor={'metadata': {'uid': 'uid-checkout'}})
    e.now = state.now
    f.evidence, f.mcp = e, e.registry
    # Use the real producer declarations, not the old synthetic version "1".
    versions = {'query_metrics': 'prometheus-query-v1', 'query_logs': 'loki-query-v1'}
    for item in e.policy:
        item['version'] = versions.get(item['name'], item['version'])
    e.health['capabilities'] = [{**c, 'path': '/'+c['name']} for c in e.policy]
    current = f.mcp.get('prom-test')
    current = f.mcp.update('prom-test', name=current['name'], endpoint=current['endpoint'], credential=None,
        capabilities=e.policy, scopes=[{"resource_type": "k8s.deployment@1", "match": {**entry, "workload_kind": None, "workload_name": None}} for entry in [{'cluster_id': 'cluster-test', 'namespace': f.scope.namespace}]],
        enabled=True, expected_revision=current['revision'], actor_id='operator', reason='wire declaration',
        request_id='wire-declaration')
    e.verify()
    phase_profiles(e, CALLER)
    f.mcp._read_authority=e.source
    f.tools, f.displays = register_observations(state, f.mcp)
    ids = itertools.count(100)
    chats = ChatSessions(state.database, clock=lambda: state.now[0])
    f.reader = ObservabilityReads(f.mcp, audit=GatewayAudit(state.database), clock=lambda: state.now[0],
        monotonic=lambda: e.ticks[0], fact_id=lambda: 'wire-fact-'+str(next(ids)))
    def context_check(conn, ctx):
        if f.contexts.get(ctx.context_id) != ctx.native_id:
            raise ToolAccessError('context_inactive')
    def health(**budget):
        with state.database.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
        return f.health
    f.core = ToolAccess(state.database, state.reads, f.registry, f.read_manifest, health,
        {'chat': context_check}, authorization=state.authorization, chats=chats, mcp=f.mcp,
        observability_reads=f.reader, clock=lambda: state.now[0], monotonic=lambda: e.ticks[0],
        handle_factory=lambda: 'wire-cap'+str(next(ids)).zfill(35), id_factory=lambda: 'wire-'+str(next(ids)),
        limits=ToolLimits())
    ctx = ToolContext('chat', 'chat-1', 'native-1', f.scope.actor_id,
                      f.scope.deployment_target_id, f.scope.binding_fingerprint)
    preparation = f.core.prepare_grant(principal=f.principal, scope=f.scope, context=ctx,
        issuing_input_id='wire-input', request_id='wire-input')
    with state.database.connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        f.grant = f.core.issue_grant_in(conn, preparation.phase_check, principal=f.principal, scope=f.scope,
            context_kind='chat', context_id='chat-1', native_id='native-1', issuing_input_id='wire-input',
            tools=('query_metrics@1', 'query_logs@1'), preparation=preparation, request_id='wire-input')
    assert f.grant, json.dumps(rows(f, 'admin_audit')[-4:], sort_keys=True)
    original_call = f.call
    f.call = lambda tool='query_metrics': original_call(tool=tool, arguments={
        'end': '2026-11-01T12:00:00Z', 'window': '1h', **({'metric': 'pod_ready'} if tool=='query_metrics' else {})})
    f.records, f.wires, f.mcp_calls, f.backend_calls, f.auth_calls = {}, [], [], [], []
    f.remote_ticks, f.auth_hook, f.drift, f.resolver_hook = [100.], None, None, None
    f.scope_target = dict(resource_type=f.scope.resource_type_revision, identity=dict(f.scope.identity))

    def authentication(*, credential_reference, route_profile, deadline):
        with e.db.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')  # real independent writer: no held Registry transaction
        f.auth_calls.append(deadline)
        if f.auth_hook:
            f.auth_hook()
        return ReadAuthentication((('authorization', 'Bearer offline-test-token'),), CALLER, 'aiops-internal',
            credential_reference.identity, route_profile.profile_id, route_profile.profile_revision, deadline)

    async def resolver(*, record_key, expected_request, context, caller_identity, inbound_peer,
                       method, path, remaining_microseconds):
        from aiops.contracts.observability_records import RecordPeer,LookupProfile
        p=e.source.profile(next(b for b in json.loads(rows(f,'tool_grants')[-1]['provider_bindings_json']).values()
                                if b['capability']==expected_request['capability']))
        phase=f.core.prepare_phase('lookup',digest(expected_request),12)
        def authorize(conn,**kw):
            return f.core.source_record_denial_in(conn,phase_check=phase,**kw)
        result=f.mcp.resolve_read_record(lookup_request=dict(version=2,record_key=record_key,
            expected_digest=digest(expected_request),lookup_id='wire-'+str(len(f.records)),
            remaining_microseconds=remaining_microseconds),authenticated_mcp=p.mcp_identity,
            observed_peer=RecordPeer(p.mcp_peer,p.mcp_peer_profile_id,p.mcp_peer_profile_revision),
            lookup_profile=LookupProfile('https://gateway.test/internal/observability/source-records/resolve',
                p.profile_id,p.revision,p.gateway_peer,p.mcp_identity,p.audience),
            authorize_record_in=authorize,deadline=12)
        record=result['record'];r=record['record_profile']
        route=SourceRoute(r['origin'],r['backend_peer'],r['source_generation'],r['backend_identity_digest'],
            r['tenant'],r['mcp_instance_id'],r['audience'],canonical_json(record['expected_request']))
        f.records[expected_request['phase']]=SimpleNamespace(request=record['expected_request'],context=record['context'],
            route=route,anchor_digest=record['read_scope']['spec']['anchor_digest'])
        assert expected_request==record['expected_request'] and context==record['context']
        resolution=SourceRouteResolution(route,canonical_json(record_key),digest(expected_request),canonical_json(context),
                                         caller_identity,result['valid_for_microseconds'])
        return f.resolver_hook(resolution) if f.resolver_hook else resolution

    async def backend_exchange(request, remaining):
        record = f.records['main' if len(f.mcp_calls)==2 else 'ownership']
        r = record.request
        f.backend_calls.append((request, remaining))
        data = owner_envelope() if r['phase']=='ownership' else (
            logs_envelope() if r['capability']=='query_logs' else metric_envelope())
        data = json.loads(json.dumps(data).replace('api', f.scope.workload_name))['data']
        if r['capability'] == 'query_metrics':
            result = [dict(metric=row['metric'], values=[row['last_value']]) for row in data['series']]
            raw = canonical_json(dict(status='success', data=dict(resultType='matrix', result=result)))
        else:
            result = [dict(stream=row['labels'], values=[[row['ts'], row['line']]]) for row in data['raw_lines']]
            raw = canonical_json(dict(status='success', data=dict(resultType='streams', result=result)))
        response = BackendResponse(request, raw, record.route.peer, r['source_generation'],
                                   r['backend_identity_digest'], r['tenant'])
        if f.drift == 'backend_generation':
            response = replace(response, generation='other-generation')
        return response

    original_auth = internal_auth.enforce_internal_auth
    def review(token, audiences):
        assert token == 'offline-test-token' and audiences == ('aiops-internal',)
        return dict(authenticated=True, audiences=['aiops-internal'], username=CALLER)
    def auth(handler, **kw):
        return original_auth(handler, namespace='offline', review_token=review, **kw)
    monkeypatch.setattr(observability_http, 'enforce_internal_auth', auth)
    f.resolver, f.backend_exchange = resolver, backend_exchange

    def exchange(*, method, url, headers, body, route_profile, response_limit, remaining_seconds):
        with e.db.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
        f.mcp_calls.append(body)
        path = urlsplit(url).path
        tool = 'query_metrics' if path == '/query_metrics' else 'query_logs'
        handler_type = observability_http.make_handler(service_name='offline-'+tool, tool_name=tool,
            query_path=path, query_handler=query_metrics if tool=='query_metrics' else query_logs,
            source_resolver=f.resolver, peer_observer=lambda *, handler: PEER,
            exchange=backend_exchange, clock=lambda: f.remote_ticks[0])
        handler = object.__new__(handler_type)
        handler.path, handler.command = path, method
        handler.request_version, handler.requestline = 'HTTP/1.1', method+' '+path+' HTTP/1.1'
        handler.headers = Message()
        for key, value in headers:
            handler.headers[key] = value
        handler.rfile, handler.wfile = io.BytesIO(body), io.BytesIO()
        handler.do_POST()
        head, raw = handler.wfile.getvalue().split(b'\r\n\r\n', 1)
        assert b' 200 ' in head and len(raw) <= response_limit
        f.wires.append(raw)
        if f.drift == 'audit_tamper':
            altered = parse(raw); altered['audit']['changed_after_sign'] = True
            raw = canonical_json(altered)
        peer = 'other-mcp-peer' if f.drift=='mcp_peer' else 'mcp-test-peer'
        response = MCPExchangeResponse(raw, 200, 'application/json', str(len(raw)),
            (('content-type', 'application/json'), ('content-length', str(len(raw)))),
            method, url, headers, body, peer, route_profile.profile_id, route_profile.profile_revision)
        changes = dict(mcp_status={'status': 302}, mcp_type={'content_type': 'text/html'},
            mcp_length={'content_length': str(len(raw)+1)}, mcp_actual={'actual_body': body+b' '},
            mcp_redirect={'redirected': True}, mcp_proxy={'proxied': True}, mcp_fallback={'fallback': True},
            mcp_chunked={'headers': response.headers+(('transfer-encoding', 'chunked'),)},
            mcp_duplicate_length={'headers': response.headers+(('Content-Length', str(len(raw))),)})
        return replace(response, **changes.get(f.drift, {}))

    profiles = tuple(ReadRouteProfile('offline-'+cap, '1', c['binding']['integration_id'],
        c['binding']['mcp_endpoint_digest'], 'POST', c['binding']['mcp_path'], ('mcp-test-peer',),
        'projected-service-account', CALLER, 'aiops-internal', c['binding']['source_generation'],
        c['binding']['backend_identity_digest'], c['binding']['tenant']) for cap, c in e.sources.items())
    transport.authentication, transport.exchange, transport.route_profile = authentication, exchange, profiles
    f.transport = transport  # supplied through the real Registry constructor
    def invoke(tool='query_metrics'):
        f.pending = f.call(tool)
        outcome = {}
        try:
            result = f.invoke(f.pending)
            outcome['result'] = result
            return result
        except ToolAccessError as exc:
            outcome['error'] = dict(code=exc.code, gap=exc.gap, reason=exc.reason)
            raise
        finally:
            outcome.update(wire_requests=[b.hex() for b in f.mcp_calls],
                wire_responses=[b.hex() for b in f.wires], authentication_deadlines=f.auth_calls,
                backend_requests=[dict(request=asdict(req), remaining=budget) for req, budget in f.backend_calls],
                independent_records={phase: dict(expected=rec.request,
                    context=rec.context, anchor_digest=rec.anchor_digest) for phase, rec in f.records.items()},
                durable={table: rows(f, table) for table in ('tool_grants', 'tool_calls', 'tool_fact_payloads',
                    'observability_read_ownership','observability_read_phase_records', 'observability_read_phase_lookups', 'admin_audit')})
            (tmp_path/'g-public.json').write_text(json.dumps(outcome, sort_keys=True,
                default=lambda v: {'bytes_hex': bytes(v).hex()}))
    f.wire_invoke = invoke
    return f


@pytest.mark.parametrize('tool', ['query_metrics', 'query_logs'], ids=['metrics', 'logs'])
def test_real_wire_reader_reaches_toolfacts(tmp_path, monkeypatch, tool):
    f = wire_state(tmp_path, monkeypatch)
    result = f.wire_invoke(tool)
    assert result['status'] == 'fetched' and len(f.mcp_calls) == len(f.backend_calls) == 2
    assert f.auth_calls == [12, 12]
    assert len(rows(f,'observability_read_phase_records'))==len(rows(f,'observability_read_phase_lookups'))==2
    own=parse(bytes(rows(f,'observability_read_ownership')[0]['canonical']))
    for body,raw,phase in zip(f.mcp_calls,f.wires,('ownership','main')):
        sent=decode_source_transport(body)
        assert sent.expected_request==f.records[phase].request
        unsigned=parse(raw);result=unsigned.pop('read_result')
        assert result['record_key']==sent.record_key and result['payload_digest']==digest(unsigned)
    assert f.records['main'].request['ownership_digest']==own['digest']
    assert rows(f, 'tool_grants')[-1]['result_bytes_used'] > 0
    assert any(r['action']=='tool_call_fetched' for r in rows(f, 'admin_audit'))
    assert type(f.core._observability) is ObservabilityReads  # no ReadBoundary in the verified path


@pytest.mark.parametrize('event', ['source', 'principal'])
def test_auth_preparation_revocation_is_rechecked_before_wire(tmp_path, monkeypatch, event):
    f = wire_state(tmp_path, monkeypatch)
    def revoke():
        if event == 'principal':
            change(f, 'DELETE FROM sessions')
        else:
            current = f.mcp.get('prom-test')
            f.mcp.update('prom-test', name='changed', endpoint=current['endpoint'], credential=None,
                capabilities=current['capabilities'], scopes=[{"resource_type": "k8s.deployment@1", "match": {**entry, "workload_kind": None, "workload_name": None}} for entry in [{'cluster_id':'cluster-test','namespace':'shop'}]],
                enabled=True, expected_revision=current['revision'], actor_id='operator', reason='revoke', request_id='revoke')
    f.auth_hook = revoke
    with pytest.raises(ToolAccessError):
        f.wire_invoke()
    assert f.auth_calls == [12] and not f.mcp_calls and not f.backend_calls
    no_delivery(f)


@pytest.mark.parametrize('drift', ['audit_tamper', 'mcp_peer', 'backend_generation', 'auth_budget', 'resolver_budget', 'resolver_expiry',
    'mcp_status', 'mcp_type', 'mcp_length', 'mcp_actual', 'mcp_redirect', 'mcp_proxy', 'mcp_fallback',
    'mcp_chunked', 'mcp_duplicate_length'])
def test_wire_rejection_leaves_no_partial_delivery(tmp_path, monkeypatch, drift):
    f = wire_state(tmp_path, monkeypatch)
    f.drift = drift
    if drift == 'auth_budget':
        f.auth_hook = lambda: f.evidence.ticks.__setitem__(0, 12.)
    if drift in ('resolver_budget', 'resolver_expiry'):
        def late(resolution):
            f.remote_ticks[0] += 12.
            return replace(resolution, valid_for_microseconds=1) if drift=='resolver_expiry' else resolution
        f.resolver_hook = late
    with pytest.raises(ToolAccessError):
        f.wire_invoke()
    no_delivery(f)
    assert not f.backend_calls if drift in ('auth_budget', 'resolver_budget', 'resolver_expiry') else f.backend_calls


@pytest.mark.parametrize('point', ['send_audit', 'delivery_audit'])
def test_real_wire_audit_failure_is_atomic(tmp_path, monkeypatch, point):
    f = wire_state(tmp_path, monkeypatch)
    action = 'mcp_integration_invoke_authorized' if point=='send_audit' else 'tool_call_fetched'
    change(f, "CREATE TRIGGER fail_wire_audit BEFORE INSERT ON admin_audit WHEN NEW.action='"+action+
           "' BEGIN SELECT RAISE(ABORT,'owned audit failure'); END")
    with pytest.raises(ToolAccessError):
        f.wire_invoke()
    assert len(f.mcp_calls) == (0 if point=='send_audit' else 2)
    no_delivery(f)
    assert len(rows(f,'observability_read_phase_records')) == (0 if point=='send_audit' else 2)


def test_default_source_assembly_remains_closed(tmp_path, monkeypatch):
    f = wire_state(tmp_path, monkeypatch)
    f.transport.exchange = None
    with pytest.raises(ToolAccessError):
        f.wire_invoke()
    assert not f.mcp_calls and not f.backend_calls
    no_delivery(f)
