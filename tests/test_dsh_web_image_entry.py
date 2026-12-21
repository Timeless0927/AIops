"""Image status entry stays inside platform admission and outside native grants."""
import subprocess
from pathlib import Path

import pytest

from apps.aiops_k8s_gateway.dsh_web_entry import DshWebEntry
from test_dsh_web_entry import Request, browser_request, configured
from test_gateway_session_status import identity


@pytest.mark.parametrize('grants', [[], [{'id': 'withheld', 'title': 'Unreadable'}]])
def test_status_entry_never_requests_native_admission_or_runtime(identity, grants):
    case = configured(identity, grants=grants)

    class NoNative:
        def __getattr__(self, _name):
            raise AssertionError('status entry must not touch native access/runtime/commands')

    case.entry.access = case.entry.runtime = case.entry.commands = NoNative()
    for path in ['/dsh/image-delivery', '/dsh/image-delivery/access']:
        request = browser_request(case, path)
        assert case.entry.dispatch(request, path) and request.status == 200
        assert request.response_headers['Cache-Control'] == 'no-store'
        if path.endswith('/access'):
            assert request.value == {'actor_id': case.session.actor.actor_id}
        else:
            body = request.wfile.getvalue().decode()
            assert 'image-check' in body and '核对图片投递' in body
            assert "default-src 'none'" in request.response_headers['Content-Security-Policy']
    assert not case.published and not case.resolved and not case.forwarded and not case.writes
    # This status-only entry also works without a Runtime/client assembly.
    entry = DshWebEntry(identity=identity.adapter, sessions=identity.sessions, enabled=True)
    request = browser_request(case, '/dsh/image-delivery/access')
    assert entry.dispatch(request, request.path) and request.status == 200


@pytest.mark.parametrize('change', ['anonymous', 'bearer', 'expired', 'revoked', 'disabled', 'nonadmin', 'closed'])
def test_status_entry_rechecks_existing_cookie_and_platform_admission(identity, change):
    case = configured(identity)
    if change == 'expired':
        identity.now[0] = case.session.expires_at
    elif change == 'revoked':
        identity.sessions.revoke(case.session.token)
    elif change == 'disabled':
        _, other = identity.identities.mutate(collection='users', target_id=None,
            payload={'username': 'other-admin', 'display_name': 'Other', 'password': 'synthetic-only'},
            actor_id='setup', reason='test', action='users_create', request_id='other')
        identity.identities.ensure_platform_administrator(other['id'])
        identity.identities.mutate(collection='users', target_id=identity.user['id'], payload={'active': False},
            actor_id='setup', reason='test', action='users_update', request_id='disable')
    elif change == 'nonadmin':
        with identity.database.connect() as conn:
            conn.execute('UPDATE role_bindings SET active=0')
    elif change == 'closed':
        case.entry.enabled = False
    for path in ['/dsh/image-delivery', '/dsh/image-delivery/access']:
        request = browser_request(case, path)
        if change in {'anonymous', 'bearer'}:
            del request.headers['Cookie']
            if change == 'bearer':
                request.headers['Authorization'] = 'Bearer ' + case.session.token
        assert case.entry.dispatch(request, path)
        assert request.response_headers['Cache-Control'] == 'no-store'
        if change in {'nonadmin', 'closed'}:
            assert request.status == 403
        elif path.endswith('/access'):
            assert request.status == 401
        else:
            assert request.status == 302
            assert request.response_headers['Location'] == '/login#image-delivery'
        assert not request.wfile.getvalue()
    assert not case.published and not case.resolved and not case.writes


@pytest.mark.parametrize('path,method,extra', [
    ('/dsh/image-delivery', 'POST', {}),
    ('/dsh/image-delivery/access', 'POST', {}),
    ('/dsh/image-delivery/access?latest=1', 'GET', {}),
    ('/dsh/image-delivery?', 'GET', {}),
    ('/dsh/image-delivery/access', 'GET', {'Content-Length': '1'}),
    ('/dsh/image-delivery/access', 'GET', {'Transfer-Encoding': 'chunked'}),
])
def test_entry_gets_are_exact_and_bodyless(identity, path, method, extra):
    case = configured(identity, grants=[])
    request = browser_request(case, path, method=method, extra=extra)
    assert case.entry.dispatch(request, path)
    assert request.status in {400, 405}
    assert request.response_headers['Cache-Control'] == 'no-store'
    assert not case.published and not case.resolved and not case.writes


def test_login_links_preserve_original_chat_and_offer_independent_status(identity):
    entry = DshWebEntry(identity=identity.adapter, sessions=identity.sessions)
    for path in ['/login', '/login/app.js', '/login/image-delivery.js', '/login/style.css']:
        request = Request(path)
        assert entry.dispatch(request, path) and request.status == 200
        assert request.response_headers['Cache-Control'] == 'no-store'
        if path == '/login':
            assert b'/dsh/image-delivery' in request.wfile.getvalue()
        if path == '/login/app.js':
            script = request.wfile.getvalue()
            assert b"'/dsh/'" in script and b"'#image-delivery'" in script


def test_image_status_user_event_contract():
    root = Path(__file__).resolve().parents[1]
    subprocess.run(['node', '--test', 'tests/dsh_web_image_entry_contract.mjs'], cwd=root, check=True)
