"""Real login/CSRF/ownership and OpenAPI for the Gateway dsh entry point."""

import json
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib import error, request

import jsonschema
import pytest

from apps.aiops_k8s_gateway import main as gateway_main
from apps.aiops_k8s_gateway.dsh_chat_http import DshChatHTTPAdapter
from dsh_gateway_fixtures import gateway_state
from test_gateway_dsh_chat import module, start


def call(base, path, *, cookie=None, csrf=None, body=None, method=None, headers=None, response_headers=False):
    fields = {"Accept": "application/json", **(headers or {})}
    if cookie:
        fields["Cookie"] = cookie
    if csrf:
        fields["X-CSRF-Token"] = csrf
    if body is not None:
        fields["Content-Type"] = "application/json"
    req = request.Request(base + path, data=json.dumps(body).encode() if body is not None else None,
                          headers=fields, method=method or ("POST" if body is not None else "GET"))
    try:
        with request.urlopen(req, timeout=5) as response:
            return response.status, json.loads(response.read()), response.headers if response_headers else response.headers.get("Set-Cookie")
    except error.HTTPError as exc:
        return exc.code, json.loads(exc.read()), exc.headers if response_headers else exc.headers.get("Set-Cookie")


def login(base, username):
    status, _, cookie = call(base, "/auth/login", body={"username": username, "password": f"{username}-test-password", "session_mode": "cookie"})
    assert status == 200 and cookie
    cookie = cookie.split(";", 1)[0]
    status, value, _ = call(base, "/auth/csrf", cookie=cookie)
    assert status == 200
    return cookie, value["csrf_token"]


def setup_gateway(tmp_path, monkeypatch):
    monkeypatch.setenv("AIOPS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AIOPS_IDENTITY_DB", str(tmp_path / "gateway.db"))
    monkeypatch.delenv("AIOPS_IDENTITY_CONFIG", raising=False)
    for name in ("AIOPS_DSH_RUNTIME_URL", "AIOPS_DSH_KEY_ID", "AIOPS_DSH_SIGNING_KEY_PATH", "AIOPS_DSH_CA_PATH", "AIOPS_DSH_PROFILE_MANIFEST_PATH"):
        monkeypatch.delenv(name, raising=False)
    state = gateway_state(tmp_path)
    state.now[0] = time.time()
    monkeypatch.setattr(gateway_main, "_DATABASE", state.database)
    monkeypatch.setattr(gateway_main, "_CONNECTOR_ENROLLMENTS", state.enrollments)
    monkeypatch.setattr(gateway_main, "_CONNECTOR_COMMANDS", state.commands)
    # Actual persisted Sessions and active-user lookup, with a controlled clock.
    monkeypatch.setattr(gateway_main, "_gateway_sessions", lambda: state.sessions)
    state.enrollments.heartbeat("connector-test-secret", "connector-test", "cluster-test", status="online", failure_summary="", request_id="http-fixture-heartbeat")
    return state


def validate_response(name, value):
    spec = json.loads(Path("api/openapi/gateway-v1.json").read_text())
    resolver = jsonschema.RefResolver.from_schema(spec)
    jsonschema.Draft202012Validator(spec["components"]["schemas"][name], resolver=resolver).validate(value)


