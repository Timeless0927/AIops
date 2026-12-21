"""Window refusal diagnostics through the Reader and its durable audit Interface."""
import json
from decimal import Decimal

import pytest

from apps.aiops_k8s_gateway.observability_reads import ObservationReadError
from tests import observability_read_fixtures
from tests.observability_read_fixtures import END, END_SECONDS, START

observation = observability_read_fixtures.observation


def denied(f):
    return [row for row in f.audit.recent() if row['action'] == 'observability_read_denied']


@pytest.mark.parametrize('phase', ['ownership', 'main'])
@pytest.mark.parametrize('boundary', ['before_start', 'after_end', 'reverse'])
def test_window_first_refusal_is_exact_bounded_and_has_no_retry(observation, phase, boundary):
    f = observation
    beginning = END_SECONDS - (60 if phase == 'ownership' else 3600)
    row = (f.ownership if phase == 'ownership' else f.response)['data']['series'][0]
    first, last = str(beginning), str(END_SECONDS)
    if boundary == 'before_start':
        first = str(beginning - 1) + '.99999999999999999999999999999'
    elif boundary == 'after_end':
        last += '.00000000000000000000000000001'
    else:
        first, last = str(END_SECONDS), str(beginning)
    row.update(sample_count=2, first_value=[first, '123456789.0123'], last_value=[last, '987654321.0123'])
    with pytest.raises(ObservationReadError) as error:
        f.read()
    assert (error.value.code, error.value.gap) == ('integration_unavailable', 'invalid_response')
    records = denied(f)
    assert len(records) == 1
    diag = records[0]['after']['window_rejection']
    assert diag['phase'] == phase and diag['stage'] == 'response_validation'
    assert diag['predicate'] == {'before_start': 'first_before_start', 'after_end': 'last_after_end',
                                 'reverse': 'first_after_last'}[boundary]
    assert diag['series_index'] == 0 and diag['call_id'] == 'read-id1'
    assert records[0]['after']['diagnostic'] == {'stage': 'ownership_response_validation' if phase == 'ownership' else 'metrics_project', 'predicate': diag['predicate'], 'field': 'last_value' if boundary == 'after_end' else 'first_value'}
    assert diag['request_start'] == ('2026-11-01T11:59:00Z' if phase == 'ownership' else START)
    assert diag['request_end'] == END
    assert diag['validation_start'] == str(beginning) and diag['validation_end'] == str(END_SECONDS)
    assert (diag['sample_first'], diag['sample_last']) == (first, last)
    assert diag['unit'] == 'unix_seconds' and diag['encoding'] == 'decimal'
    assert len(diag['expected_request_digest']) == 64
    text = json.dumps(diag)
    assert len(text.encode()) <= 2048
    assert all(secret not in text for secret in ('123456789.0123', '987654321.0123', 'kube-', 'metric'))
    assert len(f.calls) == (1 if phase == 'ownership' else 2)


@pytest.mark.parametrize('endpoint', ['first', 'last'])
@pytest.mark.parametrize('value', ['private-invalid-time', 'NaN', '1e999999999999999999999999', True])
def test_invalid_timestamp_is_stable_and_never_echoed(observation, value, endpoint):
    f = observation
    f.ownership['data']['series'][0][endpoint + '_value'][0] = value
    with pytest.raises(ObservationReadError) as error:
        f.read()
    assert (error.value.code, error.value.gap) == ('integration_unavailable', 'invalid_response')
    diag = denied(f)[0]['after']['window_rejection']
    assert diag['predicate'] == 'invalid_' + endpoint + '_timestamp' and diag['sample_' + endpoint] is None
    assert 'private-invalid-time' not in json.dumps(diag) and 'NaN' not in json.dumps(diag)
    assert '999999999999999999999999' not in json.dumps(diag)
    assert len(f.calls) == 1


def test_oversized_numeric_timestamp_is_not_truncated_into_a_diagnostic(observation):
    f = observation
    original = '9' * 129
    f.ownership['data']['series'][0]['first_value'][0] = original
    with pytest.raises(ObservationReadError):
        f.read()
    diag = denied(f)[0]['after']['window_rejection']
    assert diag['predicate'] == 'first_after_last' and diag['sample_first'] is None
    assert original[:128] not in json.dumps(diag) and len(json.dumps(diag).encode()) <= 2048
    assert len(f.calls) == 1


def test_earlier_sample_value_failure_is_not_mislabeled_as_window(observation):
    f = observation
    row = f.ownership['data']['series'][0]
    row['first_value'][1] = 'private-value-invalid'
    row['last_value'][0] = END_SECONDS + 1
    with pytest.raises(ObservationReadError):
        f.read()
    assert 'window_rejection' not in denied(f)[0]['after']
    assert len(f.calls) == 1


def test_valid_window_does_not_add_rejection_audit(observation):
    f = observation
    assert f.read()['data']['series_count'] == 1
    assert denied(f) == [] and len(f.calls) == 2


