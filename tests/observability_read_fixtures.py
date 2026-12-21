"""Shared owned SQLite and in-process observation fixtures; no source authority."""
import copy
import itertools
from contextlib import closing
from types import SimpleNamespace

import pytest

# Register the actual predecessors before gateway_state's first connection.
# Late registration made standalone selectors depend on unrelated collection.
from apps.aiops_k8s_gateway import incident, governed_action_schema, remediation_policy_schema  # noqa: F401
from apps.aiops_k8s_gateway.gateway_audit import GatewayAudit
from apps.aiops_k8s_gateway.mcp_registry import MCPRegistry
from apps.aiops_k8s_gateway.resource_authorization import AuthorizedReadScope
from apps.aiops_k8s_gateway.observability_reads import ObservabilityReads

START = "2026-11-01T11:00:00Z"
END = "2026-11-01T12:00:00Z"
END_SECONDS = 1793534400
ANCHOR = "2026-10-31T12:00:00.123456789+08:00"
CREATED = "1793419200.123456789"


def phase_profiles(f, gateway_identity='synthetic'):
    from aiops.contracts.observability_records import RecordProfile
    profiles = tuple(RecordProfile('offline-records','1',gateway_identity,
        'gateway-test-peer','offline-channel','1','system:serviceaccount:offline:aiops-record-mcp',
        'record-mcp-peer','record-channel','1',b['integration_id'],b['capability'],
        b['source_generation'],b['backend_identity_digest'],b['route_digest'],
        'https://backend.test','tls-peer-test',None,'mcp-instance',
        'aiops-internal','2026-11-03T00:00:00Z',1000) for b in (c['binding'] for c in f.sources.values()))
    from apps.aiops_k8s_gateway.observability_read_authority import ObservabilityReadAuthority
    f.source = ObservabilityReadAuthority(gateway_identity=gateway_identity,startup_id='offline-startup',
        audience='aiops-internal',record_profiles=profiles)
    return profiles


def owner_row(part, value="1", **labels):
    return {"metric": {"aiops_part": part, "job": "kube-state-metrics",
                       **({} if part.startswith("ksm_up") else {"namespace": "shop"}), **labels},
            "sample_count": 1, "first_value": [END_SECONDS, value], "last_value": [END_SECONDS, value]}


def owner_rows():
    return [
        owner_row("rs_owner", replicaset="api-a", owner_kind="Deployment", owner_name="api", owner_is_controller="true"),
        owner_row("pod_owner", pod="api-a-b", owner_kind="ReplicaSet", owner_name="api-a", owner_is_controller="true"),
        owner_row("pod_uid", pod="api-a-b", uid="uid-one"),
        owner_row("rs_created_min", "1793419300", replicaset="api-a"),
        owner_row("rs_created_max", "1793419300", replicaset="api-a"),
        owner_row("dep_created_min", CREATED, deployment="api"),
        owner_row("dep_created_max", CREATED, deployment="api"),
    ]


REQUEST = "a" * 32
READ_SCOPE = AuthorizedReadScope(actor_id="fixture-user", deployment_target_id="fixture-target",
    service_id="fixture-service", team_id="fixture-team", resource_type_revision="k8s.deployment@1",
    identity={"cluster_id": "cluster-test", "namespace": "shop", "workload_kind": "Deployment", "workload_name": "api"},
    environment="test", cluster_id="cluster-test", namespace="shop", workload_kind="Deployment", workload_name="api",
    binding_fingerprint="b" * 64, authorizing_binding_ids=("fixture-binding",), _session=None)


class ControlledRegistry(MCPRegistry):
    """Explicit fixture gate only; Registry persistence/invoke/audits are real."""
    def binding_denial_in(self, conn, binding, *, target, source_check=None, purpose="read",
                          request_id=None, context_digest=None, now=None, actor_id="system:mcp-registry"):
        return super().binding_denial_in(conn, binding, target=target, source_check=source_check,
            purpose=purpose, request_id=request_id, context_digest=context_digest, now=now, actor_id=actor_id)


def envelope(tool, data, *, truncated=False):
    return {"request_id": REQUEST, "tool_name": tool, "status": "partial" if truncated else "succeeded",
            "summary": "controlled fixture", "data": data, "errors": [], "truncated": truncated}


def owner_envelope(rows=None):
    rows = owner_rows() if rows is None else rows
    return envelope("query_metrics", {"series": rows, "series_count": len(rows), "returned_series": len(rows)})


