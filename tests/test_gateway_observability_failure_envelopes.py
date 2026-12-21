"""V1 public failure consumption: fixed deployment owners, synthetic external I/O."""
import json
from dataclasses import replace

import pytest
from observability_read_fixtures import v2_scene
from test_gateway_tool_read_phases import no_delivery
from test_observability_source_record_chain import chain_state
from tool_access_fixtures import change, rows

from aiops.contracts.observability_source import canonical_json, digest
from aiops.contracts.observability_transport import decode_source_transport
from apps import observability_http
from apps.aiops_k8s_gateway.observability_read_authority import read_result
from apps.aiops_k8s_gateway.tool_access import ToolAccessError

SENTINEL = 'PRIVATE-response-text-must-not-escape'
CODES = ('invalid_request', 'query_rejected', 'timeout', 'backend_unavailable',
         'execution_failed', 'query_cost_exceeded')


def failed(request, codes=('backend_unavailable',)):
    return {'request_id': request['request_id'], 'tool_name': request['capability'],
                'status': 'failed', 'summary': SENTINEL, 'correlation_id': request['request_id'],
                'data': {'private': SENTINEL}, 'evidence_refs': [], 'audit': {'private': SENTINEL},
                'truncated': False, 'next_cursor': None,
                'errors': [{'code': code, 'message': SENTINEL, 'details': {'private': SENTINEL}} for code in codes]}


def reply(f, phase='ownership', codes=('backend_unavailable',), mutate=None, transport=None):
    exchange = f.transport.exchange
    def replaced(**kw):
        response = exchange(**kw)
        request = decode_source_transport(kw['body']).expected_request
        if request['phase'] != phase:
            return response
        envelope = failed(request, codes)
        if mutate:
            mutate(envelope)
        raw = canonical_json(envelope)
        response = replace(response, raw=raw, content_length=str(len(raw)),
                           headers=(('content-type', 'application/json'), ('content-length', str(len(raw)))))
        return replace(response, **(transport or {}))
    f.transport.exchange = replaced


def denied(f, code='integration_unavailable', phases=1):
    with pytest.raises(ToolAccessError) as error:
        f.record_invoke()
    assert error.value.code == code
    if code == 'integration_unavailable':
        assert error.value.gap == 'invalid_response'
    assert SENTINEL not in str(error.value)
    no_delivery(f)
    calls = [r for r in rows(f, 'tool_calls') if r['tool_revision'].startswith('query_')]
    assert len(calls) == 1 and calls[0]['state'] == 'failed'
    assert len(f.mcp_calls) == len(f.backend_calls) == phases
    assert len(rows(f, 'observability_read_phase_lookups')) == phases
    assert len(rows(f, 'observability_read_ownership')) == phases - 1
    audit = rows(f, 'admin_audit')
    assert SENTINEL not in json.dumps(audit)
    assert not any(r['action'] == 'tool_call_pending' for r in audit)
    return {r['action']: json.loads(r['after_json']) for r in audit
            if r['action'] in ('observability_read_denied', 'tool_call_denied')}


def test_real_producer_http503_keeps_safe_failure_code(tmp_path, monkeypatch):
    f = chain_state(tmp_path, monkeypatch)
    factory = observability_http.make_handler
    def handler(**kw):
        exchange = kw['exchange']
        async def unavailable(request, remaining):
            return replace(await exchange(request, remaining), status=503)
        return factory(**{**kw, 'exchange': unavailable})
    monkeypatch.setattr(observability_http, 'make_handler', handler)
    audit = denied(f)
    wire = json.loads(f.wires[0])
    assert wire['status'] == 'failed' and 'read_result' not in wire
    assert wire['errors'][0]['code'] == 'backend_unavailable'
    for value in audit.values():
        assert value['diagnostic'] == {'stage': 'ownership_response_parse',
            'predicate': 'mcp_failure_backend_unavailable', 'field': 'errors'}
    assert set(audit) == {'observability_read_denied', 'tool_call_denied'}


@pytest.mark.parametrize('codes', [(c,) for c in CODES] + [CODES, ('timeout', 'timeout')])
def test_public_parser_exposes_only_validated_codes(codes):
    from apps.aiops_k8s_gateway.observability_read_authority import (
        ObservabilityReadFailure,
    )
    s = v2_scene()
    envelope = failed(s['request'], codes)
    if len(codes) == 1:
        envelope['audit']['error_code'] = codes[0]
        envelope['correlation_id'] = None
    with pytest.raises(ObservabilityReadFailure) as error:
        read_result(canonical_json(envelope), key=s['key'], request=s['request'])
    assert error.value.codes == codes
    assert SENTINEL not in str(error.value) + repr(vars(error.value))


@pytest.mark.parametrize('path,value', [
    ('request_id', 'other'), ('tool_name', 'query_logs'), ('correlation_id', 'other'),
    ('status', 'unknown'), ('read_result', {}), ('summary', None), ('data', []),
    ('evidence_refs', {}), ('evidence_refs', [{}]), ('audit', []), ('truncated', 1),
    ('next_cursor', 1), ('errors', []), ('errors', {}), ('errors', [None]),
    ('errors.0.code', 'unknown-' + SENTINEL), ('errors.0.code', []),
    ('errors.0.message', 1), ('errors.0.details', []), ('errors.0.extra', SENTINEL),
    ('errors', [{'code': 'timeout', 'message': '', 'details': {}},
                {'code': 'timeout', 'message': '', 'details': []}]),
    ('audit.error_code', 'timeout'), ('audit.error_code', None), ('audit.error_code', []),
])
def test_public_parser_rejects_malformed_failure(path, value):
    from apps.aiops_k8s_gateway.observability_read_authority import (
        ObservabilityReadFailure,
    )
    s = v2_scene(); envelope = failed(s['request'])
    keys = path.split('.'); target = envelope
    for key in keys[:-1]:
        target = target[int(key)] if isinstance(target, list) else target[key]
    target[keys[-1]] = value
    with pytest.raises((ValueError, KeyError, TypeError)) as error:
        read_result(canonical_json(envelope), key=s['key'], request=s['request'])
    assert not isinstance(error.value, ObservabilityReadFailure)


