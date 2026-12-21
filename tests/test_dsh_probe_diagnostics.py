"""Credential-free phase evidence at the public probe/parent-result seams."""
from __future__ import annotations

from types import SimpleNamespace
import http.client
import json

import pytest

from aiops.contracts.dsh_model_provider import ProviderRevision
from apps.aiops_dsh_runtime.model_provider import ModelProviderConfiguration
from apps.aiops_dsh_runtime.model_provider_crypto import CredentialCipher
from apps.aiops_dsh_runtime.model_provider_repository import ModelProviderRepository
from apps.aiops_dsh_runtime.model_provider_targets import ApprovedModelTargets
from apps.aiops_dsh_runtime.model_runtime import NativeModelRuntime
from apps.aiops_dsh_runtime.sdk_adapter import DshRuntimeConfig, DshTurnResult
from test_dsh_model_transport import relay, request, revision, upstream

MARKER = 'SYNTHETIC_CONTENT_MUST_NOT_BE_RETAINED'
ENDPOINT = 'http://probe.model.svc.cluster.local:80/v1'


def probe_runtime(tmp_path, scenario, *, finish='completed', barrier=True, parent=None,
                  diagnostics=None, emit=True, image=False, answer_factory=None):
    observed = SimpleNamespace(submits=0, closed=0, waits=[], transports=[], prompts=[])
    policy = ApprovedModelTargets([{'endpoint': ENDPOINT, 'endpoint_scope': 'cluster_internal',
                                    'protocol': 'openai-completions'}])

    class Transport:
        base_url, marker = 'http://127.0.0.1:1/v1', MARKER

        def __init__(self, *args, on_result):
            self.on_result = on_result
            observed.transports.append(self)

        def start(self):
            pass

        def begin_turn(self, required_images):
            assert required_images == 1

        def image_delivery(self):
            return {'state': 'complete', 'error_code': None}

        def close(self):
            observed.closed += 1

        def wait_for_results(self, timeout_seconds):
            observed.waits.append(timeout_seconds)
            return barrier

        def diagnostics(self):
            if isinstance(diagnostics, Exception):
                raise diagnostics
            if diagnostics is not None:
                return diagnostics
            return {'phase': 'complete', 'status': 200, 'code': 'ok',
                    'admitted': 1, 'finished': 1, 'complete': int(parent is None)}

    class Sdk:
        def __init__(self, config):
            pass

        def start(self):
            if scenario == 'start':
                raise RuntimeError(MARKER)

        def close(self):
            if scenario == 'close':
                raise RuntimeError(MARKER)

        def dispatch(self, identifier, prompt, **kwargs):
            self.prompt = prompt
            observed.prompts.append(prompt)
            observed.submits += 1
            observed.transports[-1].on_result(parent)

        def wait(self, identifier):
            pass

        def query(self, identifier, *, kind=None, limit=None):
            if kind == 'history':
                return {'events': [{'type': 'tool_call', 'display': {'tool_name': 'readiness_probe'}},
                                   {'type': 'tool_result', 'display': {'summary': 'Native tool completed'}}]}
            view = {'execution': 'completed'}
            if scenario != 'missing_content':
                view['result'] = {'text': MARKER if scenario == 'json' else
                                  json.dumps(answer_factory(MARKER) if answer_factory else {'nonce': MARKER + '-wrong'})}
            return view

        def submit(self, identifier, prompt):
            observed.submits += 1
            observed.prompts.append(prompt)
            if emit:
                observed.transports[-1].on_result(parent)
            if scenario == 'submit':
                raise RuntimeError(MARKER)
            nonce = json.loads(prompt.rsplit('\n', 1)[-1])['nonce']
            answer = json.dumps(answer_factory(nonce) if answer_factory else
                                {'nonce': nonce if scenario != 'nonce' else MARKER + '-wrong'})
            if scenario == 'json':
                answer = MARKER
            calls = [] if scenario == 'tools' else [{'type': 'tool/call', 'data':
                None if scenario == 'malformed' else
                {'name': MARKER if scenario == 'tool_name' else 'readiness_probe', 'arguments': MARKER}}]
            if scenario == 'short_circuit':
                calls *= 2
            results = [{'type': 'tool/result', 'data': {'isError': scenario == 'tool_error',
                                                       'content': MARKER}}]
            if scenario == 'missing_content':
                return SimpleNamespace(finish_reason=finish, events=tuple(calls + results))
            if scenario == 'finish_exception':
                class Result:
                    final_response = answer
                    events = tuple(calls + results)

                    @property
                    def finish_reason(self):
                        raise RuntimeError(MARKER)
                return Result()
            return DshTurnResult(identifier, answer, finish, tuple(calls + results), ())

    runtime = NativeModelRuntime(
        DshRuntimeConfig(dsh_home=tmp_path/'home', workspace=tmp_path/'work',
                         runtime_dir=tmp_path/'runtime'), policy,
        sdk_factory=Sdk, transport_factory=Transport)
    value = ProviderRevision('synthetic-revision', ENDPOINT, 'cluster_internal',
                             'synthetic-model', 10, MARKER, image_input_supported=image)
    return runtime, value, observed


