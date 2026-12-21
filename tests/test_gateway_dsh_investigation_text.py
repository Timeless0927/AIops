"""Versioned text decoding and real owned completion; external responses are controlled."""
import hashlib
import json
import os
import sqlite3
import subprocess
import sys

import pytest
from dsh_investigation_fixtures import current_view, ingest, query_count
from test_gateway_dsh_investigation_cutover import setup_evidence

from aiops.contracts.dsh import canonical_json
from aiops.contracts.dsh_investigation import OUTPUT_INSTRUCTION
from apps.aiops_k8s_gateway.dsh_investigation_producers import (
    D00_DIGEST,
    TEXT_DIGEST,
    ProducerVersionError,
    decode_final_text,
    known_descriptor,
    model_fact_refs,
)
from apps.aiops_k8s_gateway.dsh_investigations import DshInvestigations
from apps.aiops_k8s_gateway.dsh_producer_versions import active_in


def answer():
    return {'schema_version': 'investigation.v2', 'summary': '判断', 'fact_refs': ['a'],
            'findings': [], 'recommendations': [], 'next_verification': []}


def decode(text):
    return decode_final_text(known_descriptor(TEXT_DIGEST), text)


def text_version_in(conn, now):
    """Accept the real106 state, or activate within an explicitly owned105 transaction."""
    digest, _ = active_in(conn)
    if digest == TEXT_DIGEST:
        assert [tuple(r) for r in conn.execute('SELECT digest,state FROM dsh_producer_versions ORDER BY state')] == [
            (TEXT_DIGEST, 'active'), (D00_DIGEST, 'draining')]
        return
    assert digest == D00_DIGEST
    now = max(now, conn.execute('SELECT max(state_changed_at) FROM dsh_producer_versions').fetchone()[0])
    conn.execute("UPDATE dsh_producer_versions SET state='draining',state_changed_at=? WHERE state='active'", (now,))
    conn.execute('INSERT INTO dsh_producer_versions VALUES (?,?,?,?,?)',
                 (TEXT_DIGEST, canonical_json(known_descriptor(TEXT_DIGEST)).decode(), 'active', now, now))


def scene(tmp_path, monkeypatch):
    state, incidents, core, runtime = setup_evidence(tmp_path)
    with state.database.connect() as conn:
        text_version_in(conn, state.now[0])
    incident, inv = ingest(incidents, monkeypatch)
    core.reconcile_due()
    assert len(runtime.inputs) == 1 and query_count(state) == 2
    return state, incidents, core, runtime, incident, inv


def checks(state):
    with state.database.connect() as conn:
        return [dict(r) for r in conn.execute('SELECT * FROM dsh_investigation_output_checks ORDER BY input_id')]


def reopen(state, core, runtime):
    return DshInvestigations(state.database, state.reads, runtime, lambda: runtime.digest,
        authorization=state.authorization, process_epoch='text-restart', model_status=core.model_status,
        clock=lambda: state.now[0])


def test_d00_bytes_parser_and_new_descriptor_are_independent(monkeypatch):
    assert len(OUTPUT_INSTRUCTION.encode()) == 867
    assert hashlib.sha256(OUTPUT_INSTRUCTION.encode()).hexdigest() == D00_DIGEST
    producer = known_descriptor(TEXT_DIGEST)
    assert hashlib.sha256(canonical_json(producer)).hexdigest() == TEXT_DIGEST
    assert producer['prompt'] == ('Return a single raw JSON object with no Markdown, code fences, preamble, or trailing prose.\n'
        'Do not emit fields not declared in the result schema.\n'+OUTPUT_INSTRUCTION)
    assert producer['repair'] == {'mode': 'none', 'max_new_inputs': 0}
    assert set(producer['schemas']) == {'DshInvestigationResult', 'DshActionReference'}
    producer['parser']['max_depth'] = 33
    with pytest.raises(ProducerVersionError):
        decode_final_text(producer, json.dumps(answer()))
    with pytest.raises(ValueError):
        model_fact_refs({'text': '```json\n'+json.dumps(answer())+'\n```'}, producer=known_descriptor(D00_DIGEST))
    from apps.aiops_k8s_gateway import dsh_investigation_producers as codec
    monkeypatch.setitem(codec.SCHEMAS['DshActionReference'], 'description', 'drift')
    with pytest.raises(ProducerVersionError):
        known_descriptor(TEXT_DIGEST)


