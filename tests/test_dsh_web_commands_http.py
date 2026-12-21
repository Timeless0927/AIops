"""Original Web envelope boundary; real platform cookie authentication and domain commands."""
from email.message import Message
import io
import json

from apps.aiops_k8s_gateway.gateway_audit import GatewayAudit
from apps.aiops_k8s_gateway.identity_http import IdentityHTTPAdapter
from apps.aiops_k8s_gateway.dsh_web_commands_http import DshWebCommandsHTTP
from test_dsh_web_commands import scene, web_rows


def boundary(state, commands):
    identity = IdentityHTTPAdapter(state.sessions, state.identities, GatewayAudit(state.database),
        lambda *_: None, lambda _: 'http-request', lambda *_: {})
    return DshWebCommandsHTTP(identity_adapter=identity, commands=commands,
        origin='http://localhost:9000', request_id_for=lambda _: 'http-request')


class Request:
    command = 'POST'
    def __init__(self, payload, cookie=None, *, origin='http://localhost:9000', raw=None, bearer=None):
        raw = json.dumps(payload).encode() if raw is None else raw
        self.headers = Message()
        for key, value in {'Content-Type': 'application/json', 'Content-Length': str(len(raw)), 'Origin': origin,
                           **({'Cookie': 'aiops_session=' + cookie} if cookie else {}),
                           **({'Authorization': 'Bearer ' + bearer} if bearer else {})}.items():
            self.headers[key] = value
        self.rfile = io.BytesIO(raw)
    def write_json(self, status, payload):
        self.status, self.response = status, payload


def envelope(method, payload, rpc_id='transport-id'):
    return {'type': 'client-request', 'rpcId': rpc_id, 'method': 'session/' + method,
            'payload': {'args': {'request': payload}}}


def test_cookie_owner_prompt_and_cancel_terminate_as_original_rpc_envelopes(tmp_path):
    state, _, runtime, commands, alice, chat, payload = scene(tmp_path)
    adapter = boundary(state, commands)
    first = Request(envelope('prompt', payload), alice.token)
    assert adapter.dispatch(first, '/dsh/api/session/prompt')
    assert first.status == 200 and first.response == {'type': 'server-response', 'rpcId': 'transport-id',
        'result': {'ok': True, 'value': {'accepted': True}}}
    runtime.overrides.update(execution='running', turn_start_seq=10, turn_end_seq=-1)
    cancel = Request(envelope('cancel', {'sessionId': payload['sessionId']}, 'cancel-id'), alice.token)
    assert adapter.dispatch(cancel, '/dsh/api/session/cancel')
    assert cancel.response['result'] == {'ok': True, 'value': {'accepted': True}}
    assert len(runtime.calls) == 2 and len(runtime.cancel_calls) == 1 and len(web_rows(state, chat)) == 1
    runtime.overrides.update(turn_start_seq=-1, turn_end_seq=-1)
    idle = Request(envelope('cancel', {'sessionId': payload['sessionId']}, 'idle-id'), alice.token)
    adapter.dispatch(idle, '/dsh/api/session/cancel')
    assert idle.response['result']['error']['code'] == 'aiops/cancel-idle' and len(runtime.cancel_calls) == 1


def test_anonymous_bearer_cross_origin_malformed_and_other_user_fail_closed(tmp_path):
    state, _, runtime, commands, alice, chat, payload = scene(tmp_path)
    adapter = boundary(state, commands)
    value = envelope('prompt', payload)
    for req, expected in [(Request(value), 401), (Request(value, bearer=alice.token), 401),
                          (Request(value, alice.token, origin='https://other.test'), 403)]:
        assert adapter.dispatch(req, '/dsh/api/session/prompt') and req.status == expected
    for raw in [b'[]', b'null', b'{"type":"client-request","type":"client-request"}', b'{']:
        request = Request(value, alice.token, raw=raw)
        assert adapter.dispatch(request, '/dsh/api/session/prompt')
        assert request.response['result']['error']['code'] == 'invalid_request'
    bob = Request(value, state.session('bob').token)
    assert adapter.dispatch(bob, '/dsh/api/session/prompt')
    assert bob.response['result']['error']['code'] == 'not_found'
    assert len(runtime.calls) == 1 and not web_rows(state, chat) and not runtime.cancel_calls
    assert not adapter.dispatch(Request(value, alice.token), '/dsh/api/session/updateQueue')