@pytest.mark.parametrize('scenario,stage', [
    ('json', 'json'), ('tools', 'tools'), ('tool_error', 'tools'),
    ('nonce', 'nonce'), ('submit', 'submit'), ('close', 'sdk_close'),
])
def test_probe_failure_keeps_distinct_safe_stage_and_original_rejection(tmp_path, caplog, capsys, scenario, stage):
    runtime, value, observed = probe_runtime(tmp_path, scenario, finish=MARKER)
    result = runtime.probe(value, MARKER)
    assert not result.ok and result.reason_code == 'invalid_response'
    evidence = json.loads(result.provider_summary)
    assert evidence['p'] == stage and evidence['b'] is True
    assert evidence['h'][3:] == [1, 1, 1]
    assert 'f' not in evidence  # Unknown finish is missing, never copied.
    assert len(result.provider_summary) <= 200
    assert MARKER not in result.provider_summary + caplog.text + repr(capsys.readouterr())
    assert observed.submits == observed.closed == 1
    assert runtime.active_model_revision is None
    assert list((tmp_path/'runtime/probes').iterdir()) == []


@pytest.mark.parametrize('scenario,parent,barrier,reason,stage', [
    ('start', None, True, 'provider_unavailable', 'sdk_start'),
    ('nonce', None, False, 'provider_unavailable', 'barrier'),
    ('submit', 'invalid_response', True, 'invalid_response', 'submit'),
    ('nonce', 'authentication_failed', True, 'authentication_failed', 'parent'),
])
def test_diagnostics_preserve_parent_precedence_and_incomplete_barrier(tmp_path, scenario, parent, barrier, reason, stage):
    runtime, value, observed = probe_runtime(tmp_path, scenario, parent=parent, barrier=barrier)
    result = runtime.probe(value, MARKER)
    assert not result.ok and result.reason_code == reason
    evidence = json.loads(result.provider_summary)
    assert evidence['p'] == stage and evidence['b'] is barrier
    assert observed.closed == 1 and runtime.active_model_revision is None
    assert list((tmp_path/'runtime/probes').iterdir()) == []


def test_success_still_requires_original_native_tool_nonce_and_parent_completion(tmp_path):
    runtime, value, observed = probe_runtime(tmp_path, 'success')
    result = runtime.probe(value, MARKER)
    assert result.ok and result.reason_code is None
    assert result.provider_summary == 'native_tool_use_and_nonce_json_verified'
    assert observed.submits == observed.closed == 1 and observed.waits == [2]
    assert runtime.active_model_revision is None
    assert list((tmp_path/'runtime/probes').iterdir()) == []


@pytest.mark.parametrize('diagnostics', [RuntimeError(MARKER), {'phase': MARKER, 'status': MARKER,
    'code': MARKER, 'admitted': MARKER, 'finished': False, 'complete': -1, MARKER: MARKER}])
@pytest.mark.parametrize('scenario,ok', [('success', True), ('nonce', False), ('malformed', False)])
def test_diagnostic_failure_or_hostile_snapshot_never_changes_verdict_or_leaks(tmp_path, diagnostics, scenario, ok):
    runtime, value, observed = probe_runtime(tmp_path, scenario, diagnostics=diagnostics)
    result = runtime.probe(value, MARKER)
    assert result.ok is ok and result.reason_code == (None if ok else 'invalid_response')
    if not ok:
        evidence = json.loads(result.provider_summary)
        assert evidence['h'] in (None, [None] * 6)
        if scenario == 'malformed':
            assert 't' not in evidence  # An unreadable tool is not a known denial.
    assert MARKER not in result.provider_summary
    assert observed.closed == 1


