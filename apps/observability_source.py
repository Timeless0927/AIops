"""Request-scoped backend observation and final MCP wire sealing.

Assembly supplies a trusted, record-bound route per invocation. Payloads cannot
construct that authority. No default network client, trust root or signer exists.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import socket
import ssl
from http.client import HTTPException
from dataclasses import asdict, dataclass, is_dataclass
from typing import Awaitable, Callable
from urllib.parse import parse_qsl, urlsplit

from aiops.contracts.errors import ErrorCode
from aiops.contracts.observability_source import (
    MAX_BYTES, Invalid, canonical_json, digest, parse, require, text,
    validate_request,
)
from apps.observability_network import NetworkError


_FAILURE_CODES = frozenset(('invalid_schema', 'invalid_json', 'input_too_large', 'input_too_deep',
    'ambiguous_number', 'duplicate_key', 'invalid_time', 'invalid_window', 'noncanonical_time',
    'source_route_unavailable', 'source_identity_unavailable', 'source_authority_missing',
    'source_authority_mismatch', 'source_authority_expired', 'request_mismatch', 'route_mismatch',
    'invalid_clock', 'budget_exhausted', 'execution_reused', 'execution_unproven',
    'backend_response_invalid', 'backend_schema_invalid', 'invalid_envelope', 'response_mismatch',
    'wire_limit_invalid', 'final_wire_limit', 'record_lookup_unavailable', 'record_key_mismatch',
    'lookup_profile_invalid', 'lookup_authentication_invalid', 'lookup_exchange_mismatch',
    'lookup_response_invalid', 'lookup_response_mismatch', 'target_mismatch', 'read_scope_mismatch',
    'record_profile_unavailable', 'source_identity_mismatch', 'record_profile_changed',
    'record_audience_changed', 'ownership_missing', 'redirect_forbidden', 'invalid_response_header',
    'invalid_framing', 'incomplete_response', 'connection_capacity_full', 'client_closed',
    'peer_unverified', 'transfer_encoding_present', 'non_identity_encoding',
    'content_length_missing', 'content_length_invalid', 'content_length_over_limit', 'incomplete_body'))
_FAILURE_FILES = {os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), name): name
    for name in ('apps/observability_source.py', 'apps/observability_http.py',
                 'apps/observability_network.py', 'apps/observability_runtime.py',
                 'apps/observability_record_resolver.py', 'apps/mcp_prometheus/facade.py',
                 'aiops/contracts/observability_source.py', 'aiops/contracts/observability_records.py')}
_NETWORK_DIAGNOSTIC_CODES = frozenset(('redirect_forbidden', 'invalid_response_header',
    'transfer_encoding_present', 'non_identity_encoding', 'content_length_missing',
    'content_length_invalid', 'content_length_over_limit', 'incomplete_body'))


def failure_diagnostic(exc, stage):
    """Snapshot a source rejection as bounded values, never retain exception state."""
    result = {'stage': stage, 'error_class': 'other', 'code': 'unclassified', 'http_status': None, 'frames': []}
    try:
        classes = {Invalid: 'contract_rejected', NetworkError: 'transport_rejected',
            ssl.SSLCertVerificationError: 'tls_certificate_validation', ssl.SSLError: 'tls_handshake',
            TimeoutError: 'timeout', ConnectionRefusedError: 'connection_refused',
            ConnectionResetError: 'connection_reset', socket.gaierror: 'name_resolution',
            HTTPException: 'http_protocol', KeyError: 'missing_field', TypeError: 'invalid_type',
            ValueError: 'invalid_value', OverflowError: 'arithmetic', RuntimeError: 'runtime'}
        result['error_class'] = classes.get(type(exc), 'other')
        if type(exc) in (Invalid, NetworkError):
            if len(exc.args) == 1 and type(exc.args[0]) is str and exc.args[0] in _FAILURE_CODES:
                result['code'] = exc.args[0]
        if type(exc) is NetworkError:
            code = vars(exc).get('diagnostic_code')
            if type(code) is str and code in _NETWORK_DIAGNOSTIC_CODES:
                result['code'] = code
            status = vars(exc).get('diagnostic_http_status')
            if type(status) is int and 100 <= status <= 599:
                result['http_status'] = status
        tb = BaseException.__traceback__.__get__(exc)
        for _ in range(64):
            if tb is None:
                break
            name = _FAILURE_FILES.get(os.path.abspath(tb.tb_frame.f_code.co_filename))
            if name is not None and 0 < tb.tb_lineno <= 1000000:
                result['frames'].append({'file': name, 'line': tb.tb_lineno})
                result['frames'] = result['frames'][-4:]
            tb = tb.tb_next
    except Exception:
        # Diagnostics must not replace the business rejection, including hostile exceptions.
        pass
    return result


@dataclass(frozen=True)
class SourceRoute:
    """Explicit trusted assembly input, never deserialized from an HTTP payload.

    authorization is canonical ExecutedRequestV2 bound by the authenticated record,
    phase/window/target and (for main) accepted ownership. G owns its assembly.
    """
    origin: str
    peer: str
    generation: str
    backend_identity_digest: str
    tenant: str | None
    mcp_instance_id: str
    audience: str
    authorization: bytes


@dataclass(frozen=True)
class InboundPeer:
    identity: str
    profile_id: str
    profile_revision: str
    authenticated: bool


@dataclass(frozen=True)
class SourceRouteResolution:
    """Trusted resolver output; never decoded from the incoming request."""
    route: SourceRoute
    record_key_bytes: bytes
    executed_request_digest: str
    context_bytes: bytes
    caller_identity: str
    valid_for_microseconds: int


@dataclass(frozen=True)
class BackendRequest:
    method: str
    url: str
    headers: tuple[tuple[str, str], ...]
    body: bytes = b''


@dataclass(frozen=True)
class BackendResponse:
    """External exchange's actual final request, peer and backend observation."""
    request: BackendRequest
    raw: bytes
    peer: str
    generation: str
    backend_identity_digest: str
    tenant: str | None
    status: int = 200
    redirected: bool = False
    proxied: bool = False
    fallback: bool = False