def metric_envelope(metric="pod_ready", *, rows=None, total=None):
    specs = {
        "pod_ready": ("kube_pod_status_ready", "kube-state-metrics"),
        "pod_restarts": ("kube_pod_container_status_restarts_total", "kube-state-metrics"),
        "container_waiting": ("kube_pod_container_status_waiting_reason", "kube-state-metrics"),
        "container_last_terminated": ("kube_pod_container_status_last_terminated_reason", "kube-state-metrics"),
        "deployment_available_replicas": ("kube_deployment_status_replicas_available", "kube-state-metrics"),
        "http_request_rate": ("http_requests_total", "annotated-pods"),
        "http_5xx_rate": ("http_requests_total", "annotated-pods"),
        "http_latency_p95": ("http_request_duration_seconds_bucket", "annotated-pods"),
    }
    name, job = specs[metric]
    labels = {"__name__": name, "job": job, "namespace": "shop"}
    labels.update({"deployment": "api"} if metric == "deployment_available_replicas" else {"pod": "api-a-b"})
    if metric.startswith("container_"):
        labels.update(container="app", reason="CrashLoopBackOff")
    rows = [{"metric": labels, "first_value": [END_SECONDS - 60, "1"],
             "last_value": [END_SECONDS, "2"], "sample_count": 2}] if rows is None else rows
    total = len(rows) if total is None else total
    return envelope("query_metrics", {"series": rows, "returned_series": len(rows), "series_count": total},
                    truncated=total > len(rows))


def log_line(text="fixture line", *, ts=None, pod="api-a-b", **labels):
    return {"ts": str(END_SECONDS * 1_000_000_000) if ts is None else ts, "line": text,
            "labels": {"namespace": "shop", "pod": pod, "container": "app", "job": f"shop/{pod}", **labels}}


def logs_envelope(rows=None, *, total=None, truncated=False):
    rows = [log_line()] if rows is None else rows
    return envelope("query_logs", {"mode": "raw_page", "raw_lines": rows, "returned_lines": len(rows),
        "line_count": len(rows), "total_matched": len(rows) if total is None else total}, truncated=truncated)


def signed_source(tmp_path, *, database=None, scope=READ_SCOPE, anchor=None, created=ANCHOR, read_transport=None):
    """Synthetic request authority and controlled transport; no enterprise proof."""
    import json
    from apps.aiops_k8s_gateway.gateway_db import GatewayDatabase
    from aiops.contracts.observability_source import canonical_json,digest
    from aiops.contracts.observability_records import RecordPeer,LookupProfile,record_digest
    f = SimpleNamespace(db=database or GatewayDatabase(tmp_path/'gateway.db'),now=[1793578501],ticks=[0.0],
        scope=scope,anchor=anchor or {'metadata':{'uid':'dep-uid'}},created=created,
        responses={},sent=[],read_hook=None,send_hook=None,receipt_change=None)
    ids=itertools.count(1)
    f.policy=[dict(name=n,version='1',read_only=True,mutation=False) for n in ('query_metrics','query_logs','get_status')]
    f.health=dict(status='ok',capabilities=[dict(c,path='/'+c['name']) for c in f.policy])
    revisions=itertools.count(1)
    f.registry=MCPRegistry(f.db,clock=lambda:f.now[0],monotonic=lambda:f.ticks[0],
        id_factory=lambda:'prom-test' if next(ids)==1 else 'mcp-'+str(next(ids)),
        revision_id=lambda:'registry-revision:one' if next(revisions)==1 else 'registry-revision:'+str(next(revisions)),verification_id=lambda:'verification-'+str(next(ids)))
    item=f.registry.create(name='offline source',endpoint='https://fixture.invalid',credential=None,
        capabilities=f.policy,scopes=[{"resource_type": "k8s.deployment@1", "match": {**entry, "workload_kind": None, "workload_name": None}} for entry in [dict(cluster_id=scope.cluster_id,namespace=scope.namespace)]],enabled=True,
        actor_id='admin-test',reason='fixture',request_id='create-test')
    f.verify=lambda:f.registry.verify(item['id'],actor_id='admin-test',reason='fixture',request_id='verify-test',
                                     probe=lambda *_:copy.deepcopy(f.health))
    f.verify()
    f.sources={}
    for name in ('query_metrics','query_logs'):
        b=dict(integration_id=item['id'],capability=name,mcp_endpoint_digest=digest_endpoint(item['endpoint']),
            mcp_method='POST',mcp_path='/'+name,tenant=None,source_generation='offline-generation',
            backend_identity_digest=digest('offline-backend'),route_digest=record_digest(dict(
                mcp_endpoint_digest=digest_endpoint(item['endpoint']),mcp_method='POST',mcp_path='/'+name)))
        f.sources[name]={'binding':b}
    phase_profiles(f)
    class SyntheticReadTransport:
        def prepare(self, *, binding, route, record_key, expected_request, context, deadline):
            from apps.aiops_k8s_gateway.mcp_read_transport import PreparedRead,ReadAuthentication
            with f.db.connect() as conn: conn.execute('BEGIN IMMEDIATE')
            if f.read_hook:f.read_hook(f,expected_request)
            return PreparedRead(canonical_json(binding),route,canonical_json(record_key),canonical_json(expected_request),
                canonical_json(context),ReadAuthentication((),'synthetic','aiops-internal',route.credential_identity,
                                                          'synthetic','1',deadline))
        def send(self, *, prepared, deadline):
            req=json.loads(prepared.request_bytes);f.sent.append(req)
            p=f.source.profile(json.loads(prepared.binding_bytes))
            f.registry.resolve_read_record(lookup_request=dict(version=2,record_key=json.loads(prepared.record_key_bytes),
                expected_digest=digest(req),lookup_id='synthetic-'+str(len(f.sent)),remaining_microseconds=10000000),
                authenticated_mcp=p.mcp_identity,observed_peer=RecordPeer(p.mcp_peer,p.mcp_peer_profile_id,p.mcp_peer_profile_revision),
                lookup_profile=LookupProfile('https://gateway.test/internal/observability/source-records/resolve',
                    p.profile_id,p.revision,p.gateway_peer,p.mcp_identity,p.audience),
                authorize_record_in=lambda conn,**_:None,deadline=deadline)
            if f.send_hook:f.send_hook(f,req)
            raw=json.loads(json.dumps(f.responses[req['phase']]));raw.update(request_id=req['request_id'],tool_name=req['capability'])
            result=dict(version=2,record_key=json.loads(prepared.record_key_bytes),expected_digest=digest(req),payload_digest=digest(raw))
            options=f.receipt_change(f,req,raw) if f.receipt_change else {}
            result.update(options or {})
            return canonical_json(dict(raw,read_result=result))
    f.registry._read_authority=f.source
    f.registry._read_transport=read_transport if read_transport is not None else SyntheticReadTransport()
    return f


