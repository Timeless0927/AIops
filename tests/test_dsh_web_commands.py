"""Public Gateway Web commands: actual authorization/SQLite receipts, controlled runtime."""
import copy
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from apps.aiops_k8s_gateway.dsh_chat import DshChatError
from apps.aiops_k8s_gateway.chat_attachments import ChatAttachmentError
from apps.aiops_k8s_gateway.dsh_web_commands import DshWebCommands
from apps.aiops_k8s_gateway.dsh_runtime_client import DshRuntimeError
from apps.aiops_k8s_gateway.resource_authorization import ResourceReadError
from dsh_gateway_fixtures import gateway_state
from test_gateway_dsh_chat import Runtime, module, start
from test_gateway_dsh_messages import core as attachment_chat


class JournalRuntime(Runtime):
    def __init__(self):
        super().__init__()
        self.proof, self.cancel_calls, self.delay, self.cancel_failure = True, [], None, False
        self.overrides = {}

    def submit(self, native_id, payload):
        if self.delay:
            entered, release = self.delay
            entered.set()
            assert release.wait(5)
        result = super().submit(native_id, payload)
        return {**result, 'message_id': 'message-' + payload['operation_id']}

    def view(self, native_id, *, runtime_epoch):
        value = super().view(native_id, runtime_epoch=runtime_epoch)
        matching = next((p for p in reversed(self.calls) if p['operation_id'] == value['input_operation_id']), {})
        return {**value, 'client_request_id': matching.get('client_request_id') if self.proof else None,
                'message_id': 'message-' + matching['operation_id'] if matching and self.proof else None,
                **self.overrides}

    def cancel(self, native_id, payload):
        self.cancel_calls.append((native_id, copy.deepcopy(payload)))
        if self.cancel_failure:
            raise DshRuntimeError('runtime_unavailable', 'lost cancellation', uncertain=True)
        return {'cancelled': True}


def scene(tmp_path, *, resource=False):
    state = gateway_state(tmp_path)
    runtime = JournalRuntime()
    core, chats, _ = module(state, runtime)
    alice = state.session()
    chat = chats.create(alice.actor.actor_id, idempotency_key='web-chat', engine='dsh')['id']
    value = start(state.target_id) if resource else {'action': 'message', 'content': 'seed',
        'attachment_ids': [], 'expected_cursor': None, 'idempotency_key': 'seed'}
    core.submit_input(alice, chat, value, request_id='seed')
    native = core.readable_native(alice, chat, request_id='open')['native_id']
    commands = DshWebCommands(chat=core, database=state.database, runtime=runtime, clock=lambda: state.now[0])
    payload = {'sessionId': native, 'requestId': 'web-request-1', 'mode': 'queue',
               'content': [{'type': 'text', 'text': 'a controlled question'}]}
    return state, core, runtime, commands, alice, chat, payload


def failure(call, code):
    with pytest.raises((DshChatError, ResourceReadError, ChatAttachmentError)) as error:
        call()
    assert error.value.code == code
    return error.value


def web_rows(state, chat):
    with state.database.connect() as conn:
        return [dict(row) for row in conn.execute('SELECT * FROM dsh_chat_inputs WHERE chat_id=? AND client_request_id IS NOT NULL', (chat,))]


def test_prompt_replay_body_conflict_and_restart_have_one_durable_receipt(tmp_path):
    state, core, runtime, commands, alice, chat, payload = scene(tmp_path)
    assert commands.prompt(alice, payload, request_id='first') == {'accepted': True}
    runtime.epoch = 'new-runtime-epoch'
    for _ in range(2):
        assert commands.prompt(alice, payload, request_id='repeated') == {'accepted': True}
    failure(lambda: commands.prompt(alice, {**payload, 'content': [{'type': 'text', 'text': 'different'}]}, request_id='conflict'), 'idempotency_conflict')
    failure(lambda: commands.prompt(alice, {**payload, 'attachment_ids': ['different']}, request_id='files-conflict'), 'idempotency_conflict')
    restarted, _, _ = module(state, runtime, epoch='gateway-restarted')
    again = DshWebCommands(chat=restarted, database=state.database, runtime=runtime)
    assert again.prompt(alice, payload, request_id='restart') == {'accepted': True}
    rows = web_rows(state, chat)
    assert len(rows) == 1 and rows[0]['admission'] == 'submitted'
    assert len(runtime.calls) == 2 and runtime.calls[-1]['client_request_id'] == payload['requestId']
    assert rows[0]['native_message_id'] == 'message-' + rows[0]['input_id']


