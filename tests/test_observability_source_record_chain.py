"""Public offline chain: Reader/B/E -> authenticated control HTTP -> real resolver.

Only external identity review, peer observations, clocks, signing and backend I/O
are synthetic. No request-body registration or test authority resolver is used.
"""
import copy
import hashlib
import io
import itertools
import json
from dataclasses import replace, asdict
from email.message import Message
from types import SimpleNamespace

import pytest

from aiops.contracts.observability_records import (
    PATH, MEDIA_TYPE, LookupProfile, LookupAuthentication, LookupResponse, RecordPeer,
    record_bytes, record_value,
)
from aiops.contracts.observability_transport import decode_source_transport, encode_source_transport
from apps.aiops_k8s_gateway.source_records_http import SourceRecordsHTTP
from apps.aiops_k8s_gateway import remediation_policy_schema  # actual accepted predecessor 83
from apps.aiops_k8s_gateway.tool_access import ToolAccessError
from apps.observability_record_resolver import SourceRecordResolver
from apps.service_http import JsonHandler
from apps.observability_source import SourceRoute
from test_observability_source_reader_contract import wire_state
from test_gateway_tool_read_phases import no_delivery
from tool_access_fixtures import rows, change, revoke_plugin, switch_profile
from datetime import datetime, timezone
from test_gateway_dsh_investigation_tools import wiring
def instant(value):return datetime.fromtimestamp(value,timezone.utc).isoformat().replace("+00:00","Z")

TABLES = ('tool_sessions','tool_grants','tool_calls','tool_session_anchors','tool_fact_payloads',
    'observability_read_ownership','observability_read_phase_records','observability_read_phase_lookups','admin_audit')


def snapshot(f):
    return {t:rows(f,t) for t in TABLES}


def save(f, name, value):
    (f.artifacts/(name+'.json')).write_text(json.dumps(value,sort_keys=True,
        default=lambda v:dict(bytes_hex=bytes(v).hex())),encoding='utf-8')