def digest_endpoint(value):
    import hashlib
    return hashlib.sha256(value.encode()).hexdigest()


def admitted(f, request_id='read-call', *, suffix=''):
    from apps.aiops_k8s_gateway import tool_access_schema
    with f.db.connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        def seed(sql,args=()):
            for name in ('read-session','read-grant','read-id'):sql=sql.replace(name,name+suffix)
            if suffix:sql=sql.replace("'chat','chat'","'chat','chat"+suffix+"'").replace("'native'","'native"+suffix+"'")
            args=tuple(('a'*(64-len(suffix))+suffix) if v=='a'*64 and suffix else v for v in args)
            return conn.execute(sql,args)
        seed("INSERT INTO tool_sessions(id,context_kind,context_id,native_id,principal_kind,actor_id,"
            "deployment_target_id,binding_fingerprint,resource_type_revision,environment,created_at,state) "
            "VALUES ('read-session','chat','chat','native','user','fixture-user','target',?,'k8s.deployment@1','test',1,'active')",
            (f.spec['binding_fingerprint'],))
        seed("INSERT INTO tool_grants(id,tool_session_id,handle_sha256,issuing_input_id,session_hash,"
            "authorizing_binding_ids_json,runtime_epoch,profile_digest,tool_revisions_json,provider_bindings_json,"
            "skill_set_json,max_calls,max_result_bytes,issued_at,expires_at,state) "
            "VALUES ('read-grant','read-session',?,'input',?,'[]','epoch',?,'[]','{}','[]',8,163840,1,1793664000,'active')",
            ('a'*64,'c'*64,'b'*64))
        seed("INSERT INTO tool_grant_authorizations "
            "(grant_id,principal_kind,actor_id,alert_investigation_id,input_bound) "
            "VALUES ('read-grant','user','fixture-user',NULL,0)")
        seed("INSERT INTO tool_calls(id,tool_grant_id,request_id,tool_call_id,tool_revision,arguments_sha256,"
            "transport_key_id,state,created_at,updated_at) VALUES ('read-id','read-grant',?,'tool-call',?,?,'key','admitted',1,1)",
            (request_id,f.spec['tool_revision'],f.spec['arguments_digest']))
        from apps.aiops_k8s_gateway.tool_facts import ToolFacts
        # Same minimal anchor shape supported by the public ToolFacts anchor reader.
        seed("INSERT INTO tool_session_anchors(tool_session_id,anchor_json,source_tool_call_id,pinned_at,"
            "deployment_created_at) VALUES ('read-session',?,'read-id',1,?)",(canonical_anchor(f.anchor),f.created))



