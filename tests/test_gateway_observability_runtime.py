"""Gateway runtime, real scoped chain and shutdown with controlled I/O only."""
import copy
from dataclasses import asdict
import itertools
import json

import pytest
from test_platform_status_observability_tls import tls_backend as _tls_backend  # noqa: F401

from aiops.contracts.observability_records import PATH, MEDIA_TYPE as LOOKUP_TYPE
from aiops.contracts.observability_source import canonical_json
from aiops.contracts.observability_transport import decode_source_transport
from apps.aiops_k8s_gateway.observability_runtime import GatewayObservabilityRuntime
from apps.aiops_k8s_gateway.chat_sessions import ChatSessions
from apps.aiops_k8s_gateway.gateway_audit import GatewayAudit
from apps.aiops_k8s_gateway.observability_reads import ObservabilityReads
from apps.aiops_k8s_gateway.tool_access import ToolAccess, ToolAccessError, ToolLimits
from apps.observability_runtime import MCPObservabilityRuntime
from apps.observability_network import HTTPSResponse
from apps.observability_source import BackendRequest
from apps.mcp_prometheus.facade import query_metrics
from apps.mcp_loki.facade import query_logs
from observability_read_fixtures import v2_scene, owner_envelope, metric_envelope, logs_envelope
from test_mcp_observability_runtime import IOScene, common_config, connection, mcp_config, invoke, observed
from test_observability_source_reader_contract import wire_state
from tool_access_fixtures import rows


def gateway_config(records, route_profiles=None, endpoint='https://mcp.test'):
    p = records[0]
    config = common_config('gateway', records, p.gateway_identity, sorted({r.mcp_peer for r in records}))
    config.update(lookup_endpoint='https://gateway.test'+PATH, lookup_peer='gateway-control-peer')
    if route_profiles is None:
        from apps.aiops_k8s_gateway.mcp_scope_proof import endpoint_digest
        route_profiles = [dict(profile_id='data',profile_revision='1',integration_id=p.integration_id,
            mcp_endpoint_digest=endpoint_digest(endpoint),method='POST',path='/'+p.capability,
            mcp_peer_identities=['mcp-data-peer'],authentication_mode='projected-service-account',
            authentication_identity=p.gateway_identity,authentication_audience=p.audience,
            source_generation=p.source_generation,backend_identity_digest=p.backend_identity_digest,tenant=p.tenant)]
    config['mcp_routes'] = []
    for profile in route_profiles:
        profile = copy.deepcopy(profile)
        profile['mcp_peer_identities'] = list(profile['mcp_peer_identities'])
        config['mcp_routes'].append(dict(endpoint=endpoint,profile=profile,
            connection=connection(endpoint,profile['mcp_peer_identities'][0])))
    return config


def test_gateway_disabled_has_one_closed_registry_and_no_io(tmp_path):
    def forbidden(*a,**kw):
        raise AssertionError('no config must not read or create I/O')
    runtime = GatewayObservabilityRuntime.from_environ(tmp_path/'unused.db',{},config_reader=forbidden,
        tls_loader=forbidden,client_factory=forbidden,listener_factory=forbidden)
    assert runtime.registry.read_authority is None and not (tmp_path/'unused.db').exists()
    assert runtime.start(None) is runtime
    runtime.close()


@pytest.mark.parametrize('field', ['identity','endpoint','peer','audience','profile_duplicate'])
def test_gateway_explicit_invalid_configuration_closes_without_fallback(tmp_path,field):
    c,scene = v2_scene(),IOScene()
    config = gateway_config([c['profile']])
    if field=='identity':
        config['identity']='system:serviceaccount:offline:other'
    elif field=='endpoint':
        config['mcp_routes'][0]['endpoint']='https://other.test'
    elif field=='peer':
        config['listener']['peers'][0]['identity']='wrong'
    elif field=='audience':
        config['record_profiles'][0]['audience']='other'
    else:
        config['mcp_routes']*=2
    with pytest.raises(ValueError):
        GatewayObservabilityRuntime(tmp_path/'unused.db',config,**scene.seams())
    assert all(c.closed for c in scene.clients) and not scene.listeners