def chain_state(tmp_path, monkeypatch):
    f = wire_state(tmp_path,monkeypatch)
    f.production_records = True
    f.artifacts = tmp_path
    f.lookups, f.lookup_results, f.lookup_auth, f.control_reviews = [], [], [], []
    f.control_hook, f.lookup_drift, f.lookup_transform = None, None, None
    resolve=f.mcp.resolve_read_record
    def capture_lookup(**kw):
        try:return resolve(**kw)
        except Exception as exc:
            save(f,'lookup-owner-error',dict(type=type(exc).__name__,detail=str(exc)))
            raise
    monkeypatch.setattr(f.mcp,'resolve_read_record',capture_lookup)
    p = f.evidence.source.record_profiles[0]
    profile = LookupProfile('https://gateway.test'+PATH,p.profile_id,p.revision,
                            'record-gateway-peer',p.mcp_identity,'aiops-internal')
    def review(token,audiences):
        assert token=='offline-control-token' and audiences==('aiops-internal',)
        f.control_reviews.append((token,audiences))
        return dict(authenticated=True,audiences=list(audiences),username=profile.mcp_identity)
    def authorize(conn,**kw):
        denial=f.core.source_record_denial_in(conn,**kw)
        save(f,'local-gate',dict(denial=denial))
        return denial
    f.control = SourceRecordsHTTP(f.mcp,authorize_record_in=authorize,prepare_phase=f.core.prepare_phase,
        profile=profile,namespace='offline',allowed_service_account='aiops-record-mcp',review_token=review,
        peer_observer=lambda **kw:RecordPeer(p.mcp_peer,p.mcp_peer_profile_id,p.mcp_peer_profile_revision),
        monotonic=lambda:f.evidence.ticks[0],capacity=1)
    def authentication(*,profile,deadline):
        # A real independent writer proves no Registry transaction spans authentication.
        with f.evidence.db.connect() as conn: conn.execute('BEGIN IMMEDIATE')
        f.lookup_auth.append(deadline)
        return LookupAuthentication((('authorization','Bearer offline-control-token'),),
            profile.mcp_identity,profile.audience,profile.profile_id,profile.revision,deadline)
    async def exchange(**kw):
        with f.evidence.db.connect() as conn: conn.execute('BEGIN IMMEDIATE')
        f.lookups.append(dict(kw))
        if f.control_hook: f.control_hook(f)
        class Handler(JsonHandler):
            def do_POST(self): f.control.handle(self)
        handler=object.__new__(Handler)
        handler.command,handler.path=kw['method'],PATH
        handler.request_version,handler.requestline='HTTP/1.1','POST '+PATH+' HTTP/1.1'
        handler.headers=Message()
        for k,v in kw['headers']:handler.headers[k]=v
        handler.rfile,handler.wfile=io.BytesIO(kw['body']),io.BytesIO()
        handler.do_POST()
        head,raw=handler.wfile.getvalue().split(b'\r\n\r\n',1)
        status=int(head.split(b' ',2)[1]); headers=tuple(tuple(line.decode().split(': ',1))
            for line in head.split(b'\r\n')[1:])
        response=LookupResponse(raw,status,headers,kw['method'],kw['url'],kw['headers'],kw['body'],
                               profile.gateway_peer,profile.profile_id,profile.revision)
        if status==200:
            record=record_value(raw)['record']; request=record['expected_request']; r=record['record_profile']
            sent=decode_source_transport(f.mcp_calls[-1])
            f.records[request['phase']]=SimpleNamespace(request=request,
                context=record['context'],anchor_digest=record['read_scope']['spec']['anchor_digest'],
                route=SourceRoute(r['origin'],r['backend_peer'],r['source_generation'],r['backend_identity_digest'],
                    request['tenant'],r['mcp_instance_id'],r['audience'],record_bytes(request)))
        if f.lookup_transform: response=f.lookup_transform(response)
        f.lookup_results.append(response)
        return response
    f.production_resolver=SourceRecordResolver(profile=profile,record_profiles=f.evidence.source.record_profiles,
        authentication=authentication,exchange=exchange,monotonic=lambda:f.remote_ticks[0],
        lookup_id=lambda:'lookup-'+str(len(f.lookups)+1))
    async def resolver(**kw):
        try:
            result=await f.production_resolver(**kw)
            save(f,'resolver-resolution-'+kw['expected_request']['phase'],asdict(result))
            return result
        except Exception as exc:
            save(f,'resolver-error',dict(type=type(exc).__name__,detail=str(exc)))
            raise
    f.resolver=resolver
    original=f.wire_invoke
    def invoke(tool='query_metrics'):
        before=snapshot(f)
        try:
            result=original(tool); save(f,'complete-return',result);return result
        finally:
            save(f,'phase-chain-evidence',dict(before=before,after=snapshot(f),
                lookups=[{k:v for k,v in x.items() if k!='profile'} for x in f.lookups],
                lookup_responses=[vars(x) for x in f.lookup_results],
                wire=[b.hex() for b in f.mcp_calls],wire_responses=[b.hex() for b in f.wires],
                backend=[dict(request=vars(req),remaining=budget) for req,budget in f.backend_calls]))
    f.record_invoke=invoke
    return f


@pytest.mark.parametrize('tool',['query_metrics','query_logs'])
def test_real_record_chain_reaches_toolfacts(tmp_path,monkeypatch,tool):
    f=chain_state(tmp_path,monkeypatch)
    result=f.record_invoke(tool)
    assert result['status']=='fetched'
    assert result['fact']['gaps']==[]
    saved=next(row for row in rows(f,'tool_fact_payloads') if row['fact_id']==result['fact']['fact_id'])
    assert json.loads(saved['payload_json'])==result['fact']
    assert len(f.lookups)==len(f.backend_calls)==len(f.mcp_calls)==2
    records=rows(f,'observability_read_phase_records')
    assert len(records)==len(rows(f,'observability_read_phase_lookups'))==2
    assert len(rows(f,'observability_read_ownership'))==1
    assert record_value(bytes(rows(f,'observability_read_ownership')[0]['canonical']))['gaps']==[]
    for row in records:
        record=record_value(bytes(row['canonical']))
        assert record['read_scope']['arguments']==f.pending['arguments']
        assert record['read_scope']['anchor'] and record['b_authorization']['audit_ref']
        assert (record['ownership'] is not None)==(row['phase']=='main')
    assert rows(f,'tool_grants')[-1]['result_bytes_used']>0


def test_missing_record_assembly_is_closed(tmp_path,monkeypatch):
    f=chain_state(tmp_path,monkeypatch);f.evidence.source.record_profiles=()
    with pytest.raises(ToolAccessError):f.record_invoke()
    assert not f.lookups and not f.mcp_calls and not f.backend_calls
    no_delivery(f)