def canonical_anchor(value):
    from aiops.contracts.dsh import canonical_json
    return canonical_json(value).decode()


def register_observations(state, mcp):
    """Single owner of actual observation registration/approval prerequisites."""
    from aiops.contracts.dsh_tool_proxy import METRICS
    from apps.aiops_k8s_gateway.tool_registry import ToolRegistry
    from test_gateway_tool_registry import approve, context
    tools=ToolRegistry(state.database,adapters={},mcp=mcp,clock=lambda:state.now[0])
    tools.test_state=state
    state.registry_session,state.registry_auth_phase=state.session('admin'),'draft'
    displays={}
    for name in ('query_metrics','query_logs'):
        properties={k:{'type':'string'} for k in ('end','window','pod_name')}
        properties.update({'metric':{'type':'string','enum':list(METRICS)}} if name=='query_metrics' else {
            'container':{'type':'string'},'contains':{'type':'array','items':{'type':'string'}},
            'exclude':{'type':'array','items':{'type':'string'}},'errors_only':{'type':'boolean'},'limit':{'type':'integer'}})
        display={'title':'Original '+name,'sections':[]}
        registered=approve(tools,dict(tool_id=name,version=1,provider_kind='mcp',
            provider_ref=dict(capability=name,capability_version=next(c['version'] for c in
                mcp.get('prom-test')['capabilities'] if c['name'] == name)),
            input_schema={'type':'object','additionalProperties':False,'properties':properties,
                          'required':['metric'] if name=='query_metrics' else []},
            output_schema={'type':'object','additionalProperties':False,'properties':{}},risk='read',
            resource_types=['k8s.deployment@1'],max_result_bytes=32768,timeout_seconds=12,
            description='Controlled fixture only',display=display))
        tools.transition(registered['tool_revision'],state='enabled',expected_seq=2,**context(tools))
        displays[name]=display
    return tools,displays


def reader_fixture(tmp_path, *, source=None, read_transport=None):
    import json
    from aiops.contracts.dsh import canonical_json
    from aiops.contracts.observability_source import digest
    from dsh_gateway_fixtures import gateway_state
    state = gateway_state(tmp_path)
    state.now[0] = 1793578501
    s = source or signed_source(tmp_path, database=state.database, read_transport=read_transport)
    if source is not None and read_transport is not None:
        s.registry._read_transport = read_transport  # explicit fixture assembly only
    register_observations(state, s.registry)
    audit = GatewayAudit(s.db,clock=lambda:s.now[0])
    snap = s.registry.authorized_snapshot(dict(resource_type=s.scope.resource_type_revision,identity=s.scope.identity),
        actor_id=s.scope.actor_id,request_id='reader-grant',context_digest='b'*64,deadline=12)
    bindings = {k:{n:v for n,v in value.items() if n not in ('name','version','read_only','enabled','mutation','source_check')}
                for k,value in snap.items() if k.startswith('query_')}
    f = SimpleNamespace(source=s,registry=s.registry,bindings=bindings,calls=[],hooks=0,tick=0,mutate=None,
        coverage=True,coverage_calls=[],ownership=owner_envelope(),response=metric_envelope(),audit=audit)
    def transport_hook(_s,req):
        f.calls.append((dict(query=req['query_text'],start=req['start'],end=req['end'],
            cluster_id=s.scope.cluster_id,namespace=s.scope.namespace,request_id=req['request_id'],
            reason='controlled fixture',step=req['step_seconds'] or '60',
            time_range={'type':'absolute','value':req['start']+'/'+req['end']},
            max_series=req['projection']['max_series'],max_lines=req['projection']['max_lines'],limit=req['limit'],
            direction=req['direction'],mode=req['mode']), min(6,12-f.tick),req['request_id'],req['mcp_path']))
        if f.mutate: f.mutate(f)
        s.ticks[0] = f.tick
        s.responses.update(ownership=f.ownership,main=f.response)
    s.send_hook = transport_hook
    def hook(conn, **_):
        f.hooks += 1
        audit.insert_in(conn,actor_id=s.scope.actor_id,target_type='deployment_target',target_id=s.scope.deployment_target_id,
            action='observation_fixture_hook',reason='fixture',before=None,after=None,result='success',request_id=REQUEST)
    f.hook = hook
    f.reader = ObservabilityReads(s.registry,audit=audit,clock=lambda:s.now[0],monotonic=lambda:s.ticks[0],fact_id=lambda:'fixture-fact')
    read_ids=itertools.count(1)
    def read(tool='query_metrics',arguments=None,**kw):
        read_no=next(read_ids)
        scope, bound = kw.pop('scope',s.scope),kw.pop('bindings',f.bindings)
        args = dict({'metric':'pod_ready'} if tool=='query_metrics' and arguments is None else arguments or {})
        args.setdefault('end',END)
        args.setdefault('window','1h')
        request_id = kw.pop('request_id',REQUEST if read_no==1 else ('fixture-request-'+str(read_no)))
        s.coverage_available = f.coverage is True
        plan = f.reader.prepare(scope,tool,args,{k+'@1':v for k,v in bound.items()},kw.pop('anchor_created',s.created),request_id,
            anchor=s.anchor,tool_revision=tool+'@1',context_digest='b'*64,deadline=12)
        f.coverage_calls.append((scope,bound,plan and '2026-11-01T10:55:00Z',END))
        s.spec = json.loads(plan.configuration)['spec']
        # Each explicit read owns a new admitted call; no phase/key renewal.
        admitted(s,request_id,suffix=str(read_no))
        hook_fn = kw.pop('hook',f.hook)
        def phase_hook(conn,**materials): return hook_fn(conn)
        result = f.reader.read(scope,tool,args,bound,s.created,request_id,plan=plan,call_id='read-id'+str(read_no),
            prepare_phase=lambda phase,expected,deadline,**extra:(phase,expected,deadline),pre_dispatch_in=phase_hook,**kw)
        return result.fact
    f.read = read
    return f


