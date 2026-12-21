"""Bounded wire codec and ExecutedRequestV2; no transport or clock access."""
from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from fractions import Fraction

MAX_BYTES = 256 * 1024


class Invalid(ValueError):
    pass


def require(ok, reason='invalid_schema'):
    if not ok:
        raise Invalid(reason)


def fields(value, names):
    require(type(value) is dict and set(value) == set(names.split()))
    return value


def text(value):
    require(type(value) is str and 0 < len(value) <= 4096 and
            not any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in value))
    return value


def integer(value, minimum=0):
    require(type(value) is int and minimum <= value <= 9007199254740991)
    return value


def sha(value):
    require(type(value) is str and re.fullmatch('[0-9a-f]{64}', value) is not None)
    return value


def instant(value):
    """Exact UTC seconds; arbitrary decimal precision is retained, never rounded."""
    text(value)
    require(len(value) <= 128, 'invalid_time')
    match = re.fullmatch(r'(\d{4}-\d\d-\d\d)T(\d\d:\d\d:\d\d)(\.\d+)?(Z|[+-]\d\d:\d\d)', value)
    require(match is not None, 'invalid_time')
    require(match[4] == 'Z' or (int(match[4][1:3]) <= 23 and int(match[4][4:]) <= 59), 'invalid_time')
    try:
        base = datetime.fromisoformat(match[1] + 'T' + match[2] + match[4].replace('Z', '+00:00'))
        # Reject offset >=24h and invalid calendar/clock values via datetime.
        utc = base.astimezone(timezone.utc)
        epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
        seconds = (utc - epoch).days * 86400 + (utc - epoch).seconds
        fraction = (match[3] or '.0')[1:]
        return Fraction(seconds) + Fraction(int(fraction), 10 ** len(fraction))
    except (ValueError, OverflowError):
        raise Invalid('invalid_time') from None


def canonical_time(value):
    instant(value)
    match = re.fullmatch(r'(.*?)(\.\d+)?Z', value)
    require(match is not None, 'noncanonical_time')
    fraction = (match[2] or '').rstrip('0').rstrip('.')
    require(value == match[1] + fraction + 'Z', 'noncanonical_time')
    return value


def _walk(value, depth=1):
    require(depth <= 16, 'input_too_deep')
    if type(value) is dict:
        for key, item in value.items():
            text(key)
            _walk(item, depth + 1)
    elif type(value) is list:
        for item in value:
            _walk(item, depth + 1)
    elif type(value) is str:
        # Envelope strings may exceed identifier lengths, within the wire cap.
        require(not any(0xD800 <= ord(c) <= 0xDFFF for c in value))
    elif type(value) is int:
        require(abs(value) <= 9007199254740991)
    elif type(value) is float:
        require(math.isfinite(value) and abs(value) <= 9007199254740991, 'ambiguous_number')
    else:
        require(value is None or type(value) is bool)


def canonical_json(value):
    _walk(value)
    try:
        result = json.dumps(value, sort_keys=True, ensure_ascii=False,
                            separators=(',', ':'), allow_nan=False).encode('utf-8')
    except (ValueError, UnicodeError, TypeError):
        raise Invalid('invalid_json') from None
    require(len(result) <= MAX_BYTES, 'input_too_large')
    return result


def digest(value):
    return hashlib.sha256(canonical_json(value)).hexdigest()


def _lossless_float(token):
    """Preserve decimal token semantics across the project's canonical float."""
    try:
        exact = Decimal(token)
        value = float(token)
        require(math.isfinite(value) and
                Decimal(json.dumps(value, allow_nan=False)) == exact, 'ambiguous_number')
        return value
    except (InvalidOperation, OverflowError):
        raise Invalid('ambiguous_number') from None


def parse(raw):
    require(type(raw) in (bytes, str), 'invalid_json')
    try:
        data = raw.encode('utf-8') if type(raw) is str else raw
        require(len(data) <= MAX_BYTES, 'input_too_large')
        def pairs(items):
            result = {}
            for key, value in items:
                require(key not in result, 'duplicate_key')
                result[key] = value
            return result
        value = json.loads(data.decode('utf-8'), object_pairs_hook=pairs, parse_float=_lossless_float,
                           parse_constant=lambda _: require(False, 'ambiguous_number'))
        canonical_json(value)
        return value
    except (UnicodeError, ValueError, RecursionError) as exc:
        if isinstance(exc, Invalid):
            raise
        raise Invalid('invalid_json') from None