@pytest.mark.parametrize('prefix,suffix,unwrapped', [('', '', False), (' \n', '\t ', False),
    ('```json\n', '\n```', True), (' \n```\n', '\n``` \n', True)])
def test_only_bare_or_exact_single_fence_is_unwrapped(prefix, suffix, unwrapped):
    text = prefix+json.dumps(answer(), ensure_ascii=False)+suffix
    result = decode(text)
    assert result.value == answer() and result.references == ('a',)
    assert result.output_unwrapped is unwrapped and result.error_category is None
    assert result.output_sha256 == hashlib.sha256(text.encode()).hexdigest()
    assert model_fact_refs({'text': text}, producer=known_descriptor(TEXT_DIGEST)) == (answer(), ['a'])


@pytest.mark.parametrize('prefix,suffix', [('说明\n```json\n', '\n```'), ('```JSON\n', '\n```'),
    ('```json\r\n', '\r\n```'), ('```json\n', '\r\n```'), ('```json \n', '\n```'),
    ('```json\n', '\n```\n尾文'), ('```\n```json\n', '\n```\n```'), ('```json\n', '\n```\n```\n{}\n```')])
def test_prose_multiple_nested_or_crlf_fences_are_not_normalized(prefix, suffix):
    result = decode(prefix+json.dumps(answer())+suffix)
    assert result.error_category == 'not_json' and result.output_unwrapped is False


def test_internal_backticks_and_quoted_brackets_are_not_confused_with_structure():
    value = {**answer(), 'summary': '内部```内容'}
    assert decode(json.dumps(value)).value == value
    assert decode('```json\n'+json.dumps(value)+'\n```').error_category == 'not_json'
    value['summary'] = '{[\\"' * 30
    assert decode(json.dumps(value)).error_category is None
    assert decode('['*33+'0'+']'*33).error_category == 'depth_limit'
    nested = '0'
    for _ in range(31):
        nested = '['+nested+']'
    # Root object counts as one; schema rejection shows depth32 passed lexical gate.
    at_limit = '{"extra":'+nested+'}'
    assert decode(at_limit).error_category != 'depth_limit'


@pytest.mark.parametrize('mutation,category,pointer', [
    ({'unknowns': None}, 'additional_property', '/unknowns'),
    ({'summary': None}, 'type_mismatch', '/summary'),
    ({'schema_version': 'investigation.v1', 'unknowns': None}, 'enum', '/schema_version'),
    ({'fact_refs': []}, 'invalid_reference', '/fact_refs'),
    ({'fact_refs': ['a', 'a'], 'extra': None}, 'invalid_reference', '/fact_refs'),
    ({'summary': 'x'*2001, 'extra': None}, 'length_limit', '/summary'),
])
def test_diagnostics_do_not_repair_or_echo_values(mutation, category, pointer):
    outcome = decode(json.dumps({**answer(), **mutation}))
    assert (outcome.error_category, outcome.error_pointer) == (category, pointer)
    assert outcome.value is None and outcome.references == ()


def test_missing_action_reference_and_duplicate_keys_have_stable_escaped_pointers():
    value = answer()
    del value['summary']
    assert (decode(json.dumps(value)).error_category, decode(json.dumps(value)).error_pointer) == ('missing_required', '/summary')
    value = {**answer(), 'recommendations': [{'summary':'x', 'change_intent':'generic', 'fact_refs':['a'], 'safeguards':[]}]}
    outcome = decode(json.dumps(value))
    assert (outcome.error_category, outcome.error_pointer) == ('action_reference', '/recommendations/0/action_reference')
    outcome = decode('{"x/y~z":{"a":1,"a":2}}')
    assert (outcome.error_category, outcome.error_pointer) == ('missing_required', '/fact_refs')
    assert ('duplicate_key', '/x~1y~0z/a') in outcome.errors
    assert decode('{"fact_refs":["a"],"fact_refs":["b"]}').value is None
    value = {**answer(), 'recommendations': [{'summary':'x', 'change_intent':'generic', 'fact_refs':['a'],
        'safeguards':[], 'action_reference':{'action_revision':'unknown@1'}}]}
    result = decode(json.dumps(value))
    assert (result.error_category, result.error_pointer) == ('action_reference', '/recommendations/0/action_reference/arguments')
    text = json.dumps(value).replace('"action_revision": "unknown@1"', '"action_revision":"a@1","action_revision":"b@1"')
    result = decode(text)
    assert (result.error_category, result.error_pointer) == ('action_reference', '/recommendations/0/action_reference/action_revision')


