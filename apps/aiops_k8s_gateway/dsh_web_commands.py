"""Gateway-owned explicit Web inputs and independent frozen cancellation actions."""
from __future__ import annotations

import hashlib
import json
import time
import uuid

from aiops.contracts.dsh import canonical_json, validate
from .dsh_chat import DshChatError
from .dsh_runtime_client import DshRuntimeError
from .gateway_audit import insert_admin_audit


class DshWebCommands:
    def __init__(self, *, chat, database, runtime, clock=time.time, id_factory=lambda: uuid.uuid4().hex):
        self.chat, self.database, self.runtime = chat, database, runtime
        self.clock, self.id_factory = clock, id_factory

    def prompt(self, session, payload, *, request_id):
        value, content = prompt_input(payload)
        chat_id = self.chat.native_chat(session, value['sessionId'], request_id=request_id)
        digest = hashlib.sha256(canonical_json({'web_prompt': value})).hexdigest()
        try:
            receipt = self.chat.client_submission(session, chat_id, value['requestId'], digest, request_id=request_id)
        except DshRuntimeError:
            raise DshChatError('aiops/submit-uncertain', '结果未确认，不会自动重发') from None
        if receipt is None:
            state = self.chat.analysis(session, chat_id, request_id=request_id)
            try:
                receipt, _ = self.chat.submit_input(session, chat_id, {'action': 'message', 'content': content,
                    'attachment_ids': value['attachment_ids'],
                    'expected_cursor': None if state['execution'] == 'not_started' else state['cursor'],
                    'idempotency_key': 'web:' + hashlib.sha256(value['requestId'].encode()).hexdigest()},
                    request_id=request_id, client_request_id=value['requestId'], client_request_hash=digest)
            except DshChatError as exc:
                if exc.code == 'dispatch_uncertain':
                    raise DshChatError('aiops/submit-uncertain', '结果未确认，不会自动重发', submission=exc.submission) from exc
                raise
        if receipt['admission'] != 'submitted':
            code = 'aiops/submit-uncertain' if receipt['admission'] in {'reserved', 'uncertain'} else receipt.get('error_code', 'input_rejected')
            raise DshChatError(code, '输入结果未确认，不会自动重发' if code == 'aiops/submit-uncertain' else '输入未被受理', submission=receipt)
        return {'accepted': True}

    def inputs(self, session, native_id, *, request_id):
        chat_id = self.chat.native_chat(session, identity(native_id), request_id=request_id)
        return self.chat.pending_inputs(session, chat_id, request_id=request_id)

    def chat_link(self, session, native_id, *, request_id):
        chat_id = self.chat.native_chat(session, identity(native_id), request_id=request_id)
        return validate('DshWebChatLink', {'chat_session_id': chat_id})

    def cancel(self, session, payload, *, rpc_id, request_id):
        if not isinstance(payload, dict) or set(payload) != {'sessionId'}:
            raise DshChatError('invalid_request', 'Invalid cancellation')
        native_id = identity(payload['sessionId'])
        rpc_id = identity(rpc_id) if rpc_id is not None else self.id_factory()
        chat_id = self.chat.native_chat(session, native_id, request_id=request_id)
        with self.database.connect() as conn:
            prior = conn.execute('SELECT * FROM dsh_chat_cancels WHERE chat_id=? AND rpc_id=?', (chat_id, rpc_id)).fetchone()
        if prior is not None:
            return self._cancel_result(prior)
        health = self.runtime.health(require_ready=False)
        native = self.runtime.view(native_id, runtime_epoch=health['runtime_epoch'])
        turn = native.get('turn_start_seq', -1)
        active = turn >= 0 and native.get('turn_end_seq', -1) < turn
        self.chat.native_chat(session, native_id, request_id=request_id)
        idle = None if active else {'cancelled': False, 'reason': 'idle'}
        with self.database.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            prior = conn.execute('SELECT * FROM dsh_chat_cancels WHERE chat_id=? AND rpc_id=?', (chat_id, rpc_id)).fetchone()
            if prior is not None:
                return self._cancel_result(prior)
            conn.execute('INSERT INTO dsh_chat_cancels VALUES (?,?,?,?,?,?,NULL,?)',
                (chat_id, rpc_id, session.actor.actor_id, health['runtime_epoch'], turn,
                 json.dumps(idle) if idle else None, self.clock()))
            self._audit(conn, session, chat_id, rpc_id, health['runtime_epoch'], turn, 'idle' if idle else 'reserved', request_id)
        if idle:
            return idle
        try:
            self.chat.native_chat(session, native_id, request_id=request_id)
            result = validate('DshCancelResult', self.runtime.cancel(native_id,
                {'cancelId': rpc_id, 'runtime_epoch': health['runtime_epoch'], 'turn': turn}))
        except Exception:
            with self.database.connect() as conn:
                conn.execute("UPDATE dsh_chat_cancels SET error_code='aiops/cancel-uncertain' WHERE chat_id=? AND rpc_id=?", (chat_id, rpc_id))
                self._audit(conn, session, chat_id, rpc_id, health['runtime_epoch'], turn, 'uncertain', request_id)
            raise DshChatError('aiops/cancel-uncertain', '取消结果未确认，不会自动重发') from None
        with self.database.connect() as conn:
            conn.execute('UPDATE dsh_chat_cancels SET result_json=? WHERE chat_id=? AND rpc_id=?', (json.dumps(result), chat_id, rpc_id))
            self._audit(conn, session, chat_id, rpc_id, health['runtime_epoch'], turn,
                        'cancelled' if result['cancelled'] else result['reason'], request_id)
        return result

    @staticmethod
    def _cancel_result(row):
        if row['result_json'] is not None:
            return validate('DshCancelResult', json.loads(row['result_json']))
        raise DshChatError(row['error_code'] or 'aiops/cancel-uncertain', '取消结果未确认，不会自动重发')

    def _audit(self, conn, session, chat_id, rpc_id, epoch, turn, result, request_id):
        insert_admin_audit(conn, actor_id=session.actor.actor_id, target_type='dsh_cancel', target_id=chat_id,
            action='dsh_cancel', reason='explicit_user_cancel', before=None,
            after={'rpc_id': rpc_id, 'runtime_epoch': epoch, 'turn_start_seq': turn}, result=result,
            request_id=request_id, clock=self.clock)