def window_digest(start, end):
    canonical_time(start)
    canonical_time(end)
    require(instant(start) < instant(end), 'invalid_window')
    return digest({'start': start, 'end': end})


def validate_request(r):
    fields(r, 'request_spec_version request_id phase capability capability_version mcp_method mcp_path source_generation backend_identity_digest target_digest tenant backend_request query_text start end step_seconds limit direction mode projection ownership_digest')
    require(type(r['request_spec_version']) is int and r['request_spec_version'] == 2)
    for key in ('request_id', 'capability', 'capability_version', 'mcp_path', 'source_generation', 'query_text', 'mode'):
        text(r[key])
    require(r['phase'] in ('ownership', 'main') and r['mcp_method'] in ('GET', 'POST'))
    for key in ('backend_identity_digest', 'target_digest'):
        sha(r[key])
    if r['tenant'] is not None:
        text(r['tenant'])
    for key in ('start', 'end'):
        canonical_time(r[key])
    require(instant(r['start']) < instant(r['end']), 'invalid_window')
    if r['step_seconds'] is not None:
        require(type(r['step_seconds']) is str and re.fullmatch(r'(0|[1-9]\d*)(\.\d*[1-9])?', r['step_seconds']) is not None)
        require(Decimal(r['step_seconds']) > 0)
    if r['limit'] is not None:
        integer(r['limit'], 1)
    require(r['direction'] in (None, 'forward', 'backward'))
    if r['phase'] == 'ownership':
        require(r['ownership_digest'] is None, 'phase_mismatch')
    else:
        sha(r['ownership_digest'])
    p = fields(r['projection'], 'max_series max_lines sample_size cursor max_bytes')
    for key in ('max_series', 'max_lines', 'sample_size', 'max_bytes'):
        if p[key] is not None:
            integer(p[key], 1)
    if p['cursor'] is not None:
        text(p['cursor'])
    b = fields(r['backend_request'], 'method path query_parameters body_sha256 result_headers')
    require(b['method'] == 'GET' and type(b['path']) is str)
    require(b['path'].endswith(('/api/v1/query_range', '/loki/api/v1/query_range')) and
            b['path'].startswith('/') and not any(c in b['path'] for c in ('?', '#', '%', '..')), 'route_mismatch')
    require(b['body_sha256'] == hashlib.sha256(b'').hexdigest(), 'request_mismatch')
    q = b['query_parameters']
    require(type(q) is dict and set(q) <= {'query', 'start', 'end', 'step', 'limit', 'direction', 'timeout'}, 'request_mismatch')
    require({'query', 'start', 'end'} <= set(q), 'request_mismatch')
    for key, value in q.items():
        text(value)
    require(q['query'] == r['query_text'], 'request_mismatch')
    loki = b['path'].endswith('/loki/api/v1/query_range')
    for key in ('start', 'end'):
        value = q[key]
        if loki:
            require(re.fullmatch(r'\d+', value) is not None, 'request_mismatch')
            # Integer nanoseconds: no decimal arithmetic / truncation.
            seconds = Decimal((0, tuple(map(int, value)), -9))
        else:
            require(re.fullmatch(r'-?(0|[1-9]\d*)(\.\d+)?', value) is not None, 'request_mismatch')
            seconds = Decimal(value)
        require(seconds == instant(r[key]), 'request_mismatch')
    if loki:
        require(set(q) <= {'query', 'start', 'end', 'limit', 'direction'} and
                q.get('limit') == str(r['limit']) and q.get('direction') == r['direction'] and
                r['step_seconds'] is None, 'request_mismatch')
    else:
        require(q.get('step') == r['step_seconds'] and r['limit'] is None and r['direction'] is None,
                'request_mismatch')
    headers = b['result_headers']
    require(type(headers) is dict and set(headers) <= {'accept', 'x-scope-orgid'}, 'request_mismatch')
    require(headers.get('accept') == 'application/json' and headers.get('x-scope-orgid') == r['tenant'], 'request_mismatch')
    return digest(r)
