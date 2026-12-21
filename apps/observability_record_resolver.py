"""MCP consumer of independently authenticated Gateway phase authority.

No Gateway implementation imports, database, environment, key discovery or
default exchange. Assembly supplies the approved peers and authentication.
"""
from __future__ import annotations

import asyncio
import hashlib
import math
from urllib.parse import urlsplit

from aiops.contracts.observability_records import (
    PATH, MEDIA_TYPE, MAX_RECORD, LookupProfile, LookupAuthentication, LookupResponse,
    RecordProfile, framing, record_bytes, record_digest, response_value,
)
from aiops.contracts.observability_source import (
    canonical_json, digest, parse, require, text, validate_request,
)
from apps.observability_source import InboundPeer, SourceRoute, SourceRouteResolution


class SourceRecordResolver:
    def __init__(self, *, profile=None, record_profiles=(), authentication=None, exchange=None,
                 monotonic=None, lookup_id=None):
        self.profile, self.records = profile, tuple(record_profiles)
        self.authentication, self.exchange, self.clock, self.lookup_id = authentication, exchange, monotonic, lookup_id

    async def __call__(self, *, record_key, expected_request, context, caller_identity,
                       inbound_peer, method, path, remaining_microseconds):
        p = self.profile
        require(type(p) is LookupProfile and all(callable(x) for x in
            (self.authentication,self.exchange,self.clock,self.lookup_id)), 'record_lookup_unavailable')
        for v in (p.endpoint,p.profile_id,p.revision,p.gateway_peer,p.mcp_identity,p.audience):text(v)
        require(type(remaining_microseconds) is int and 1 <= remaining_microseconds <= 12000000,
                'budget_exhausted')
        start = self.clock(); last = start
        require(type(start) in (int,float) and math.isfinite(start), 'invalid_clock')
        deadline = start + remaining_microseconds/1e6
        def remaining():
            nonlocal last
            now = self.clock()
            require(type(now) in (int,float) and math.isfinite(now) and last <= now < deadline, 'budget_exhausted')
            last = now
            return deadline-now
        validate_request(expected_request)
        from aiops.contracts.observability_records import key_fields
        key_fields(record_key)
        require(type(inbound_peer) is InboundPeer and
                inbound_peer.authenticated is True, 'source_identity_unavailable')
        url = urlsplit(p.endpoint)
        require(url.scheme == 'https' and url.netloc and not url.username and not url.password and
                url.path == PATH and not url.query and not url.fragment and
                p.endpoint=='https://'+url.netloc+PATH, 'lookup_profile_invalid')
        require(record_key == dict(authenticated_gateway=caller_identity,
            gateway_startup_id=context['gateway_startup_id'],request_id=expected_request['request_id'],
            phase=expected_request['phase']), 'record_key_mismatch')
        lookup = dict(version=2,record_key=record_key,expected_digest=digest(expected_request),
            lookup_id=self.lookup_id(),remaining_microseconds=math.floor(remaining()*1e6))
        from aiops.contracts.observability_records import lookup_value
        body = record_bytes(lookup,limit=16384); lookup_value(body)
        auth = self.authentication(profile=p,deadline=deadline)
        require(type(auth) is LookupAuthentication and auth.identity == p.mcp_identity and
                auth.audience == p.audience and auth.profile_id == p.profile_id and
                auth.profile_revision == p.revision and type(auth.valid_until_monotonic) in (int,float) and
                math.isfinite(auth.valid_until_monotonic) and auth.valid_until_monotonic >= deadline,
                'lookup_authentication_invalid')
        require(type(auth.headers) is tuple and len(auth.headers) == 1 and auth.headers[0][0] == 'authorization' and
                auth.headers[0][1].startswith('Bearer ') and '\n' not in auth.headers[0][1] and
                '\r' not in auth.headers[0][1], 'lookup_authentication_invalid')
        headers = auth.headers + (('content-type',MEDIA_TYPE),('content-length',str(len(body))))
        timeout = remaining()
        response = await asyncio.wait_for(self.exchange(method='POST',url=p.endpoint,headers=headers,body=body,
            profile=p,response_limit=MAX_RECORD,remaining_seconds=timeout),timeout=timeout)
        remaining()
        require(type(response) is LookupResponse and response.status == 200 and
                response.redirected is False and response.proxied is False and response.fallback is False and
                (response.actual_method,response.actual_url,response.actual_headers,response.actual_body) ==
                ('POST',p.endpoint,headers,body) and response.peer == p.gateway_peer and
                response.profile_id == p.profile_id and response.profile_revision == p.revision,
                'lookup_exchange_mismatch')
        require(type(response.raw) is bytes, 'lookup_response_invalid')
        framing(response.headers,len(response.raw),maximum=MAX_RECORD)
        value = response_value(response.raw); record = value['record']
        require(value['lookup_id'] == lookup['lookup_id'] and value['lookup_request_digest'] == record_digest(lookup),
                'lookup_response_mismatch')
        # FIRST authority comparison: complete original target, before any digest/projection.
        require(context['target'] == record['read_scope']['target'], 'target_mismatch')
        scope = record['read_scope']; spec = scope['spec']
        target_digest = digest(dict(target=scope['target'],anchor_digest=spec['anchor_digest']))
        require(digest(scope['anchor']) == spec['anchor_digest'] and
                digest(scope['arguments']) == spec['arguments_digest'], 'read_scope_mismatch')
        trusted = record['expected_request']
        require(record['record_key'] == lookup['record_key'] and
                trusted['target_digest'] == expected_request['target_digest'] == target_digest and
                trusted == expected_request and record['context'] == context and method == trusted['mcp_method'] and
                path == trusted['mcp_path'], 'source_authority_mismatch')
        profile = record['record_profile']
        candidates = [v for v in self.records if type(v) is RecordProfile and v.data()==profile]
        require(len(candidates)==1, 'record_profile_unavailable')
        r = candidates[0]
        require((caller_identity,inbound_peer.identity,inbound_peer.profile_id,inbound_peer.profile_revision)==
                (r.gateway_identity,r.gateway_peer,r.gateway_peer_profile_id,r.gateway_peer_profile_revision) and
                r.mcp_identity==p.mcp_identity, 'source_identity_mismatch')
        binding = record['binding']
        for k in ('integration_id','capability'):
            require(profile[k] == binding[k], 'record_profile_changed')
        for k in ('source_generation','backend_identity_digest','tenant'):
            require(profile[k] == trusted[k], 'record_profile_changed')
        require(r.audience == context['gateway_audience'], 'record_audience_changed')
        if trusted['phase']=='main':
            require(record['ownership'] is not None and
                    record['ownership']['digest']==trusted['ownership_digest'], 'ownership_missing')
        route = SourceRoute(r.origin,r.backend_peer,r.source_generation,r.backend_identity_digest,
            trusted['tenant'],r.mcp_instance_id,r.audience,canonical_json(trusted))
        remaining()
        lease = min(remaining_microseconds,value['valid_for_microseconds'])
        require(lease-math.ceil((last-start)*1e6)>=1, 'source_authority_expired')
        return SourceRouteResolution(route,canonical_json(record_key),digest(trusted),canonical_json(context),
                                     caller_identity,lease)