def test_web_txt_prompt_binds_one_input_and_preserves_client_request_id(tmp_path):
    state = gateway_state(tmp_path)
    runtime = JournalRuntime()
    runtime.revision = runtime.model_revision
    chat_module, chats, files, _ = attachment_chat(state, runtime)
    session = state.session()
    owner = session.actor.actor_id
    chat = chats.create(owner, engine='dsh', idempotency_key='chat')['id']
    chat_module.submit_input(session, chat, {'action': 'message', 'content': 'seed', 'idempotency_key': 'seed',
                                            'attachment_ids': [], 'expected_cursor': None}, request_id='seed')
    native = chat_module.readable_native(session, chat, request_id='open')['native_id']
    draft = files.reserve(owner, chat, filename='note.txt', content_type='text/plain', declared_size=4, idempotency_key='reserve')
    ready = files.upload(owner, chat, draft['id'], b'note', idempotency_key='upload')
    commands = DshWebCommands(chat=chat_module, database=state.database, runtime=runtime)
    request = {'sessionId': native, 'requestId': 'sdk-id', 'content': [{'type': 'text', 'text': 'read'}],
               'mode': 'queue', 'attachment_ids': [ready['id']]}
    assert commands.prompt(session, request, request_id='http-id') == {'accepted': True}
    [receipt] = web_rows(state, chat)
    assert files.list(owner, chat)[0]['input_id'] == receipt['input_id']
    assert len(runtime.calls) == 2 and set(runtime.states) == {native}
    wire = runtime.calls[-1]
    assert (wire['client_request_id'], wire['operation_id']) == ('sdk-id', receipt['input_id'])
    assert receipt['native_message_id'] == 'message-' + wire['operation_id']
    assert [(item['attachment_id'], item['text']) for item in wire['attachments']] == [(ready['id'], 'note')]


def test_concurrent_prompt_reserves_once_and_pending_replay_never_dispatches(tmp_path):
    state, _, runtime, commands, alice, chat, payload = scene(tmp_path)
    entered, release = threading.Event(), threading.Event()
    runtime.delay = entered, release
    with ThreadPoolExecutor(max_workers=2) as workers:
        pending = workers.submit(commands.prompt, alice, payload, request_id='first')
        assert entered.wait(5)
        try:
            failure(lambda: commands.prompt(alice, payload, request_id='concurrent'), 'aiops/submit-uncertain')
            assert len(web_rows(state, chat)) == 1 and len(runtime.calls) == 1
        finally:
            release.set()
        assert pending.result(5) == {'accepted': True}
    assert len(runtime.calls) == 2 and len(web_rows(state, chat)) == 1


@pytest.mark.parametrize('mismatch', [None, 'client_request_id', 'message_id', 'input_operation_id', 'input_runtime_epoch', 'input_profile_digest', 'capacity_class', 'model_revision', 'input_seq'])
def test_uncertain_reconciliation_requires_exact_journal_identity_and_never_resends(tmp_path, mismatch):
    state, _, runtime, commands, alice, chat, payload = scene(tmp_path)
    runtime.lose_receipt = True
    failure(lambda: commands.prompt(alice, payload, request_id='lost-ack'), 'aiops/submit-uncertain')
    assert web_rows(state, chat)[0]['admission'] == 'uncertain'
    runtime.lose_receipt = False
    if mismatch:
        runtime.overrides[mismatch] = -1 if mismatch == 'input_seq' else None if mismatch == 'message_id' else 'wrong'
    for _ in range(3):
        if mismatch:
            failure(lambda: commands.prompt(alice, payload, request_id='reconcile'), 'aiops/submit-uncertain')
        else:
            assert commands.prompt(alice, payload, request_id='reconcile') == {'accepted': True}
    assert len(runtime.calls) == 2
    assert web_rows(state, chat)[0]['admission'] == ('uncertain' if mismatch else 'submitted')


def test_missing_journal_proof_stays_uncertain_after_restart_and_blocks_new_web_input(tmp_path):
    state, _, runtime, commands, alice, chat, payload = scene(tmp_path)
    runtime.lose_receipt, runtime.proof = True, False
    failure(lambda: commands.prompt(alice, payload, request_id='lost'), 'aiops/submit-uncertain')
    restarted, _, _ = module(state, runtime, epoch='restarted')
    again = DshWebCommands(chat=restarted, database=state.database, runtime=runtime)
    failure(lambda: again.prompt(alice, payload, request_id='same'), 'aiops/submit-uncertain')
    failure(lambda: again.prompt(alice, {**payload, 'requestId': 'new'}, request_id='new'), 'input_in_progress')
    assert len(runtime.calls) == 2 and len(web_rows(state, chat)) == 1