@pytest.mark.parametrize('text,category', [('{"x":NaN}', 'invalid_number'), ('{"x":1e999}', 'invalid_number'),
    ('{"x":"\\ud800"}', 'invalid_unicode'), ('\ud800', 'invalid_unicode'), (' '*16001, 'text_limit'),
    ('😀'*16001, 'text_limit'), (None, 'transport_unavailable'),
    ('Content omitted: internal attachment path or image encoding.', 'transport_unavailable')])
def test_raw_unicode_numbers_and_transport_fail_closed(text, category):
    result = decode(text)
    assert result.error_category == category
    if text is None or category in {'text_limit', 'transport_unavailable'}:
        assert result.output_unwrapped is None


def test_multibyte_exact_budget_and_canonical_budget_are_checked_before_schema():
    exact = '😀'*16000  # 64000 UTF-8 bytes; JSON syntax fails after the raw gate.
    assert len(exact.encode()) == 64000 and decode(exact).error_category == 'not_json'
    value = {**answer(), 'summary': '\u007f'*2000}
    assert decode(json.dumps(value, ensure_ascii=False)).value == value
    assert decode(json.dumps(value, ensure_ascii=True)).value == value
    # Tabs/control characters encoded as JSON escapes are counted before parsing.
    assert decode(json.dumps({'a': '\x01'*4000})).error_category == 'text_limit'


@pytest.mark.parametrize('wrapped,invalid', [(False, False), (True, False), (True, True)])
def test_real_completion_audits_unwrap_even_for_schema_failure_and_never_repairs(tmp_path, monkeypatch, wrapped, invalid):
    state, incidents, core, runtime, incident, inv = scene(tmp_path, monkeypatch)
    source = current_view(runtime)['result']['text']
    if invalid:
        value = json.loads(source)
        value['unknowns'] = None
        source = json.dumps(value)
    source = '```json\n'+source+'\n```' if wrapped else source
    current_view(runtime)['result']['text'] = source
    first = core.analysis(state.session(), inv, request_id='text')
    assert first['result_projected'] is (not invalid)
    assert first['latest_submission']['output_unwrapped'] is wrapped
    audit = checks(state)
    assert len(audit) == 1 and audit[0]['output_unwrapped'] == int(wrapped)
    assert audit[0]['output_sha256'] == hashlib.sha256(source.encode()).hexdigest()
    assert audit[0]['producer_digest'] == TEXT_DIGEST
    assert audit[0]['error_category'] == ('additional_property' if invalid else None)
    assert source not in json.dumps(audit, ensure_ascii=False)
    with state.database.connect() as conn:
        receipt = dict(conn.execute('SELECT * FROM dsh_investigation_inputs WHERE investigation_id=?', (inv,)).fetchone())
        assert audit[0]['terminal_record_json'] == receipt['terminal_record_json']
        assert json.loads(receipt['terminal_record_json'])['input_operation_id'] == audit[0]['input_id']
        assert conn.execute('SELECT count(*) FROM dsh_investigation_inputs').fetchone()[0] == 1
        assert 'retry_of' not in receipt
    core = reopen(state, core, runtime)
    for _ in range(2):
        assert core.analysis(state.session(), inv, request_id='reread') == first
        assert core.reconcile_due() == 0
    assert checks(state) == audit and len(runtime.inputs) == 1 and query_count(state) == 2
    workbench = incidents.workbench(incident, team_ids=None, actor_capabilities=[])
    assert (workbench['judgment'] is None) is invalid