def configured_chain(tmp_path,monkeypatch):
    f = wire_state(tmp_path,monkeypatch)
    records = f.evidence.source.record_profiles
    gateway_scene = IOScene()
    gateway_scene.ticks,gateway_scene.wall = f.evidence.ticks[0],f.state.now[0]
    gateway_scene.register(records[0].gateway_identity,'/projected/internal')
    endpoint = f.mcp.get('prom-test')['endpoint']
    config = gateway_config(records,[asdict(p) for p in f.transport.route_profile],endpoint)
    gateway = GatewayObservabilityRuntime(f.state.database,config,startup_id='offline-startup',**gateway_scene.seams())
    ids = itertools.count(10000)
    chats = ChatSessions(f.state.database,clock=lambda:f.state.now[0])
    def context_check(conn,ctx):
        if f.contexts.get(ctx.context_id)!=ctx.native_id:
            raise ToolAccessError('context_inactive')
    f.mcp = gateway.registry
    f.reader = ObservabilityReads(f.mcp,audit=GatewayAudit(f.state.database),clock=lambda:f.state.now[0],
        monotonic=lambda:gateway_scene.ticks,fact_id=lambda:'assembled-fact-'+str(next(ids)))
    f.core = ToolAccess(f.state.database,f.state.reads,f.registry,f.read_manifest,lambda **kw:f.health,
        {'chat':context_check},authorization=f.state.authorization,chats=chats,mcp=f.mcp,
        observability_reads=f.reader,clock=lambda:f.state.now[0],monotonic=lambda:gateway_scene.ticks,
        handle_factory=lambda:'assembled-cap-'+str(next(ids)).zfill(35),
        id_factory=lambda:'assembled-call-'+str(next(ids)),limits=ToolLimits())
    gateway.start(f.core)
    services,scenes = {},{}
    f.sent,f.lookups,f.backend_calls = [],[],[]
    for tool,query in [('query_metrics',query_metrics),('query_logs',query_logs)]:
        selected = [p for p in records if p.capability==tool]
        scene = IOScene()
        scene.wall = f.state.now[0]
        scene.register(selected[0].mcp_identity,'/projected/internal')
        scene.register(selected[0].gateway_identity)
        gateway_scene.register(selected[0].mcp_identity)
        service = MCPObservabilityRuntime(mcp_config(selected),service_name=tool,tool_name=tool,
            query_handler=query,lookup_id=lambda:'assembled-lookup-'+str(next(ids)),**scene.seams())
        services[tool],scenes[tool] = service,scene
        service.start()

        def outbound(client,kw,*,selected=selected,scene=scene,tool=tool):
            p = selected[0]
            if client.origin=='https://gateway.test':
                f.lookups.append(copy.deepcopy(kw))
                status,raw,headers = invoke(gateway.handler,body=kw['body'],peer=p.mcp_peer,
                    token_value=dict(kw['headers'])['authorization'][7:],path=PATH,media=LOOKUP_TYPE,
                    deadline=gateway_scene.ticks+kw['deadline']-scene.ticks)
                return HTTPSResponse(raw,status,headers,kw['method'],kw['url'],kw['headers'],kw['body'],
                                     client.peer.identity,kw['headers'])
            sent = f.sent[-1]
            data = owner_envelope() if sent.expected_request['phase']=='ownership' else (
                metric_envelope() if tool=='query_metrics' else logs_envelope())
            data = json.loads(json.dumps(data).replace('api',f.scope.workload_name))['data']
            if tool=='query_metrics':
                result = [dict(metric=row['metric'],values=[row['last_value']]) for row in data['series']]
                raw = canonical_json(dict(status='success',data=dict(resultType='matrix',result=result)))
            else:
                result = [dict(stream=row['labels'],values=[[row['ts'],row['line']]]) for row in data['raw_lines']]
                raw = canonical_json(dict(status='success',data=dict(resultType='streams',result=result)))
            f.backend_calls.append(BackendRequest(kw['method'],kw['url'],kw['headers'],kw['body']))
            return observed(client,kw,raw)
        scene.outbound = outbound

    def outbound(client,kw):
        sent = decode_source_transport(kw['body'])
        f.sent.append(sent)
        tool = sent.expected_request['capability']
        p = next(p for p in records if p.capability==tool)
        status,raw,headers = invoke(services[tool].handler,body=kw['body'],peer=p.gateway_peer,
            token_value=dict(kw['headers'])['authorization'][7:],path='/'+tool,
            deadline=scenes[tool].ticks+kw['deadline']-gateway_scene.ticks)
        return HTTPSResponse(raw,status,headers,kw['method'],kw['url'],kw['headers'],kw['body'],
                             client.peer.identity,kw['headers'])
    gateway_scene.outbound = outbound
    f.gateway,f.gateway_scene,f.services,f.scenes = gateway,gateway_scene,services,scenes
    return f