Exchange = Callable[[BackendRequest, float], Awaitable[BackendResponse]]


def json_bytes(value) -> bytes:
    """The HTTP serializer: tuple/str-enum normalization then strict wire parse."""
    if is_dataclass(value):
        value = asdict(value)
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True,
                     separators=(',', ':'), allow_nan=False).encode('utf-8')
    return canonical_json(parse(raw))


def _envelope(value):
    m = parse(json_bytes(value))
    require(type(m) is dict and 'read_result' not in m and 'route_receipt' not in m, 'invalid_envelope')
    for key in ('request_id', 'tool_name', 'summary'):
        require(type(m.get(key)) is str, 'invalid_envelope')
    require(m.get('status') in ('succeeded', 'partial', 'failed'), 'invalid_envelope')
    for key in ('data', 'audit'):
        require(type(m.get(key)) is dict, 'invalid_envelope')
    for key in ('evidence_refs', 'errors'):
        require(type(m.get(key)) is list and all(type(x) is dict for x in m[key]), 'invalid_envelope')
    require(type(m.get('truncated')) is bool and
            (m.get('next_cursor') is None or type(m['next_cursor']) is str) and
            (m.get('correlation_id') is None or type(m['correlation_id']) is str), 'invalid_envelope')
    for error in m['errors']:
        require(set(error) == {'code', 'message', 'details'} and
                error.get('code') in {code.value for code in ErrorCode} and type(error.get('message')) is str and
                type(error.get('details')) is dict, 'invalid_envelope')
    for evidence in m['evidence_refs']:
        require(set(evidence) == {'ref_id', 'source', 'cluster_id', 'namespace', 'service',
                                  'time_range', 'query_digest', 'cursor'}, 'invalid_envelope')
        require(all(type(evidence[k]) is str for k in ('ref_id', 'source', 'cluster_id')) and
                all(v is None or type(v) is str for v in evidence.values()), 'invalid_envelope')
    return m