@pytest.mark.parametrize('event',['plugin','profile','epoch'])
def test_lookup_revocation_prevents_backend(tmp_path,monkeypatch,event):
    f=chain_state(tmp_path,monkeypatch)
    def revoke(f):
        if event=='plugin':revoke_plugin(f)
        elif event=='profile':switch_profile(f)
        else:f.health['runtime_epoch']='runtime-2'
    f.control_hook=revoke
    with pytest.raises(ToolAccessError):f.record_invoke()
    assert len(f.lookups)==1 and f.lookup_results[0].status==503
    assert not rows(f,'observability_read_phase_lookups')
    assert not f.backend_calls
    no_delivery(f)


@pytest.mark.parametrize('event',['missing','unknown','admission_after_snapshot'])
def test_lookup_requires_current_stage_and_local_admission(tmp_path,monkeypatch,event):
    f=chain_state(tmp_path,monkeypatch)
    if event=='missing':f.control.prepare_phase=lambda *args:None
    elif event=='unknown':f.control_hook=lambda f:f.health.update(ready=False)
    else:
        prepare=f.control.prepare_phase
        def revoke_after_snapshot(*args):
            phase=prepare(*args)
            revoke_plugin(f)
            return phase
        f.control.prepare_phase=revoke_after_snapshot
    with pytest.raises(ToolAccessError):f.record_invoke()
    assert len(f.lookups)==1 and f.lookup_results[0].status==503
    assert not rows(f,'observability_read_phase_lookups') and not f.backend_calls
    no_delivery(f)


@pytest.mark.parametrize('event',['principal','context','call','integration','credential','profile','restart','wall','deadline'])
def test_lookup_revalidates_current_owners(tmp_path,monkeypatch,event):
    f=chain_state(tmp_path,monkeypatch)
    def revoke(f):
        if event=='principal':change(f,'DELETE FROM sessions')
        elif event=='context':f.contexts.clear()
        elif event=='call':change(f,"UPDATE tool_calls SET state='failed' WHERE state='admitted'")
        elif event=='integration':change(f,"UPDATE mcp_integrations SET enabled=0 WHERE id='prom-test'")
        elif event=='credential':change(f,"UPDATE mcp_integrations SET credential_sha256='other' WHERE id='prom-test'")
        elif event=='profile':f.evidence.source.record_profiles=()
        elif event=='restart':f.evidence.source.startup_id='restarted'
        elif event=='wall':f.evidence.now[0]-=1
        else:f.evidence.ticks[0]=12
    f.control_hook=revoke
    with pytest.raises(ToolAccessError):f.record_invoke()
    assert not f.backend_calls and len(rows(f,'observability_read_phase_records'))==1
    assert not rows(f,'observability_read_phase_lookups')
    no_delivery(f)


@pytest.mark.parametrize('action,wire,records,ownership,claims',[
    ('mcp_integration_invoke_authorized',0,0,0,0),
    ('observability_read_phase_record',0,0,0,0),
    ('observability_read_ownership',1,1,0,1),
    ('source_record_lookup',1,1,0,0),
    ('tool_call_fetched',2,2,1,2)])
def test_new_chain_audit_failure_is_atomic(tmp_path,monkeypatch,action,wire,records,ownership,claims):
    f=chain_state(tmp_path,monkeypatch)
    change(f,"CREATE TRIGGER fail_new_audit BEFORE INSERT ON admin_audit WHEN NEW.action='"+action+
        "' BEGIN SELECT RAISE(ABORT,'owned phase audit failure'); END")
    with pytest.raises(ToolAccessError):f.record_invoke()
    assert len(f.mcp_calls)==wire
    assert len(rows(f,'observability_read_phase_records'))==records
    assert len(rows(f,'observability_read_ownership'))==ownership
    assert len(rows(f,'observability_read_phase_lookups'))==claims
    assert len([r for r in rows(f,'admin_audit') if r['action']=='mcp_integration_invoke_authorized'])==wire
    no_delivery(f)


class CommitFault:
    def __init__(self,conn,*,after=None,fail=False):self.conn,self.after,self.fail=conn,after,fail
    def __getattr__(self,key):return getattr(self.conn,key)
    def __enter__(self):self.conn.__enter__();return self
    def __exit__(self,*exc):return self.conn.__exit__(*exc)
    def commit(self):
        if self.fail:
            import sqlite3
            raise sqlite3.OperationalError('owned commit failure')
        self.conn.commit()
        if self.after:self.after()


