"""V2 source dispatch and actual backend request binding, without network/child."""
import asyncio
import copy
from dataclasses import replace
from urllib.parse import urlencode

import pytest

from aiops.contracts.observability_source import canonical_json,digest,parse
from aiops.contracts.observability_transport import encode_source_transport,decode_source_transport
from apps.observability_source import (InboundPeer,SourceRoute,SourceRouteResolution,SourceExecution,BackendRequest,BackendResponse)
from apps.observability_http import dispatch
from apps.mcp_prometheus.facade import query_metrics
from observability_read_fixtures import v2_scene,owner_rows

CALLER='system:serviceaccount:offline:aiops-gateway'
PEER=InboundPeer('gateway-test-peer','offline-channel','1',True)


def scene():return v2_scene()
def wire_context(c):return c['context']


def route(c):
    p=c['profile']
    return SourceRoute(p.origin,p.backend_peer,p.source_generation,p.backend_identity_digest,p.tenant,
                       p.mcp_instance_id,p.audience,canonical_json(c['request']))


def execution(c,exchange):
    return SourceExecution(route=route(c),expected=c['request'],record_key=c['key'],exchange=exchange,
        clock=lambda:100,remaining_seconds=12,local_deadline=112,tool_name='query_metrics',method='POST',path='/query_metrics')


def test_source_execution_exact_request_single_exchange_and_final_bytes():
    c=scene();calls=[]
    async def exchange(request,budget):
        calls.append((request,budget))
        return BackendResponse(request,b'{}','backend-peer','generation',c['request']['backend_identity_digest'],None)
    source=execution(c,exchange);r=c['request'];b=r['backend_request']
    request=BackendRequest('GET','https://backend.test'+b['path']+'?'+urlencode(b['query_parameters']),tuple(b['result_headers'].items()))
    metadata={k:v for k,v in r.items() if k!='backend_request'}
    asyncio.run(source.execute(request,metadata))
    with pytest.raises(ValueError):asyncio.run(source.execute(request,metadata))
    from aiops.contracts import ToolEnvelope
    envelope=ToolEnvelope(request_id=r['request_id'],tool_name='query_metrics',status='succeeded',summary='ok',data={},audit={})
    raw=source.seal(envelope,lambda _:envelope);value=parse(raw);result=value.pop('read_result')
    assert len(calls)==1 and result==dict(version=2,record_key=c['key'],expected_digest=digest(r),payload_digest=digest(value))


@pytest.mark.parametrize('change',['query','method','origin','headers','body','path'])
def test_backend_request_drift_is_rejected_before_exchange(change):
    c=scene();calls=[]
    async def exchange(*a):calls.append(a);raise AssertionError('must not send')
    s=execution(c,exchange);r=c['request'];b=r['backend_request']
    req=BackendRequest('GET','https://backend.test'+b['path']+'?'+urlencode(b['query_parameters']),tuple(b['result_headers'].items()))
    if change=='query':req=replace(req,url=req.url+'&limit=1')
    elif change=='method':req=replace(req,method='POST')
    elif change=='origin':req=replace(req,url=req.url.replace('backend.test','other.test'))
    elif change=='headers':req=replace(req,headers=req.headers+(('x-scope-orgid','other'),))
    elif change=='body':req=replace(req,body=b'changed')
    else:req=replace(req,url=req.url.replace('/api/v1/query_range','/other'))
    with pytest.raises(ValueError):asyncio.run(s.execute(req,{k:v for k,v in r.items() if k!='backend_request'}))
    assert calls==[]


@pytest.mark.parametrize('marker',['permit_b64','record_key','expected_request','source_request','read_result','route_receipt'])
def test_plain_json_cannot_bypass_source_lookup(marker):
    calls=[]
    async def handler(*a,**kw):calls.append(a);raise AssertionError('must not dispatch')
    raw=asyncio.run(dispatch({marker:{}},tool_name='query_metrics',query_path='/query_metrics',query_handler=handler))
    assert parse(raw)['status']=='failed' and calls==[] and 'read_result' not in parse(raw)
