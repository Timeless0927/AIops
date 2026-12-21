"""Request authority public transaction Interface, on owned SQLite only."""
import copy
import json
import sqlite3
import threading
from datetime import datetime, timezone

import pytest

from aiops.contracts.observability_source import digest
from aiops.contracts.observability_records import record_bytes, record_digest, RecordPeer, LookupProfile
from observability_read_fixtures import reader_fixture, admitted, REQUEST, END


def authority_scene(tmp_path):
    f=reader_fixture(tmp_path);s=f.source
    args=dict(metric='pod_ready',end=END,window='1h')
    plan=f.reader.prepare(s.scope,'query_metrics',args,{k+'@1':v for k,v in f.bindings.items()},s.created,REQUEST,
        anchor=s.anchor,tool_revision='query_metrics@1',context_digest='b'*64,deadline=12)
    c=json.loads(plan.configuration);s.spec=c['spec'];admitted(s,REQUEST)
    binding=c['bindings']['query_metrics'];p=s.source.profile(binding)
    request=json.loads(plan.ownership_request)
    with s.db.connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        f.audit.insert_in(conn,actor_id=s.scope.actor_id,target_type='mcp_integration',target_id=binding['integration_id'],
            action='mcp_integration_invoke_authorized',reason='read_phase',before=None,
            after=dict(phase='ownership',expected_executed_request_digest=digest(request)),result='success',request_id=REQUEST)
        audit=conn.execute('SELECT max(id) FROM admin_audit').fetchone()[0]
    f.record=dict(version=2,record_key=s.source.key(REQUEST,'ownership'),call_id='read-id',binding=binding,
        read_scope={k:c[k] for k in ('arguments','anchor','spec','target')},
        context=dict(integration_id=binding['integration_id'],integration_revision=binding['integration_revision'],
            verification_id=binding['verification_id'],verification_digest=binding['verification_digest'],
            tool_context_digest='b'*64,gateway_startup_id=s.source.startup_id,gateway_audience=s.source.audience,target=c['target']),
        expected_request=request,record_profile=p.data(),credential_identity=digest('fixture-credential'),
        b_authorization=dict(audit_ref=audit,actor=s.scope.actor_id,
            authorized_at=datetime.fromtimestamp(s.now[0],timezone.utc).isoformat()),ownership=None,
        expires_at=datetime.fromtimestamp(s.now[0]+10,timezone.utc).isoformat())
    f.lookup=dict(version=2,record_key=f.record['record_key'],expected_digest=digest(request),lookup_id='lookup-1',
                  remaining_microseconds=10000000)
    f.requester=dict(identity=p.mcp_identity,peer=p.mcp_peer,profile_id=p.mcp_peer_profile_id,
                     profile_revision=p.mcp_peer_profile_revision)
    f.profile=p;f.owner=s.source;f.db=s.db
    return f


def register(f,conn):
    return f.owner.record_phase_in(conn,record=f.record,local_deadline=12,monotonic_now=0)


def test_record_is_immutable_original_and_requires_transaction(tmp_path):
    f=authority_scene(tmp_path)
    with f.db.connect() as c:
        with pytest.raises(ValueError):register(f,c)
        c.execute('BEGIN IMMEDIATE');assert register(f,c)==record_digest(f.record)
        c.commit()
        c.execute('BEGIN IMMEDIATE')
        record,deadline=f.owner.read_phase_in(c,key=f.record['record_key'],requester=f.requester,profile=f.profile,
            now=f.record['b_authorization']['authorized_at'],monotonic_now=1)
        assert record==f.record and deadline==12
        with pytest.raises(sqlite3.IntegrityError):register(f,c)
        with pytest.raises(sqlite3.IntegrityError):c.execute('UPDATE observability_read_phase_records SET digest=digest')
        with pytest.raises(sqlite3.IntegrityError):c.execute('DELETE FROM observability_read_phase_records')


