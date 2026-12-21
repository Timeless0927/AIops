"""Bounded source wire values shared by Gateway and the MCP HTTP boundary.

Decoding proves structure and preserves bytes; it never supplies authority.
"""
from __future__ import annotations

import json
from dataclasses import dataclass

from .observability_source import canonical_json, fields, parse, require, sha, validate_request

MEDIA_TYPE = 'application/vnd.aiops.source-transport.v2+json'
MAX_WIRE = 524288
MAX_RESPONSE = 65536
MAX_EXPECTED = 65536
MAX_CONTEXT = 16384
SOURCE_MARKERS = frozenset(('source_request', 'remaining_seconds', 'source_transport_version',
    'permit_encoding', 'permit_b64', 'record_key', 'route_receipt', 'read_result', 'expected_request', 'context', 'remaining_microseconds'))


@dataclass(frozen=True)
class SourceTransportV2:
    record_key_bytes: bytes
    request_bytes: bytes
    context_bytes: bytes
    remaining_microseconds: int

    @property
    def record_key(self):
        return parse(self.record_key_bytes)

    @property
    def expected_request(self):
        return parse(self.request_bytes)

    @property
    def context(self):
        return parse(self.context_bytes)


def _dump(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False,
                      separators=(',', ':'), allow_nan=False).encode('utf-8')


def _walk(value, depth=0):
    require(depth <= 16, 'input_too_deep')
    if type(value) is dict:
        for key, child in value.items():
            require(type(key) is str)
            _walk(key, depth + 1)
            _walk(child, depth + 1)
    elif type(value) is list:
        for child in value:
            _walk(child, depth + 1)
    elif type(value) is str:
        require(not any(0xD800 <= ord(c) <= 0xDFFF for c in value))
    elif type(value) is int:
        require(abs(value) <= 9007199254740991)
    else:
        require(value is None or type(value) is bool, 'ambiguous_number')


def _text(value, maximum=1024):
    require(type(value) is str and 0 < len(value.encode('utf-8')) <= maximum)
    require(not any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in value))


def _context(value):
    fields(value, 'integration_id integration_revision verification_id verification_digest '
        'tool_context_digest gateway_startup_id '
        'gateway_audience target')
    hashes = ('verification_digest', 'tool_context_digest')
    for key in hashes:
        sha(value[key])
    for key in ('integration_id', 'integration_revision', 'verification_id',
                'gateway_startup_id', 'gateway_audience'):
        _text(value[key])
    target = fields(value['target'], 'resource_type identity')
    identity = fields(target['identity'], 'cluster_id namespace workload_kind workload_name')
    require(target['resource_type'] == 'k8s.deployment@1' and identity['workload_kind'] == 'Deployment')
    for item in identity.values():
        _text(item, 253)
    # The authorized digest includes an anchor held by the trusted record owner.
    # This untrusted wire value cannot establish that association.
    raw = canonical_json(value)
    require(len(raw) <= MAX_CONTEXT, 'input_too_large')
    return raw


def decode_source_transport(raw: bytes) -> SourceTransportV2:
    require(type(raw) is bytes and 0 < len(raw) <= MAX_WIRE, 'input_too_large')
    def pairs(items):
        result = {}
        for key, value in items:
            require(key not in result, 'duplicate_key')
            result[key] = value
        return result
    def integer(token):
        require(len(token.lstrip('-')) <= 16, 'ambiguous_number')
        return int(token)
    def invalid(_):
        raise ValueError('ambiguous_number')
    try:
        value = json.loads(raw.decode('utf-8'), object_pairs_hook=pairs,
            parse_int=integer, parse_float=invalid, parse_constant=invalid)
        _walk(value)
        require(raw == _dump(value), 'noncanonical_wire')
        fields(value, 'source_transport_version record_key expected_request context remaining_microseconds')
        require(type(value['source_transport_version']) is int and value['source_transport_version'] == 2)
        from .observability_records import key_fields
        key = canonical_json(key_fields(value['record_key']))
        expected = value['expected_request']
        validate_request(expected)
        request = canonical_json(expected)
        require(len(request) <= MAX_EXPECTED, 'input_too_large')
        context = _context(value['context'])
        remaining = value['remaining_microseconds']
        require(type(remaining) is int and 1 <= remaining <= 12000000, 'budget_exhausted')
        require(value['record_key']['request_id'] == expected['request_id'] and
                value['record_key']['phase'] == expected['phase'] and
                value['record_key']['gateway_startup_id'] == value['context']['gateway_startup_id'])
        return SourceTransportV2(key, request, context, remaining)
    except (UnicodeError, RecursionError, OverflowError) as exc:
        raise ValueError('invalid_source_transport') from exc


def encode_source_transport(*, record_key, expected_request, context, remaining_microseconds) -> bytes:
    value = dict(source_transport_version=2, record_key=record_key,
        expected_request=expected_request, context=context, remaining_microseconds=remaining_microseconds)
    try:
        _walk(value)
        raw = _dump(value)
        decode_source_transport(raw)
        return raw
    except (UnicodeError, RecursionError, OverflowError) as exc:
        raise ValueError('invalid_source_transport') from exc
