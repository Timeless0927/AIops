"""E/Registry public phase ownership, complete records and one-live-claim gates."""
import copy
import sqlite3
from dataclasses import replace

import pytest

from aiops.contracts.observability_records import record_value, record_bytes, RecordPeer
from apps.aiops_k8s_gateway.mcp_registry import MCPRegistryError
from apps.aiops_k8s_gateway.tool_access import ToolAccessError
from test_observability_source_record_chain import chain_state, save, snapshot
from tool_access_fixtures import rows,change


def test_b_record_same_key_conflict_preserves_original_scope(tmp_path,monkeypatch):
    f=chain_state(tmp_path,monkeypatch)
    def inspect(f):
        row=rows(f,'observability_read_phase_records')[-1]
        record=record_value(bytes(row['canonical']));phase=record['record_key']['phase']
        owner=f.evidence.source
        with f.evidence.db.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            with pytest.raises(sqlite3.IntegrityError):
                owner.record_phase_in(conn,record=record,local_deadline=row['local_deadline'],
                                      monotonic_now=row['recorded_monotonic'])
            bad=copy.deepcopy(record);bad['read_scope']['anchor']['metadata']['uid']='other'
            with pytest.raises(ValueError):
                owner.record_phase_in(conn,record=bad,local_deadline=row['local_deadline'],
                                      monotonic_now=row['recorded_monotonic'])
            if phase=='main':
                bad=copy.deepcopy(record);bad['expected_request']['ownership_digest']='0'*64
                with pytest.raises(ValueError):
                    owner.record_phase_in(conn,record=bad,local_deadline=row['local_deadline'],
                                          monotonic_now=row['recorded_monotonic'])
            conn.rollback()
        assert rows(f,'observability_read_phase_records')[-1]==row
    f.control_hook=inspect
    assert f.record_invoke('query_logs')['status']=='fetched'


def test_two_real_connections_have_one_phase_claim(tmp_path,monkeypatch):
    import threading
    f=chain_state(tmp_path,monkeypatch);outcomes=[]
    def race(f):
        f.control_hook=None
        barrier=threading.Barrier(3);p=f.control.profile
        def contender(index):
            lookup=record_value(f.lookups[0]['body']);lookup['lookup_id']='race-'+str(index)
            phase=f.core.prepare_phase('lookup',lookup['expected_digest'],12)
            def authorize(conn,**kw):
                return f.core.source_record_denial_in(conn,phase_check=phase,**kw)
            barrier.wait(timeout=5)
            try:
                value=f.mcp.resolve_read_record(lookup_request=lookup,authenticated_mcp=p.mcp_identity,
                    observed_peer=RecordPeer('record-mcp-peer','record-channel','1'),lookup_profile=p,
                    authorize_record_in=authorize,deadline=12,started=0)
                outcomes.append(dict(result=value))
            except MCPRegistryError as exc:outcomes.append(dict(error=exc.code))
        workers=[threading.Thread(target=contender,args=(i,),name='owned-phase-claim-'+str(i)) for i in (1,2)]
        for t in workers:t.start()
        barrier.wait(timeout=5)
        for t in workers:t.join(timeout=5)
        assert all(not t.is_alive() for t in workers)
        save(f,'concurrent-claims',outcomes)
    f.control_hook=race
    with pytest.raises(ToolAccessError):f.record_invoke()
    assert len([x for x in outcomes if 'result' in x])==1
    assert len([x for x in outcomes if x.get('error')=='record_already_resolved'])==1
    assert len(rows(f,'observability_read_phase_lookups'))==1 and not f.backend_calls


def test_duplicate_lookup_has_no_second_live_outcome(tmp_path,monkeypatch):
    f=chain_state(tmp_path,monkeypatch);resolve=f.mcp.resolve_read_record;observed=[]
    def replay(**kw):
        value=resolve(**kw)
        for different in (False,True):
            again=dict(kw,lookup_request=copy.deepcopy(kw['lookup_request']))
            if different:again['lookup_request']['lookup_id']+='-different'
            with pytest.raises(MCPRegistryError) as error:resolve(**again)
            observed.append(error.value.code)
        return value
    monkeypatch.setattr(f.mcp,'resolve_read_record',replay)
    assert f.record_invoke('query_logs')['status']=='fetched'
    assert observed==['record_already_resolved','record_already_resolved']*2
    assert len(f.backend_calls)==len(rows(f,'observability_read_phase_lookups'))==2
    save(f,'claim-outcomes',observed)


