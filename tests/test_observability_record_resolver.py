"""Independent authenticated control lookup; exact original request and identity."""
import asyncio
import copy
from dataclasses import replace
import pytest

from aiops.contracts.observability_records import (PATH,MEDIA_TYPE,LookupProfile,LookupAuthentication,LookupResponse,
    record_bytes,record_value,record_digest)
from aiops.contracts.observability_source import canonical_json,digest
from apps.observability_record_resolver import SourceRecordResolver
from apps.observability_source import InboundPeer
from observability_read_fixtures import v2_scene


def resolver_scene():
    c=v2_scene();p=c['profile'];calls=[];ticks=[100.]
    profile=LookupProfile('https://gateway.test'+PATH,p.profile_id,p.revision,'gateway-control-peer',p.mcp_identity,p.audience)
    def auth(*,profile,deadline):
        return LookupAuthentication((('authorization','Bearer synthetic'),),profile.mcp_identity,profile.audience,
                                    profile.profile_id,profile.revision,deadline)
    async def exchange(**kw):
        calls.append(kw);lookup=record_value(kw['body'])
        raw=record_bytes(dict(version=2,lookup_request_digest=record_digest(lookup),lookup_id=lookup['lookup_id'],
            record_digest=record_digest(c['record']),record=c['record'],valid_for_microseconds=10000000))
        return LookupResponse(raw,200,(('content-type',MEDIA_TYPE),('content-length',str(len(raw)))),
            kw['method'],kw['url'],kw['headers'],kw['body'],profile.gateway_peer,profile.profile_id,profile.revision)
    resolver=SourceRecordResolver(profile=profile,record_profiles=(p,),authentication=auth,exchange=exchange,
        monotonic=lambda:ticks[0],lookup_id=lambda:'lookup')
    args=dict(record_key=copy.deepcopy(c['key']),expected_request=copy.deepcopy(c['request']),context=copy.deepcopy(c['context']),
        caller_identity=p.gateway_identity,inbound_peer=InboundPeer(p.gateway_peer,p.gateway_peer_profile_id,p.gateway_peer_profile_revision,True),
        method='POST',path='/query_metrics',remaining_microseconds=12000000)
    return c,resolver,args,calls,ticks


def test_resolver_uses_v2_lookup_without_permit_or_record_digest_cycle():
    c,r,args,calls,_=resolver_scene();result=asyncio.run(r(**args))
    assert len(calls)==1 and record_value(calls[0]['body'])==dict(version=2,record_key=c['key'],
        expected_digest=digest(c['request']),lookup_id='lookup',remaining_microseconds=12000000)
    assert result.record_key_bytes==canonical_json(c['key']) and result.context_bytes==canonical_json(c['context'])
    assert result.route.authorization==canonical_json(c['request']) and result.valid_for_microseconds==10000000


@pytest.mark.parametrize('change',['target','arguments','anchor','query','window','limit','method','path','identity','peer','profile','revision','deadline','key'])
def test_resolver_never_substitutes_scope_request_or_identity(change):
    c,r,a,calls,ticks=resolver_scene()
    if change=='target':a['context']['target']['identity']['namespace']='other'
    elif change=='arguments':c['record']['read_scope']['arguments']['metric']='pod_restarts'
    elif change=='anchor':c['record']['read_scope']['anchor']['metadata']['uid']='other'
    elif change=='query':a['expected_request']['query_text']+=' different'
    elif change=='window':a['expected_request']['end']='2026-11-01T12:00:01Z'
    elif change=='limit':a['expected_request']['limit']=1
    elif change=='method':a['method']='GET'
    elif change=='path':a['path']='/other'
    elif change=='identity':a['caller_identity']='other'
    elif change=='peer':a['inbound_peer']=replace(a['inbound_peer'],identity='other')
    elif change=='profile':r.records=(replace(c['profile'],revision='other'),)
    elif change=='revision':a['context']['integration_revision']='other'
    elif change=='deadline':
        original=r.exchange
        async def late(**kw):
            response=await original(**kw);ticks[0]=112;return response
        r.exchange=late
    else:a['record_key']['gateway_startup_id']='other'
    with pytest.raises((ValueError,TypeError)):asyncio.run(r(**a))


@pytest.mark.parametrize('change',['redirected','proxied','fallback','peer','actual_body','status','headers'])
def test_lookup_actual_exchange_and_framing_are_strict(change):
    c,r,a,calls,ticks=resolver_scene();original=r.exchange
    async def bad(**kw):
        response=await original(**kw)
        return replace(response,**{change:({'redirected':True,'proxied':True,'fallback':True,'peer':'other',
            'actual_body':b'changed','status':302,'headers':response.headers+(('content-length','1'),)})[change]})
    r.exchange=bad
    with pytest.raises(ValueError):asyncio.run(r(**a))
