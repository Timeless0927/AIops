"""Explicit observability HTTPS assembly and MCP source listener lifecycle.

AIOPS_OBSERVABILITY_CONFIG selects one operator-approved JSON file per process.
Absent configuration leaves source reads closed. Construction never connects or
binds; only start() owns a listener. Ordinary facade HTTP remains unchanged.
"""
from __future__ import annotations

import asyncio
import base64
import json
import math
import os
from pathlib import Path
import ssl
import time
import uuid
from urllib.parse import urlsplit

from aiops.contracts.observability_records import (
    PATH, LookupAuthentication, LookupProfile, LookupResponse, RecordProfile,
)
from aiops.contracts.observability_source import canonical_json, instant, require
from aiops.contracts.observability_transport import MEDIA_TYPE, MAX_WIRE, decode_source_transport
from apps.internal_auth import INTERNAL_AUDIENCE, enforce_internal_auth, internal_auth_headers
from apps.observability_http import dispatch, make_handler
from apps.observability_network import HTTPSClient, TLSListener, TLSPeer
from apps.observability_record_resolver import SourceRecordResolver
from apps.observability_source import BackendRequest, BackendResponse, InboundPeer


CONFIG_ENV = 'AIOPS_OBSERVABILITY_CONFIG'
REVIEW_PATH = '/apis/authentication.k8s.io/v1/tokenreviews'
COMMON_FIELDS = {'version', 'kind', 'identity', 'namespace', 'token_path', 'token_review',
                 'listener', 'record_profiles'}


def strict(value, keys):
    require(type(value) is dict and set(value) == set(keys), 'runtime_configuration_invalid')
    return value


