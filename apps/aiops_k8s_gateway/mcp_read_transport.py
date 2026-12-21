"""Attested MCP wire Adapter. All actual authentication and exchange I/O is injected.

No default client, credentials, proxy, redirect, retry or source authority exists.
The Registry owns authorization and the immutable route snapshot.
"""
from __future__ import annotations

import base64
import math
from dataclasses import dataclass
from urllib.parse import urlsplit

from aiops.contracts.observability_source import canonical_json, digest, parse, require, validate_request
from aiops.contracts.observability_transport import MEDIA_TYPE, MAX_RESPONSE, encode_source_transport
from .mcp_scope_proof import endpoint_digest


@dataclass(frozen=True)
class CredentialReference:
    integration_id: str
    nonce: bytes | None
    ciphertext: bytes | None
    sha256: str | None
    key_fingerprint: str | None

    @property
    def identity(self):
        return digest(dict(integration_id=self.integration_id, sha256=self.sha256,
            key_fingerprint=self.key_fingerprint,
            nonce=None if self.nonce is None else base64.b64encode(self.nonce).decode('ascii'),
            ciphertext=None if self.ciphertext is None else base64.b64encode(self.ciphertext).decode('ascii')))


@dataclass(frozen=True)
class FrozenReadRoute:
    endpoint: str
    method: str
    path: str
    integration_id: str
    integration_revision: str
    verification_id: str
    verification_digest: str
    credential_reference: CredentialReference

    @property
    def credential_identity(self):
        return self.credential_reference.identity


@dataclass(frozen=True)
class ReadRouteProfile:
    profile_id: str
    profile_revision: str
    integration_id: str
    mcp_endpoint_digest: str
    method: str
    path: str
    mcp_peer_identities: tuple[str, ...]
    authentication_mode: str
    authentication_identity: str
    authentication_audience: str
    source_generation: str
    backend_identity_digest: str
    tenant: str | None


@dataclass(frozen=True)
class ReadAuthentication:
    headers: tuple[tuple[str, str], ...]
    identity: str
    audience: str
    credential_identity: str
    profile_id: str
    profile_revision: str
    valid_until_monotonic: float


@dataclass(frozen=True)
class PreparedRead:
    binding_bytes: bytes
    route: FrozenReadRoute
    record_key_bytes: bytes
    request_bytes: bytes
    context_bytes: bytes
    authentication: ReadAuthentication


@dataclass(frozen=True)
class MCPExchangeResponse:
    raw: bytes
    status: int
    content_type: str
    content_length: str
    headers: tuple[tuple[str, str], ...]
    actual_method: str
    actual_url: str
    actual_headers: tuple[tuple[str, str], ...]
    actual_body: bytes
    peer: str
    profile_id: str
    profile_revision: str
    redirected: bool = False
    proxied: bool = False
    fallback: bool = False