@pytest.mark.parametrize('fault',['before','after'])
def test_lookup_commit_failure_and_committed_lateness(tmp_path,monkeypatch,fault):
    f=chain_state(tmp_path,monkeypatch)
    connect=f.evidence.db.connect_existing
    def connection(**kw):
        return CommitFault(connect(**kw),fail=fault=='before',
            after=(lambda:f.evidence.ticks.__setitem__(0,12)) if fault=='after' else None)
    monkeypatch.setattr(f.evidence.db,'connect_existing',connection)
    with pytest.raises(ToolAccessError):f.record_invoke()
    assert len(rows(f,'observability_read_phase_lookups'))==(1 if fault=='after' else 0)
    assert not f.backend_calls and f.lookup_results[0].status==503
    no_delivery(f)


def test_control_gate_saturation_and_original_relative_budget(tmp_path,monkeypatch):
    f=chain_state(tmp_path,monkeypatch)
    assert f.control.gate.acquire(blocking=False)
    try:
        with pytest.raises(ToolAccessError):f.record_invoke()
    finally:f.control.gate.release()
    assert f.lookup_results[0].status==503 and not f.backend_calls
    assert not rows(f,'observability_read_phase_lookups')
    no_delivery(f)


def test_lookup_roundtrip_is_charged_before_backend(tmp_path,monkeypatch):
    f=chain_state(tmp_path,monkeypatch)
    def late(response):
        f.remote_ticks[0]+=12
        return response
    f.lookup_transform=late
    with pytest.raises(ToolAccessError):f.record_invoke()
    assert len(rows(f,'observability_read_phase_lookups'))==1
    assert not f.backend_calls
    no_delivery(f)


def test_payload_purge_keeps_phase_history_and_never_revives(tmp_path,monkeypatch):
    f=chain_state(tmp_path,monkeypatch);f.record_invoke()
    before=snapshot(f)
    expiry=max(row['chat_expires_at'] for row in before['tool_fact_payloads'])
    assert f.core.purge_expired_payloads(expiry)>0
    after=snapshot(f)
    for table in ('observability_read_ownership','observability_read_phase_records',
                  'observability_read_phase_lookups','tool_calls','tool_session_anchors'):
        assert before[table]==after[table]
    assert len(after['tool_fact_payloads'])<len(before['tool_fact_payloads'])
    save(f,'phase-retention',dict(before=before,after=after))


@pytest.mark.parametrize('event,status',[('auth',401),('runtime',403),('peer',503),
    ('missing',503),('framing',400),('body_registration',400)])
def test_control_identity_and_framing_cannot_register_authority(tmp_path,monkeypatch,event,status):
    f=chain_state(tmp_path,monkeypatch)
    if event in ('auth','runtime'):
        f.control.review=lambda *a:dict(authenticated=event!='auth',audiences=['aiops-internal'],
            username='system:serviceaccount:offline:aiops-runtime')
    elif event=='peer':f.control.peer=lambda **kw:RecordPeer('wrong-peer','record-channel','1')
    elif event=='missing':f.control.profile=None
    else:
        exchange=f.production_resolver.exchange
        async def changed(**kw):
            if event=='framing':kw['headers']+=(('Content-Length',str(len(kw['body']))),)
            else:
                body=record_value(kw['body']);body['record']={'self_reported':True};kw['body']=record_bytes(body)
                kw['headers']=tuple((k,str(len(kw['body']))) if k=='content-length' else (k,v) for k,v in kw['headers'])
            return await exchange(**kw)
        f.production_resolver.exchange=changed
    with pytest.raises(ToolAccessError):f.record_invoke()
    assert f.lookup_results[0].status==status
    assert len(rows(f,'observability_read_phase_records'))==1
    assert not rows(f,'observability_read_phase_lookups') and not f.backend_calls
    no_delivery(f)


def test_decodable_wire_target_mismatch_has_zero_backend(tmp_path,monkeypatch):
    f=chain_state(tmp_path,monkeypatch);exchange=f.transport.exchange
    def altered(**kw):
        sent=decode_source_transport(kw['body']);context=sent.context
        context['target']['identity']['namespace']='other-valid-namespace'
        kw['body']=encode_source_transport(record_key=sent.record_key,expected_request=sent.expected_request,
            context=context,remaining_microseconds=sent.remaining_microseconds)
        assert decode_source_transport(kw['body']).context==context
        kw['headers']=tuple((k,str(len(kw['body']))) if k=='content-length' else (k,v) for k,v in kw['headers'])
        return exchange(**kw)
    f.transport.exchange=altered
    with pytest.raises(ToolAccessError):f.record_invoke()
    assert f.lookup_results[0].status==200 and not f.backend_calls
    assert len(rows(f,'observability_read_phase_lookups'))==1
    no_delivery(f)