@pytest.mark.parametrize('tool', ['query_metrics','query_logs'])
def test_runtime_chain_same_registry_tool_access_lookup_and_final_persistence(tmp_path,monkeypatch,tool):
    f = configured_chain(tmp_path,monkeypatch)
    try:
        result = f.invoke(f.call(tool))
        assert result['status']=='fetched' and result['fact']['gaps']==[]
        assert len(f.sent)==len(f.lookups)==len(f.backend_calls)==2
        assert len(rows(f,'observability_read_phase_records'))==len(rows(f,'observability_read_phase_lookups'))==2
        saved = next(row for row in rows(f,'tool_fact_payloads') if row['fact_id']==result['fact']['fact_id'])
        assert json.loads(saved['payload_json'])==result['fact']
        assert all(record.record_key['gateway_startup_id']=='offline-startup' for record in f.sent)
        assert f.gateway.registry is f.mcp
    finally:
        for service in f.services.values():
            service.close()
        f.gateway.close()
    assert all(c.closed for s in [f.gateway_scene,*f.scenes.values()] for c in s.clients)
    assert all(l.closed for s in [f.gateway_scene,*f.scenes.values()] for l in s.listeners)


@pytest.mark.parametrize('failure', ['token_review','lookup_deadline','lookup_peer','principal_revoked'])
def test_assembled_lookup_denial_prevents_backend_and_delivery(tmp_path,monkeypatch,failure):
    f = configured_chain(tmp_path,monkeypatch)
    if failure=='token_review':
        f.gateway_scene.review_change=lambda s:dict(s,authenticated=False) if f.lookups else s
    elif failure=='lookup_deadline':
        f.gateway_scene.hook=lambda c,kw:setattr(f.gateway_scene,'ticks',12.) if f.lookups else None
    elif failure=='lookup_peer':
        f.gateway.control_profiles.clear()
    else:
        from tool_access_fixtures import change
        original=f.scenes['query_metrics'].outbound
        def revoked(client,kw):
            if client.origin=='https://gateway.test':
                change(f,'DELETE FROM sessions')
            return original(client,kw)
        f.scenes['query_metrics'].outbound=revoked
    try:
        with pytest.raises(ToolAccessError):
            f.invoke(f.call('query_metrics'))
        assert not f.backend_calls
        assert not rows(f,'observability_read_phase_lookups')
        assert len(rows(f,'tool_fact_payloads'))==1  # existing S2 anchor only
    finally:
        for service in f.services.values():
            service.close()
        f.gateway.close()


def test_gateway_exchange_maps_actual_response_and_closes_start_failure(tmp_path):
    c,scene = v2_scene(),IOScene()
    config=gateway_config([c['profile']])
    assembled=GatewayObservabilityRuntime(tmp_path/'unused.db',config,**scene.seams())
    scene.outbound=lambda client,kw:HTTPSResponse(b'actual',200,(('content-type','application/json'),
        ('content-length','6')),'GET',client.origin+'/actual',(('accept','actual'),),b'observed','observed-peer',())
    p=assembled.routes[0][0]
    response=assembled.exchange(method='POST',url='https://mcp.test/query_metrics',headers=(),body=b'{}',
        route_profile=p,response_limit=65536,remaining_seconds=12)
    assert (response.actual_method,response.actual_url,response.actual_headers,response.actual_body,response.peer)==(
        'GET','https://mcp.test/actual',(('accept','actual'),),b'observed','observed-peer')
    scene.listener_failure=True
    core=type('Core',(),dict(prepare_phase=lambda *a:None,source_record_denial_in=lambda *a,**kw:None))()
    with pytest.raises(OSError):
        assembled.start(core)
    assert all(c.closed for c in scene.clients) and scene.listeners[0].closed


