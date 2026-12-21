"""Receipt-backed status, safe original question, and read-only exact reconciliation."""
import sqlite3

import pytest

from aiops.contracts.dsh import DshContractError, validate
from apps.aiops_k8s_gateway.dsh_runtime_client import DshRuntimeError
from test_dsh_web_commands import scene, failure, web_rows
from test_dsh_web_commands_http import Request as OriginalRequest, boundary, envelope


class Request(OriginalRequest):
    def write_json(self, status, payload, **kwargs):
        super().write_json(status, payload)
        self.response_headers = kwargs.get("headers", {})


def test_prompt_redaction_length_boundary_returns_rpc_error_and_rolls_back(tmp_path):
    state, _, runtime, commands, alice, chat, payload = scene(tmp_path)
    adapter = boundary(state, commands)
    with state.database.connect() as conn:
        before = [dict(row) for row in conn.execute('SELECT * FROM dsh_chat_inputs')]
    dispatches = len(runtime.calls)
    payload['content'][0]['text'] = 'a' * 3992 + ' token=x'
    assert len(payload['content'][0]['text']) == 4000
    rejected = Request(envelope('prompt', payload), alice.token)
    assert adapter.dispatch(rejected, '/dsh/api/session/prompt')
    assert rejected.status == 200 and rejected.response == {
        'type': 'server-response', 'rpcId': 'transport-id',
        'result': {'ok': False, 'error': {'code': 'invalid_request', 'message': 'Invalid analysis input', 'details': {}}}}
    with state.database.connect() as conn:
        assert [dict(row) for row in conn.execute('SELECT * FROM dsh_chat_inputs')] == before
    assert not web_rows(state, chat) and len(runtime.calls) == dispatches
    # The rejected transaction leaves the same requestId available for a valid boundary value.
    payload['content'][0]['text'] = 'a' * 3989 + ' token=x'
    accepted = Request(envelope('prompt', payload), alice.token)
    assert adapter.dispatch(accepted, '/dsh/api/session/prompt')
    assert accepted.status == 200 and accepted.response['result'] == {'ok': True, 'value': {'accepted': True}}
    rows = web_rows(state, chat)
    assert len(rows) == 1 and rows[0]['admission'] == 'submitted'
    safe = 'a' * 3989 + ' [REDACTED]'
    assert len(safe) == 4000 and rows[0]['client_content'] == safe
    assert len(runtime.calls) == dispatches + 1 and runtime.calls[-1]['content'] == safe


def test_pending_status_survives_restart_and_reconciles_without_dispatch(tmp_path):
    state, core, runtime, commands, alice, chat, payload = scene(tmp_path)
    payload['content'][0]['text'] = 'question password=secret-value'
    runtime.lose_receipt, runtime.proof = True, False
    failure(lambda: commands.prompt(alice, payload, request_id='ack-lost'), 'aiops/submit-uncertain')
    for _ in range(2):
        value = commands.inputs(alice, payload['sessionId'], request_id='read')
        validate('DshPendingInputs', value)
        assert len(value['items']) == 1
        item = value['items'][0]
        assert item['request_id'] == payload['requestId'] and item['state'] == 'uncertain'
        assert 'secret-value' not in item['content'] and 'question' in item['content']
        assert item['created_at'] == state.now[0]
    # Re-open the owning module against the same persisted receipt.
    from test_gateway_dsh_chat import module
    restarted, _, _ = module(state, runtime, epoch='restarted')
    assert restarted.pending_inputs(alice, chat, request_id='reload') == value
    runtime.proof = True
    assert commands.inputs(alice, payload['sessionId'], request_id='proof') == {'items': []}
    assert len(runtime.calls) == 2 and web_rows(state, chat)[0]['admission'] == 'submitted'
    assert commands.prompt(alice, payload, request_id='same-key') == {'accepted': True}
    assert len(runtime.calls) == 2


