"""Ordinary Integration authorization snapshots; no external proof collection."""
import copy
import json
from contextlib import contextmanager
from datetime import datetime,timezone
from dataclasses import replace
import pytest
from aiops.contracts.observability_source import digest
from apps.aiops_k8s_gateway.mcp_registry import MCPRegistryError
from observability_read_fixtures import signed_source,READ_SCOPE

TARGET=dict(resource_type=READ_SCOPE.resource_type_revision,identity=dict(READ_SCOPE.identity,namespace='test',workload_name='checkout'))
CONTEXT=digest({'actor':'fixture-user','scope':TARGET})
NOW=1793578501

def instant(seconds):return datetime.fromtimestamp(seconds,timezone.utc).isoformat().replace('+00:00','Z')

@contextmanager
def txn(db):
    with db.connect() as conn:
        conn.execute('BEGIN IMMEDIATE');yield conn


def scene(tmp_path, case=None, *, assembly='ready',registry_class=None,database=None):
    scope=replace(READ_SCOPE,namespace='test',workload_name='checkout',identity=TARGET['identity'])
    f=signed_source(tmp_path,database=database,scope=scope)
    f.calls=[]
    if assembly=='default':f.registry._read_authority=None;f.registry._read_transport=None
    return f


def snapshot(f,request='snapshot-test',**kw):
    return f.registry.authorized_snapshot(TARGET,actor_id='fixture-user',request_id=request,context_digest=CONTEXT,deadline=12,**kw)


def rows(f,table):
    with f.db.connect() as c:return [dict(r) for r in c.execute('SELECT * FROM '+table)]


def test_snapshot_bindings_use_current_verification_without_proof(tmp_path):
    f=scene(tmp_path);value=snapshot(f)
    assert set(value)=={'query_metrics','query_logs','get_status'}
    logs=value['query_logs'];metrics=value['query_metrics']
    hidden=logs['ownership_source']
    assert hidden['capability']=='query_metrics' and hidden['verification_id']==metrics['verification_id']
    assert hidden['ownership_source'] is None and hidden['mcp_path']=='/query_metrics'
    with f.db.connect() as c:
        assert c.execute('SELECT observability_scope_proof_json FROM mcp_verifications').fetchone()[0] is None
        for table in ('source_evidence_records','source_evidence_sets','source_evidence_challenges'):
            assert c.execute('SELECT count(*) FROM '+table).fetchone()[0]==0


@pytest.mark.parametrize('field',['integration_revision','verification_id','verification_digest','mcp_path','mcp_endpoint_digest','ownership_source'])
def test_frozen_binding_drift_rejected(tmp_path,field):
    f=scene(tmp_path);value=snapshot(f)['query_logs'];binding={k:v for k,v in value.items() if k not in ('name','version','enabled','read_only','mutation')}
    binding[field]=None if field=='ownership_source' else 'other'
    with txn(f.db) as c:assert f.registry.binding_denial_in(c,binding,target=TARGET) is not None


def test_missing_ownership_integration_omits_logs_without_replacement(tmp_path):
    f=scene(tmp_path)
    with txn(f.db) as c:c.execute("UPDATE mcp_integrations SET health_status='unavailable'")
    assert snapshot(f)=={}


def test_grant_snapshot_does_not_require_read_transport(tmp_path):
    f=scene(tmp_path,assembly='default')
    assert {'query_metrics','query_logs'} <= snapshot(f).keys()


def test_snapshot_audit_failure_is_atomic(tmp_path):
    import sqlite3
    f=scene(tmp_path)
    with txn(f.db) as c:c.execute("CREATE TRIGGER fail_snapshot BEFORE INSERT ON admin_audit WHEN NEW.action='mcp_integration_use' BEGIN SELECT RAISE(ABORT,'owned audit failure'); END")
    with pytest.raises(sqlite3.IntegrityError):snapshot(f)
    assert not [r for r in rows(f,'admin_audit') if r['action']=='mcp_integration_use']