def test_unreadable_diagnostic_finish_never_rejects_original_success(tmp_path):
    runtime, value, _ = probe_runtime(tmp_path, 'finish_exception')
    result = runtime.probe(value, MARKER)
    assert result.ok and result.provider_summary == 'native_tool_use_and_nonce_json_verified'


@pytest.mark.parametrize('image', [False, True])
@pytest.mark.parametrize('scenario,parsed', [('missing_content', None), ('json', False), ('nonce', True)])
def test_json_parse_observation_distinguishes_missing_false_true(tmp_path, image, scenario, parsed):
    runtime, value, observed = probe_runtime(tmp_path, scenario, image=image)
    result = runtime.probe(value, MARKER)
    assert not result.ok and result.reason_code == 'invalid_response'
    evidence = json.loads(result.provider_summary)
    assert evidence.get('j') is parsed
    if parsed is None:
        assert 'j' not in evidence
    assert evidence['a'] == ([True, True, True, True, False] if parsed else [None] * 5)
    assert evidence['p'] == ('nonce' if parsed else 'json')
    assert evidence['b'] is True and evidence['h'] == ['complete', 200, 'ok', 1, 1, 1]
    assert observed.submits == observed.closed == 1 and runtime.active_model_revision is None
    assert list((tmp_path/'runtime/probes').iterdir()) == []
    assert MARKER not in result.provider_summary


@pytest.mark.parametrize('scenario,expected', [('tool_name', False), ('short_circuit', False), ('malformed', None)])
def test_dynamic_or_malformed_tool_fields_remain_safe_and_preserve_validation(tmp_path, scenario, expected):
    runtime, value, _ = probe_runtime(tmp_path, scenario)
    result = runtime.probe(value, MARKER)
    assert not result.ok and result.reason_code == 'invalid_response'
    evidence = json.loads(result.provider_summary)
    assert evidence['p'] == 'tools' and evidence.get('t') is expected
    assert MARKER not in result.provider_summary


def test_native_terminal_barrier_and_http_snapshot_without_parent_result_still_fail(tmp_path):
    runtime, value, _ = probe_runtime(tmp_path, 'success', emit=False)
    result = runtime.probe(value, MARKER)
    assert not result.ok and result.reason_code == 'provider_unavailable'
    evidence = json.loads(result.provider_summary)
    assert evidence['b'] is True and evidence['f'] == 'completed'
    assert evidence['p'] == 'parent'  # The snapshot never replaces trusted results.


def test_compact_public_result_keeps_stage_and_subcode_with_maximum_allowed_values(tmp_path):
    parent = {'phase': 'http_status', 'status': 599, 'code': 'authentication_failed',
              'admitted': 999, 'finished': 999, 'complete': 999}
    runtime, value, _ = probe_runtime(tmp_path, 'nonce', finish='tool_calls', diagnostics=parent)
    result = runtime.probe(value, MARKER)
    assert not result.ok and len(result.provider_summary) <= 200
    evidence = json.loads(result.provider_summary)
    assert evidence['p'] == 'nonce' and evidence['n'] is False
    assert evidence['h'] == ['http_status', 599, 'authentication_failed', 999, 999, 999]


def test_same_revision_sequential_probes_keep_distinct_results(tmp_path):
    runtime, value, observed = probe_runtime(tmp_path, 'tools')
    first = runtime.probe(value, MARKER)
    second = runtime.probe(value, MARKER + '-next')
    assert first.reason_code == second.reason_code == 'invalid_response'
    assert json.loads(first.provider_summary)['h'][3:] == [1, 1, 1]
    assert json.loads(second.provider_summary)['h'][3:] == [1, 1, 1]
    assert observed.transports[0] is not observed.transports[1]
    assert observed.submits == observed.closed == 2


