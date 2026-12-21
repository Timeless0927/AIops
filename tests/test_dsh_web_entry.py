"""Optional original-Web entry through real local platform sessions."""
import io
from email.message import Message

from apps.aiops_k8s_gateway.dsh_web_entry import DshWebEntry
from test_gateway_session_status import identity


class Request:
    def __init__(self, path, *, method='GET', headers=None, body=b''):
        self.command, self.path = method, path
        self.headers = Message()
        for key, value in (headers or {}).items():
            self.headers[key] = value
        self.rfile, self.wfile = io.BytesIO(body), io.BytesIO()
        self.response_headers = {}

    def send_response(self, status):
        self.status = status

    def send_header(self, key, value):
        self.response_headers[key] = value

    def end_headers(self):
        pass

    def write_json(self, status, value, *, headers=None):
        self.status, self.value = status, value
        self.response_headers.update(headers or {})


def test_anonymous_redirect_and_platform_login_assets(identity):
    entry = DshWebEntry(identity=identity.adapter, sessions=identity.sessions)
    for path in ['/dsh', '/dsh/', '/dsh/api/remote.mux']:
        request = Request(path)
        assert entry.dispatch(request, path)
        assert request.status == 302 and request.response_headers['Location'] == '/login'
    for path, expected in [('/login', '登录 AIOps'.encode()), ('/login/app.js', b'/auth/login')]:
        request = Request(path)
        assert entry.dispatch(request, path) and request.status == 200
        assert expected in request.wfile.getvalue()
        assert request.response_headers['Cache-Control'] == 'no-store'
    assert not entry.dispatch(Request('/healthz'), '/healthz')


def test_gate_is_closed_by_default_and_platform_admin_only(identity):
    session = identity.sessions.issue(identity.actor)
    headers = {'Cookie': 'aiops_session=' + session.token}
    for enabled in [False, True]:
        entry = DshWebEntry(identity=identity.adapter, sessions=identity.sessions, enabled=enabled)
        request = Request('/dsh/', headers=headers)
        assert entry.dispatch(request, '/dsh/') and request.status == 403
    bearer = Request('/dsh/', headers={'Authorization': 'Bearer ' + session.token})
    entry.dispatch(bearer, '/dsh/')
    assert bearer.status == 302


def configured(identity, *, grants=None):
    from types import SimpleNamespace
    from apps.aiops_k8s_gateway.dsh_web_access import DshWebAccess
    identity.identities.ensure_platform_administrator(identity.actor.actor_id)
    session = identity.sessions.issue(identity.actor)
    published, resolved, forwarded, writes = [], [], [], []
    chats = grants if grants is not None else [{'id': 'chat', 'title': 'Synthetic'}]
    access = DshWebAccess(identity=identity.adapter, sessions=identity.sessions,
        database=identity.database, clock=lambda: identity.now[0], nonce=lambda: 'n' * 24,
        key=b'k' * 32, origin='https://platform.test',
        runtime_epoch=lambda: 'epoch', readable_native=lambda session, chat, *, runtime_epoch: {'native_id': chat + '-native'},
        chats_for=lambda s: chats, publish_grant=lambda grant, *, runtime_epoch: published.append(grant))

    class Runtime:
        def resolve(self, native_id, **kwargs):
            resolved.append((native_id, kwargs))
            return {'runtime_epoch': 'epoch', 'native_id': native_id,
                    'child_generation': 'generation', 'owner_kind': 'history'}

        def forward(self, handler, body, **kwargs):
            forwarded.append((handler, body, kwargs))

    class Commands:
        def dispatch(self, handler, path):
            if path in {'/dsh/api/session/prompt', '/dsh/api/session/cancel'}:
                writes.append((path, handler.rfile.read()))
                handler.write_json(200, {'accepted': True})
                return True
            return False

    entry = DshWebEntry(identity=identity.adapter, sessions=identity.sessions,
        access=access, commands=Commands(), runtime=Runtime(), enabled=True)
    return SimpleNamespace(entry=entry, access=access, session=session, chats=chats,
        published=published, resolved=resolved, forwarded=forwarded, writes=writes)


def browser_request(case, path='/dsh/', *, method='GET', value=None, extra=None):
    import json
    body = json.dumps(value).encode() if value is not None else b''
    return Request(path, method=method, body=body, headers={
        'Cookie': 'aiops_session=' + case.session.token,
        'Origin': 'https://platform.test', 'Sec-Fetch-Site': 'same-origin',
        'Content-Type': 'application/json', 'Content-Length': str(len(body)), **(extra or {})})


def read_envelope(native_id='chat-native', method='session/page'):
    return {'type': 'client-request', 'method': method, 'rpcId': 'read',
        'payload': {'args': {'request': {'address': {'kind': 'session', 'sessionId': native_id}}}}}


