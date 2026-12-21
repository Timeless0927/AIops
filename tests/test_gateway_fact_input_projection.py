"""Input-specific fresh facts and explicit history through real Gateway owners."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from aiops.contracts.dsh import DshContractError, validate
from apps.aiops_k8s_gateway.tool_access import ToolContext
from test_gateway_dsh_tool_access import scene, continuation, rows
from test_gateway_dsh_chat import start, query_count
from test_gateway_tool_facts_api import facts_api
from test_gateway_tool_facts_observability import fact_state, generic, persist
from tool_access_fixtures import tool_state, issuing_input, change


def context(f):
    return ToolContext('chat', 'chat-1', 'native-1', f.scope.actor_id,
                       f.scope.deployment_target_id, f.scope.binding_fingerprint)


def selected(f, ids, operation, *, history=False, ctx=None, principal=None):
    with f.state.database.connect() as conn:
        args = dict(context=ctx or context(f), principal=principal or f.principal)
        if history:
            return f.core.historical_facts_in(conn, fact_ids=ids, reference_input_id=operation, **args)
        return (f.core.accepted_facts_in(conn, fact_ids=ids, input_operation_id=operation, **args),
                f.core.verified_fact_refs_in(conn, candidates=ids, input_operation_id=operation, **args))


def test_fresh_call_grant_input_is_mandatory_and_history_never_becomes_fresh(tmp_path):
    f = tool_state(tmp_path)
    a = f.invoke()['fact']
    input_a = issuing_input(f, f.grant)
    f.grant = f.issue()
    input_b = issuing_input(f, f.grant)
    b = f.invoke()['fact']
    facts, refs = selected(f, [a['fact_id'], b['fact_id']], input_b)
    assert [item['fact'] for item in facts] == [b] and refs == {b['fact_id']}
    history = selected(f, [a['fact_id'], b['fact_id']], input_b, history=True)
    assert [item['fact'] for item in history['facts']] == [a, b]
    assert history['fact_context']['references'] == [
        dict(fact_id=a['fact_id'], origin_input_id=input_a, observed_at=a['observed_at'], relation='historical'),
        dict(fact_id=b['fact_id'], origin_input_id=input_b, observed_at=b['observed_at'], relation='same_input')]
    assert selected(f, [a['fact_id']], input_a)[1] == {a['fact_id']}
    with f.state.database.connect() as conn:
        for method, fields in ((f.core.accepted_facts_in, {'fact_ids': [a['fact_id']]}),
                               (f.core.verified_fact_refs_in, {'candidates': [a['fact_id']]})):
            with pytest.raises(TypeError):
                method(conn, context=context(f), principal=f.principal, **fields)
            with pytest.raises(ValueError):
                method(conn, context=context(f), principal=f.principal, input_operation_id=None, **fields)
    # Grant expiration does not remove accepted history or change its source.
    f.state.now[0] += 901
    assert selected(f, [a['fact_id']], None, history=True)['facts'][0]['fact'] == a


@pytest.mark.parametrize('drift', ['native', 'context', 'binding', 'login', 'permission', 'principal'])
def test_fresh_and_history_both_recheck_current_trusted_viewer_and_context(tmp_path, drift):
    f = tool_state(tmp_path)
    fact = f.invoke()['fact']
    operation = issuing_input(f, f.grant)
    ctx, principal = context(f), f.principal
    if drift in {'native', 'context', 'binding'}:
        field = {'native': 'native_id', 'context': 'context_id', 'binding': 'binding_fingerprint'}[drift]
        ctx = replace(ctx, **{field: 'other'})
    elif drift == 'login':
        f.state.sessions.revoke(f.session.token)
    elif drift == 'permission':
        change(f, "UPDATE role_bindings SET active=0 WHERE role='sre'")
    else:
        principal = replace(principal, actor_id=f.state.users['bob'])
    assert selected(f, [fact['fact_id']], operation, ctx=ctx, principal=principal) == ([], set())
    result = selected(f, [fact['fact_id']], operation, history=True, ctx=ctx, principal=principal)
    assert result['facts'] == result['fact_context']['references'] == []


def test_retained_journal_reference_survives_payload_purge_without_rebuilding_body(tmp_path):
    f = tool_state(tmp_path)
    fact = f.invoke()['fact']
    operation = issuing_input(f, f.grant)
    expiry = rows(f, 'tool_fact_payloads')[0]['chat_expires_at']
    before = {name: rows(f, name) for name in ('tool_calls', 'tool_grants', 'tool_session_anchors')}
    assert f.core.purge_expired_payloads(expiry) == 1
    assert selected(f, [fact['fact_id']], operation) == ([], {fact['fact_id']})
    history = selected(f, [fact['fact_id']], None, history=True)
    assert history['facts'] == []
    assert history['fact_context']['references'] == [dict(fact_id=fact['fact_id'], origin_input_id=operation,
                                                        observed_at=None, relation='unknown')]
    assert {name: rows(f, name) for name in before} == before
    assert rows(f, 'tool_fact_payloads') == []


def proof_event(operation, revision, refs, *, seq, start_seq, input_seq, end_seq):
    return {'seq': seq, 'type': 'answer', 'time': '2026-10-26T00:00:00Z',
            'display': {'summary': 'Original answer', 'text': 'Original answer', 'input_id': operation, 'fact_refs': refs},
            'handoff_proof': {'input_id': operation, 'model_revision': revision,
                             'input_seq': input_seq, 'turn_start_seq': start_seq, 'turn_end_seq': end_seq}}


def test_chat_analysis_and_each_history_use_their_own_input_without_requery(tmp_path):
    f = scene(tmp_path)
    first, _ = f.submit(start(f.state.target_id))
    native = f.runtime.native_ids[-1]
    initial = f.runtime.calls[-1]['facts'][0]
    a = f.invoke()['fact']
    second, _ = f.submit(continuation(f, 'second'))
    b = f.invoke()['fact']
    f.runtime.states[native]['fact_refs'] = [initial['fact_id'], a['fact_id'], b['fact_id'], 'forged']
    revision = f.runtime.calls[-1]['model_revision']
    f.runtime.pages[native] = {'native_id': native, 'events': [
        proof_event(first['input_id'], revision, [initial['fact_id'], a['fact_id']], seq=3, start_seq=0, input_seq=1, end_seq=4),
        proof_event(second['input_id'], revision, [a['fact_id'], b['fact_id']], seq=8, start_seq=5, input_seq=6, end_seq=9),
        {'seq': 10, 'type': 'answer', 'time': '2026-10-26T00:00:00Z',
         'display': {'summary': 'Legacy answer', 'text': 'Keep old text', 'fact_refs': [a['fact_id']]}}],
        'has_more': False, 'next_cursor': None}
    before = len(f.runtime.calls), query_count(f.state), rows(f, 'tool_calls'), rows(f, 'dsh_chat_inputs')
    analysis = f.core.analysis(f.session, f.chat_id, request_id='analysis')
    refs = analysis['result']['fact_context']['references']
    assert [ref['relation'] for ref in refs] == ['historical', 'historical', 'same_input']
    assert refs[0]['observed_at'] == initial['observed_at']
    assert analysis['result']['fact_context']['input_operation_id'] == second['input_id']
    history = f.core.history(f.session, f.chat_id, request_id='history')
    assert [event['fact_context']['input_operation_id'] for event in history['events']] == [first['input_id'], second['input_id'], None]
    assert [ref['relation'] for ref in history['events'][0]['fact_context']['references']] == ['same_input', 'same_input']
    assert [ref['relation'] for ref in history['events'][1]['fact_context']['references']] == ['historical', 'same_input']
    assert history['events'][2]['display']['text'] == 'Keep old text'
    assert history['events'][2]['fact_context']['references'][0]['relation'] == 'unknown'
    assert history['events'][2]['fact_context']['references'][0]['origin_input_id'] == first['input_id']
    assert (len(f.runtime.calls), query_count(f.state), rows(f, 'tool_calls'), rows(f, 'dsh_chat_inputs')) == before
    # Cursor/epoch rotation and pagination never relabel an older event as the latest input.
    f.runtime.epoch = 'restarted'
    old = f.core.history(f.session, f.chat_id, request_id='cold-history', limit=1)['events'][0]
    assert old['fact_context'] == history['events'][0]['fact_context']


@pytest.mark.parametrize('query,status', [
    ('ids=generic-fact', 400), ('ids=generic-fact&view=input', 400),
    ('ids=generic-fact&view=history&input_operation_id=other', 400),
    ('ids=generic-fact&view=input&input_operation_id=', 400),
    ('ids=generic-fact&view=history&view=history', 400),
    ('ids=generic-fact&view=history', 200),
])
def test_facts_get_requires_explicit_view_without_runtime_or_compatibility(tmp_path, query, status):
    f = fact_state(tmp_path)
    fact = generic(f)
    persist(f, fact, revision=fact['tool_revision'])
    adapter = facts_api(f)
    route = '/api/v1/chat/sessions/chat-1/analysis/facts'
    response = []
    handler = SimpleNamespace(command='GET', path=route + '?' + query,
                              write_json=lambda code, value: response.append((code, value)))
    assert adapter.dispatch(handler, route)
    assert response[0][0] == status
    if status == 200:
        body = validate('DshFactsResponse', response[0][1])
        assert body['facts'][0]['fact'] == fact
        assert body['fact_context']['input_operation_id'] is None
        assert body['fact_context']['references'][0]['relation'] == 'unknown'


def test_facts_input_view_filters_exact_receipt_while_explicit_history_keeps_originals(tmp_path):
    from apps.aiops_k8s_gateway.dsh_chat_http import DshChatHTTPAdapter
    f = scene(tmp_path)
    first, _ = f.submit(start(f.state.target_id))
    a = f.invoke()['fact']
    second, _ = f.submit(continuation(f, 'next'))
    b = f.invoke()['fact']
    adapter = DshChatHTTPAdapter(f.core, lambda _: (f.session, 'cookie'), lambda *_: True,
                                lambda _: 'facts', lambda code, message, rid: {'error': {'code': code}})
    def forbidden(*_args, **_kwargs):
        raise AssertionError('facts GET must not access Runtime')
    f.runtime.health = f.runtime.view = f.runtime.history = f.runtime.submit = forbidden
    route = f'/api/v1/chat/sessions/{f.chat_id}/analysis/facts'
    def get(query):
        reply = []
        handler = SimpleNamespace(command='GET', path=route + '?ids=' + a['fact_id'] + ',' + b['fact_id'] + '&' + query,
                                  write_json=lambda code, body: reply.append((code, body)))
        assert adapter.dispatch(handler, route)
        return reply[0]
    code, body = get('view=input&input_operation_id=' + second['input_id'])
    assert code == 200
    validate('DshFactsResponse', body)
    assert [item['fact'] for item in body['facts']] == [b]
    assert [item['tool_revision'] for item in body['facts']] == [b['tool_revision']]
    assert body['fact_context']['references'][0]['relation'] == 'same_input'
    code, body = get('view=history')
    assert code == 200 and [item['fact'] for item in body['facts']] == [a, b]
    assert [item['tool_revision'] for item in body['facts']] == [a['tool_revision'], b['tool_revision']]
    assert [ref['origin_input_id'] for ref in body['fact_context']['references']] == [first['input_id'], second['input_id']]
    assert all(ref['relation'] == 'unknown' for ref in body['fact_context']['references'])
    assert get('view=input&input_operation_id=foreign-input')[0] == 404
    assert get('view=input&input_operation_id=' + first['input_id'] + '&input_operation_id=' + second['input_id'])[0] == 400


def test_prefetch_time_and_fact_identity_roll_back_together_before_dispatch(tmp_path):
    from apps.aiops_k8s_gateway.dsh_chat import DshChatError
    f = scene(tmp_path)
    with f.state.database.connect() as conn:
        conn.execute("CREATE TRIGGER reject_time BEFORE UPDATE OF fact_observed_at ON dsh_chat_inputs BEGIN SELECT RAISE(ABORT,'injected'); END")
    with pytest.raises(DshChatError):
        f.submit(start(f.state.target_id))
    receipt = rows(f, 'dsh_chat_inputs')[0]
    assert receipt['fact_id'] is None and receipt['fact_digest'] is None and receipt['fact_observed_at'] is None
    assert f.runtime.calls == []
    assert query_count(f.state) == 1  # original authorized prefetch Command is retained


def test_wrong_native_input_still_withholds_analysis_result_instead_of_relabeling(tmp_path):
    f = scene(tmp_path)
    f.submit(start(f.state.target_id))
    original_view = f.runtime.view
    f.runtime.view = lambda *args, **kwargs: {**original_view(*args, **kwargs), 'input_operation_id': 'another-input'}
    view = f.core.analysis(f.session, f.chat_id, request_id='wrong-input')
    assert view['execution'] == 'unknown' and 'result' not in view


@pytest.mark.parametrize('fault', ['revision', 'input', 'sequence'])
def test_history_without_matching_original_proof_stays_readable_and_unknown(tmp_path, fault):
    f = scene(tmp_path)
    receipt, _ = f.submit(start(f.state.target_id))
    fact = f.runtime.calls[-1]['facts'][0]
    native = f.runtime.native_ids[-1]
    event = proof_event(receipt['input_id'], receipt['model_revision'], [fact['fact_id']],
                        seq=3, start_seq=0, input_seq=1, end_seq=4)
    if fault == 'revision':
        event['handoff_proof']['model_revision'] = 'another-revision'
    elif fault == 'input':
        event['handoff_proof']['input_id'] = 'another-input'
    else:
        event['handoff_proof']['turn_end_seq'] = 2
    f.runtime.pages[native] = {'native_id': native, 'events': [event], 'has_more': False, 'next_cursor': None}
    projected = f.core.history(f.session, f.chat_id, request_id='unproved')['events'][0]
    assert projected['display']['text'] == 'Original answer'
    assert projected['display']['fact_refs'] == [fact['fact_id']]
    assert projected['fact_context']['input_operation_id'] is None
    assert projected['fact_context']['references'][0]['origin_input_id'] == receipt['input_id']
    assert projected['fact_context']['references'][0]['relation'] == 'unknown'
    assert 'handoff' not in projected


def test_old_prefetch_time_is_explicitly_unknown_without_erasing_the_reference(tmp_path):
    f = scene(tmp_path)
    receipt, _ = f.submit(start(f.state.target_id))
    fact = f.runtime.calls[-1]['facts'][0]
    with f.state.database.connect() as conn:
        conn.execute('UPDATE dsh_chat_inputs SET fact_observed_at=NULL WHERE input_id=?', (receipt['input_id'],))
    projected = f.core.analysis(f.session, f.chat_id, request_id='legacy-time')['result']
    assert projected['fact_refs'] == [fact['fact_id']]
    assert projected['fact_context']['references'] == [dict(fact_id=fact['fact_id'],
        origin_input_id=receipt['input_id'], observed_at=None, relation='same_input')]
