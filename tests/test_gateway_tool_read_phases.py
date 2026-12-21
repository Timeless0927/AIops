"""O4 public phase workflow, real owners/SQLite and signed synthetic Adapter.

No fixture assertion establishes production source authority or a real route.
"""
import copy
import json
import sqlite3
import threading
import time
from dataclasses import replace

import pytest

from apps.aiops_k8s_gateway.tool_access import PhaseCheck, ToolAccessError
from apps.aiops_k8s_gateway.observability_reads import PreparedObservation
from test_gateway_tool_access_observability import observation_state, observation_calls, denial
from tool_access_fixtures import rows, change


def no_delivery(f):
    assert len(rows(f,'tool_fact_payloads')) == 1  # original S2 anchor only
    assert rows(f,'tool_grants')[-1]['result_bytes_used'] == 0
    assert not any(c['state']=='fetched' for c in observation_calls(f))


@pytest.mark.parametrize('tool',['query_metrics','query_logs'])
def test_complete_three_phase_read_uses_one_deadline_and_real_acceptance(tmp_path,tool):
    f=observation_state(tmp_path)
    phases=[]
    original=f.read_manifest
    def manifest(**budget):
        # The actual manifest Adapter can acquire a second SQLite writer.
        with f.state.database.connect() as conn: conn.execute('BEGIN IMMEDIATE')
        phases.append(budget['deadline'])
        return original(**budget)
    f.read_manifest=manifest
    f.core=f.build_core()
    f.evidence.read_hook=lambda _f,expected: phases.append(12)
    result=f.invoke(f.call(tool))
    assert result['status']=='fetched' and result['fact']['scope']['owner_scrape_interval_seconds']==15
    assert len(phases)==6 and set(phases)=={12}
    requests=f.evidence.sent
    assert [r['phase'] for r in requests]==['ownership','main']
    assert all(r['request_id']==result['request_id'] for r in requests)
    assert requests[0]['ownership_digest'] is None
    identity=json.loads(bytes(rows(f,'observability_read_ownership')[0]['canonical']))
    assert requests[1]['ownership_digest']==identity['digest']
    assert len(rows(f,'observability_read_phase_records'))==len(rows(f,'observability_read_phase_lookups'))==2
    assert rows(f,'observability_read_ownership')[0]['call_id']==observation_calls(f)[0]['id']
    with f.state.database.connect() as conn: assert not conn.execute('PRAGMA foreign_key_check').fetchall()


@pytest.mark.parametrize('event',['principal','profile','generation','deadline'])
def test_material_then_current_local_change_prevents_any_send(tmp_path,event):
    f=observation_state(tmp_path)
    def changed(_f,expected):
        if event=='principal': change(f,'DELETE FROM sessions')
        elif event=='deadline': f.evidence.ticks[0]=12
        elif event=='generation':
            current=f.mcp.get('prom-test')
            f.mcp.update('prom-test',name='changed',endpoint=current['endpoint'],credential=None,
                capabilities=f.capabilities,scopes=[{"resource_type": "k8s.deployment@1", "match": {**entry, "workload_kind": None, "workload_name": None}} for entry in f.scopes],enabled=True,expected_revision=current['revision'],
                actor_id='operator',reason='replace',request_id='replace')
        else:
            f.evidence.source.record_profiles=()
    f.evidence.read_hook=changed
    with pytest.raises(ToolAccessError): f.invoke()
    assert not f.sent
    no_delivery(f)


@pytest.mark.parametrize('phase',['ownership','main'])
def test_signed_receipt_must_match_full_executed_request(tmp_path,phase):
    f=observation_state(tmp_path)
    f.evidence.receipt_change=lambda _f,req,_raw: {'expected_digest':'0'*64} if req['phase']==phase else {}
    denial(f,'integration_unavailable')
    assert len(f.sent)==(1 if phase=='ownership' else 2)
    no_delivery(f)


def test_signed_main_cannot_borrow_another_ownership_digest(tmp_path):
    f=observation_state(tmp_path)
    f.evidence.receipt_change=lambda _f,req,_raw: {'record_key':{}} if req['phase']=='main' else {}
    denial(f,'integration_unavailable')
    no_delivery(f)


@pytest.mark.parametrize('point',['authority_record','authority_claim','authority_ownership','payload','bytes','fetched','success_audit'])
def test_tx_b_each_real_trigger_failure_rolls_back_entire_acceptance(tmp_path,point):
    f=observation_state(tmp_path)
    table,operation,condition={
        'authority_record':('observability_read_phase_records','INSERT','1'),
        'authority_claim':('observability_read_phase_lookups','INSERT','1'),
        'authority_ownership':('observability_read_ownership','INSERT','1'),
        'payload':('tool_fact_payloads','INSERT','1'),
        'bytes':('tool_grants','UPDATE','NEW.result_bytes_used>OLD.result_bytes_used'),
        'fetched':('tool_calls','UPDATE',"NEW.state='fetched'"),
        'success_audit':('admin_audit','INSERT',"NEW.action='tool_call_fetched'")}[point]
    def install(_fact=None):
        change(f,f'CREATE TRIGGER fail_delivery BEFORE {operation} ON {table} WHEN {condition} '
            "BEGIN SELECT RAISE(ABORT,'controlled delivery failure'); END")
    if point.startswith('authority_'):install()
    else:f.after_read=install
    with pytest.raises(ToolAccessError):f.invoke()
    no_delivery(f)
    if point in ('payload','bytes','fetched','success_audit'):
        assert len(f.sent)==2 and observation_calls(f)[0]['state']=='admitted'
        assert len(rows(f,'observability_read_phase_records'))==2