def test_sqlite_publication_failure_rolls_back_check_and_terminal_then_restart_retries_once(tmp_path, monkeypatch):
    state, _, core, runtime, _, inv = scene(tmp_path, monkeypatch)
    view = current_view(runtime)
    view['result']['text'] = '```json\n'+view['result']['text']+'\n```'
    with state.database.connect() as conn:
        before = {name: [tuple(r) for r in conn.execute(f'SELECT * FROM {name}')]
                  for name in ('dsh_investigation_inputs', 'dsh_investigations', 'investigations',
                               'investigation_events', 'investigation_judgments', 'recommended_actions')}
        conn.execute("CREATE TRIGGER reject_text_publish BEFORE INSERT ON investigation_events WHEN NEW.event_type='diagnosis.output' BEGIN SELECT RAISE(ABORT,'text publication failed'); END")
    with pytest.raises(sqlite3.IntegrityError, match='text publication failed'):
        core.analysis(state.session(), inv, request_id='fail')
    assert checks(state) == []
    with state.database.connect() as conn:
        assert {name: [tuple(r) for r in conn.execute(f'SELECT * FROM {name}')]
                for name in before} == before
        conn.execute('DROP TRIGGER reject_text_publish')
    core = reopen(state, core, runtime)
    assert core.analysis(state.session(), inv, request_id='retry')['result_projected']
    retained = checks(state)
    assert len(retained) == 1 and retained[0]['output_unwrapped'] == 1
    core = reopen(state, core, runtime)
    assert core.analysis(state.session(), inv, request_id='again')['result_projected']
    assert checks(state) == retained and len(runtime.inputs) == 1 and query_count(state) == 2


@pytest.mark.parametrize('failure', ['unknown', 'disabled', 'arguments', 'incomplete'])
def test_new_version_uses_real_action_semantic_owner_and_does_not_reject_incomplete_gate(tmp_path, monkeypatch, failure):
    from test_gateway_investigation_candidates import propose, register_action
    state, incidents, core, runtime = setup_evidence(tmp_path)
    _, reference = register_action(state, lifecycle='disabled' if failure == 'disabled' else 'enabled')
    with state.database.connect() as conn:
        text_version_in(conn, state.now[0])
    incident, inv = ingest(incidents, monkeypatch)
    core.reconcile_due()
    if failure == 'unknown': reference['action_revision'] = 'unknown@1'
    if failure == 'arguments': reference['arguments'] = {'forged': True}
    propose(runtime, reference)
    view = current_view(runtime)
    view['result']['text'] = '```json\n'+view['result']['text']+'\n```'
    first = core.analysis(state.session(), inv, request_id='semantic')
    valid = failure == 'incomplete'
    assert first['result_projected'] is valid
    audit = checks(state)
    assert len(audit) == 1 and audit[0]['output_unwrapped'] == 1
    assert audit[0]['error_category'] == (None if valid else 'action_reference')
    workbench = incidents.workbench(incident, team_ids=None, actor_capabilities=[])
    if valid:
        assert workbench['recommended_actions'][0]['gate']['status'] == 'incomplete'
    else:
        assert workbench['judgment'] is None and workbench['recommended_actions'] == []
    assert reopen(state, core, runtime).analysis(state.session(), inv, request_id='restart') == first
    assert checks(state) == audit and len(runtime.inputs) == 1 and query_count(state) == 2


def test_unknown_fact_and_inexact_terminal_never_create_a_successful_check(tmp_path, monkeypatch):
    state, incidents, core, runtime, incident, inv = scene(tmp_path, monkeypatch)
    native = current_view(runtime)
    operation = native['input_operation_id']
    native['input_operation_id'] = 'unrelated'
    first = core.analysis(state.session(), inv, request_id='inexact')
    assert not first['result_projected'] and checks(state) == []
    native['input_operation_id'] = operation
    value = json.loads(native['result']['text'])
    value['fact_refs'] = ['unknown']
    native['result']['text'] = json.dumps(value)
    final = core.analysis(state.session(), inv, request_id='exact-bad-fact')
    assert final['error_code'] == 'invalid_output'
    assert checks(state)[0]['error_category'] == 'invalid_reference'
    assert checks(state)[0]['output_unwrapped'] == 0
    assert incidents.workbench(incident, team_ids=None, actor_capabilities=[])['judgment'] is None
    assert len(runtime.inputs) == 1 and query_count(state) == 2


@pytest.mark.parametrize('field,bad,category,pointer', [
    ('schema_version', 'investigation.v1', 'enum', '/schema_version'),
    ('summary', 'x'*2001, 'length_limit', '/summary'),
    ('next_verification', ['x'*1001], 'length_limit', '/next_verification/0'),
    ('next_verification', ['\ud800'], 'invalid_unicode', '/next_verification/0'),
])
@pytest.mark.parametrize('bad_first', [False, True])
def test_all_duplicate_occurrences_and_independent_fields_participate_in_reject_priority(field, bad, category, pointer, bad_first):
    value = {**answer(), field: bad}
    text = json.dumps(value, ensure_ascii=True)
    # Put the invalid summary both before and after its duplicate. Neither
    # position may be discarded as a selected last/first value.
    marker = '"summary": '+json.dumps(value['summary'])
    duplicate = '"summary": "valid", '+marker if not bad_first else marker+', "summary": "valid"'
    result = decode(text.replace(marker, duplicate, 1))
    assert (result.error_category, result.error_pointer) == (category, pointer)
    assert result.value is None and result.references == ()