@pytest.mark.parametrize('drift',['query','window','limit','method','path','target','revision','identity','deadline','audit','anchor'])
def test_record_rejects_mismatched_authorization(tmp_path,drift):
    f=authority_scene(tmp_path);r=f.record
    if drift=='query':r['expected_request']['query_text']+=' changed'
    elif drift=='window':r['expected_request']['end']='2026-11-01T12:00:01Z'
    elif drift=='limit':r['expected_request']['limit']=1
    elif drift=='method':r['expected_request']['mcp_method']='GET'
    elif drift=='path':r['expected_request']['mcp_path']='/other'
    elif drift=='target':r['context']['target']=copy.deepcopy(r['context']['target']);r['context']['target']['identity']['namespace']='other'
    elif drift=='revision':r['binding']['integration_revision']='other'
    elif drift=='identity':r['record_key']['authenticated_gateway']='other'
    elif drift=='deadline':r['expires_at']=r['b_authorization']['authorized_at']
    elif drift=='audit':r['b_authorization']['audit_ref']+=100
    else:r['read_scope']['anchor']['metadata']['uid']='other'
    with f.db.connect() as c:
        c.execute('BEGIN IMMEDIATE')
        with pytest.raises((ValueError,sqlite3.IntegrityError)):register(f,c)
        assert c.execute('SELECT count(*) FROM observability_read_phase_records').fetchone()[0]==0


def test_atomic_insert_claim_has_one_winner_and_rollback_retry(tmp_path):
    f=authority_scene(tmp_path)
    with f.db.connect() as c:c.execute('BEGIN IMMEDIATE');register(f,c)
    # Failed outer transaction leaves the claim available.
    with f.db.connect() as c:
        c.execute('BEGIN IMMEDIATE')
        f.owner.claim_phase_in(c,record=f.record,lookup=f.lookup,requester='mcp',now=f.record['b_authorization']['authorized_at'])
        c.rollback()
    barrier=threading.Barrier(3);results=[]
    def contender(index):
        lookup=copy.deepcopy(f.lookup);lookup['lookup_id']+='-'+str(index)
        barrier.wait(timeout=5)
        try:
            with f.db.connect() as c:
                c.execute('BEGIN IMMEDIATE')
                f.owner.claim_phase_in(c,record=f.record,lookup=lookup,requester='mcp',now=f.record['b_authorization']['authorized_at'])
            results.append('claimed')
        except sqlite3.IntegrityError:results.append('duplicate')
    workers=[threading.Thread(target=contender,args=(i,),name='owned-authority-claim-'+str(i)) for i in range(2)]
    try:
        for t in workers:t.start()
        barrier.wait(timeout=5)
    finally:
        for t in workers:t.join(5)
    assert all(not t.is_alive() for t in workers) and sorted(results)==['claimed','duplicate']
    with f.db.connect() as c:
        assert c.execute('SELECT count(*) FROM observability_read_phase_lookups').fetchone()[0]==1


@pytest.mark.parametrize('change',['startup','peer','profile','expired','backward'])
def test_read_phase_current_identity_and_deadline(tmp_path,change):
    f=authority_scene(tmp_path)
    with f.db.connect() as c:c.execute('BEGIN IMMEDIATE');register(f,c)
    key=copy.deepcopy(f.record['record_key']);requester=dict(f.requester);profile=f.profile;mono=1
    if change=='startup':key['gateway_startup_id']='restarted'
    elif change=='peer':requester['peer']='other'
    elif change=='profile':
        from dataclasses import replace
        profile=replace(profile,revision='other')
    elif change=='expired':mono=12
    else:mono=-1
    with f.db.connect() as c:
        c.execute('BEGIN IMMEDIATE')
        with pytest.raises(ValueError):f.owner.read_phase_in(c,key=key,requester=requester,profile=profile,
            now=f.record['b_authorization']['authorized_at'],monotonic_now=mono)