def test_control_profile_audience_mismatch_is_closed(tmp_path,monkeypatch):
    f=chain_state(tmp_path,monkeypatch)
    p=replace(f.production_resolver.profile,audience='independent-record-control')
    f.production_resolver.profile=p;f.control.profile=p
    f.production_resolver.authentication=lambda **kw:LookupAuthentication((('authorization','Bearer offline-control-token'),),p.mcp_identity,p.audience,p.profile_id,p.revision,kw['deadline'])
    outcome=None
    try:outcome=f.record_invoke()
    except ToolAccessError as exc:outcome=dict(error=exc.code)
    claims=rows(f,'observability_read_phase_lookups')
    save(f,'audience-mismatch',dict(configured_audience=p.audience,review_calls=f.control_reviews,
        outcome=outcome,backend_count=len(f.backend_calls),claims=claims))
    assert not f.backend_calls,'control accepted token reviewed for aiops-internal despite different approved profile audience'
    assert not claims
    assert f.lookup_results[0].status==503
    no_delivery(f)


@pytest.fixture
def user_on_alert(wiring, tmp_path, monkeypatch):
    from apps.aiops_k8s_gateway.dsh_investigations import DshInvestigations
    from apps.aiops_k8s_gateway.chat_sessions import ChatSessions
    from apps.aiops_k8s_gateway.gateway_audit import GatewayAudit
    from apps.aiops_k8s_gateway.investigation_evidence import InvestigationEvidenceSink
    from apps.aiops_k8s_gateway.observability_reads import ObservabilityReads
    from apps.aiops_k8s_gateway.tool_access import ToolAccess, ToolLimits
    from dsh_gateway_fixtures import deployment
    from dsh_investigation_fixtures import ingest
    from observability_read_fixtures import ANCHOR, signed_source, register_observations, owner_envelope, metric_envelope
    f, state = wiring, wiring.state
    state.now[0] = 1793578501
    state.enrollments.heartbeat('connector-test-secret','connector-test','cluster-test',
        status='online',failure_summary='',request_id='phase-heartbeat')
    f.read_data = deployment(); f.read_data['metadata']['creationTimestamp'] = ANCHOR
    scope = state.authorization.authorize_resource_read(state.session(),state.target_id,request_id='phase-source')
    source = signed_source(tmp_path,database=state.database,scope=scope,anchor={'metadata':{'uid':'uid-checkout'}})
    source.now = state.now; register_observations(state,source.registry)
    def transport(_source,req):
        raw = owner_envelope() if req['phase']=='ownership' else metric_envelope()
        source.responses[req['phase']] = json.loads(json.dumps(raw).replace('api','checkout'))
    source.send_hook = transport; f.source = source
    serial = itertools.count(12000)
    reader = ObservabilityReads(source.registry,audit=GatewayAudit(state.database,clock=lambda:state.now[0]),
        clock=lambda:state.now[0],monotonic=lambda:source.ticks[0],fact_id=lambda:'phase-fact-'+str(next(serial)))
    tools = ToolAccess(state.database,f.core.reads,f.tool_fixture.registry,f.tool_fixture.read_manifest,
        lambda **_:{**f.runtime.health(),'tool_proxy':'alive'}, {'investigation':DshInvestigations.check_tool_context_in},
        authorization=state.authorization,chats=ChatSessions(state.database),mcp=source.registry,observability_reads=reader,
        clock=lambda:state.now[0],monotonic=lambda:source.ticks[0],handle_factory=lambda:f'phase-{next(serial):037d}',
        id_factory=lambda:'phase-call-'+str(next(serial)),limits=ToolLimits(),
        acquisition_sink=InvestigationEvidenceSink(DshInvestigations.evidence_context_in))
    f.tools = f.core.tools = tools
    def collect(native,payload,grant):
        f.invoke(native,payload,grant)
        f.observed = tools.invoke(dict(capability=grant['capability'],native_id=native,input_operation_id=payload['operation_id'],
            request_id=f'{next(serial):032x}',tool_call_id='metrics',tool='query_metrics',tool_version=1,
            arguments={'metric':'pod_ready','window':'1h','end':'2026-11-01T12:00:00Z'}),
            transport_key_id='fake',transport_epoch=f.runtime.epoch,http_request_id='metrics')
    f.runtime.on_submit = collect
    def start():
        f.incident,f.investigation = ingest(f.incidents,monkeypatch)
        f.original_session = state.session()
        return f.core.submit_input(f.original_session,f.investigation,
            dict(action='confirm_query',content='读取当前事实',idempotency_key='user-phase',expected_cursor=None),request_id='user-phase')
    f.start = start
    return f