def test_real_login_explicit_inputs_and_cross_user_contract(tmp_path, monkeypatch):
    state = setup_gateway(tmp_path, monkeypatch)
    core, _, runtime = module(state)

    def adapter():
        identity = gateway_main._identity_http()
        return DshChatHTTPAdapter(core, identity.request_session, identity.csrf_valid, gateway_main._request_id, gateway_main._error_payload)

    monkeypatch.setattr(gateway_main, "_dsh_chat_http", adapter)
    server = ThreadingHTTPServer(("0.0.0.0", 0), gateway_main.GatewayHandler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        alice, csrf = login(base, "alice")
        bob, bob_csrf = login(base, "bob")
        status, created, _ = call(base, "/api/v1/chat/sessions", cookie=alice, csrf=csrf, body={"idempotency_key": "chat", "engine": "dsh"})
        assert status == 201
        validate_response("ChatSessionResponse", created)
        chat_id = created["chat_session"]["id"]
        root = f"/api/v1/chat/sessions/{chat_id}"
        status, empty, _ = call(base, root + "/analysis", cookie=alice)
        assert status == 200 and empty["analysis"]["cursor"] is None and runtime.calls == []
        validate_response("DshAnalysisResponse", empty)
        assert "target" not in empty["analysis"] and empty["analysis"]["resource_target"] is None
        assert call(base, root + "/analysis/inputs", cookie=alice, body=start(state.target_id))[0] == 403
        assert call(base, root + "/analysis/inputs", body=start(state.target_id), headers={"X-User-ID": state.users["alice"]})[0] == 401
        assert call(base, root + "/analysis/inputs", cookie=alice, csrf=csrf, body={**start(state.target_id), "actor_id": state.users["alice"]})[0] == 400
        start_payload = start(state.target_id)
        start_payload.pop("query_type")
        status, receipt, _ = call(base, root + "/analysis/inputs", cookie=alice, csrf=csrf, body=start_payload)
        assert status == 202
        validate_response("DshSubmissionResponse", receipt)
        status, duplicate, _ = call(base, root + "/analysis/inputs", cookie=alice, csrf=csrf, body=start_payload)
        assert status == 200 and duplicate["submission"] == receipt["submission"] and len(runtime.calls) == 1
        for endpoint, schema in (("", "DshAnalysisResponse"), ("/history", "DshHistoryResponse"), ("/trace", "DshTraceResponse")):
            status, value, _ = call(base, root + "/analysis" + endpoint, cookie=alice)
            assert status == 200
            validate_response(schema, value)
            if endpoint == "":
                assert "target" not in value["analysis"]
                resource = value["analysis"]["resource_target"]
                assert resource["target_id"] == state.target_id and resource["resource_type"] == "k8s.deployment@1"
                assert resource["context"] == {"team_name": "Payments", "service_name": "Checkout", "cluster_name": "cluster-test"}
            assert "foreign-fact" not in json.dumps(value)
            denied, payload, _ = call(base, root + "/analysis" + endpoint, cookie=bob, headers={"X-User-ID": state.users["alice"]})
            assert denied == 404 and "submission" not in payload
        assert call(base, root + "/analysis/inputs", cookie=bob, csrf=bob_csrf, body=start(state.target_id))[0] == 404
        for endpoint in ("/messages", "/messages/cancel", "/messages/fake/retry", "/messages/fake/edit", "/messages/fake/reload", "/branches", "/handoffs"):
            status, value, _ = call(base, root + endpoint, cookie=alice, csrf=csrf, body={})
            assert status == 409 and value["error"]["code"] == "engine_mismatch"
        assert call(base, root, cookie=alice, csrf=csrf, method="PATCH", body={"idempotency_key": "switch", "engine": "diagnosis"})[0] == 400
        _, view, _ = call(base, root + "/analysis", cookie=alice)
        before = len(runtime.calls)
        state.identities.mutate(collection="role-bindings", target_id=state.role_id, payload={"active": False}, actor_id=state.users["admin"],
                                reason="revoke read", action="role-bindings_update", request_id="http-revoke")
        assert call(base, root + "/analysis", cookie=alice)[0] == 401
        alice, csrf = login(base, "alice")
        for action in ("continue", "confirm_query"):
            payload = {"action": action, "content": "继续", "idempotency_key": action, "expected_cursor": view["analysis"]["cursor"]}
            if action == "confirm_query":
                payload["query_type"] = "k8s.deployment_status.v1"
            assert call(base, root + "/analysis/inputs", cookie=alice, csrf=csrf, body=payload)[0] == 404
        assert call(base, root + "/analysis/history", cookie=alice)[0] == 404
        assert len(runtime.calls) == before
        assert call(base, "/auth/logout", cookie=alice, csrf=csrf, body={})[0] == 200
        assert call(base, root + "/analysis", cookie=alice)[0] == 401
    finally:
        server.shutdown()
        server.server_close()
        worker.join(5)


def test_main_unconfigured_runtime_returns_unavailable_without_query_or_fallback(tmp_path, monkeypatch):
    state = setup_gateway(tmp_path, monkeypatch)
    server = ThreadingHTTPServer(("0.0.0.0", 0), gateway_main.GatewayHandler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        cookie, csrf = login(base, "alice")
        _, value, _ = call(base, "/api/v1/chat/sessions", cookie=cookie, csrf=csrf, body={"idempotency_key": "chat", "engine": "dsh"})
        root = f"/api/v1/chat/sessions/{value['chat_session']['id']}/analysis"
        assert call(base, root, cookie=cookie)[0] == 200
        status, value, _ = call(base, root + "/inputs", cookie=cookie, csrf=csrf, body=start(state.target_id))
        assert status == 503 and value["error"]["code"] == "runtime_unavailable"
        validate_response("DshErrorResponse", value)
        with state.database.connect() as conn:
            assert conn.execute("SELECT count(*) FROM dsh_chat_inputs").fetchone()[0] == 0
            assert conn.execute("SELECT count(*) FROM connector_commands WHERE json_extract(parameters_json,'$.resource_kind')='deployments'").fetchone()[0] == 0
    finally:
        server.shutdown()
        server.server_close()
        worker.join(5)


@pytest.mark.parametrize('case,status,code', [
    ('exact', 200, None), ('encoded', 200, None), ('connector_offline', 200, None),
    ('no_image', 404, 'not_found'), ('unknown', 404, 'not_found'), ('other_chat', 404, 'not_found'),
    ('other_owner', 404, 'not_found'), ('missing_chat', 404, 'not_found'), ('latest', 404, 'not_found'),
    ('no_login', 401, 'unauthorized'), ('expired', 401, 'unauthorized'), ('inactive', 401, 'unauthorized'),
    ('revoked', 404, 'not_found'), ('binding', 409, 'scope_changed'), ('engine', 409, 'engine_mismatch'),
    ('attachment', 409, 'attachment_not_ready'), ('scan', 409, 'attachment_not_ready'),
    ('attachments_unavailable', 503, 'attachment_unavailable'),
    ('query', 400, 'invalid_request'), ('empty_query', 400, 'invalid_request'),
    ('body', 400, 'invalid_request'), ('transfer_encoding', 400, 'invalid_request'),
    ('post', 400, 'invalid_request'), ('csrf', 403, 'csrf_required'),
    ('long_chat', 400, 'invalid_request'), ('long_input', 400, 'invalid_request'),
    ('empty_chat', 400, 'invalid_request'), ('empty_input', 400, 'invalid_request'),
])
def test_single_input_image_delivery_get_contract(tmp_path, monkeypatch, case, status, code):
    from test_gateway_dsh_messages import core as attachment_core, message
    from test_gateway_dsh_images import picture

    state = setup_gateway(tmp_path, monkeypatch)
    service, chats, files, runtime = attachment_core(state)
    actor = state.session('alice')
    chat = chats.create(actor.actor.actor_id, engine='dsh', idempotency_key='image-chat')['id']
    item, _ = picture(files, actor, chat)
    service._model_status = lambda _id: {'readiness': 'ready', 'context_window_tokens': 65536, 'configuration_revision': runtime.revision,
        'image_input_supported': True, 'runtime': {'state': 'ready', 'active_model_revision': runtime.revision, 'runtime_epoch': runtime.epoch}}
    receipt, _ = service.submit_input(actor, chat, message(attachments=[item['id']]), request_id='seed')
    input_id = receipt['input_id']
    with state.database.connect() as conn:
        scope = state.authorization.authorize_resource_read_in(conn, actor, state.target_id)
        conn.execute('UPDATE dsh_chat_links SET deployment_target_id=?,binding_fingerprint=? WHERE chat_id=?',
                     (state.target_id, scope.binding_fingerprint, chat))

    identity = gateway_main._identity_http()
    adapter = DshChatHTTPAdapter(service, identity.request_session, identity.csrf_valid, gateway_main._request_id, gateway_main._error_payload)
    # Real HTTP framing and identity, with only the adapter under test dispatched.
    class Handler(gateway_main.GatewayHandler):
        def _dispatch(self, route_path):
            return identity.dispatch(self, route_path) or adapter.dispatch(self, route_path)

    server = ThreadingHTTPServer(('0.0.0.0', 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        base = f'http://127.0.0.1:{server.server_address[1]}'
        cookie, csrf = login(base, 'alice')
        method, body, headers, suffix = 'GET', None, {}, ''
        if case == 'other_owner':
            cookie, csrf = login(base, 'bob')
        elif case == 'no_login':
            cookie = None
        elif case == 'other_chat':
            chat = chats.create(actor.actor.actor_id, engine='dsh', idempotency_key='other')['id']
        elif case == 'missing_chat':
            chat = 'absent-chat'
        elif case in {'unknown', 'latest'}:
            input_id = 'absent-input' if case == 'unknown' else 'latest'
        elif case in {'long_chat', 'long_input', 'empty_chat', 'empty_input'}:
            if case.endswith('chat'):
                chat = 'x' * 201 if case.startswith('long') else ''
            else:
                input_id = 'x' * 201 if case.startswith('long') else ''
        elif case == 'encoded':
            chat = '%' + format(ord(chat[0]), '02X') + chat[1:]
            input_id = '%' + format(ord(input_id[0]), '02X') + input_id[1:]
        elif case in {'query', 'empty_query'}:
            suffix = '?input_id=other' if case == 'query' else '?'
        elif case == 'body':
            body = {}
        elif case == 'transfer_encoding':
            headers = {'Transfer-Encoding': 'chunked'}
        elif case in {'post', 'csrf'}:
            method = 'POST'
            if case == 'csrf':
                csrf = None
        with state.database.connect() as conn:
            if case == 'no_image':
                conn.execute('UPDATE dsh_chat_inputs SET image_delivery_state=NULL WHERE input_id=?', (input_id,))
            elif case == 'expired':
                conn.execute('UPDATE sessions SET created_at=1,expires_at=2')
            elif case == 'revoked':
                conn.execute('UPDATE role_bindings SET active=0 WHERE id=?', (state.role_id,))
            elif case == 'binding':
                conn.execute('UPDATE dsh_chat_links SET binding_fingerprint=? WHERE chat_id=?', ('0' * 64, chat))
            elif case == 'connector_offline':
                conn.execute("UPDATE clusters SET runtime_status='offline'")
            elif case == 'attachment':
                conn.execute("UPDATE chat_attachments SET status='failed' WHERE id=?", (item['id'],))
        if case == 'inactive':
            state.identities.mutate(collection='users', target_id=actor.actor.actor_id, payload={'active': False},
                actor_id=state.users['admin'], reason='test current identity', action='users_update', request_id='inactive')
        if case == 'scan':
            files._scanning_enabled = True
        elif case == 'attachments_unavailable':
            service._attachments = None
        elif case == 'engine':
            # A real legacy Chat, without changing any existing Chat's immutable engine.
            with state.database.connect() as conn:
                conn.execute("INSERT INTO chat_sessions(id,owner_id,title,create_key,create_hash,created_at,updated_at,expires_at,engine) VALUES(?,?,?,?,?,?,?,?,?)",
                             ('legacy', actor.actor.actor_id, 'legacy', 'legacy', 'a' * 64, state.now[0], state.now[0], state.now[0] + 3600, 'diagnosis'))
            chat = 'legacy'
        path = f'/api/v1/chat/sessions/{chat}/analysis/inputs/{input_id}/image-delivery' + suffix
        before = list(runtime.inputs)
        class NoRuntime:
            def __getattr__(self, name):
                pytest.fail('Image delivery HTTP GET touched Runtime: ' + name)
        service._runtime = NoRuntime()
        if case == 'empty_query':
            from http.client import HTTPConnection
            connection = HTTPConnection('127.0.0.1', server.server_address[1], timeout=5)
            try:
                connection.request('GET', path, headers={'Cookie': cookie})
                response = connection.getresponse()
                actual, value, response_headers = response.status, json.loads(response.read()), response.headers
            finally:
                connection.close()
        else:
            actual, value, response_headers = call(base, path, cookie=cookie, csrf=csrf, body=body,
                method=method, headers=headers, response_headers=True)
        assert actual == status and response_headers['Cache-Control'] == 'no-store'
        if status == 200:
            assert value == {'input_id': receipt['input_id'], 'image_delivery': {'state': 'pending', 'error_code': None}}
            validate_response('DshImageDeliveryResponse', value)
        else:
            assert value['error']['code'] == code and 'image_delivery' not in json.dumps(value)
            validate_response('DshErrorResponse', value)
        assert runtime.inputs == before
        spec = json.loads(Path('api/openapi/gateway-v1.json').read_text())
        operation = spec['paths']['/api/v1/chat/sessions/{chat_id}/analysis/inputs/{input_id}/image-delivery']
        assert set(operation) == {'get'}
        assert [p['name'] for p in operation['get']['parameters']] == ['chat_id', 'input_id']
        assert operation['get']['responses']['200']['content']['application/json']['schema'] == {'$ref': '#/components/schemas/DshImageDeliveryResponse'}
    finally:
        server.shutdown()
        server.server_close()
        worker.join(5)
        assert not worker.is_alive()