class MCPReadTransport:
    """One complete prepare/send capability; no authorization or persistent state."""
    def __init__(self, *, authentication=None, exchange=None, route_profile=None, monotonic):
        self.authentication, self.exchange = authentication, exchange
        self.route_profile, self.monotonic = route_profile, monotonic

    def _remaining(self, deadline):
        now = self.monotonic()
        require(type(now) in (int, float) and math.isfinite(now) and
                type(deadline) in (int, float) and math.isfinite(deadline), 'invalid_clock')
        remaining = deadline - now
        require(0 < remaining <= 12, 'budget_exhausted')
        return remaining

    def _profile(self, route, request):
        p = self.route_profile
        if type(p) is tuple:
            matches = [v for v in p if type(v) is ReadRouteProfile and
                       (v.integration_id, v.method, v.path) == (route.integration_id, route.method, route.path)]
            require(len(matches) == 1, 'read_route_unavailable')
            p = matches[0]
        require(type(p) is ReadRouteProfile and type(route) is FrozenReadRoute, 'read_route_unavailable')
        require(all(type(v) is str and v for v in (p.profile_id, p.profile_revision,
            p.authentication_identity, p.authentication_audience)), 'read_route_unavailable')
        require(type(p.mcp_peer_identities) is tuple and bool(p.mcp_peer_identities) and
                all(type(v) is str and v for v in p.mcp_peer_identities), 'read_peer_unavailable')
        require(p.authentication_mode in ('projected-service-account', 'pinned-bearer'), 'read_auth_unavailable')
        require(p.integration_id == route.integration_id and p.method == route.method == request['mcp_method'] == 'POST'
                and p.path == route.path == request['mcp_path']
                and p.mcp_endpoint_digest == endpoint_digest(route.endpoint)
                and p.source_generation == request['source_generation']
                and p.backend_identity_digest == request['backend_identity_digest']
                and p.tenant == request['tenant'], 'read_route_changed')
        url = urlsplit(route.endpoint)
        require(url.scheme in ('https', 'http') and url.netloc and not url.username and not url.password
                and not url.query and not url.fragment, 'read_route_changed')
        require(route.path.startswith('/') and not any(c in route.path for c in ('?', '#', '%', '..')))
        return p

    def _authentication(self, auth, route, profile, deadline):
        remaining = self._remaining(deadline)
        require(type(auth) is ReadAuthentication and auth.identity == profile.authentication_identity
                and auth.audience == profile.authentication_audience
                and auth.credential_identity == route.credential_identity
                and (auth.profile_id, auth.profile_revision) == (profile.profile_id, profile.profile_revision),
                'read_auth_changed')
        require(type(auth.valid_until_monotonic) in (int, float) and math.isfinite(auth.valid_until_monotonic)
                and auth.valid_until_monotonic > deadline - remaining, 'read_auth_expired')
        require(type(auth.headers) is tuple and len(auth.headers) == 1 and
                type(auth.headers[0]) is tuple and len(auth.headers[0]) == 2, 'read_auth_invalid')
        key, value = auth.headers[0]
        require(key == 'authorization' and type(value) is str and value.startswith('Bearer ')
                and bool(value[7:]) and not any(ord(c) < 32 or ord(c) == 127 for c in value), 'read_auth_invalid')

    def prepare(self, *, binding, route, record_key, expected_request, context, deadline):
        require(callable(self.authentication) and callable(self.exchange), 'read_route_unavailable')
        self._remaining(deadline)
        validate_request(expected_request)
        profile = self._profile(route, expected_request)
        from aiops.contracts.observability_records import key_fields
        record_key_bytes = canonical_json(key_fields(record_key))
        binding_bytes, request_bytes = canonical_json(binding), canonical_json(expected_request)
        context_bytes = canonical_json(context)
        # Authentication happens before the Registry's fresh PhaseCheck and B transaction.
        auth = self.authentication(credential_reference=route.credential_reference,
                                   route_profile=profile, deadline=deadline)
        self._authentication(auth, route, profile, deadline)
        return PreparedRead(binding_bytes, route, record_key_bytes, request_bytes, context_bytes, auth)

    def send(self, *, prepared, deadline):
        require(type(prepared) is PreparedRead, 'read_material_invalid')
        request = parse(prepared.request_bytes)
        validate_request(request)
        profile = self._profile(prepared.route, request)
        self._authentication(prepared.authentication, prepared.route, profile, deadline)
        limit = request['projection']['max_bytes']
        require(type(limit) is int and 4096 <= limit <= MAX_RESPONSE, 'wire_limit_invalid')
        body = encode_source_transport(record_key=parse(prepared.record_key_bytes), expected_request=request,
            context=parse(prepared.context_bytes),
            remaining_microseconds=math.floor(self._remaining(deadline) * 1000000))
        route = prepared.route
        url = route.endpoint + route.path
        headers = (('accept', 'application/json'), ('content-type', MEDIA_TYPE),
            ('content-length', str(len(body))), ('x-request-id', request['request_id']),
            ('x-correlation-id', request['request_id'])) + prepared.authentication.headers
        remaining = self._remaining(deadline)
        require(self.monotonic() < prepared.authentication.valid_until_monotonic, 'read_auth_expired')
        response = self.exchange(method=route.method, url=url, headers=headers, body=body,
            route_profile=profile, response_limit=limit, remaining_seconds=remaining)
        self._remaining(deadline)
        self._authentication(prepared.authentication, route, profile, deadline)
        require(type(response) is MCPExchangeResponse and type(response.raw) is bytes, 'read_response_invalid')
        require(response.redirected is False and response.proxied is False and response.fallback is False
                and response.status == 200 and type(response.status) is int, 'read_response_invalid')
        require(response.actual_method == route.method and response.actual_url == url
                and response.actual_headers == headers and response.actual_body == body, 'read_request_changed')
        require(response.peer in profile.mcp_peer_identities and
                (response.profile_id, response.profile_revision) == (profile.profile_id, profile.profile_revision),
                'read_peer_changed')
        require(type(response.headers) is tuple and all(type(p) is tuple and len(p) == 2 and
                all(type(v) is str for v in p) for p in response.headers), 'read_response_invalid')
        observed = {}
        for key, value in response.headers:
            lower = key.lower()
            require(lower not in observed, 'read_response_invalid')
            observed[lower] = value
        require('transfer-encoding' not in observed and observed.get('content-encoding', 'identity') == 'identity')
        require(observed.get('content-type') == response.content_type == 'application/json'
                and observed.get('content-length') == response.content_length, 'read_response_invalid')
        length = response.content_length
        require(type(length) is str and length.isascii() and length.isdecimal() and
                len(length) <= 6 and str(int(length)) == length and 0 < int(length) <= limit
                and len(response.raw) == int(length), 'read_response_invalid')
        return response.raw