def test_status_cookie_owner_and_resource_boundary(tmp_path):
    state, core, runtime, commands, alice, chat, payload = scene(tmp_path, resource=True)
    runtime.lose_receipt, runtime.proof = True, False
    failure(lambda: commands.prompt(alice, payload, request_id='lost'), 'aiops/submit-uncertain')
    path = '/api/v1/dsh-web/sessions/' + payload['sessionId'] + '/inputs'
    adapter = boundary(state, commands)
    for session, expected in [(None, 401), (alice, 200), (state.session('bob'), 404)]:
        request = Request({}, session.token if session else None)
        request.command = 'GET'
        assert adapter.dispatch(request, path) and request.status == expected
        if expected == 200:
            assert request.response_headers['Cache-Control'] == 'no-store'
    with state.database.connect() as conn:
        conn.execute('UPDATE role_bindings SET active=0 WHERE id=?', (state.role_id,))
    request = Request({}, alice.token); request.command = 'GET'
    adapter.dispatch(request, path)
    assert request.status == 404 and len(runtime.calls) == 2


def test_unknown_status_read_failure_does_not_discard_persisted_question(tmp_path):
    _, core, runtime, commands, alice, chat, payload = scene(tmp_path)
    runtime.lose_receipt, runtime.proof = True, False
    failure(lambda: commands.prompt(alice, payload, request_id='lost'), 'aiops/submit-uncertain')
    def unavailable(*_args, **_kwargs):
        raise DshRuntimeError('runtime_unavailable', 'controlled unavailable')
    runtime.view = unavailable
    assert core.pending_inputs(alice, chat, request_id='unavailable')['items'][0]['content'] == 'a controlled question'
    assert len(runtime.calls) == 2


def test_status_dto_is_closed_and_question_is_immutable(tmp_path):
    state, _, runtime, commands, alice, chat, payload = scene(tmp_path)
    runtime.lose_receipt, runtime.proof = True, False
    failure(lambda: commands.prompt(alice, payload, request_id='lost'), 'aiops/submit-uncertain')
    with state.database.connect() as conn, pytest.raises(sqlite3.IntegrityError):
        conn.execute('UPDATE dsh_chat_inputs SET client_content=? WHERE chat_id=? AND client_request_id IS NOT NULL', ('changed', chat))
    with pytest.raises(DshContractError):
        validate('DshPendingInputs', {'items': [], 'owner': True})
    with pytest.raises(DshContractError):
        validate('DshPendingInputs', {'items': [{'request_id': 'R', 'content': 'Q', 'created_at': 1, 'state': 'submitted'}]})


def test_upgrade_from_108_preserves_prior_receipt_without_inventing_question(tmp_path, monkeypatch):
    from apps.aiops_k8s_gateway import gateway_db
    from apps.aiops_k8s_gateway.chat_sessions import ChatSessions
    from dsh_gateway_fixtures import gateway_state
    scene(tmp_path / 'register')
    with monkeypatch.context() as patch:
        patch.setattr(gateway_db, '_MIGRATIONS', {v: sql for v, sql in gateway_db._MIGRATIONS.items() if v < 109})
        state = gateway_state(tmp_path / 'old')
        chats = ChatSessions(state.database, clock=lambda: state.now[0])
        alice = state.session()
        chat = chats.create(alice.actor.actor_id, idempotency_key='old', engine='dsh')['id']
        with state.database.connect() as conn:
            conn.execute("INSERT INTO dsh_chat_links VALUES (?, 'old-native', NULL, NULL, ?, 1)", (chat, 'a' * 64))
            conn.execute("""INSERT INTO dsh_chat_inputs
                (input_id,chat_id,idempotency_key,request_hash,actor_id,action,admission,process_epoch,runtime_epoch,
                 created_at,updated_at,capacity_class,input_profile_digest,client_request_id)
                VALUES ('old-input',?,'old-key',?,?,'message','uncertain','gateway','runtime',1,1,'interactive',?,'old-web-R')""",
                (chat, 'a' * 64, alice.actor.actor_id, 'a' * 64))
            before = dict(conn.execute('SELECT * FROM dsh_chat_inputs').fetchone())
    with state.database.connect() as conn:
        after = dict(conn.execute('SELECT * FROM dsh_chat_inputs').fetchone())
        assert {key: after[key] for key in before} == before
        assert after['client_content'] is None
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