@pytest.mark.parametrize('bounded',[False,True])
def test_control_original_start_and_deadline_charge_authentication_before_resolve(tmp_path,bounded):
    from apps.aiops_k8s_gateway.source_records_http import SourceRecordsHTTP
    from aiops.contracts.observability_records import LookupProfile, RecordPeer, record_bytes, record_digest
    c,scene=v2_scene(),IOScene()
    seen=[]
    p=c['profile']
    def review(*a):
        scene.ticks=104.
        return dict(authenticated=True,audiences=['aiops-internal'],username=p.mcp_identity)
    class Registry:
        def resolve_read_record(self,**kw):
            seen.append(kw)
            return dict(version=2,lookup_id='one',lookup_request_digest=record_digest(kw['lookup_request']),
                record=c['record'],record_digest=record_digest(c['record']),valid_for_microseconds=12000000)
    control=SourceRecordsHTTP(Registry(),authorize_record_in=lambda *a,**kw:None,
        prepare_phase=lambda *args:seen.append(args),profile=LookupProfile('https://gateway.test'+PATH,
            p.profile_id,p.revision,'gateway-control-peer',p.mcp_identity,p.audience),namespace='offline',
        allowed_service_account='aiops-record-mcp',review_token=review,
        peer_observer=lambda **kw:RecordPeer(p.mcp_peer,p.mcp_peer_profile_id,p.mcp_peer_profile_revision),
        monotonic=lambda:scene.ticks,capacity=1)
    class Handler:
        def do_POST(self):
            if bounded:
                control.handle(self,started=100.,deadline=105.)
            else:
                control.handle(self)
        def write_json(self,*args):
            raise AssertionError('unexpected control failure')
        def send_response(self,status):
            assert status==200
        def send_header(self,*args):
            pass
        def end_headers(self):
            pass
    from email.message import Message
    handler=Handler()
    handler.command,handler.path='POST',PATH
    body=record_bytes(dict(version=2,record_key=c['key'],expected_digest='a'*64,lookup_id='one',
                           remaining_microseconds=12000000))
    handler.headers=Message()
    for k,v in [('Authorization','Bearer controlled'),('Content-Type',LOOKUP_TYPE),('Content-Length',str(len(body)))]:
        handler.headers[k]=v
    import io
    handler.rfile=io.BytesIO(body)
    handler.wfile=io.BytesIO()
    handler.do_POST()
    assert seen[0]==('lookup','a'*64,105. if bounded else 112.)
    assert seen[1]['started']==100. and seen[1]['deadline']==(105. if bounded else 112.)
    assert json.loads(handler.wfile.getvalue())['valid_for_microseconds']==(1000000 if bounded else 12000000)


def test_source_health_probe_uses_bound_client_and_original_deadline(tmp_path):
    from dataclasses import replace

    c, scene = v2_scene(), IOScene()
    runtime = GatewayObservabilityRuntime(tmp_path/'unused.db', gateway_config([c['profile']]), **scene.seams())
    p, client = runtime.routes[0]
    # Multiple capabilities may share a single trusted connection, never pick
    # between independently configured clients for the same Integration ID.
    runtime.routes.append((replace(p, path='/query_logs'), client))
    scene.outbound = lambda client, kw: observed(client, kw, b'{"status":"ok"}')
    scene.hook = lambda *_: setattr(scene, 'ticks', 102.)
    try:
        assert runtime.probe_health(p.integration_id, client.origin, 'owned-token', 'health-request') == {'status': 'ok'}
        [(origin, sent)] = scene.calls
        assert origin == client.origin
        assert sent == {'method': 'GET', 'url': client.origin+'/healthz',
                        'headers': (('Accept', 'application/json'), ('X-Request-ID', 'health-request'),
                                    ('Authorization', 'Bearer owned-token')),
                        'body': b'', 'deadline': 103., 'response_limit': 65536}
        assert scene.reads == []  # no TokenReview or new credential source
    finally:
        runtime.close()