def test_owner_ready_attachment_and_revoked_resource_gates_prevent_writes(tmp_path):
    state, core, runtime, commands, alice, chat, payload = scene(tmp_path, resource=True)
    bob = state.session('bob')
    failure(lambda: commands.prompt(bob, payload, request_id='other'), 'not_found')
    failure(lambda: commands.cancel(bob, {'sessionId': payload['sessionId']}, rpc_id='C', request_id='other'), 'not_found')
    core._model_status = lambda _: {'readiness': 'not_ready', 'configuration_revision': None,
        'runtime': {'state': 'unconfigured', 'active_model_revision': None, 'runtime_epoch': runtime.epoch}}
    failure(lambda: commands.prompt(alice, payload, request_id='not-ready'), 'provider_not_ready')
    core, _, _ = module(state, runtime)
    commands.chat = core
    failure(lambda: commands.prompt(alice, {**payload, 'attachment_ids': ['missing']}, request_id='attachment'), 'attachment_unavailable')
    with state.database.connect() as conn:
        conn.execute('UPDATE role_bindings SET active=0 WHERE id=?', (state.role_id,))
    failure(lambda: commands.prompt(alice, payload, request_id='revoked'), 'not_found')
    failure(lambda: commands.cancel(alice, {'sessionId': payload['sessionId']}, rpc_id='C', request_id='revoked'), 'not_found')
    assert len(runtime.calls) == 1 and not runtime.cancel_calls and not web_rows(state, chat)


def test_cancel_idle_and_duplicate_freeze_target_without_any_input_receipt(tmp_path):
    state, _, runtime, commands, alice, chat, payload = scene(tmp_path)
    target = {'sessionId': payload['sessionId']}
    assert commands.cancel(alice, target, rpc_id='idle', request_id='idle') == {'cancelled': False, 'reason': 'idle'}
    assert runtime.cancel_calls == []
    runtime.overrides.update(execution='running', turn_start_seq=10, turn_end_seq=-1)
    assert commands.cancel(alice, target, rpc_id='active', request_id='active') == {'cancelled': True}
    runtime.overrides.update(turn_start_seq=20)
    assert commands.cancel(alice, target, rpc_id='active', request_id='old-replay') == {'cancelled': True}
    assert commands.cancel(alice, target, rpc_id='idle', request_id='idle-replay') == {'cancelled': False, 'reason': 'idle'}
    assert len(runtime.cancel_calls) == 1 and runtime.cancel_calls[0][1]['turn'] == 10
    assert not web_rows(state, chat) and len(runtime.calls) == 1
    with state.database.connect() as conn:
        rows = conn.execute('SELECT rpc_id,runtime_epoch,turn_start_seq,result_json FROM dsh_chat_cancels').fetchall()
        assert len(rows) == 2 and rows[1]['turn_start_seq'] == 10
        assert conn.execute('SELECT count(*) FROM admin_audit WHERE action=\'dsh_cancel\'').fetchone()[0] == 3


def test_cancel_uncertain_replay_and_concurrent_attempt_never_send_again(tmp_path):
    state, _, runtime, commands, alice, chat, payload = scene(tmp_path)
    target = {'sessionId': payload['sessionId']}
    runtime.overrides.update(execution='running', turn_start_seq=10, turn_end_seq=-1)
    runtime.cancel_failure = True
    failure(lambda: commands.cancel(alice, target, rpc_id='lost', request_id='first'), 'aiops/cancel-uncertain')
    runtime.cancel_failure = False
    runtime.overrides['turn_start_seq'] = 20
    failure(lambda: commands.cancel(alice, target, rpc_id='lost', request_id='repeat'), 'aiops/cancel-uncertain')
    assert len(runtime.cancel_calls) == 1 and not web_rows(state, chat)


def test_concurrent_cancel_keeps_first_frozen_target_and_pending_replay_never_posts(tmp_path):
    state, _, runtime, commands, alice, chat, payload = scene(tmp_path)
    runtime.overrides.update(execution='running', turn_start_seq=10, turn_end_seq=-1)
    entered, release = threading.Event(), threading.Event()
    real_cancel = runtime.cancel
    def delayed(native_id, target):
        entered.set()
        assert release.wait(5)
        return real_cancel(native_id, target)
    runtime.cancel = delayed
    target = {'sessionId': payload['sessionId']}
    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(commands.cancel, alice, target, rpc_id='C', request_id='first')
        assert entered.wait(5)
        try:
            runtime.overrides['turn_start_seq'] = 20
            failure(lambda: commands.cancel(alice, target, rpc_id='C', request_id='duplicate'), 'aiops/cancel-uncertain')
        finally:
            release.set()
        assert first.result(5) == {'cancelled': True}
    assert runtime.cancel_calls == [(payload['sessionId'], {'cancelId': 'C', 'runtime_epoch': runtime.epoch, 'turn': 10})]
    assert not web_rows(state, chat) and len(runtime.calls) == 1