@pytest.mark.parametrize('failure,category,pointer', [
    ('fact', 'invalid_reference', '/fact_refs'),
    ('action', 'action_reference', '/recommendations/0/action_reference'),
])
@pytest.mark.parametrize('format_error', ['extra', 'duplicate', 'missing', 'type'])
def test_format_errors_do_not_hide_real_gateway_semantic_rejection(tmp_path, monkeypatch, failure, category, pointer, format_error):
    state, incidents, core, runtime, incident, inv = scene(tmp_path, monkeypatch)
    value = json.loads(current_view(runtime)['result']['text'])
    if failure == 'fact':
        value['fact_refs'] = ['not-delivered']
    else:
        value['recommendations'][0]['action_reference'] = {'action_revision':'unknown_action@1', 'arguments':{}}
    if format_error == 'extra': value['unknowns'] = None
    if format_error == 'missing': del value['summary']
    if format_error == 'type': value['summary'] = None
    text = json.dumps(value)
    if format_error == 'duplicate': text = text.replace('"summary":', '"summary":"duplicate", "summary":', 1)
    current_view(runtime)['result']['text'] = text
    response = core.analysis(state.session(), inv, request_id='mixed')
    assert response['error_code'] == 'invalid_output' and not response['result_projected']
    audit = checks(state)
    assert (audit[0]['error_category'], audit[0]['error_pointer']) == (category, pointer)
    assert len(audit) == 1 and len(runtime.inputs) == 1 and query_count(state) == 2
    assert incidents.workbench(incident, team_ids=None, actor_capabilities=[])['judgment'] is None
    assert reopen(state, core, runtime).analysis(state.session(), inv, request_id='again') == response
    assert checks(state) == audit


def test_numeric_digit_budget_is_independent_of_host_integer_setting():
    code = '''
import json
from apps.aiops_k8s_gateway.dsh_investigation_producers import decode_final_text, known_descriptor, TEXT_DIGEST
text='{"schema_version":'+('1'*5000)+',"summary":"x","fact_refs":["a"],"findings":[],"recommendations":[],"next_verification":[]}'
outcome=decode_final_text(known_descriptor(TEXT_DIGEST), text)
print(json.dumps([TEXT_DIGEST, outcome.error_category, outcome.error_pointer]))
'''
    outputs = []
    for limit in ('640', '0'):
        child = subprocess.run([sys.executable, '-X', 'int_max_str_digits='+limit, '-c', code],
            env=dict(os.environ), capture_output=True, text=True, timeout=20, check=False)
        assert child.returncode == 0, child.stderr
        outputs.append(json.loads(child.stdout))
    assert outputs[0] == outputs[1] == [TEXT_DIGEST, 'invalid_number', '/schema_version']
    text = '{"schema_version":'+('1'*257)+'}'
    assert decode(text).error_category == 'invalid_number'
    assert decode('{"extra":'+('1'*256)+'}').error_category != 'invalid_number'


@pytest.mark.parametrize('group,pointer', [('root', '/fact_refs'),
    ('finding', '/findings/0/fact_refs'), ('recommendation', '/recommendations/0/fact_refs')])
def test_mixed_refs_keep_readable_duplicate_rejection_at_each_declared_group(group, pointer):
    value = answer()
    if group == 'root': value['fact_refs'] = ['a', 'a', 1]
    if group == 'finding':
        value['findings'] = [{'cause':'x', 'fact_refs':['a', 'a', 1], 'confidence':'low'}]
    if group == 'recommendation':
        value['recommendations'] = [{'summary':'x', 'change_intent':'generic', 'fact_refs':['a', 'a', 1],
                                    'safeguards':[], 'action_reference':None}]
    outcome = decode(json.dumps(value))
    assert (outcome.error_category, outcome.error_pointer) == ('invalid_reference', pointer)
    assert outcome.value is None and outcome.references == ()
    with pytest.raises(ValueError):
        model_fact_refs({'text':json.dumps(value)}, producer=known_descriptor(TEXT_DIGEST))