def test_snapshot_is_detached_and_never_issues_requests():
    with upstream() as (port, calls):
        with relay(revision(port)) as transport:
            evidence = transport.diagnostics()
            assert evidence == {'phase': None, 'status': None, 'code': None,
                                'admitted': 0, 'finished': 0, 'complete': 0}
            evidence['code'] = MARKER
            assert transport.diagnostics()['code'] is None and calls == []
            assert request(transport)[0] == 200 and transport.wait_for_results(1)
            assert transport.diagnostics() == {'phase': 'complete', 'status': 200, 'code': 'ok',
                                                'admitted': 1, 'finished': 1, 'complete': 1}


@pytest.mark.parametrize('headers,body,phase,code', [
    ({'Content-Type': MARKER}, b'', 'headers', 'response_headers'),
    ({'Content-Type': 'application/json', 'Content-Length': '16777217'}, b'', 'headers', 'response_limit'),
    ({'Content-Type': 'application/json'}, MARKER.encode(), 'body', 'response_limit'),
])
def test_parent_result_distinguishes_header_rejection_and_size_without_response_text(
        monkeypatch, caplog, capsys, headers, body, phase, code):
    if phase == 'body':
        monkeypatch.setattr('apps.aiops_dsh_runtime.model_transport._RESPONSE_LIMIT', 8)
    outcomes = []
    with upstream(headers=headers, body=body) as (port, calls):
        with relay(revision(port), on_result=outcomes.append) as transport:
            if phase == 'body':
                with pytest.raises(http.client.IncompleteRead):
                    request(transport)
            else:
                assert request(transport)[0] == 502
            assert transport.wait_for_results(1)
            evidence = transport.diagnostics()
            assert evidence == {'phase': phase, 'status': 200, 'code': code,
                                'admitted': 1, 'finished': 1, 'complete': 0}
            assert outcomes == ['invalid_response'] and len(calls) == 1
            assert MARKER not in repr(evidence) + caplog.text + repr(capsys.readouterr())


def test_parent_summary_keeps_first_failure_across_multiple_http_results():
    outcomes = []
    with upstream(headers={'Content-Type': 'text/html'}) as (port, _):
        with relay(revision(port), on_result=outcomes.append) as transport:
            assert request(transport)[0] == 502
            assert request(transport)[0] == 502
            assert transport.wait_for_results(1)
            evidence = transport.diagnostics()
            assert evidence['admitted'] == evidence['finished'] == 2
            assert evidence['complete'] == 0 and evidence['code'] == 'response_headers'
            assert outcomes == ['invalid_response', 'invalid_response']


def test_existing_verification_result_retains_operation_revision_association_without_new_storage(tmp_path):
    repository = ModelProviderRepository(tmp_path/'synthetic.db')
    owner = ModelProviderConfiguration(repository,
        CredentialCipher(b'k'*32, nonce_source=lambda size: b'n'*size),
        clock=lambda: 123.0, revision_id=lambda: 'synthetic-revision', verification_nonce=lambda: MARKER)
    value = owner.save({'endpoint': ENDPOINT, 'endpoint_scope': 'cluster_internal',
                        'model': 'synthetic-model', 'timeout_seconds': 10, 'api_key': MARKER}, actor_id='test')
    identifier = value['configuration_revision']
    retained = []
    for operation, scenario in [('operation-one', 'tools'), ('operation-two', 'nonce')]:
        owner.start_verification(expected_revision=identifier, actor_id='test', operation_id=operation)
        runtime, _, _ = probe_runtime(tmp_path/operation, scenario, finish='tool_calls',
            diagnostics={'phase': 'http_status', 'status': 599, 'code': 'authentication_failed',
                         'admitted': 999, 'finished': 999, 'complete': 999},
            answer_factory=lambda nonce: {'nonce': nonce, MARKER: False})

        def probe(revision, nonce):
            result = runtime.probe(revision, nonce)
            retained.append(result.provider_summary)
            return result

        assert owner.run_verification_once(probe, operation_id=operation, reclaim=False)
        row = repository.verification(operation)
        assert row['operation_id'] == operation and row['revision'] == identifier
        assert row['attempt_count'] == 1 and row['state'] == 'failed'
        assert row['reason_code'] == 'invalid_response'
        assert row['provider_summary'] == retained[-1]  # Owner's 200-char projection lost no bytes.
        assert len(retained[-1]) <= 200 and MARKER not in retained[-1]
        assert json.loads(row['provider_summary'])['a'] == [True, True, False, True, True]
    assert json.loads(repository.verification('operation-one')['provider_summary'])['p'] == 'tools'
    assert json.loads(repository.verification('operation-two')['provider_summary'])['p'] == 'nonce'
    assert owner.detail()['readiness'] == 'not_ready'


