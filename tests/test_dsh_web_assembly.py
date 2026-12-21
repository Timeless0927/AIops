"""Opt-in Gateway Web assembly and actual dispatcher, without serving."""
from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import pytest

from apps.aiops_k8s_gateway import dsh_web_assembly as assembly
from apps.aiops_k8s_gateway.dsh_runtime_client import DshRuntimeError
from apps.aiops_k8s_gateway.dsh_web_runtime import WebRuntimeUnavailable
from test_dsh_web_entry import Request
from test_gateway_session_status import identity


@pytest.fixture
def environment(tmp_path):
    key_path = tmp_path / 'synthetic-signing.pem'
    key_path.write_bytes(Ed25519PrivateKey.generate().private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    hmac_path = tmp_path / 'synthetic-web.key'
    hmac_path.write_bytes(b'local-test-hmac-key-' * 2)
    return {'AIOPS_DSH_WEB_ENABLED': 'true',
        'AIOPS_DSH_WEB_PUBLIC_ORIGIN': 'https://platform.test',
        'AIOPS_DSH_WEB_HMAC_KEY_PATH': str(hmac_path),
        'AIOPS_DSH_RUNTIME_URL': 'https://runtime.test',
        'AIOPS_DSH_KEY_ID': 'gateway', 'AIOPS_DSH_SIGNING_KEY_PATH': str(key_path)}


def build(identity, config, **kwargs):
    return assembly.assemble_dsh_web(config, database=identity.database, identity=identity.adapter,
        sessions=identity.sessions, chat_factory=kwargs.pop('chat_factory', lambda: None),
        request_id_for=lambda _: 'assembly-request', clock=lambda: identity.now[0], **kwargs)


def test_closed_mode_reads_no_keys_constructs_no_runtime_or_chat(identity, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('Closed assembly must not read secrets, construct clients or create chat owner')
    monkeypatch.setattr(assembly, 'DshRuntimeClient', forbidden)
    monkeypatch.setattr(assembly, 'DshWebRuntime', forbidden)
    monkeypatch.setattr(Path, 'open', forbidden)
    config = assembly.DshWebConfig.from_environ({'AIOPS_DSH_WEB_HMAC_KEY_PATH': '/unreadable'})
    entry = build(identity, config, chat_factory=forbidden)
    assert not entry.enabled and entry.runtime is None and entry.access is None
    request = Request('/dsh/')
    assert entry.dispatch(request, request.path) and request.status == 302


@pytest.mark.parametrize('change', [
    {'AIOPS_DSH_WEB_ENABLED': 'TRUE'}, {'AIOPS_DSH_WEB_ENABLED': '1'},
    {'AIOPS_DSH_WEB_PUBLIC_ORIGIN': ''}, {'AIOPS_DSH_WEB_PUBLIC_ORIGIN': 'https://platform.test/'},
    {'AIOPS_DSH_WEB_PUBLIC_ORIGIN': 'https://user:secret@platform.test'},
    {'AIOPS_DSH_WEB_PUBLIC_ORIGIN': 'https://platform.test?other=1'},
    {'AIOPS_DSH_WEB_PUBLIC_ORIGIN': 'https://platform.test:99999'},
    {'AIOPS_DSH_WEB_PUBLIC_ORIGIN': 'https://platform.test%2Fevil'},
    {'AIOPS_DSH_WEB_HMAC_KEY_PATH': ''}, {'AIOPS_DSH_RUNTIME_URL': ''},
    {'AIOPS_DSH_KEY_ID': ''}, {'AIOPS_DSH_SIGNING_KEY_PATH': ''},
])
def test_enabled_config_rejects_missing_and_ambiguous_settings(environment, change):
    with pytest.raises(assembly.WebConfigurationError, match='configuration is missing or invalid'):
        assembly.DshWebConfig.from_environ({**environment, **change})


@pytest.mark.parametrize('fault', ['missing-hmac', 'short-hmac', 'bad-signing-key', 'bad-ca', 'http-runtime', 'shared-key-path'])
def test_invalid_local_transport_settings_fail_before_chat_and_do_not_expose_paths(
        identity, environment, tmp_path, fault):
    if fault == 'missing-hmac':
        environment['AIOPS_DSH_WEB_HMAC_KEY_PATH'] = str(tmp_path / 'private-missing-key')
    elif fault == 'short-hmac':
        Path(environment['AIOPS_DSH_WEB_HMAC_KEY_PATH']).write_bytes(b'secret')
    elif fault == 'bad-signing-key':
        Path(environment['AIOPS_DSH_SIGNING_KEY_PATH']).write_text('synthetic-invalid-private-material')
    elif fault == 'bad-ca':
        environment['AIOPS_DSH_CA_PATH'] = str(tmp_path / 'private-missing-ca')
    elif fault == 'http-runtime':
        environment['AIOPS_DSH_RUNTIME_URL'] = 'http://runtime.test'
    else:
        environment['AIOPS_DSH_WEB_HMAC_KEY_PATH'] = environment['AIOPS_DSH_SIGNING_KEY_PATH']
    with pytest.raises(assembly.WebConfigurationError) as failure:
        build(identity, assembly.DshWebConfig.from_environ(environment),
            chat_factory=lambda: pytest.fail('Cannot assemble chat with invalid config'))
    assert str(failure.value) == 'DSH Web configuration is missing or invalid'
    assert failure.value.__suppress_context__


class PublicationResponse(io.BytesIO):
    status = 200


def test_enabled_assembly_uses_real_metadata_read_gate_and_signed_grant_client(
        identity, environment, monkeypatch):
    from aiops.security.request_signature import RequestVerifier
    from apps.aiops_k8s_gateway.chat_sessions import ChatSessions
    calls, reads = [], []
    chats = ChatSessions(identity.database, clock=lambda: identity.now[0])
    own = chats.create(identity.actor.actor_id, idempotency_key='own')
    archived = chats.create(identity.actor.actor_id, idempotency_key='archived')
    chats.update(identity.actor.actor_id, archived['id'],
        archived=True, idempotency_key='archive')
    denied = chats.create(identity.actor.actor_id, idempotency_key='denied')
    chats.create('another-user', idempotency_key='other')
    def readable(session, chat_id, *, request_id, runtime_epoch=None):
        reads.append((session.actor.actor_id, chat_id, runtime_epoch))
        assert request_id == 'dsh-web-grant'
        if chat_id == denied['id']:
            raise ValueError('domain denied')
        return {'native_id': 'native-' + chat_id, 'withheld': [42]}
    entry = build(identity, assembly.DshWebConfig.from_environ(environment),
        chat_factory=lambda: SimpleNamespace(readable_native=readable))
    health_calls = []
    epochs = iter(['controlled-epoch', 'next-epoch'])
    monkeypatch.setattr(assembly.DshRuntimeClient, 'health',
        lambda self, **kwargs: health_calls.append(kwargs) or {'runtime_epoch': next(epochs)})
    key = serialization.load_pem_private_key(Path(environment['AIOPS_DSH_SIGNING_KEY_PATH']).read_bytes(), None)
    verifier = RequestVerifier({'gateway': key.public_key()}, permitted_roles={'gateway'}, clock=lambda: identity.now[0])
    class Opener:
        def open(self, request, timeout):
            from email.message import Message
            headers = Message()
            for key, value in request.header_items():
                headers[key] = value
            path = request.full_url.removeprefix('https://runtime.test')
            assert path == '/internal/v1/dsh-web/grants'
            assert verifier.verify('POST', path, headers, request.data, runtime_epoch=reads[-1][2]) == 'gateway'
            assert not headers.get('X-AIOps-Principal')
            calls.append(json.loads(request.data))
            return PublicationResponse(b'{"accepted":true}')
    entry.runtime.opener = Opener()
    session = identity.sessions.issue(identity.actor)
    for epoch in ['controlled-epoch', 'next-epoch']:
        reads.clear()
        grant = entry.access.refresh(session)
        assert {item['nativeId'] for item in grant['sessions']} == {'native-' + own['id'], 'native-' + archived['id']}
        assert len(reads) == 3 and all((actor, used) == (identity.actor.actor_id, epoch) for actor, _, used in reads)
        assert calls[-1] == grant and grant['validUntil'] == identity.now[0] + 15
    assert health_calls == [{'require_ready': False}] * 2 and len(calls) == 2
    assert entry.commands.commands.chat.readable_native is readable


def test_epoch_lookup_failure_cannot_become_fallback_owner(identity, environment, monkeypatch):
    entry = build(identity, assembly.DshWebConfig.from_environ(environment))
    def failed(*args, **kwargs):
        raise DshRuntimeError('runtime_unavailable', 'private provider detail')
    monkeypatch.setattr(assembly.DshRuntimeClient, 'health', failed)
    with pytest.raises(WebRuntimeUnavailable, match='web_route_unavailable'):
        entry.runtime.resolve(None)


def test_real_dsh_read_authority_and_prompt_are_composed_without_new_owner(
        tmp_path, environment, monkeypatch):
    from apps.aiops_k8s_gateway.gateway_audit import GatewayAudit
    from apps.aiops_k8s_gateway.identity_http import IdentityHTTPAdapter
    from test_dsh_web_commands import scene
    from test_dsh_web_commands_http import envelope
    state, chat, runtime, _, alice, chat_id, payload = scene(tmp_path)
    state.identities.ensure_platform_administrator(alice.actor.actor_id)
    identity_adapter = IdentityHTTPAdapter(state.sessions, state.identities, GatewayAudit(state.database),
        lambda *_: pytest.fail('No reauthentication'), lambda _: 'assembly-request', lambda *_: {})
    entry = assembly.assemble_dsh_web(assembly.DshWebConfig.from_environ(environment),
        database=state.database, identity=identity_adapter, sessions=state.sessions,
        chat_factory=lambda: chat, request_id_for=lambda _: 'assembly-request', clock=lambda: state.now[0])
    published, health_calls = [], []
    health = runtime.health
    def counted_health(**kwargs):
        health_calls.append(kwargs)
        return health(**kwargs)
    monkeypatch.setattr(runtime, 'health', counted_health)
    monkeypatch.setattr(assembly.DshRuntimeClient, 'health', lambda self, **kwargs: counted_health(**kwargs))
    def publish(request, timeout):
        published.append(json.loads(request.data))
        return PublicationResponse(b'{"accepted":true}')
    entry.runtime.opener = SimpleNamespace(open=publish)
    grant = entry.access.refresh(alice)
    assert [item['nativeId'] for item in grant['sessions']] == [payload['sessionId']]
    assert published == [grant]
    assert health_calls == [{'require_ready': False}]
    raw = json.dumps(envelope('prompt', payload)).encode()
    headers = {'Cookie': 'aiops_session=' + alice.token, 'Origin': environment['AIOPS_DSH_WEB_PUBLIC_ORIGIN'],
        'Content-Type': 'application/json', 'Content-Length': str(len(raw))}
    for _ in range(2):
        request = Request('/dsh/api/session/prompt', method='POST', headers=headers, body=raw)
        assert entry.dispatch(request, request.path)
        assert request.value['result'] == {'ok': True, 'value': {'accepted': True}}
    assert len(runtime.calls) == 2  # Seed + one explicit input; replay creates no owner/input.
    state.sessions.revoke(alice.token)
    assert entry.access.refresh(alice)['sessions'] == []


@pytest.fixture
def gateway(identity, monkeypatch, tmp_path):
    monkeypatch.setenv('AIOPS_DATA_DIR', str(tmp_path / 'entry-import-only'))
    monkeypatch.delenv('AIOPS_DSH_WEB_ENABLED', raising=False)
    from apps.aiops_k8s_gateway import main
    main._dsh_web_entry.cache_clear()
    monkeypatch.setattr(main, '_DATABASE', identity.database)
    monkeypatch.setattr(main, '_identity_http', lambda: identity.adapter)
    monkeypatch.setattr(main, '_gateway_sessions', lambda: identity.sessions)
    yield main
    main._dsh_web_entry.cache_clear()


def test_actual_dispatcher_keeps_closed_web_before_other_adapters_and_auth_with_identity(gateway, identity, monkeypatch):
    monkeypatch.setattr(gateway, '_request_http_adapters', lambda: (identity.adapter,))
    request = Request('/dsh/')
    assert gateway.GatewayHandler._dispatch(request, request.path)
    assert request.status == 302
    login = Request('/login')
    assert gateway.GatewayHandler._dispatch(login, login.path)
    assert b'/login/app.js' in login.wfile.getvalue()
    state = Request('/auth/session')
    assert gateway.GatewayHandler._dispatch(state, state.path)
    assert state.status == 200 and state.value['actor'] is None
    assert gateway._dsh_web_entry() is gateway._dsh_web_entry()


def test_dispatcher_platform_cookie_login_and_csrf_stay_with_identity_owner(gateway, identity, monkeypatch):
    from aiops.domain.identity import SQLiteIdentityStore
    from apps.aiops_k8s_gateway.gateway_audit import GatewayAudit
    from apps.aiops_k8s_gateway.identity_http import IdentityHTTPAdapter
    def login(username, password):
        store = SQLiteIdentityStore(identity.database.db_path)
        try:
            return store.authenticate_seed_user(username, password)
        finally:
            store.close()
    adapter = IdentityHTTPAdapter(identity.sessions, identity.identities, GatewayAudit(identity.database),
        login, lambda _: 'assembly-auth', lambda code, *args: {'error': {'code': code}})
    monkeypatch.setattr(gateway, '_request_http_adapters', lambda: (adapter,))
    request = Request('/auth/login', method='POST')
    request.read_json_body = lambda: {'username': 'alice', 'password': 'synthetic-password', 'session_mode': 'cookie'}
    assert gateway.GatewayHandler._dispatch(request, request.path)
    assert request.status == 200 and 'token' not in request.value
    cookie = request.response_headers['Set-Cookie'].split(';')[0]
    assert 'HttpOnly' in request.response_headers['Set-Cookie']
    csrf = Request('/auth/csrf', headers={'Cookie': cookie})
    assert gateway.GatewayHandler._dispatch(csrf, csrf.path)
    for token, expected in [(None, 403), (csrf.value['csrf_token'], 200)]:
        headers = {'Cookie': cookie, **({'X-CSRF-Token': token} if token else {})}
        logout = Request('/auth/logout', method='POST', headers=headers)
        assert gateway.GatewayHandler._dispatch(logout, logout.path)
        assert logout.status == expected
    assert identity.sessions.lookup(cookie.split('=', 1)[1]) is None


def test_startup_config_failure_precedes_any_worker_or_server(gateway, monkeypatch):
    monkeypatch.setenv('AIOPS_DSH_WEB_ENABLED', 'true')
    monkeypatch.delenv('AIOPS_DSH_WEB_HMAC_KEY_PATH', raising=False)
    monkeypatch.setattr(gateway, '_build_parser', lambda: SimpleNamespace(
        parse_args=lambda: SimpleNamespace(host='0.0.0.0', port=0)))
    monkeypatch.setattr(gateway, 'start_incident_reconciler',
        lambda *a, **kw: pytest.fail('Config must fail before starting workers'))
    monkeypatch.setattr(gateway, 'serve', lambda *a, **kw: pytest.fail('Must never bind'))
    with pytest.raises(assembly.WebConfigurationError):
        gateway.main()


def test_actual_dispatcher_enabled_reuses_one_entry_and_existing_prompt_boundary(
        gateway, identity, environment, monkeypatch):
    for key, value in environment.items():
        monkeypatch.setenv(key, value)
    identity.identities.ensure_platform_administrator(identity.actor.actor_id)
    session = identity.sessions.issue(identity.actor)
    monkeypatch.setattr(gateway, '_dsh_chat', lambda: SimpleNamespace())
    monkeypatch.setattr(gateway, '_request_http_adapters', lambda: pytest.fail('Web must dispatch first'))
    entry = gateway._dsh_web_entry()
    assert entry.enabled and gateway._dsh_web_entry() is entry
    request = Request('/dsh/api/session/prompt', method='POST',
        headers={'Cookie': 'aiops_session=' + session.token, 'Origin': 'https://untrusted.test'})
    assert gateway.GatewayHandler._dispatch(request, request.path)
    assert request.status == 403
    identity.sessions.revoke(session.token)
    revoked = Request('/dsh/', headers={'Cookie': 'aiops_session=' + session.token})
    assert gateway.GatewayHandler._dispatch(revoked, revoked.path)
    assert revoked.status == 302