@pytest.mark.parametrize('failure', ['duplicate', 'unknown', 'type_only'])
def test_mixed_refs_real_completion_rejects_without_coercing_or_publishing(tmp_path, monkeypatch, failure):
    state, incidents, core, runtime, incident, inv = scene(tmp_path, monkeypatch)
    native = current_view(runtime)
    value = json.loads(native['result']['text'])
    ref = value['fact_refs'][0]
    value['fact_refs'] = [ref, ref, 1] if failure == 'duplicate' else [
        'not-delivered' if failure == 'unknown' else ref, 1]
    native['result']['text'] = json.dumps(value)
    first = core.analysis(state.session(), inv, request_id='mixed-refs')
    assert first['error_code'] == 'invalid_output' and not first['result_projected']
    audit = checks(state)
    assert len(audit) == 1
    assert audit[0]['error_category'] == ('type_mismatch' if failure == 'type_only' else 'invalid_reference')
    assert audit[0]['output_sha256'] == hashlib.sha256(native['result']['text'].encode()).hexdigest()
    assert incidents.workbench(incident, team_ids=None, actor_capabilities=[])['judgment'] is None
    assert reopen(state, core, runtime).analysis(state.session(), inv, request_id='again') == first
    assert checks(state) == audit and len(runtime.inputs) == 1 and query_count(state) == 2


def test_readable_ref_missing_step_is_still_rejected_when_another_item_has_wrong_type(tmp_path, monkeypatch):
    from apps.aiops_k8s_gateway.dsh_investigation_producers import FinalTextError
    from apps.aiops_k8s_gateway.dsh_investigation_results import project_model_result
    state, _, _, runtime, incident, inv = scene(tmp_path, monkeypatch)
    value = json.loads(current_view(runtime)['result']['text'])
    value['fact_refs'].append(1)
    with state.database.connect() as conn:
        receipt = dict(conn.execute('SELECT * FROM dsh_investigation_inputs WHERE investigation_id=?', (inv,)).fetchone())
        link = dict(conn.execute('SELECT * FROM dsh_investigations WHERE investigation_id=?', (inv,)).fetchone())
        with pytest.raises(FinalTextError) as caught:
            project_model_result({'text':json.dumps(value)}, conn=conn, receipt=receipt, link=link,
                incident_id=incident, evidence_steps=[], created_at=state.now[0])
    assert (caught.value.outcome.error_category, caught.value.outcome.error_pointer) == ('invalid_reference', '/fact_refs')
    assert checks(state) == [] and len(runtime.inputs) == 1 and query_count(state) == 2


def test_missing_projected_text_records_unavailable_without_inventing_unwrap_metadata(tmp_path, monkeypatch):
    state, _, core, runtime, _, inv = scene(tmp_path, monkeypatch)
    current_view(runtime)['result'] = {}
    first = core.analysis(state.session(), inv, request_id='unavailable')
    assert first['error_code'] == 'invalid_output' and 'output_unwrapped' not in first['latest_submission']
    audit = checks(state)[0]
    assert audit['error_category'] == 'transport_unavailable'
    assert audit['output_unwrapped'] is None and audit['output_sha256'] is None
    assert reopen(state, core, runtime).analysis(state.session(), inv, request_id='reread') == first
    assert checks(state) == [audit] and len(runtime.inputs) == 1 and query_count(state) == 2


def test_interleaved_public_reader_keeps_first_rejection_without_reinterpreting_changed_text(tmp_path, monkeypatch):
    state, _, core, runtime, _, inv = scene(tmp_path, monkeypatch)
    native = current_view(runtime)
    original = native['result']['text']
    retained = []
    def other_reader_finishes():
        runtime.before_view = None
        value = json.loads(original)
        value['unknowns'] = None
        native['result']['text'] = '```json\n'+json.dumps(value)+'\n```'
        assert reopen(state, core, runtime).analysis(state.session(), inv, request_id='inner')['error_code'] == 'invalid_output'
        retained.extend(checks(state))
        native['result']['text'] = original
    runtime.before_view = other_reader_finishes
    outer = core.analysis(state.session(), inv, request_id='outer')
    assert outer['error_code'] == 'invalid_output' and not outer['result_projected']
    assert outer['latest_submission']['output_unwrapped'] is True
    assert checks(state) == retained and retained[0]['error_category'] == 'additional_property'
    assert len(runtime.inputs) == 1 and query_count(state) == 2