def test_lookup_id_cannot_be_reused_for_another_phase(tmp_path,monkeypatch):
    f=chain_state(tmp_path,monkeypatch)
    f.production_resolver.lookup_id=lambda:'same-lookup-id'
    with pytest.raises(ToolAccessError):f.record_invoke()
    assert [r.status for r in f.lookup_results]==[200,409]
    assert len(rows(f,'observability_read_phase_lookups'))==1 and len(f.backend_calls)==1


def test_main_needs_durable_real_ownership(tmp_path,monkeypatch):
    f=chain_state(tmp_path,monkeypatch)
    def change_ownership(f):
        if len(f.lookups)==2:
            # The retained E result cannot be overwritten even by a valid SQLite writer.
            with f.evidence.db.connect() as conn:
                conn.execute('BEGIN IMMEDIATE')
                with pytest.raises(sqlite3.IntegrityError):
                    conn.execute("UPDATE observability_read_ownership SET digest=?",('0'*64,))
    f.control_hook=change_ownership
    assert f.record_invoke()['status']=='fetched'
    main=next(record_value(bytes(x['canonical'])) for x in rows(f,'observability_read_phase_records') if x['phase']=='main')
    own=rows(f,'observability_read_ownership')[0]
    assert main['ownership']['digest']==own['digest']==main['expected_request']['ownership_digest']
    assert main['ownership']['request_digest'] and bytes(own['response'])==f.wires[0]
    assert record_value(bytes(own['request']))==f.records['ownership'].request


@pytest.mark.parametrize('event',['fetched','failed','expired','peer','profile'])
def test_inactive_or_unbound_record_never_revives(tmp_path,monkeypatch,event):
    f=chain_state(tmp_path,monkeypatch)
    if event=='failed':
        f.lookup_transform=lambda r:replace(r,status=503)
        with pytest.raises(ToolAccessError):f.record_invoke()
    else:f.record_invoke()
    request=record_value(f.lookups[0]['body']);p=f.control.profile
    observed=RecordPeer('record-mcp-peer','record-channel','1')
    phase=f.core.prepare_phase('lookup',request['expected_digest'],12)
    def authorize(conn,**kw):
        return f.core.source_record_denial_in(conn,phase_check=phase,**kw)
    if event=='expired':f.evidence.ticks[0]=12
    elif event=='peer':observed=replace(observed,identity='other')
    elif event=='profile':p=replace(p,revision='other')
    before=snapshot(f)
    with pytest.raises((MCPRegistryError,ValueError)):
        f.mcp.resolve_read_record(lookup_request=request,authenticated_mcp=p.mcp_identity,observed_peer=observed,
            lookup_profile=p,authorize_record_in=authorize,deadline=12,started=0)
    after=snapshot(f)
    for table in before:
        if table!='admin_audit':assert after[table]==before[table]
    save(f,'inactive-current',dict(event=event,before=before,after=after))


@pytest.mark.parametrize('table',['observability_read_phase_records','observability_read_phase_lookups',
                                  'observability_read_ownership'])
def test_record_insert_statement_failure_is_atomic(tmp_path,monkeypatch,table):
    f=chain_state(tmp_path,monkeypatch)
    change(f,'CREATE TRIGGER fail_record_statement BEFORE INSERT ON '+table+
        " BEGIN SELECT RAISE(ABORT,'owned statement failure'); END")
    with pytest.raises(ToolAccessError):f.record_invoke()
    assert not rows(f,table)
    assert len(f.backend_calls)==(1 if table=='observability_read_ownership' else 0)
    from test_gateway_tool_read_phases import no_delivery
    no_delivery(f)
