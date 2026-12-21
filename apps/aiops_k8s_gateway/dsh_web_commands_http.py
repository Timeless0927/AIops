"""Gateway-owned Session reads and unary writes terminate before native transport."""
from functools import partial
import json
import re
from urllib.parse import unquote, urlsplit

from aiops.contracts.dsh import DshContractError
from .chat_attachments import ChatAttachmentError
from .dsh_chat import DshChatError
from .dsh_runtime_client import DshRuntimeError
from .dsh_web_commands import identity
from .resource_authorization import ResourceReadError


class DshWebCommandsHTTP:
    def __init__(self, *, identity_adapter, commands, origin, request_id_for):
        self.identity, self.commands, self.origin = identity_adapter, commands, origin
        self.request_id_for = request_id_for

    def dispatch(self, handler, route_path):
        parsed = urlsplit(route_path)
        session_read = re.fullmatch(r'/api/v1/dsh-web/sessions/([^/]+)/(inputs|chat-link)', parsed.path)
        if not session_read and parsed.path not in {'/dsh/api/session/prompt', '/dsh/api/session/cancel'}:
            return False
        respond = partial(handler.write_json, headers={'Cache-Control': 'no-store'}) if session_read else handler.write_json
        session, source = self.identity.request_session(handler)
        if session is None or source != 'cookie':
            respond(401, {'error': {'code': 'unauthorized'}})
            return True
        if session_read:
            if (handler.command != 'GET' or '?' in route_path or '#' in route_path
                    or handler.headers.get('Origin', self.origin) != self.origin
                    or handler.headers.get('Sec-Fetch-Site', 'same-origin') != 'same-origin'):
                respond(403, {'error': {'code': 'remote-access/denied'}})
                return True
            try:
                read = self.commands.inputs if session_read[2] == 'inputs' else self.commands.chat_link
                native_id = unquote(session_read[1], errors='strict')
                value = read(session, native_id, request_id=self.request_id_for(handler))
                respond(200, value)
            except UnicodeDecodeError:
                respond(409, {'error': {'code': 'invalid_request'}})
            except (DshChatError, DshRuntimeError, ResourceReadError, ChatAttachmentError) as exc:
                respond(404 if exc.code == 'not_found' else 409, {'error': {'code': exc.code}})
            return True
        if (handler.command != 'POST' or parsed.query or handler.headers.get('Origin') != self.origin
                or handler.headers.get('Sec-Fetch-Site', 'same-origin') != 'same-origin'):
            handler.write_json(403, {'error': {'code': 'remote-access/denied'}})
            return True
        rpc_id = ''
        try:
            if handler.headers.get('Transfer-Encoding') or handler.headers.get_content_type() != 'application/json':
                raise ValueError('body')
            lengths = handler.headers.get_all('Content-Length', [])
            if len(lengths) != 1 or not lengths[0].isdigit() or not 0 < int(lengths[0]) <= 64*1024:
                raise ValueError('size')
            raw = handler.rfile.read(int(lengths[0]))
            if len(raw) != int(lengths[0]):
                raise ValueError('incomplete')
            envelope = json.loads(raw, object_pairs_hook=unique)
            method = parsed.path.removeprefix('/dsh/api/')
            if (set(envelope) - {'type', 'method', 'rpcId', 'payload'} or envelope['type'] != 'client-request'
                    or envelope['method'] != method or set(envelope['payload']) != {'args'}
                    or set(envelope['payload']['args']) != {'request'}):
                raise ValueError('envelope')
            rpc_id = identity(envelope['rpcId']) if 'rpcId' in envelope else self.commands.id_factory()
            payload = envelope['payload']['args']['request']
            request_id = self.request_id_for(handler)
            result = (self.commands.prompt(session, payload, request_id=request_id) if method == 'session/prompt'
                      else self.commands.cancel(session, payload, rpc_id=rpc_id, request_id=request_id))
            if method == 'session/cancel':
                if not result['cancelled']:
                    raise DshChatError('aiops/cancel-' + result['reason'], '取消对象已不再运行')
                result = {'accepted': True}
            answer = {'ok': True, 'value': result}
        except (DshChatError, DshRuntimeError, ResourceReadError, ChatAttachmentError) as exc:
            answer = {'ok': False, 'error': {'code': exc.code, 'message': str(exc), 'details': {}}}
        except (DshContractError, ValueError, TypeError, KeyError, UnicodeError, RecursionError):
            answer = {'ok': False, 'error': {'code': 'invalid_request', 'message': 'Invalid Web request', 'details': {}}}
        handler.write_json(200, {'type': 'server-response', 'rpcId': rpc_id, 'result': answer})
        return True


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate JSON field')
        result[key] = value
    return result
