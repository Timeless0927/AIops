"""Independent phase-record lookup contract; decoding never grants authority."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, asdict
from urllib.parse import urlsplit
from .observability_source import fields, require, sha, text, instant, validate_request

MEDIA_TYPE = 'application/vnd.aiops.source-record-lookup.v2+json'
PATH = '/internal/observability/source-records/resolve'
MAX_LOOKUP, MAX_RECORD = 16384, 524288


def _walk(value, depth=0):
    require(depth <= 16, 'input_too_deep')
    if type(value) is dict:
        for k, v in value.items():
            require(type(k) is str); _walk(k, depth+1); _walk(v, depth+1)
    elif type(value) is list:
        for v in value: _walk(v, depth+1)
    elif type(value) is str:
        require(not any(0xD800 <= ord(c) <= 0xDFFF for c in value))
    elif type(value) is int:
        require(abs(value) <= 9007199254740991)
    else:
        require(value is None or type(value) is bool, 'ambiguous_number')


def record_bytes(value, *, limit=MAX_RECORD):
    _walk(value)
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()
    require(0 < len(raw) <= limit, 'record_too_large')
    return raw


def record_value(raw, *, limit=MAX_RECORD):
    require(type(raw) is bytes and 0 < len(raw) <= limit)
    def pairs(items):
        out = {}
        for k, v in items:
            require(k not in out, 'duplicate_key'); out[k] = v
        return out
    def bad(value):
        raise ValueError('ambiguous_number')
    value = json.loads(raw.decode('utf-8'), object_pairs_hook=pairs, parse_float=bad, parse_constant=bad)
    require(record_bytes(value, limit=limit) == raw, 'noncanonical_record')
    return value


def record_digest(value):
    return hashlib.sha256(record_bytes(value)).hexdigest()


def key_fields(value):
    fields(value, 'authenticated_gateway gateway_startup_id request_id phase')
    require(value['phase'] in ('ownership', 'main'), 'phase_mismatch')
    for v in value.values():
        text(v); require(len(v.encode()) <= 1024)
    return value


def lookup_value(raw):
    v = record_value(raw, limit=MAX_LOOKUP)
    fields(v, 'version record_key expected_digest lookup_id remaining_microseconds')
    require(type(v['version']) is int and v['version'] == 2)
    key_fields(v['record_key']); sha(v['expected_digest'])
    text(v['lookup_id']); require(len(v['lookup_id'].encode()) <= 1024)
    require(type(v['remaining_microseconds']) is int and 1 <= v['remaining_microseconds'] <= 12000000)
    return v


def response_value(raw):
    v = record_value(raw)
    fields(v, 'version lookup_request_digest lookup_id record_digest record valid_for_microseconds')
    require(type(v['version']) is int and v['version'] == 2)
    sha(v['lookup_request_digest']); sha(v['record_digest']); text(v['lookup_id'])
    require(type(v['valid_for_microseconds']) is int and 1 <= v['valid_for_microseconds'] <= 12000000)
    validate_record(v['record'])
    require(record_digest(v['record']) == v['record_digest'], 'record_corrupt')
    return v


def framing(headers, length, *, maximum):
    require(type(headers) is tuple)
    grouped = {}
    for k, v in headers:
        require(type(k) is str and type(v) is str and '\r' not in v and '\n' not in v)
        grouped.setdefault(k.lower(), []).append(v)
    require(not any(k in grouped for k in ('transfer-encoding','content-encoding')), 'invalid_framing')
    require(grouped.get('content-type') == [MEDIA_TYPE] and
            grouped.get('content-length') == [str(length)] and 0 < length <= maximum, 'invalid_framing')
    return grouped


@dataclass(frozen=True)
class RecordPeer:
    identity: str
    profile_id: str
    profile_revision: str


@dataclass(frozen=True)
class RecordProfile:
    """Explicit operator-approved mapping; no environment/default discovery."""
    profile_id: str
    revision: str
    gateway_identity: str
    gateway_peer: str
    gateway_peer_profile_id: str
    gateway_peer_profile_revision: str
    mcp_identity: str
    mcp_peer: str
    mcp_peer_profile_id: str
    mcp_peer_profile_revision: str
    integration_id: str
    capability: str
    source_generation: str
    backend_identity_digest: str
    route_digest: str
    origin: str
    backend_peer: str
    tenant: str | None
    mcp_instance_id: str
    audience: str
    not_after: str
    clock_error_microseconds: int

    def data(self):
        value = asdict(self)
        for k, v in value.items():
            if k not in ('clock_error_microseconds', 'tenant'): text(v)
        if self.tenant is not None: text(self.tenant)
        sha(self.backend_identity_digest); sha(self.route_digest); instant(self.not_after)
        origin = urlsplit(self.origin)
        require(origin.scheme == 'https' and origin.netloc and not origin.username and not origin.password and
                not origin.path and not origin.query and not origin.fragment and
                self.origin == 'https://' + origin.netloc, 'record_profile_invalid')
        require(type(self.clock_error_microseconds) is int and 0 <= self.clock_error_microseconds <= 1000000)
        return value


@dataclass(frozen=True)
class LookupProfile:
    endpoint: str
    profile_id: str
    revision: str
    gateway_peer: str
    mcp_identity: str
    audience: str


@dataclass(frozen=True)
class LookupAuthentication:
    headers: tuple[tuple[str, str], ...]
    identity: str
    audience: str
    profile_id: str
    profile_revision: str
    valid_until_monotonic: float


@dataclass(frozen=True)
class LookupResponse:
    raw: bytes
    status: int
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


def validate_binding(value, *, nested=False):
    fields(value, 'integration_id integration_revision verification_id verification_digest capability '
           'capability_version mcp_endpoint_digest mcp_method mcp_path ownership_source')
    for k in ('verification_digest', 'mcp_endpoint_digest'): sha(value[k])
    for k in ('integration_id', 'integration_revision', 'verification_id', 'capability',
              'capability_version', 'mcp_path'): text(value[k])
    require(value['mcp_method'] == 'POST' and value['mcp_path'].startswith('/'))
    require(value['capability'] in ('query_metrics', 'query_logs'))
    if value['capability'] == 'query_logs':
        require(not nested and type(value['ownership_source']) is dict)
        validate_binding(value['ownership_source'], nested=True)
        require(value['ownership_source']['capability'] == 'query_metrics')
    else:
        require(value['ownership_source'] is None)
    return value


def validate_ownership(value):
    fields(value, 'digest request_digest response_digest pods reused gaps')
    for k in ('digest', 'request_digest', 'response_digest'): sha(value[k])
    for k in ('pods', 'reused', 'gaps'):
        v = value[k]
        require(type(v) is list and len(v) <= 50 and v == sorted(set(v)))
        for item in v: text(item)
    require(not set(value['pods']) & set(value['reused']))
    require(set(value['gaps']) <= {'owner_unresolved', 'name_reused'})
    require(value['digest'] == record_digest({k:v for k,v in value.items() if k != 'digest'}))
    return value


def validate_record(record):
    fields(record, 'version record_key call_id binding read_scope context expected_request '
           'record_profile credential_identity b_authorization ownership expires_at')
    require(type(record['version']) is int and record['version'] == 2)
    key = key_fields(record['record_key']); sha(record['credential_identity']); text(record['call_id'])
    binding = validate_binding(record['binding'])
    scope = fields(record['read_scope'], 'arguments anchor spec target')
    require(type(scope['arguments']) is dict and type(scope['anchor']) is dict)
    spec = fields(scope['spec'], 'tool_revision arguments_digest namespace deployment_uid deployment_name '
                  'deployment_created_at binding_fingerprint anchor_digest window_start window_end '
                  'expected_owner_query_digest phase_windows')
    for k in ('arguments_digest','binding_fingerprint','anchor_digest','expected_owner_query_digest'): sha(spec[k])
    for k in ('tool_revision','namespace','deployment_uid','deployment_name'): text(spec[k])
    for k in ('deployment_created_at','window_start','window_end'): instant(spec[k])
    require(instant(spec['window_start']) < instant(spec['window_end']))
    windows = fields(spec['phase_windows'], 'ownership main')
    for w in windows.values():
        require(type(w) is list and len(w) == 2)
        require(instant(w[0]) < instant(w[1]))
    from .observability_transport import _context
    _context(record['context'])
    request = record['expected_request']; validate_request(request)
    profile = RecordProfile(**record['record_profile']).data()
    context = record['context']
    require(context['target'] == scope['target'] and key['gateway_startup_id'] == context['gateway_startup_id'])
    require(key['authenticated_gateway'] == profile['gateway_identity'])
    require(request['request_id'] == key['request_id'] and request['phase'] == key['phase'])
    for k in ('integration_id','integration_revision','verification_id','verification_digest'):
        require(binding[k] == context[k], 'record_binding_mismatch')
    for k in ('capability','capability_version','mcp_method','mcp_path'):
        require(binding[k] == request[k], 'record_binding_mismatch')
    for k in ('integration_id','capability'): require(profile[k] == binding[k])
    for k in ('source_generation','backend_identity_digest','tenant'): require(profile[k] == request[k])
    require(profile['audience'] == context['gateway_audience'])
    require(profile['route_digest'] == record_digest(dict(mcp_endpoint_digest=binding['mcp_endpoint_digest'],
            mcp_method=binding['mcp_method'],mcp_path=binding['mcp_path'])))
    from .observability_source import digest
    require(digest(scope['arguments']) == spec['arguments_digest'] and digest(scope['anchor']) == spec['anchor_digest'])
    require(request['target_digest'] == digest(dict(target=scope['target'],anchor_digest=spec['anchor_digest'])))
    require([request['start'],request['end']] == windows[key['phase']])
    if key['phase'] == 'ownership':
        require(record['ownership'] is None and digest(request['query_text']) == spec['expected_owner_query_digest'])
    else:
        validate_ownership(record['ownership'])
        require(record['ownership']['digest'] == request['ownership_digest'])
    auth = fields(record['b_authorization'], 'audit_ref actor authorized_at')
    require(type(auth['audit_ref']) is int and auth['audit_ref'] > 0); text(auth['actor']); instant(auth['authorized_at'])
    require(instant(auth['authorized_at']) < instant(record['expires_at']) <= instant(profile['not_after']))
    record_bytes(record)
    return record