@pytest.mark.parametrize('mismatched_audit', [False, True])
def test_alert_business_owner_user_input_phase_uses_persisted_grant_actor(user_on_alert, mismatched_audit):
    from apps.aiops_k8s_gateway.dsh_investigations import DshInvestigationError
    f = user_on_alert
    if mismatched_audit:
        with f.state.database.connect() as conn:
            conn.execute("""CREATE TRIGGER wrong_phase_audit_actor AFTER INSERT ON admin_audit
                WHEN NEW.action='mcp_integration_invoke_authorized' AND NEW.reason='read_phase'
                BEGIN UPDATE admin_audit SET actor_id='wrong-phase-actor' WHERE id=NEW.id; END""")
        with pytest.raises(DshInvestigationError):
            f.start()
        with f.state.database.connect() as conn:
            assert conn.execute('SELECT count(*) FROM observability_read_phase_records').fetchone()[0] == 0
            assert conn.execute("SELECT count(*) FROM tool_fact_payloads WHERE tool_revision IN ('query_metrics@1','query_logs@1')").fetchone()[0] == 0
        assert f.source.sent == []
        return
    f.start()
    assert f.observed['status']=='fetched' and f.observed['fact']['gaps']==[]
    with f.state.database.connect() as conn:
        records = conn.execute('SELECT * FROM observability_read_phase_records').fetchall()
        assert len(records) == 2
        for row in records:
            record = record_value(bytes(row['canonical']))
            owner = conn.execute('SELECT s.actor_id AS business_owner,a.actor_id AS authorizer '
                'FROM tool_calls c JOIN tool_grants g ON g.id=c.tool_grant_id '
                'JOIN tool_sessions s ON s.id=g.tool_session_id '
                'JOIN tool_grant_authorizations a ON a.grant_id=g.id WHERE c.id=?', (record['call_id'],)).fetchone()
            audit = conn.execute('SELECT actor_id FROM admin_audit WHERE id=?', (record['b_authorization']['audit_ref'],)).fetchone()
            assert owner['business_owner'] != owner['authorizer'] == f.original_session.actor.actor_id
            assert record['b_authorization']['actor'] == audit[0] == owner['authorizer']


def test_real94_actor_migration_failure_rollback_retry_and_reopen_preserve_records(tmp_path, monkeypatch):
    import sqlite3
    from apps.aiops_k8s_gateway import gateway_db
    from apps.aiops_k8s_gateway.gateway_db import GatewayDatabase
    from apps.aiops_k8s_gateway.observability_read_actor_schema import MIGRATIONS
    with monkeypatch.context() as predecessor:
        predecessor.delitem(gateway_db._MIGRATIONS,95)
        f=chain_state(tmp_path,monkeypatch); f.record_invoke()
        before=snapshot(f)
        with f.evidence.db.connect() as conn:
            assert conn.execute('SELECT max(version) FROM schema_migrations').fetchone()[0]==94
            schema=[tuple(r) for r in conn.execute('SELECT type,name,sql FROM sqlite_schema ORDER BY name')]
    with monkeypatch.context() as broken:
        broken.setitem(gateway_db._MIGRATIONS,95,MIGRATIONS[0][1]+'\nINVALID ACTOR MIGRATION;')
        with pytest.raises(sqlite3.Error): f.evidence.db.connect()
        with sqlite3.connect(f.evidence.db.db_path) as conn:
            assert conn.execute('SELECT count(*) FROM schema_migrations WHERE version=95').fetchone()[0]==0
            assert list(conn.execute('SELECT type,name,sql FROM sqlite_schema ORDER BY name'))==schema
    for _ in range(2):
        with GatewayDatabase(f.evidence.db.db_path).connect() as conn:
            assert conn.execute('SELECT count(*) FROM schema_migrations WHERE version=95').fetchone()[0]==1
            assert conn.execute('PRAGMA foreign_key_check').fetchall()==[]
        assert snapshot(f)==before
    assert len(f.backend_calls)==len(f.lookups)==2