def json_object(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            require(key not in result, 'duplicate_key')
            result[key] = value
        return result
    def invalid(value):
        raise ValueError('invalid_json_number')
    result = json.loads(raw, object_pairs_hook=pairs, parse_constant=invalid)
    require(type(result) is dict, 'runtime_configuration_invalid')
    return result


def read_config_file(path):
    with Path(path).open('rb') as stream:
        raw = stream.read(262145)
    require(0 < len(raw) <= 262144, 'runtime_configuration_invalid')
    return json_object(raw)


def configuration(environ, *, reader=read_config_file):
    path = environ.get(CONFIG_ENV, '')
    if not path:
        return None
    absolute_path(path)
    return reader(path)


def absolute_path(value):
    require(type(value) is str and value.startswith('/') and '\x00' not in value,
            'runtime_path_invalid')
    return value


def remaining(clock, deadline):
    now = clock()
    require(type(now) in (int, float) and math.isfinite(now) and type(deadline) in (int, float)
            and math.isfinite(deadline) and 0 < deadline-now <= 12, 'budget_exhausted')
    return deadline-now


def account(identity, namespace):
    prefix = 'system:serviceaccount:' + namespace + ':'
    require(type(identity) is str and identity.startswith(prefix) and identity[len(prefix):]
            and ':' not in identity[len(prefix):], 'runtime_identity_invalid')
    return identity[len(prefix):]


def profiles(values, wall_clock):
    require(type(values) is list and 1 <= len(values) <= 64, 'record_profile_unavailable')
    result = tuple(RecordProfile(**v) for v in values)
    for profile in result:
        profile.data()
        require(profile.audience == INTERNAL_AUDIENCE
                and wall_clock() < instant(profile.not_after)-profile.clock_error_microseconds/1e6,
                'record_profile_expired')
    require(len({(p.integration_id, p.capability) for p in result}) == len(result),
            'record_profile_ambiguous')
    return result


def lookup_profile(value):
    profile = LookupProfile(**value)
    parsed = urlsplit(profile.endpoint)
    require(parsed.scheme == 'https' and parsed.netloc and not parsed.username and not parsed.password
            and parsed.path == PATH and not parsed.query and not parsed.fragment
            and profile.endpoint == 'https://' + parsed.netloc + PATH
            and profile.audience == INTERNAL_AUDIENCE, 'lookup_profile_invalid')
    return profile


def load_tls(value, *, server=False):
    strict(value, ('ca_file', 'cert_file', 'key_file'))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER if server else ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.verify_mode = ssl.CERT_REQUIRED
    context.load_verify_locations(cafile=absolute_path(value['ca_file']))
    cert, key = value['cert_file'], value['key_file']
    require((cert is None) == (key is None) and (not server or cert is not None), 'runtime_tls_invalid')
    if cert is not None:
        context.load_cert_chain(absolute_path(cert), absolute_path(key))
    return context


class RuntimeIO:
    """Shared approved TLS connections, rotating SA auth, and owned shutdown.

    Factories are the actual connection/listener and file seams. No network
    discovery, implicit Kubernetes SDK client, retry, or proxy path exists.
    """
    def __init__(self, config, *, clock=time.monotonic, wall_clock=time.time,
                 tls_loader=load_tls, token_loader=internal_auth_headers,
                 client_factory=HTTPSClient, listener_factory=TLSListener):
        require(config['version'] == 1 and type(config['version']) is int, 'runtime_version_invalid')
        self.identity, self.namespace = config['identity'], config['namespace']
        require(type(self.namespace) is str and self.namespace, 'runtime_identity_invalid')
        account(self.identity, self.namespace)
        self.token_path = absolute_path(config['token_path'])
        self.clock, self.wall_clock = clock, wall_clock
        self.tls_loader, self.token_loader = tls_loader, token_loader
        self.client_factory, self.listener_factory = client_factory, listener_factory
        self.clients, self.listener, self.closed = [], None, False
        review = strict(config['token_review'], ('connection', 'token_path'))
        self.review_token_path = absolute_path(review['token_path'])
        try:
            self.review_client = self.client(review['connection'])
        except BaseException:
            self.close()
            raise

    def client(self, value):
        require(not self.closed, 'runtime_closed')
        strict(value, ('origin', 'address', 'tls', 'peer', 'capacity'))
        peer = TLSPeer(**value['peer'])
        require(type(value['address']) is list and len(value['address']) == 2,
                'runtime_address_invalid')
        client = self.client_factory(origin=value['origin'], address=tuple(value['address']),
            tls_context=self.tls_loader(value['tls']), peer=peer, clock=self.clock,
            capacity=value['capacity'])
        self.clients.append(client)
        return client

    def make_listener(self, handler, value):
        strict(value, ('address', 'tls', 'peers', 'capacity'))
        require(type(value['address']) is list and len(value['address']) == 2
                and type(value['peers']) is list, 'runtime_listener_invalid')
        require(self.listener is None and not self.closed, 'runtime_closed')
        self.listener = self.listener_factory(handler, address=tuple(value['address']),
            tls_context=self.tls_loader(value['tls'], server=True),
            peers=tuple(TLSPeer(**p) for p in value['peers']), clock=self.clock,
            capacity=value['capacity'], request_limit=MAX_WIRE, response_limit=524288)
        return self.listener

    def headers(self, path, deadline):
        require(not self.closed, 'runtime_closed')
        remaining(self.clock, deadline)
        values = self.token_loader(path)
        remaining(self.clock, deadline)
        require(type(values) is dict and set(values) == {'Authorization'}, 'projected_token_invalid')
        value = values['Authorization']
        require(type(value) is str and value.startswith('Bearer ') and 0 < len(value[7:]) <= 65536
                and not any(ord(c) <= 32 or ord(c) == 127 for c in value[7:]), 'projected_token_invalid')
        return (('authorization', value),)

    def review(self, token, audiences, deadline):
        require(not self.closed, 'runtime_closed')
        require(audiences == (INTERNAL_AUDIENCE,), 'runtime_audience_invalid')
        require(type(token) is str and 0 < len(token) <= 65536, 'projected_token_invalid')
        headers = self.headers(self.review_token_path, deadline)
        body = canonical_json(dict(apiVersion='authentication.k8s.io/v1', kind='TokenReview',
                                   spec=dict(token=token, audiences=list(audiences))))
        out = self.review_client.request(method='POST', url=self.review_client.origin+REVIEW_PATH,
            headers=headers+(('content-type', 'application/json'),), body=body,
            deadline=deadline, response_limit=16384)
        remaining(self.clock, deadline)
        actual_headers = headers+(('content-type', 'application/json'),)
        require(out.status in (200, 201) and out.peer == self.review_client.peer.identity
                and (out.method, out.url, out.request_headers, out.body) ==
                ('POST', self.review_client.origin+REVIEW_PATH, actual_headers, body)
                and dict((k.lower(),v) for k,v in out.headers).get('content-type') == 'application/json',
                'token_review_unavailable')
        value = json_object(out.raw)
        require(value.get('apiVersion') == 'authentication.k8s.io/v1'
                and value.get('kind') == 'TokenReview' and type(value.get('status')) is dict,
                'token_review_invalid')
        status = value['status']
        return dict(authenticated=status.get('authenticated') is True and not status.get('error'),
            audiences=status.get('audiences'), username=(status.get('user') or {}).get('username'))

    def authenticate(self, *, identity, audience, deadline):
        require(identity == self.identity and audience == INTERNAL_AUDIENCE, 'runtime_identity_invalid')
        headers = self.headers(self.token_path, deadline)
        token = headers[0][1][7:]
        review = self.review(token, (audience,), deadline)
        require(review['authenticated'] is True and review['username'] == identity
                and type(review['audiences']) is list and audience in review['audiences'],
                'projected_token_denied')
        # TokenReview authenticates these exact token bytes. Read only exp from
        # that reviewed JWT to avoid inventing a local lease beyond its expiry.
        parts = token.split('.')
        require(len(parts) == 3, 'projected_token_invalid')
        claims = json_object(base64.urlsafe_b64decode(parts[1] + '=' * (-len(parts[1]) % 4)))
        exp = claims.get('exp')
        require(type(exp) is int and self.wall_clock() + remaining(self.clock, deadline) < exp,
                'projected_token_expired')
        return headers

    def close(self, *, timeout=12):
        self.closed = True
        deadline = self.clock() + timeout
        failures = []
        # Abort active outbound calls before waiting for handlers using them.
        for client in self.clients:
            try:
                client.close()
            except Exception as exc:
                failures.append(exc)
        if self.listener is not None:
            try:
                self.listener.close(timeout=remaining(self.clock, deadline))
            except Exception as exc:
                failures.append(exc)
        require(not failures, 'runtime_shutdown_incomplete')


class MCPObservabilityRuntime:
    """One MCP's source-only TLS route; ordinary facade has its existing owner."""
    def __init__(self, config, *, service_name, tool_name, query_handler,
                 clock=time.monotonic, wall_clock=time.time, lookup_id=lambda: uuid.uuid4().hex,
                 **io_seams):
        strict(config, COMMON_FIELDS | {'lookup', 'backends'})
        require(config['kind'] == tool_name and tool_name in ('query_metrics', 'query_logs'),
                'runtime_kind_invalid')
        self.io = RuntimeIO(config, clock=clock, wall_clock=wall_clock, **io_seams)
        try:
            self.records = profiles(config['record_profiles'], wall_clock)
            require(all(p.mcp_identity == self.io.identity and p.capability == tool_name for p in self.records),
                    'record_profile_changed')
            lookup = strict(config['lookup'], ('profile', 'connection'))
            self.profile = lookup_profile(lookup['profile'])
            p = self.profile
            require(p.mcp_identity == self.io.identity and all((r.profile_id, r.revision) ==
                    (p.profile_id, p.revision) for r in self.records), 'lookup_profile_changed')
            client = self.io.client(lookup['connection'])
            require(p.endpoint == client.origin+PATH and p.gateway_peer == client.peer.identity,
                    'lookup_profile_changed')
            self.lookup_client = client
            self.backends = []
            require(type(config['backends']) is list and 1 <= len(config['backends']) <= 64,
                    'backend_profile_unavailable')
            for entry in config['backends']:
                strict(entry, ('connection', 'source_generation', 'backend_identity_digest', 'tenant'))
                c = self.io.client(entry['connection'])
                matches = [r for r in self.records if (r.origin, r.backend_peer, r.source_generation,
                    r.backend_identity_digest, r.tenant) == (c.origin, c.peer.identity,
                    entry['source_generation'], entry['backend_identity_digest'], entry['tenant'])]
                require(matches, 'backend_profile_changed')
                self.backends.append((c, entry))
            require(len({(c.origin, e['tenant']) for c,e in self.backends}) == len(self.backends)
                    and all(any((c.origin, c.peer.identity, e['source_generation'], e['backend_identity_digest'],
                        e['tenant']) == (r.origin, r.backend_peer, r.source_generation,
                        r.backend_identity_digest, r.tenant) for c,e in self.backends) for r in self.records),
                    'backend_profile_ambiguous')
            self.peer_profiles = {}
            for r in self.records:
                value = (r.gateway_peer_profile_id, r.gateway_peer_profile_revision)
                require(self.peer_profiles.setdefault(r.gateway_peer, value) == value,
                        'inbound_peer_ambiguous')
                account(r.gateway_identity, self.io.namespace)
            allowed = {v['identity'] for v in config['listener']['peers']}
            require(allowed == set(self.peer_profiles), 'inbound_peer_changed')
            self.resolver = SourceRecordResolver(profile=p, record_profiles=self.records,
                authentication=self.lookup_authentication, exchange=self.lookup_exchange,
                monotonic=clock, lookup_id=lookup_id)
            self.service_name, self.tool_name = service_name, tool_name
            self.query_path, self.query_handler = '/'+tool_name, query_handler
            self.handler = self.make_handler()
            self.io.make_listener(self.handler, config['listener'])
        except BaseException:
            self.io.close()
            raise

    @classmethod
    def from_environ(cls, environ, *, config_reader=read_config_file, **kwargs):
        config = configuration(environ, reader=config_reader)
        return None if config is None else cls(config, **kwargs)

    def lookup_authentication(self, *, profile, deadline):
        require(profile == self.profile, 'lookup_profile_changed')
        headers = self.io.authenticate(identity=profile.mcp_identity, audience=profile.audience, deadline=deadline)
        return LookupAuthentication(headers, profile.mcp_identity, profile.audience,
                                    profile.profile_id, profile.revision, deadline)

    def lookup_exchange(self, *, method, url, headers, body, profile, response_limit, remaining_seconds):
        # Capture before wait_for schedules the awaitable, so queue time consumes
        # this call's budget. Keep the absolute deadline local to this invocation.
        deadline = self.io.clock() + remaining_seconds

        async def lookup_exchange():
            require(not self.io.closed, 'runtime_closed')
            require(profile == self.profile, 'lookup_profile_changed')
            remaining(self.io.clock, deadline)
            # Listener workers execute bounded I/O here, without detached jobs.
            out = self.lookup_client.request(method=method, url=url, headers=headers, body=body,
                deadline=deadline, response_limit=response_limit)
            return LookupResponse(out.raw, out.status, out.headers, out.method, out.url,
                out.request_headers, out.body, out.peer, profile.profile_id, profile.revision)

        return lookup_exchange()

    def backend_exchange(self, request, remaining_seconds):
        deadline = self.io.clock() + remaining_seconds

        async def backend_exchange():
            require(not self.io.closed, 'runtime_closed')
            origin = urlsplit(request.url)
            tenant = dict(request.headers).get('x-scope-orgid')
            matches = [(c,e) for c,e in self.backends if c.origin == origin.scheme+'://'+origin.netloc
                       and e['tenant'] == tenant]
            require(len(matches) == 1, 'backend_profile_unavailable')
            client, entry = matches[0]
            remaining(self.io.clock, deadline)
            out = client.request(method=request.method, url=request.url, headers=request.headers, body=request.body,
                deadline=deadline, response_limit=65536, allow_chunked_response=True)
            actual = BackendRequest(out.method, out.url, out.request_headers, out.body)
            return BackendResponse(actual, out.raw, out.peer, entry['source_generation'],
                entry['backend_identity_digest'], entry['tenant'], out.status)

        return backend_exchange()

    def make_handler(self):
        runtime = self
        ordinary = make_handler(service_name=self.service_name, tool_name=self.tool_name,
            query_path=self.query_path, query_handler=self.query_handler)

        class SourceHandler(ordinary):
            def do_POST(self):
                started = runtime.io.clock()
                try:
                    require(not runtime.io.closed and self.path == runtime.query_path, 'source_route_unavailable')
                    require(len(self.headers.get_all('Authorization', [])) == 1
                            and self.headers.get_all('Content-Type', []) == [MEDIA_TYPE]
                            and not self.headers.get_all('Transfer-Encoding', []), 'source_input_invalid')
                    lengths = self.headers.get_all('Content-Length', [])
                    require(len(lengths) == 1 and lengths[0].isascii() and lengths[0].isdecimal()
                            and len(lengths[0]) <= 6 and str(int(lengths[0])) == lengths[0]
                            and 0 < int(lengths[0]) <= MAX_WIRE, 'source_input_invalid')
                    raw = self.rfile.read(int(lengths[0]))
                    payload = decode_source_transport(raw)
                    deadline = min(self.network_deadline, started+payload.remaining_microseconds/1e6)
                    remaining(runtime.io.clock, deadline)
                    peer = self.network_peer
                    candidates = [r for r in runtime.records if r.gateway_peer == peer]
                    identities = {r.gateway_identity for r in candidates}
                    require(len(identities) == 1, 'inbound_peer_changed')
                    expected = next(iter(identities))
                    identity = enforce_internal_auth(self, service_name=runtime.service_name,
                        namespace=runtime.io.namespace, allowed_service_account=account(expected, runtime.io.namespace),
                        review_token=lambda token,audiences:runtime.io.review(token,audiences,deadline))
                    if identity is None:
                        return
                    remaining(runtime.io.clock, deadline)
                    async def resolve(**kw):
                        # Narrow the resolver's local lease to the actual TLS
                        # request deadline without modifying the received DTO.
                        kw['remaining_microseconds'] = min(kw['remaining_microseconds'],
                            math.floor(remaining(runtime.io.clock, deadline)*1e6))
                        return await runtime.resolver(**kw)
                    meta = runtime.peer_profiles[peer]
                    inbound = InboundPeer(peer, *meta, True)
                    body = asyncio.run(dispatch(payload, tool_name=runtime.tool_name, query_path=self.path,
                        query_handler=runtime.query_handler, source_resolver=resolve,
                        caller_identity=identity, inbound_peer=inbound, request_started=started,
                        exchange=runtime.backend_exchange, clock=runtime.io.clock, service_name=runtime.service_name))
                    remaining(runtime.io.clock, deadline)
                    self.write_json_bytes(200, body)
                except Exception:
                    self.write_json(503, dict(status='unavailable', reason='source_runtime_unavailable'))

        return SourceHandler

    def start(self):
        require(not self.io.closed, 'runtime_closed')
        try:
            self.io.listener.start()
        except BaseException:
            self.io.close()
            raise
        return self

    def close(self, *, timeout=12):
        self.io.close(timeout=timeout)


def run_service(**kwargs):
    """Main-only assembly: dedicated source TLS plus the unchanged facade."""
    from apps.observability_http import run_service as ordinary_service
    runtime = MCPObservabilityRuntime.from_environ(os.environ,
        service_name=kwargs['service_name'], tool_name=kwargs['tool_name'], query_handler=kwargs['query_handler'])
    try:
        if runtime is not None:
            runtime.start()
        ordinary_service(**kwargs)
    finally:
        if runtime is not None:
            runtime.close()