@pytest.fixture
def observation(tmp_path):
    return reader_fixture(tmp_path)


def v2_scene():
    """One pure exact-field fixture used by both wire producers and consumers."""
    from aiops.contracts.observability_source import canonical_json,digest
    from aiops.contracts.observability_records import RecordProfile,record_digest
    from apps.aiops_k8s_gateway.observability_read_queries import render_query,executed_request
    target=dict(resource_type=READ_SCOPE.resource_type_revision,identity=dict(READ_SCOPE.identity))
    anchor={'metadata':{'uid':'dep-uid'}}
    binding=dict(integration_id='integration',integration_revision='revision',verification_id='verification',
        verification_digest=digest('verification'),capability='query_metrics',capability_version='prometheus-query-v1',
        mcp_endpoint_digest=digest_endpoint('https://mcp.test'),mcp_method='POST',mcp_path='/query_metrics',ownership_source=None)
    route=dict(binding,source_generation='generation',backend_identity_digest=digest('backend'),tenant=None,
               target_digest=digest(dict(target=target,anchor_digest=digest(anchor))))
    rendered=render_query('ownership',dict(start=START,end=END),namespace='shop',deployment='api',now=END)
    request=executed_request(rendered,route,request_id=REQUEST,phase='ownership')
    key=dict(authenticated_gateway='system:serviceaccount:offline:aiops-gateway',gateway_startup_id='startup',request_id=REQUEST,phase='ownership')
    context=dict(integration_id='integration',integration_revision='revision',verification_id='verification',
        verification_digest=binding['verification_digest'],tool_context_digest='b'*64,gateway_startup_id='startup',
        gateway_audience='aiops-internal',target=target)
    profile=RecordProfile('records','1',key['authenticated_gateway'],'gateway-test-peer','offline-channel','1',
        'system:serviceaccount:offline:aiops-record-mcp','mcp-peer','mcp-channel','1','integration','query_metrics',
        route['source_generation'],route['backend_identity_digest'],record_digest({k:binding[k] for k in
            ('mcp_endpoint_digest','mcp_method','mcp_path')}),'https://backend.test','backend-peer',None,
        'mcp-instance','aiops-internal','2026-11-03T00:00:00Z',0)
    args=dict(metric='pod_ready',end=END,window='1h')
    spec=dict(tool_revision='query_metrics@1',arguments_digest=digest(args),namespace='shop',deployment_uid='dep-uid',
        deployment_name='api',deployment_created_at=ANCHOR,binding_fingerprint='b'*64,anchor_digest=digest(anchor),
        window_start=START,window_end=END,expected_owner_query_digest=digest(rendered.query),
        phase_windows=dict(ownership=[rendered.start,rendered.end],main=[START,END]))
    record=dict(version=2,record_key=key,call_id='call',binding=binding,
        read_scope=dict(arguments=args,anchor=anchor,spec=spec,target=target),context=context,expected_request=request,
        record_profile=profile.data(),credential_identity='c'*64,b_authorization=dict(audit_ref=1,actor='actor',
            authorized_at='2026-11-02T00:00:00Z'),ownership=None,expires_at='2026-11-02T00:00:10Z')
    return dict(request=request,key=key,context=context,binding=binding,record=record,profile=profile)