@pytest.mark.parametrize('phase', ['ownership', 'main'])
def test_authenticated_response_parse_rejection_preserves_claim_and_no_delivery(observation, phase):
    f = observation
    f.source.receipt_change = lambda _f, req, _raw: (
        {'expected_digest': '0' * 64} if req['phase'] == phase else {})
    with pytest.raises(ObservationReadError) as error:
        f.read()
    assert (error.value.code, error.value.gap) == ('integration_unavailable', 'invalid_response')
    record = denied(f)[0]['after']
    assert record['diagnostic'] == {'stage': phase + '_response_parse', 'predicate': 'read_result_mismatch', 'field': 'read_result'}
    assert 'window_rejection' not in record
    assert len(f.calls) == (1 if phase == 'ownership' else 2)
    with f.source.db.connect() as conn:
        assert conn.execute('SELECT count(*) FROM observability_read_phase_lookups').fetchone()[0] == len(f.calls)
        assert conn.execute('SELECT count(*) FROM tool_fact_payloads').fetchone()[0] == 0


@pytest.mark.parametrize('phase', ['ownership', 'main'])
def test_sample_value_refuses_before_later_window_and_never_leaks(observation, phase):
    f = observation
    row = (f.ownership if phase == 'ownership' else f.response)['data']['series'][0]
    row['first_value'][1] = 'Credential-private-response-value'
    row['last_value'][0] = END_SECONDS + 1
    with pytest.raises(ObservationReadError) as error:
        f.read()
    assert (error.value.code, error.value.gap) == ('integration_unavailable', 'invalid_response')
    record = denied(f)[0]['after']
    assert record['diagnostic'] == {'stage': 'ownership_response_validation' if phase == 'ownership' else 'metrics_project', 'predicate': 'invalid_number', 'field': 'first_value'}
    assert 'window_rejection' not in record
    assert 'Credential-private-response-value' not in json.dumps(denied(f))


def test_raw_log_projection_refusal_never_copies_line_or_label_keys(observation):
    from tests.observability_read_fixtures import logs_envelope

    f = observation
    f.response = logs_envelope()
    f.response['data']['raw_lines'][0].update(line={'Credential-private-line': 'private-value'},
        labels={'Credential-private-label': 'private-value'})
    with pytest.raises(ObservationReadError) as error:
        f.read('query_logs', {'contains': ['private-query']})
    assert (error.value.code, error.value.gap) == ('integration_unavailable', 'invalid_response')
    assert denied(f)[0]['after']['diagnostic'] == {'stage': 'logs_project', 'predicate': 'invalid_line', 'field': 'line'}
    assert 'private-' not in json.dumps(denied(f)) and len(f.calls) == 2


def test_ownership_label_name_refusal_reports_actual_stage(observation):
    f = observation
    row = next(row for row in f.ownership['data']['series'] if row['metric']['aiops_part'] == 'pod_owner')
    row['metric']['pod'] = 'Credential-PRIVATE-invalid-name'
    with pytest.raises(ObservationReadError) as error:
        f.read()
    assert (error.value.code, error.value.gap) == ('invalid_request', None)
    after = denied(f)[0]['after']
    assert 'Credential-PRIVATE' not in json.dumps(after) and len(f.calls) == 1
    with f.source.db.connect() as conn:
        assert conn.execute('SELECT count(*) FROM observability_read_phase_lookups').fetchone()[0] == 1
        assert conn.execute('SELECT count(*) FROM observability_read_ownership').fetchone()[0] == 0
        assert conn.execute('SELECT count(*) FROM tool_fact_payloads').fetchone()[0] == 0
    assert after['diagnostic'] == {'stage': 'ownership_check', 'predicate': 'invalid_name', 'field': None}


def test_window_denial_audit_failure_preserves_fail_closed(observation):
    f = observation
    f.ownership['data']['series'][0]['first_value'][0] = END_SECONDS - 61
    with f.source.db.connect() as conn:
        conn.execute("CREATE TRIGGER fail_window_audit BEFORE INSERT ON admin_audit "
                     "WHEN NEW.action='observability_read_denied' "
                     "BEGIN SELECT RAISE(ABORT,'controlled audit failure'); END")
    with pytest.raises(ObservationReadError) as error:
        f.read()
    assert error.value.code == 'audit_unavailable'
    assert denied(f) == [] and len(f.calls) == 1


def test_first_failing_row_and_predicate_are_preserved(observation):
    f = observation
    rows = f.ownership['data']['series']
    # Row 1 violates both first<start and first>last; row 2 is invalid too.
    rows[1].update(sample_count=2, first_value=[END_SECONDS - 61, '1'],
                   last_value=[END_SECONDS - 62, '1'])
    rows[2]['first_value'][0] = 'private-invalid-time'
    with pytest.raises(ObservationReadError):
        f.read()
    diag = denied(f)[0]['after']['window_rejection']
    assert diag['series_index'] == 1 and diag['predicate'] == 'first_before_start'
    assert len(f.calls) == 1