@pytest.mark.parametrize('raw', [b'{} ', b'{"a":1,"a":1}', b'{"a":NaN}', b'[]',
                                b'[' * 18 + b'0' + b']' * 18, b' ' * 65537, 'not-bytes'])
def test_public_parser_rejects_invalid_wire(raw):
    from apps.aiops_k8s_gateway.observability_read_authority import (
        ObservabilityReadFailure,
    )
    s = v2_scene()
    with pytest.raises((ValueError, KeyError, TypeError)) as error:
        read_result(raw, key=s['key'], request=s['request'])
    assert not isinstance(error.value, ObservabilityReadFailure)


@pytest.mark.parametrize('phase,tool,codes,predicate', [
    ('ownership', 'query_metrics', ('backend_unavailable',), 'mcp_failure_backend_unavailable'),
    ('main', 'query_metrics', ('execution_failed',), 'mcp_failure_execution_failed'),
    ('main', 'query_logs', ('query_cost_exceeded',), 'mcp_failure_query_cost_exceeded'),
    ('ownership', 'query_metrics', ('timeout', 'timeout'), 'mcp_failure_multiple'),
    ('ownership', 'query_metrics', CODES, 'mcp_failure_multiple'),
    ('ownership', 'query_metrics', ('timeout', 'unknown-' + SENTINEL), 'invalid_schema'),
])
def test_chain_fixed_diagnostic_and_no_delivery(tmp_path, monkeypatch, phase, tool, codes, predicate):
    f = chain_state(tmp_path, monkeypatch)
    original = f.record_invoke
    f.record_invoke = lambda: original(tool)
    reply(f, phase, codes)
    audit = denied(f, phases=1 if phase == 'ownership' else 2)
    assert set(audit) == {'observability_read_denied', 'tool_call_denied'}
    for value in audit.values():
        assert value['diagnostic'] == {'stage': phase + '_response_parse', 'predicate': predicate,
                                           'field': 'errors' if predicate.startswith('mcp_failure_') else None}


@pytest.mark.parametrize('mutate', [lambda e: e['audit'].update(error_code='timeout'),
                                   lambda e: e.update(request_id=SENTINEL),
                                   lambda e: e.pop('errors'),
                                   lambda e: (e['errors'].append({'code': 'timeout', 'message': '', 'details': {}}),
                                              e['audit'].update(error_code='backend_unavailable'))])
def test_conflict_or_mismatch_is_never_failure_classification(tmp_path, monkeypatch, mutate):
    f = chain_state(tmp_path, monkeypatch); reply(f, mutate=mutate)
    audit = denied(f)
    assert all(not v['diagnostic']['predicate'].startswith('mcp_failure_') for v in audit.values())


def test_denial_audit_failure_keeps_audit_unavailable(tmp_path, monkeypatch):
    f = chain_state(tmp_path, monkeypatch); reply(f)
    change(f, "CREATE TRIGGER reject_failure_audit BEFORE INSERT ON admin_audit "
              "WHEN NEW.action='observability_read_denied' "
              "BEGIN SELECT RAISE(ABORT,'controlled audit failure'); END")
    audit = denied(f, code='audit_unavailable')
    assert 'observability_read_denied' not in audit


@pytest.mark.parametrize('transport', [{'peer': 'other-peer'}, {'content_length': '1'},
                                      {'actual_body': b'other-request'}])
def test_failed_envelope_cannot_bypass_transport_identity_or_framing(tmp_path, monkeypatch, transport):
    f = chain_state(tmp_path, monkeypatch); reply(f, transport=transport)
    with pytest.raises(ToolAccessError) as error:
        f.record_invoke()
    assert error.value.code == 'integration_unavailable'
    no_delivery(f)
    audit = json.dumps(rows(f, 'admin_audit'))
    assert 'mcp_failure_' not in audit and SENTINEL not in audit
    assert not rows(f, 'observability_read_ownership') and len(f.mcp_calls) == 1


@pytest.mark.parametrize('status', ['succeeded', 'partial'])
def test_success_requires_complete_bound_read_result(status):
    s = v2_scene(); envelope = failed(s['request'])
    envelope.update(status=status, errors=[])
    proof = {'version': 2, 'record_key': s['key'], 'expected_digest': digest(s['request']),
                 'payload_digest': digest(envelope)}
    wire = {**envelope, 'read_result': proof}
    assert read_result(canonical_json(wire), key=s['key'], request=s['request']) == envelope
    for bad in [envelope, {**wire, 'summary': 'tampered'},
                *[{**wire, 'read_result': {**proof, name: value}} for name, value in
                  [('version', 1), ('record_key', {}), ('expected_digest', '0' * 64), ('payload_digest', '0' * 64)]]]:
        with pytest.raises((ValueError, KeyError, TypeError)):
            read_result(canonical_json(bad), key=s['key'], request=s['request'])