def identity(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 200:
        raise DshChatError('invalid_request', 'Invalid request identity')
    return value


def prompt_input(payload):
    if (not isinstance(payload, dict) or set(payload) - {'sessionId', 'requestId', 'mode', 'content', 'attachment_ids', 'clientTimeZone'}
            or not {'sessionId', 'requestId', 'mode', 'content'} <= set(payload) or payload['mode'] != 'queue'):
        raise DshChatError('invalid_request', 'Only explicit queued Chat messages are supported')
    value = {**payload, 'sessionId': identity(payload['sessionId']), 'requestId': identity(payload['requestId']),
             'attachment_ids': payload.get('attachment_ids', [])}
    blocks = value['content']
    if (not isinstance(blocks, list) or not blocks or any(not isinstance(b, dict) or set(b) != {'type', 'text'}
            or b['type'] != 'text' or not isinstance(b['text'], str) for b in blocks)):
        raise DshChatError('invalid_request', 'Files and images require platform attachment_ids')
    content = ''.join(b['text'] for b in blocks)
    validate('DshMessageInput', {'action': 'message', 'idempotency_key': value['requestId'], 'content': content,
                               'attachment_ids': value['attachment_ids'], 'expected_cursor': None})
    if 'clientTimeZone' in value:
        identity(value['clientTimeZone'])
    if len(canonical_json(value)) > 64*1024:
        raise DshChatError('invalid_request', 'Input exceeds 64KiB')
    return value, content