@pytest.mark.parametrize('image', [False, True])
def test_probe_task_explicitly_requests_one_tool_and_only_its_json_without_business_action(tmp_path, image):
    runtime, value, observed = probe_runtime(tmp_path, 'success', image=image,
                                           answer_factory=lambda nonce: {'nonce': nonce})
    result = runtime.probe(value, MARKER)
    assert result.ok and result.provider_summary == 'native_tool_use_and_nonce_json_verified'
    instructions, payload = observed.prompts[0].rsplit('\n', 1)
    assert 'readiness_probe exactly once' in instructions
    assert 'only the JSON object produced by that tool' in instructions
    assert 'single key "nonce"' in instructions and 'unchanged string value' in instructions
    assert 'Do not echo aiops_model_probe_v1' in instructions and 'Markdown' in instructions
    assert json.loads(payload) == {'aiops_model_probe_v1': True, 'nonce': MARKER}
    assert observed.submits == observed.closed == 1 and runtime.active_model_revision is None
    assert list((tmp_path/'runtime/probes').iterdir()) == []


@pytest.mark.parametrize('factory,shape', [
    (lambda nonce: {'nonce': nonce, 'aiops_model_probe_v1': True}, [True, True, False, True, True]),
    (lambda nonce: {'nonce': nonce + '-wrong'}, [True, True, True, True, False]),
    (lambda nonce: {'nonce': 123}, [True, True, True, False, None]),
    (lambda nonce: {MARKER: True}, [True, False, False, None, None]),
    (lambda nonce: [nonce], [False, None, None, None, None]),
])
@pytest.mark.parametrize('image', [False, True])
def test_shape_evidence_distinguishes_strict_object_rejections_without_content(tmp_path, caplog, capsys, factory, shape, image):
    runtime, value, observed = probe_runtime(tmp_path, 'nonce', image=image, answer_factory=factory)
    result = runtime.probe(value, MARKER)
    assert not result.ok and result.reason_code == 'invalid_response'
    evidence = json.loads(result.provider_summary)
    assert evidence['p'] == 'nonce' and evidence['n'] is False
    assert evidence['a'] == shape and evidence['b'] is True
    assert MARKER not in result.provider_summary + caplog.text + repr(capsys.readouterr())
    assert len(result.provider_summary) <= 200 and observed.submits == observed.closed == 1
    assert runtime.active_model_revision is None and list((tmp_path/'runtime/probes').iterdir()) == []


@pytest.mark.parametrize('scenario', ['start', 'missing_content', 'json'])
def test_shape_before_parsing_is_five_missing_values(tmp_path, scenario):
    runtime, value, _ = probe_runtime(tmp_path, scenario)
    result = runtime.probe(value, MARKER)
    assert not result.ok and json.loads(result.provider_summary)['a'] == [None] * 5


def test_shape_and_critical_fields_survive_maximum_parent_snapshot(tmp_path):
    parent = {'phase': 'http_status', 'status': 599, 'code': 'authentication_failed',
              'admitted': 999, 'finished': 999, 'complete': 999}
    runtime, value, _ = probe_runtime(tmp_path, 'nonce', finish='tool_calls', diagnostics=parent,
        answer_factory=lambda nonce: {'nonce': nonce, MARKER: False})
    result = runtime.probe(value, MARKER)
    summary = result.provider_summary
    assert not result.ok and result.reason_code == 'invalid_response' and len(summary) <= 200
    evidence = json.loads(summary)
    assert evidence['a'] == [True, True, False, True, True]
    assert evidence['p'] == 'nonce' and evidence['n'] is False and evidence['j'] is True and evidence['b'] is True
    assert evidence['h'] == ['http_status', 599, 'authentication_failed', 999, 999, 999]
    assert MARKER not in summary