def test_authorized_shell_and_scoped_reads_choose_only_trusted_native_ids(identity):
    import base64
    import json
    case = configured(identity)
    for path in ['/dsh/', '/dsh/plugins/??one/client.js&rev=a%2Fb&token=forged',
                 '/dsh/api/remote.mux', '/dsh/session/chat-native/api/remote.mux']:
        extra = {'Upgrade': 'websocket'} if 'remote.mux' in path else {}
        req = browser_request(case, path, extra=extra)
        assert case.entry.dispatch(req, path)
    req = browser_request(case, '/dsh/session/chat-native/api/session/page',
        method='POST', value=read_envelope())
    assert case.entry.dispatch(req, req.path)
    assert [row[0] for row in case.resolved] == [None, None, None, 'chat-native', 'chat-native']
    assert case.forwarded[1][2]['path'] == '/dsh/plugins/??one/client.js&rev=a%2Fb'
    assert case.forwarded[-1][2]['path'] == '/dsh/api/session/page'
    p = case.forwarded[-1][2]['principal_headers']['X-AIOps-Principal']
    principal = json.loads(base64.urlsafe_b64decode(p + '=' * (-len(p) % 4)))
    assert principal['exp'] <= identity.now[0] + 60
    assert principal['gsid'] != case.session.token
    assert case.forwarded[-1][2]['is_current']()


import pytest


@pytest.mark.parametrize('path,value,extra', [
    ('/dsh/session/other/api/session/page', read_envelope('other'), {}),
    ('/dsh/session/chat-native/api/session/page', read_envelope('other'), {}),
    ('/dsh/api/session/page', read_envelope(), {}),
    ('/dsh/api/session/rename', read_envelope(), {}),
    ('/dsh/session/chat-native/api/session/page', read_envelope(), {'Origin': 'https://evil.test'}),
    ('/dsh/session/chat-native/api/session/page', read_envelope(), {'Sec-Fetch-Site': 'cross-site'}),
    ('/dsh/session/chat%2Fnative/api/session/page', read_envelope(), {}),
    ('/dsh/../internal/v1/health', read_envelope(), {}),
])
def test_scope_origin_and_native_method_failures_never_reach_runtime(identity, path, value, extra):
    case = configured(identity)
    request = browser_request(case, path, method='POST', value=value, extra=extra)
    assert case.entry.dispatch(request, path) and request.status in {400, 403}
    assert not case.resolved and not case.forwarded and not case.writes


@pytest.mark.parametrize('change', ['logout', 'expired', 'admin-removed', 'grayscale-off', 'grant-revoked', 'grant-expired'])
def test_existing_stream_closes_on_current_authority_and_ttl(identity, change):
    case = configured(identity)
    req = browser_request(case, '/dsh/session/chat-native/api/remote.mux', extra={'Upgrade': 'websocket'})
    case.entry.dispatch(req, req.path)
    current = case.forwarded[-1][2]['is_current']
    assert current()
    if change == 'logout':
        identity.sessions.revoke(case.session.token)
    elif change == 'expired':
        identity.now[0] = case.session.expires_at
    elif change == 'admin-removed':
        with identity.database.connect() as conn:
            conn.execute("UPDATE role_bindings SET active=0 WHERE role='platform_administrator'")
    elif change == 'grayscale-off':
        case.entry.enabled = False
    elif change == 'grant-revoked':
        case.chats.clear()
        identity.now[0] += 5
    else:
        identity.now[0] += 16
    assert current() is False


def test_live_grant_refresh_keeps_ttl_bounded_without_resolving_or_writing_again(identity):
    case = configured(identity)
    req = browser_request(case, '/dsh/api/remote.mux', extra={'Upgrade': 'websocket'})
    case.entry.dispatch(req, req.path)
    current = case.forwarded[-1][2]['is_current']
    for _ in range(4):
        identity.now[0] += 5
        assert current()
        assert case.published[-1]['validUntil'] == identity.now[0] + 15
    assert len(case.resolved) == 1 and len(case.forwarded) == 1 and not case.writes


def test_enabled_without_assembly_stays_unavailable_and_disabled_admin_stays_denied(identity):
    identity.identities.ensure_platform_administrator(identity.actor.actor_id)
    session = identity.sessions.issue(identity.actor)
    request = Request('/dsh/', headers={'Cookie': 'aiops_session=' + session.token})
    closed = DshWebEntry(identity=identity.adapter, sessions=identity.sessions)
    closed.dispatch(request, '/dsh/')
    assert request.status == 403
    closed.enabled = True
    closed.dispatch(request, '/dsh/')
    assert request.status == 503