class SourceExecution:
    """One dispatch's observation, with no global or reusable signing state."""
    def __init__(self, *, route, expected, record_key, exchange, clock, remaining_seconds,
                 local_deadline, tool_name, method, path):
        require(type(route) is SourceRoute and callable(exchange) and callable(clock), 'source_route_unavailable')
        for value in (route.origin, route.peer, route.generation, route.mcp_instance_id,
                      route.audience):
            text(value)
        origin = urlsplit(route.origin)
        require(origin.scheme == 'https' and bool(origin.netloc) and not origin.username
                and not origin.password and not origin.path and not origin.query
                and not origin.fragment, 'route_mismatch')
        require(type(route.authorization) is bytes, 'source_authority_missing')
        self.authorized = parse(route.authorization)
        self.expected = parse(canonical_json(expected))
        validate_request(self.authorized)
        validate_request(self.expected)
        require(self.expected == self.authorized, 'source_authority_mismatch')
        a = self.authorized
        require(a['capability'] == tool_name and a['mcp_method'] == method and
                a['mcp_path'] == path and a['source_generation'] == route.generation and
                a['backend_identity_digest'] == route.backend_identity_digest and
                a['tenant'] == route.tenant, 'route_mismatch')
        require(type(remaining_seconds) in (int, float) and math.isfinite(remaining_seconds)
                and 0 < remaining_seconds <= 12, 'budget_exhausted')
        self.route, self.exchange, self.clock = route, exchange, clock
        from aiops.contracts.observability_records import key_fields
        self.record_key = key_fields(parse(canonical_json(record_key)))
        require(self.record_key["request_id"] == a["request_id"] and self.record_key["phase"] == a["phase"])
        self.started = clock()
        require(type(self.started) in (int, float) and math.isfinite(self.started), 'invalid_clock')
        require(type(local_deadline) in (int, float) and math.isfinite(local_deadline)
                and self.started < local_deadline, 'budget_exhausted')
        self.deadline = min(self.started + remaining_seconds, local_deadline)
        self.last_clock = self.started
        self.observed_digest = None
        self.sent = False
        self.first_failure = None
        self.backend_http_status = None

    def remaining(self):
        now = self.clock()
        require(type(now) in (int, float) and math.isfinite(now) and now >= self.last_clock,
                'invalid_clock')
        self.last_clock = now
        remaining = self.deadline - now
        require(remaining > 0, 'budget_exhausted')
        return remaining

    def describe(self, request, metadata):
        """Describe actual raw method/URL/headers/body, plus facade projection."""
        require(type(request) is BackendRequest and type(request.body) is bytes, 'request_mismatch')
        url = urlsplit(request.url)
        require(url.scheme + '://' + url.netloc == self.route.origin and not url.fragment
                and not url.username and not url.password, 'route_mismatch')
        require(re.search(r'%(?![0-9a-fA-F]{2})', url.query) is None, 'request_mismatch')
        pairs = parse_qsl(url.query, keep_blank_values=True, strict_parsing=True,
                          encoding='utf-8', errors='strict')
        require(len(dict(pairs)) == len(pairs), 'request_mismatch')
        require(type(request.headers) is tuple and
                all(type(k) is str and type(v) is str and k == k.lower()
                    for k, v in request.headers), 'request_mismatch')
        headers = dict(request.headers)
        require(len(headers) == len(request.headers), 'request_mismatch')
        actual = dict(metadata, backend_request=dict(method=request.method, path=url.path,
                      query_parameters=dict(pairs), body_sha256=hashlib.sha256(request.body).hexdigest(),
                      result_headers=headers))
        validate_request(actual)
        require(actual == self.expected, 'request_mismatch')
        return digest(actual)

    async def execute(self, request, metadata):
        try:
            require(not self.sent, 'execution_reused')
            self.describe(request, metadata)
            budget = self.remaining()
            self.sent = True
            response = await asyncio.wait_for(self.exchange(request, budget), timeout=budget)
            if type(response) is BackendResponse and type(response.status) is int and 100 <= response.status <= 599:
                self.backend_http_status = response.status
            require(type(response) is BackendResponse and type(response.raw) is bytes and
                    len(response.raw) <= MAX_BYTES, 'backend_response_invalid')
            require(response.redirected is False and response.proxied is False and
                    response.fallback is False and response.peer == self.route.peer and
                    response.generation == self.route.generation and
                    response.backend_identity_digest == self.route.backend_identity_digest and
                    response.tenant == self.route.tenant, 'route_mismatch')
            observed = self.describe(response.request, metadata)
            self.remaining()
            self.observed_digest = observed
            return response
        except Exception as exc:
            self.first_failure = self.first_failure or failure_diagnostic(exc, 'source_execute')
            raise

    def seal(self, envelope, failure):
        require(self.observed_digest is not None, 'execution_unproven')
        self.remaining()
        try:
            m = _envelope(envelope)
        except (ValueError, TypeError, OverflowError) as exc:
            self.first_failure = self.first_failure or failure_diagnostic(exc, 'seal_envelope')
            m = _envelope(failure('invalid_final_envelope'))
        require(m['request_id'] == self.authorized['request_id'] and
                m['tool_name'] == self.authorized['capability'], 'response_mismatch')
        limit = self.authorized['projection']['max_bytes']
        require(type(limit) is int and 4096 <= limit <= MAX_BYTES, 'wire_limit_invalid')
        # Trim/serialize the final envelope before binding its actual canonical bytes.
        if m['status'] == 'failed':
            return canonical_json(m)
        if len(canonical_json(m)) > limit - 2048:
            self.first_failure = self.first_failure or {'stage': 'seal_limit', 'error_class': 'limit_rejected',
                'code': 'final_wire_limit', 'http_status': self.backend_http_status, 'frames': []}
            return canonical_json(_envelope(failure('final_wire_limit')))
        result = dict(version=2,record_key=self.record_key,expected_digest=self.observed_digest,payload_digest=digest(m))
        wire = canonical_json(dict(m,read_result=result))
        require(len(wire) <= limit,'final_wire_limit')
        self.remaining()
        return wire
