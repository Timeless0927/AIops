"""Gateway observability assembly: one Registry, transport and control listener."""
from __future__ import annotations

import io
import json
import time
import uuid

from aiops.contracts.observability_records import (
    PATH, MEDIA_TYPE, MAX_LOOKUP, LookupProfile, RecordPeer, framing, lookup_value,
)
from aiops.contracts.observability_source import require
from apps.observability_runtime import (
    COMMON_FIELDS, RuntimeIO, account, configuration, lookup_profile, profiles,
    read_config_file, remaining, strict,
)
from apps.service_http import JsonHandler, MAX_OWNER_RESPONSE_BYTES
from .mcp_read_transport import MCPReadTransport, MCPExchangeResponse, ReadAuthentication, ReadRouteProfile
from .mcp_registry import MCPRegistry
from .mcp_scope_proof import endpoint_digest
from .observability_read_authority import ObservabilityReadAuthority
from .source_records_http import SourceRecordsHTTP


class GatewayObservabilityRuntime:
    def __init__(self, database, config=None, *, clock=time.monotonic, wall_clock=time.time,
                 startup_id=None, **io_seams):
        self.io, self.handler = None, None
        self.clock = clock
        if config is None:
            self.registry = MCPRegistry(database, clock=wall_clock, monotonic=clock)
            return
        strict(config, COMMON_FIELDS | {'lookup_endpoint', 'lookup_peer', 'mcp_routes'})
        require(config['kind'] == 'gateway', 'runtime_kind_invalid')
        self.io = RuntimeIO(config, clock=clock, wall_clock=wall_clock, **io_seams)
        try:
            records = profiles(config['record_profiles'], wall_clock)
            require(all(p.gateway_identity == self.io.identity for p in records), 'record_profile_changed')
            self.lookup_endpoint, self.lookup_peer = config['lookup_endpoint'], config['lookup_peer']
            self.control_profiles = {}
            for r in records:
                account(r.mcp_identity, self.io.namespace)
                value = (r.profile_id, r.revision, r.mcp_identity,
                         r.mcp_peer_profile_id, r.mcp_peer_profile_revision)
                require(self.control_profiles.setdefault(r.mcp_peer, value) == value,
                        'control_peer_ambiguous')
                lookup_profile(dict(endpoint=self.lookup_endpoint, profile_id=r.profile_id,
                    revision=r.revision, gateway_peer=self.lookup_peer,
                    mcp_identity=r.mcp_identity, audience=r.audience))
            require({p['identity'] for p in config['listener']['peers']} == set(self.control_profiles),
                    'control_peer_changed')
            self.routes = []
            require(type(config['mcp_routes']) is list and 1 <= len(config['mcp_routes']) <= 64,
                    'read_route_unavailable')
            for entry in config['mcp_routes']:
                strict(entry, ('endpoint', 'profile', 'connection'))
                fields = dict(entry['profile'])
                require(type(fields['mcp_peer_identities']) is list, 'read_profile_invalid')
                fields['mcp_peer_identities'] = tuple(fields['mcp_peer_identities'])
                p = ReadRouteProfile(**fields)
                client = self.io.client(entry['connection'])
                require(entry['endpoint'] == client.origin and p.mcp_endpoint_digest == endpoint_digest(client.origin)
                        and p.method == 'POST' and p.path in ('/query_metrics', '/query_logs')
                        and p.authentication_mode == 'projected-service-account'
                        and p.authentication_identity == self.io.identity
                        and p.authentication_audience == 'aiops-internal'
                        and p.mcp_peer_identities == (client.peer.identity,)
                        and p.profile_id and p.profile_revision, 'read_profile_changed')
                matches = [r for r in records if (r.integration_id, '/'+r.capability, r.source_generation,
                    r.backend_identity_digest, r.tenant) == (p.integration_id, p.path, p.source_generation,
                    p.backend_identity_digest, p.tenant)]
                require(len(matches) == 1, 'read_profile_changed')
                self.routes.append((p, client))
            require(len({(p.integration_id, p.path) for p,c in self.routes}) == len(self.routes)
                    and len(self.routes) == len(records), 'read_profile_ambiguous')
            transport = MCPReadTransport(authentication=self.authentication, exchange=self.exchange,
                route_profile=tuple(p for p,c in self.routes), monotonic=clock)
            authority = ObservabilityReadAuthority(gateway_identity=self.io.identity,
                startup_id=startup_id or uuid.uuid4().hex, audience='aiops-internal', record_profiles=records)
            self.registry = MCPRegistry(database, clock=wall_clock, monotonic=clock,
                                        read_authority=authority, read_transport=transport)
            self.listener_config = config['listener']
        except BaseException:
            self.io.close()
            raise

    @classmethod
    def from_environ(cls, database, environ, *, config_reader=read_config_file, **kwargs):
        return cls(database, configuration(environ, reader=config_reader), **kwargs)

    def authentication(self, *, credential_reference, route_profile, deadline):
        require(any(p == route_profile for p,c in self.routes), 'read_profile_changed')
        require(credential_reference.integration_id == route_profile.integration_id, 'read_credential_changed')
        headers = self.io.authenticate(identity=route_profile.authentication_identity,
            audience=route_profile.authentication_audience, deadline=deadline)
        return ReadAuthentication(headers, self.io.identity, route_profile.authentication_audience,
            credential_reference.identity, route_profile.profile_id, route_profile.profile_revision, deadline)

    def exchange(self, *, method, url, headers, body, route_profile, response_limit, remaining_seconds):
        started = self.clock()
        require(self.io is not None and not self.io.closed, 'runtime_closed')
        matches = [c for p,c in self.routes if p == route_profile]
        require(len(matches) == 1, 'read_profile_changed')
        out = matches[0].request(method=method, url=url, headers=headers, body=body,
            deadline=started+remaining_seconds, response_limit=response_limit)
        values = {k.lower():v for k,v in out.headers}
        return MCPExchangeResponse(out.raw, out.status, values.get('content-type', ''),
            values.get('content-length', ''), out.headers, out.method, out.url,
            out.request_headers, out.body, out.peer, route_profile.profile_id, route_profile.profile_revision)

    def probe_health(self, integration_id, endpoint, credential, request_id):
        """Verify one ID-bound source using its already approved HTTPS client."""
        deadline = self.clock() + 3
        require(self.io is not None and not self.io.closed, 'runtime_closed')
        matches = [(p, c) for p, c in self.routes if p.integration_id == integration_id]
        require(bool(matches), 'read_profile_changed')
        client = matches[0][1]
        require(all(c is client and c.origin == endpoint
                    and p.mcp_endpoint_digest == endpoint_digest(endpoint)
                    and p.mcp_peer_identities == (c.peer.identity,)
                    for p, c in matches), 'read_profile_ambiguous')
        headers = (('Accept', 'application/json'), ('X-Request-ID', request_id))
        if credential is not None:
            headers += (('Authorization', f'Bearer {credential}'),)
        remaining(self.clock, deadline)
        out = client.request(method='GET', url=endpoint + '/healthz', headers=headers,
            body=b'', deadline=deadline, response_limit=MAX_OWNER_RESPONSE_BYTES)
        require(200 <= out.status < 300, 'health_unavailable')
        require(len(out.raw) <= MAX_OWNER_RESPONSE_BYTES, 'health_response_invalid')
        payload = json.loads(out.raw)
        require(isinstance(payload, dict), 'health_response_invalid')
        remaining(self.clock, deadline)
        require(not self.io.closed, 'runtime_closed')
        return payload

    def bind(self, core):
        """Bind the already assembled ToolAccess; no second authorization owner."""
        require(self.io is not None and not self.io.closed and self.handler is None, 'runtime_closed')
        require(callable(core.prepare_phase) and callable(core.source_record_denial_in), 'tool_access_unavailable')
        runtime = self

        class LookupHandler(JsonHandler):
            service_name = 'source-records'

            def do_POST(self):
                started = runtime.clock()
                try:
                    require(not runtime.io.closed and self.path == PATH, 'lookup_input_invalid')
                    lengths = self.headers.get_all('Content-Length', [])
                    require(len(lengths) == 1 and lengths[0].isascii() and lengths[0].isdecimal()
                            and len(lengths[0]) <= 6, 'lookup_input_invalid')
                    length = int(lengths[0])
                    framing(tuple(self.headers.items()), length, maximum=MAX_LOOKUP)
                    raw = self.rfile.read(length)
                    require(len(raw) == length, 'lookup_input_invalid')
                    lookup = lookup_value(raw)
                    deadline = min(self.network_deadline, started+lookup['remaining_microseconds']/1e6)
                    remaining(runtime.clock, deadline)
                    peer = self.network_peer
                    require(peer in runtime.control_profiles, 'control_peer_changed')
                    profile_id, revision, identity, peer_id, peer_revision = runtime.control_profiles[peer]
                    profile = LookupProfile(runtime.lookup_endpoint, profile_id, revision,
                                            runtime.lookup_peer, identity, 'aiops-internal')
                    # Reuse actual received bytes; pre-read exists solely to
                    # establish the original budget before TokenReview I/O.
                    self.rfile = io.BytesIO(raw)
                    SourceRecordsHTTP(runtime.registry, authorize_record_in=core.source_record_denial_in,
                        prepare_phase=core.prepare_phase, profile=profile, namespace=runtime.io.namespace,
                        allowed_service_account=account(identity, runtime.io.namespace),
                        review_token=lambda token,audiences:runtime.io.review(token,audiences,deadline),
                        peer_observer=lambda **kw:RecordPeer(peer, peer_id, peer_revision),
                        monotonic=runtime.clock, capacity=1).handle(self, started=started, deadline=deadline)
                except Exception:
                    self.write_json(503, dict(status='unavailable', reason='record_lookup_unavailable'))

        self.handler = LookupHandler
        self.io.make_listener(self.handler, self.listener_config)
        return self.handler

    def start(self, core):
        if self.io is None:
            return self
        try:
            self.bind(core)
            self.io.listener.start()
        except BaseException:
            self.io.close()
            raise
        return self

    def close(self, *, timeout=12):
        if self.io is not None:
            self.io.close(timeout=timeout)