def test_request_precision_and_actual_comparison_boundary_are_distinct(observation):
    f = observation
    end = '2026-11-01T12:00:00.12345678901234567890123456789+00:00'
    row = f.ownership['data']['series'][0]
    # The canonical numeric token's decimal value is read from verified wire,
    # while a decimal string retains precision beyond the source float codec.
    row.update(sample_count=2, first_value=[1793534339.1234567, '1'],
               last_value=['1793534400.12345678901234567890123456789', '1'])
    with pytest.raises(ObservationReadError):
        f.read(arguments={'metric': 'pod_ready', 'end': end})
    diag = denied(f)[0]['after']['window_rejection']
    assert diag['sample_first'] == '1793534339.1234567'
    assert diag['sample_last'] == '1793534400.12345678901234567890123456789'
    # Existing ownership subtraction uses Decimal's default 28 digit context.
    assert diag['validation_start'] == '1793534340.123456789012345679'
    assert diag['validation_end'] == '1793534400.12345678901234567890123456789'
    assert diag['request_start'] == '2026-11-01T11:59:00.12345678901234567890123456789Z'
    assert diag['request_end'] == '2026-11-01T12:00:00.12345678901234567890123456789Z'


def test_diagnostic_extraction_failure_keeps_original_denial(observation, monkeypatch):
    f = observation
    f.ownership['data']['series'][0]['first_value'][0] = END_SECONDS - 61
    # Fault only the diagnostic decoder; read_result and all validation remain real.
    from apps.aiops_k8s_gateway import observability_read_results

    original = observability_read_results.json.loads

    def unavailable(*args, **kwargs):
        if kwargs.get('parse_float') is Decimal:
            raise ValueError('private-extraction-failure')
        return original(*args, **kwargs)

    monkeypatch.setattr(observability_read_results.json, 'loads', unavailable)
    with pytest.raises(ObservationReadError) as error:
        f.read()
    assert (error.value.code, error.value.gap) == ('integration_unavailable', 'invalid_response')
    assert 'window_rejection' not in denied(f)[0]['after']
    assert 'private-extraction-failure' not in json.dumps(denied(f))
    assert len(f.calls) == 1


@pytest.mark.parametrize('phase', ['ownership', 'main'])
def test_real_record_chain_denial_has_diagnostic_without_delivery(tmp_path, monkeypatch, phase):
    from dataclasses import replace

    import test_observability_source_reader_contract as reader_contract
    from test_observability_source_record_chain import chain_state
    from tool_access_fixtures import rows

    from aiops.contracts.observability_source import canonical_json, parse
    from apps.aiops_k8s_gateway.gateway_audit import GatewayAudit
    from apps.aiops_k8s_gateway.tool_access import ToolAccessError

    f = chain_state(tmp_path, monkeypatch)
    previous_facts = rows(f, 'tool_fact_payloads')
    real_facade = reader_contract.query_metrics

    async def facade_with_window_error(args, runner=None, *, source=None):
        original_exchange = source.exchange

        async def backend(request, remaining):
            response = await original_exchange(request, remaining)
            if source.authorized['phase'] == phase:
                matrix = parse(response.raw)
                matrix['data']['result'][0]['values'][0][0] = END_SECONDS - (61 if phase == 'ownership' else 3601)
                response = replace(response, raw=canonical_json(matrix))
            return response

        source.exchange = backend
        return await real_facade(args, runner=runner, source=source)

    monkeypatch.setattr(reader_contract, 'query_metrics', facade_with_window_error)
    with pytest.raises(ToolAccessError) as error:
        f.record_invoke()
    assert (error.value.code, error.value.gap) == ('integration_unavailable', 'invalid_response')
    audit = GatewayAudit(f.state.database).recent()
    diag = next(item['after']['window_rejection'] for item in audit if item['action'] == 'observability_read_denied')
    narrow = next(item['after']['diagnostic'] for item in audit if item['action'] == 'observability_read_denied')
    assert next(item['after']['diagnostic'] for item in audit if item['action'] == 'tool_call_denied') == narrow
    assert narrow == {'stage': 'ownership_response_validation' if phase == 'ownership' else 'metrics_project', 'predicate': 'first_before_start', 'field': 'first_value'}
    assert diag['phase'] == phase and diag['predicate'] == 'first_before_start'
    assert diag['sample_first'] == str(END_SECONDS - (61 if phase == 'ownership' else 3601))
    count = 1 if phase == 'ownership' else 2
    assert len(f.lookups) == len(f.backend_calls) == len(f.mcp_calls) == count
    assert len(rows(f, 'observability_read_ownership')) == (0 if phase == 'ownership' else 1)
    assert rows(f, 'tool_fact_payloads') == previous_facts
    call = next(row for row in rows(f, 'tool_calls') if row['id'] == diag['call_id'])
    assert call['state'] == 'failed' and call['result_bytes'] == 0