def test_after_lock_wait_uses_new_monotonic_time_and_does_not_reset_deadline(tmp_path):
    f=observation_state(tmp_path)
    locked, release = threading.Event(), threading.Event()
    holder=[]
    def writer():
        with f.state.database.connect() as conn:
            conn.execute('BEGIN IMMEDIATE');locked.set()
            release.wait(2)
            f.evidence.ticks[0]=12
    def after_material(_fact):
        def health(**_):
            t=threading.Thread(target=writer,name='owned-lock-holder');holder.append(t);t.start()
            assert locked.wait(2)
            # This health snapshot is captured before lock waiting consumes the deadline.
            def unlock():
                time.sleep(0.15);release.set()
            t2=threading.Thread(target=unlock,name='owned-lock-release');holder.append(t2);t2.start()
            return dict(f.health)
        # Public assembly dependency, installed by rebuilding the same ToolAccess owner.
        # The next core below already captured this mutable Adapter through the closure.
        gate['health']=health
    gate={'health':lambda **_:dict(f.health)}
    original=f.build_core
    # A real external health seam used in all phases; no private owner slots are changed.
    from apps.aiops_k8s_gateway.tool_access import ToolAccess,ToolLimits
    from test_gateway_tool_access_observability import check_context
    f.core=ToolAccess(f.state.database,f.state.reads,f.registry,f.read_manifest,
        lambda **kw:gate['health'](**kw),{'chat':lambda conn,ctx:check_context(f,ctx)},
        authorization=f.state.authorization,chats=f.chats,mcp=f.mcp,clock=lambda:f.state.now[0],
        monotonic=lambda:f.evidence.ticks[0],handle_factory=lambda:'unused',id_factory=lambda:'lock-call',
        limits=ToolLimits(),observability_reads=type('Boundary',(),{
            'prepare':staticmethod(f.reader.prepare),'accept_in':staticmethod(f.reader.accept_in),
            'read':lambda _self,*a,**kw:read_then(*a,**kw)})())
    def read_then(*a,**kw):
        result=f.reader.read(*a,**kw);after_material(result.fact);return result
    try:
        with pytest.raises(ToolAccessError) as exc: f.invoke()
        assert exc.value.code=='result_withheld'
        no_delivery(f)
    finally:
        release.set()
        for t in holder:t.join(3)
        assert not any(t.is_alive() for t in holder)


def test_grant_issue_rejects_empty_or_expired_explicit_material(tmp_path):
    f=observation_state(tmp_path)
    check=f.core.prepare_phase('grant_issue',None,12)
    assert type(check) is PhaseCheck
    f.evidence.ticks[0]=12
    with f.state.database.connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        for material in (None,check,check.stage_snapshot):
            assert f.core.issue_grant_in(conn,material,principal=f.principal,scope=f.scope,
                context_kind='chat',context_id='chat-1',native_id='native-1',issuing_input_id='rejected',
                tools=('query_metrics@1',)) is None
    assert not f.sent


@pytest.mark.parametrize('tool',['query_metrics','query_logs'])
def test_empty_scope_final_delivery_has_one_claim_and_explicit_audit(tmp_path,tool):
    from tests.observability_read_fixtures import owner_envelope,owner_rows
    from aiops.contracts.dsh import validate
    f=observation_state(tmp_path)
    send=f.evidence.send_hook
    def empty(source,request):
        send(source,request)
        assert request['phase']=='ownership'
        source.responses['ownership']=json.loads(json.dumps(owner_envelope([
            r for r in owner_rows() if r['metric']['aiops_part'].startswith('dep_created')])).replace('api','checkout'))
    f.evidence.send_hook=empty
    fact=f.invoke(f.call(tool))['fact']
    validate('DshObservabilityToolFact',fact)
    assert fact['scope']['pod_count']==0 and fact['gaps']==['owner_unresolved']
    assert fact['data']['series' if tool=='query_metrics' else 'lines']==[]
    assert len(f.sent)==1 and len(rows(f,'observability_read_phase_records'))==1
    assert len(rows(f,'observability_read_phase_lookups'))==1
    fetched=[r for r in rows(f,'admin_audit') if r['action']=='tool_call_fetched'][-1]
    assert json.loads(fetched['after_json'])['main_skipped']=='empty_scope'
    assert rows(f,'tool_grants')[-1]['result_bytes_used']>0
    assert rows(f,'tool_calls')[-1]['state']=='fetched' and len(rows(f,'tool_fact_payloads'))==2