@pytest.mark.parametrize('failure', ['disabled', 'closed', 'id', 'endpoint', 'digest', 'ambiguous',
                                    'status', 'json', 'empty', 'array', 'oversize', 'deadline'])
def test_source_health_probe_rejects_invalid_binding_or_response(tmp_path, failure):
    from dataclasses import replace

    c, scene = v2_scene(), IOScene()
    config = None if failure == 'disabled' else gateway_config([c['profile']])
    runtime = GatewayObservabilityRuntime(tmp_path/'unused.db', config, **scene.seams())
    integration_id, endpoint = c['profile'].integration_id, 'https://mcp.test'
    if failure == 'closed':
        runtime.close()
    elif failure == 'id':
        integration_id = 'other-integration'
    elif failure == 'endpoint':
        endpoint = 'https://other.test'
    elif failure == 'digest':
        p, client = runtime.routes[0]
        runtime.routes[0] = replace(p, mcp_endpoint_digest='b'*64), client
    elif failure == 'ambiguous':
        p, _ = runtime.routes[0]
        runtime.routes.append((replace(p, path='/query_logs'), runtime.io.client(config['mcp_routes'][0]['connection'])))
    raw = {'json': b'not-json', 'empty': b'', 'array': b'[]', 'oversize': b' '*65537}.get(failure, b'{}')
    scene.outbound = lambda client, kw: observed(client, kw, raw, status=503 if failure == 'status' else 200)
    if failure == 'deadline':
        scene.hook = lambda *_: setattr(scene, 'ticks', 103.)
    try:
        with pytest.raises(ValueError):
            runtime.probe_health(integration_id, endpoint, None, 'reject-health')
        assert len(scene.calls) == (1 if failure in {'status', 'json', 'empty', 'array', 'oversize', 'deadline'} else 0)
    finally:
        runtime.close()


@pytest.mark.parametrize('failure', ['valid', 'wrong_ca', 'hostname', 'pin', 'no_identity'])
def test_source_health_probe_real_tls_requires_ca_hostname_pin_and_client_identity(tmp_path, tls_backend, failure):
    import hashlib
    import ssl
    import time

    from apps.observability_runtime import load_tls

    c, scene = v2_scene(), IOScene()
    endpoint = tls_backend.origin.replace('127.0.0.1', 'localhost') if failure == 'hostname' else tls_backend.origin
    config = gateway_config([c['profile']], endpoint=endpoint)
    connection_config = config['mcp_routes'][0]['connection']
    connection_config['address'] = ['127.0.0.1', int(endpoint.rsplit(':', 1)[1])]
    cert = ssl.PEM_cert_to_DER_cert((tls_backend.root/'server.crt').read_text())
    connection_config['peer']['certificate_sha256'] = 'b'*64 if failure == 'pin' else hashlib.sha256(cert).hexdigest()
    connection_config['tls'] = {
        'ca_file': str(tls_backend.root/('wrong-ca.crt' if failure == 'wrong_ca' else 'ca.crt')),
        'cert_file': None if failure == 'no_identity' else str(tls_backend.root/'client.crt'),
        'key_file': None if failure == 'no_identity' else str(tls_backend.root/'client.key')}
    seams = scene.seams()
    controlled_factory, controlled_loader = seams['client_factory'], seams['tls_loader']
    def factory(**kw):
        from apps.observability_network import HTTPSClient
        return HTTPSClient(**kw) if kw['origin'] == endpoint else controlled_factory(**kw)
    def loader(value, **kw):
        return load_tls(value, **kw) if value is connection_config['tls'] else controlled_loader(value, **kw)
    seams.update(client_factory=factory, tls_loader=loader, clock=time.monotonic)
    runtime = GatewayObservabilityRuntime(tmp_path/'unused.db', config, **seams)
    try:
        if failure == 'valid':
            assert runtime.probe_health(c['profile'].integration_id, endpoint, None, 'real-health')['status'] == 'success'
            assert tls_backend.tls_paths == ['/healthz'] and len(tls_backend.clients) == 1
        else:
            with pytest.raises((ValueError, OSError)):
                runtime.probe_health(c['profile'].integration_id, endpoint, None, 'real-health')
            assert tls_backend.tls_paths == []
        assert tls_backend.http_paths == []
    finally:
        runtime.close()
