"""MCP management contracts through real Adapters and an in-memory transport."""
from __future__ import annotations

import io
import itertools
import json
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import jsonschema
import pytest

from aiops.domain import identity as identity_domain
from aiops.domain.identity import IdentityError, SQLiteIdentityStore
from apps.aiops_k8s_gateway.gateway_audit import GatewayAudit
from apps.aiops_k8s_gateway.gateway_db import GatewayDatabase
from apps.aiops_k8s_gateway.gateway_sessions import GatewaySessions
from apps.aiops_k8s_gateway.identity_administration import IdentityAdministration
from apps.aiops_k8s_gateway.identity_http import IdentityHTTPAdapter
from apps.aiops_k8s_gateway.mcp_registry import MCPRegistry
from apps.aiops_k8s_gateway.mcp_registry_http import MCPRegistryHTTPAdapter


def _request(
    url: str,
    *,
    method: str = "GET",
    body: dict | None = None,
    cookie: str | None = None,
    csrf: str | None = None,
    request_id: str | None = None,
) -> tuple[int, dict, str | None]:
    headers = {"Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if cookie:
        headers["Cookie"] = cookie
    if csrf:
        headers["X-CSRF-Token"] = csrf
    if request_id:
        headers["X-Request-ID"] = request_id
    outbound = urllib.request.Request(
        url, data=json.dumps(body).encode() if body is not None else None,
        headers=headers, method=method,
    )
    try:
        with urllib.request.urlopen(outbound, timeout=3) as response:
            return response.status, json.loads(response.read()), response.headers.get("Set-Cookie")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read()), exc.headers.get("Set-Cookie")



def _login(base_url: str) -> tuple[str, str]:
    status, _, set_cookie = _request(
        f"{base_url}/auth/login", method="POST",
        body={"username": "admin", "password": "admin-pass", "session_mode": "cookie"},
    )
    assert status == 200 and set_cookie
    cookie = set_cookie.split(";", 1)[0]
    status, payload, _ = _request(f"{base_url}/auth/csrf", cookie=cookie)
    assert status == 200
    return cookie, payload["csrf_token"]



def validate(schema_name, payload):
    spec = json.loads(Path("api/openapi/gateway-v1.json").read_text())
    jsonschema.Draft202012Validator(
        spec["components"]["schemas"][schema_name], resolver=jsonschema.RefResolver.from_schema(spec),
    ).validate(payload)


@contextmanager
def _registry_http(tmp_path, monkeypatch, *, assembly=None):
    # Explicit schema assembly, without importing main or starting an application.
    from test_gateway_resource_type_registration import enable

    from apps.aiops_k8s_gateway import incident as _incident  # noqa: F401
    from apps.aiops_k8s_gateway.resource_types import ResourceTypes

    now = [1_700_000_000.0]
    clock = lambda: now[0]
    ids = itertools.count(1)
    database = GatewayDatabase(tmp_path / "gateway.db")
    identities = IdentityAdministration(database, clock=clock, id_factory=lambda prefix: f"{prefix}-{next(ids)}")
    for username in ("admin", "member"):
        _, user = identities.mutate(
            collection="users", target_id=None,
            payload={"username": username, "display_name": username, "password": "admin-pass"},
            actor_id="fixture", reason="fixture", action="fixture_user", request_id="fixture-user",
        )
        if username == "admin":
            identities.ensure_platform_administrator(user["id"])
    enable(ResourceTypes(database, clock=clock))
    monkeypatch.setattr(identity_domain, "time", SimpleNamespace(time=clock))

    def active_actor(username):
        store = SQLiteIdentityStore(database.db_path)
        try:
            return store.get_actor(username)
        finally:
            store.close()

    def login(username, password):
        store = SQLiteIdentityStore(database.db_path)
        try:
            actor = store.authenticate_seed_user(username, password)
        finally:
            store.close()
        if actor is None:
            raise IdentityError("invalid_credentials", "invalid username or password")
        return actor

    sessions = GatewaySessions(database, clock=clock, token_factory=lambda: f"session-{next(ids)}",
                               active_actor_lookup=active_actor)
    audit = GatewayAudit(database, clock=clock)
    def error(code, message, request):
        return {"request_id": request, "error": {"code": code, "message": message}}
    identity = IdentityHTTPAdapter(sessions, identities, audit, login, lambda h: h.request, error)
    key = tmp_path / "mcp-key"
    key.write_bytes(b"k" * 32)
    owner = MCPRegistry(database, key_path=key, clock=clock, monotonic=lambda: 0,
                        id_factory=lambda: f"mcp-{next(ids)}", revision_id=lambda: f"revision-{next(ids)}",
                        verification_id=lambda: f"verification-{next(ids)}", nonce_source=lambda size: b"n" * size)
    adapter = MCPRegistryHTTPAdapter(owner, identity.authorize_admin, identity.require_fresh_auth,
                                     lambda h: h.request, error, audit.record_failure)
    if assembly is not None:
        from apps.aiops_k8s_gateway import main
        assembly['owner'] = owner
        assembly['runtime'] = None
        monkeypatch.setattr(main, '_DATABASE', database)
        monkeypatch.setattr(main, '_identity_http', lambda: identity)
        monkeypatch.setattr(main, '_gateway_sessions', lambda: sessions)
        monkeypatch.setattr(main, '_gateway_audit', lambda: audit)
        monkeypatch.setattr(main, '_observability_runtime', lambda: assembly['runtime'])
        monkeypatch.setattr(main, '_request_id', lambda h: h.request)
        monkeypatch.setattr(main, '_dsh_tool_access', main._dsh_tool_access.__wrapped__)
        tool_access = main.ToolAccess
        assembly['tool_registries'] = []
        def assemble_tools(*args, **kwargs):
            assembly['tool_registries'].append(kwargs['mcp'])
            return tool_access(*args, **kwargs)
        monkeypatch.setattr(main, 'ToolAccess', assemble_tools)
    def forbidden_network(*args, **kwargs):
        pytest.fail("Management contract must not access a network")
    monkeypatch.setattr(urllib.request, "urlopen", forbidden_network)

    def request(path, *, method="GET", body=None, cookie=None, csrf=None, request_id="registry-contract"):
        writes = []
        headers = {}
        if cookie:
            headers["Cookie"] = cookie
        if csrf:
            headers["X-CSRF-Token"] = csrf
        handler = SimpleNamespace(command=method, headers=headers, request=request_id,
            read_json_body=lambda: json.loads(json.dumps(body)),
            write_json=lambda status, payload, headers=None: writes.append((int(status), payload, headers or {})))
        if assembly is None or assembly['runtime'] is None:
            assert identity.dispatch(handler, path) or adapter.dispatch(handler, path)
        else:
            assert identity.dispatch(handler, path) or main.GatewayHandler._dispatch(handler, path)
        assert len(writes) == 1
        status, payload, response_headers = writes[0]
        return status, payload, response_headers.get("Set-Cookie")

    status, _, header = request("/auth/login", method="POST", body={
        "username": "admin", "password": "admin-pass", "session_mode": "cookie"})
    assert status == 200 and header
    cookie = header.split(";", 1)[0]
    status, payload, _ = request("/auth/csrf", cookie=cookie)
    assert status == 200
    csrf = payload["csrf_token"]
    def call(path, *, method="GET", body=None, request_id="registry-scope-http", **auth):
        return request(path, method=method, body=body, request_id=request_id,
                       cookie=auth.get("cookie", cookie), csrf=auth.get("csrf", csrf))[:2]
    yield database, call


def test_mcp_registry_admin_contract_is_fresh_authenticated_masked_and_audited(tmp_path, monkeypatch):
    with _registry_http(tmp_path, monkeypatch) as (database, call):
        path = "/api/v1/admin/mcp-integrations"
        policy = [{"name": "query_metrics", "version": "prometheus-query-v1", "read_only": True}]
        allowed_scope = [{"cluster_id": "cluster-a", "namespace": "payments"}]
        create_body = {
            "name": "Prometheus production", "endpoint": "https://mcp.fixture.invalid",
            "credential": "mcp-contract-secret", "capabilities": policy,
            "scopes": [{"resource_type": "k8s.deployment@1", "match": {**entry, "workload_kind": None, "workload_name": None}} for entry in allowed_scope], "enabled": True,
            "reason": "register approved production metrics",
        }
        assert call(path, cookie=None)[0] == 401
        assert call(path, method="POST", body=create_body, csrf="wrong", request_id="mcp-csrf")[0] == 403
        # A real non-admin session must fail the same management gate.
        status, login = call("/auth/login", method="POST", body={"username": "member", "password": "admin-pass"})
        assert status == 200
        assert call(path, cookie="aiops_session=" + login["token"], request_id="mcp-forbidden")[0] == 403
        with database.connect() as conn:
            conn.execute("UPDATE sessions SET fresh_at = 0")
        stale_status, stale = call(path, method="POST", body=create_body, request_id="mcp-stale-create")
        assert stale_status == 403 and stale["error"]["code"] == "fresh_auth_required"
        assert call("/auth/reauth", method="POST", body={"password": "wrong"})[0] == 401
        assert call("/auth/reauth", method="POST", body={"password": "admin-pass"})[0] == 200
        create_status, created = call(path, method="POST", body=create_body, request_id="mcp-create-contract")
        assert create_status == 201
        integration = created["mcp_integration"]
        detail = path + "/" + integration["id"]
        outbound = []
        def health_response(request, *, timeout):
            outbound.append((request, timeout))
            assert request.get_method() == "GET" and request.full_url == integration["endpoint"] + "/healthz"
            return io.BytesIO(json.dumps({"status": "ok", "capabilities": [
                {**policy[0], "mutation": False, "path": "/query_metrics"},
            ]}).encode())
        monkeypatch.setattr(urllib.request, "urlopen", health_response)
        verify_status, verified = call(detail + "/verify", method="POST",
            body={"reason": "verify advertised tools"}, request_id="mcp-verify-contract")
        list_status, listed = call(path)
        detail_status, fetched = call(detail)
        update_status, updated = call(detail, method="PATCH", body={
            "name": integration["name"], "endpoint": integration["endpoint"],
            "capabilities": policy, "scopes": [{"resource_type": "k8s.deployment@1", "match": {**entry, "workload_kind": None, "workload_name": None}} for entry in allowed_scope], "enabled": False,
            "expected_revision": verified["mcp_integration"]["revision"], "reason": "disable integration after test",
        }, request_id="mcp-disable-contract")
        audit_status, audit = call("/api/v1/admin/audit")
        assert verify_status == list_status == detail_status == update_status == audit_status == 200
        assert integration["credential_configured"] is True
        assert verified["mcp_integration"]["verification"]["state"] == "verified"
        assert fetched["mcp_integration"] == verified["mcp_integration"]
        assert listed["mcp_integrations"][0]["health"]["status"] == "ok"
        assert updated["mcp_integration"]["enabled"] is False
        assert len(outbound) == 1 and outbound[0][1] == 3
        assert outbound[0][0].get_header("Authorization") == "Bearer mcp-contract-secret"
        assert outbound[0][0].get_header("X-request-id") == "mcp-verify-contract"
        serialized = json.dumps([created, verified, listed, fetched, updated, audit], ensure_ascii=False)
        assert "mcp-contract-secret" not in serialized
        assert {item["action"] for item in audit["audit"]} >= {
            "mcp_integration_create", "mcp_integration_verify", "mcp_integration_disable",
        }
        assert all("before_json" not in item and "after_json" not in item for item in audit["audit"])
        for request_id, result in (("mcp-stale-create", "fresh_auth_required"),
                                   ("mcp-csrf", "csrf_required"), ("mcp-forbidden", "forbidden")):
            [denial] = [item for item in audit["audit"] if item["request_id"] == request_id]
            assert denial["result"] == result
        for schema_name, payload in (
            ("MCPIntegrationResponse", created), ("MCPIntegrationResponse", verified),
            ("MCPIntegrationListResponse", listed), ("MCPIntegrationResponse", fetched),
            ("MCPIntegrationResponse", updated), ("AdminAuditResponse", audit),
        ):
            validate(schema_name, payload)


def test_mcp_retired_field_rejected_and_canonical_patch_keeps_revision_auth_and_audit(tmp_path, monkeypatch):
    from test_gateway_registry_scopes import CANONICAL, LEGACY
    with _registry_http(tmp_path, monkeypatch) as (database, call):
        path = "/api/v1/admin/mcp-integrations"
        body = {"name": "generic", "endpoint": "https://fixture.invalid", "enabled": True,
                "capabilities": [{"name": "query_metrics", "version": "prometheus-query-v1", "read_only": True, "mutation": False}],
                "scopes": CANONICAL, "reason": "register generic scope"}
        validate("MCPIntegrationCreateRequest", body)
        status, created = call(path, method="POST", body=body)
        assert status == 201
        validate("MCPIntegrationResponse", created)
        item = created["mcp_integration"]
        assert "allowed_scope" not in item and item["scopes"] == CANONICAL
        detail = path + "/" + item["id"]
        patch = {**body, "expected_revision": item["revision"]}
        del patch["scopes"]
        patch["allowed_scope"] = LEGACY
        validate("MCPIntegrationUpdateRequest", {**body, "expected_revision": item["revision"]})
        assert call(detail, method="PATCH", body=patch, cookie=None)[0] == 401
        assert call(detail, method="PATCH", body=patch, csrf="wrong")[0] == 403
        with database.connect() as conn:
            conn.execute("UPDATE sessions SET fresh_at=0")
        status, error = call(detail, method="PATCH", body=patch)
        assert status == 403 and error["error"]["code"] == "fresh_auth_required"
        assert call("/auth/reauth", method="POST", body={"password": "admin-pass"})[0] == 200
        status, error = call(detail, method="PATCH", body={**body, "expected_revision": "stale"})
        assert status == 409 and error["error"]["code"] == "revision_conflict"
        status, error = call(detail, method="PATCH", body=patch, request_id="retired-mcp")
        assert status == 400 and error["error"]["code"] == "invalid_request"
        assert call(detail)[1]["mcp_integration"] == item
        with database.connect() as conn:
            audit = conn.execute("SELECT * FROM admin_audit WHERE request_id='retired-mcp'").fetchall()
            assert len(audit) == 1 and audit[0]["actor_id"] == conn.execute("SELECT id FROM users WHERE username='admin'").fetchone()[0]
            assert audit[0]["result"] == "invalid_request" and audit[0]["reason"] == body["reason"]
        status, updated = call(detail, method="PATCH", body={**body, "enabled": False,
            "expected_revision": item["revision"]})
        assert status == 200 and updated["mcp_integration"]["scopes"] == CANONICAL
        assert updated["mcp_integration"]["revision"] != item["revision"]
        validate("MCPIntegrationResponse", updated)
        for bad in ([{**CANONICAL[0], "match": {}}], [{**CANONICAL[0], "resource_type": "unknown@99"}]):
            assert call(path, method="POST", body={**body, "scopes": bad})[0] == 400
        assert call(path, method="POST", body={**body, "allowed_scope": LEGACY})[0] == 400



def test_mcp_scope_field_validation_denials_are_audited_once_without_business_changes(tmp_path, monkeypatch):
    from test_gateway_registry_scopes import CANONICAL, LEGACY
    with _registry_http(tmp_path, monkeypatch) as (database, call):
        path = "/api/v1/admin/mcp-integrations"
        content = {"name": "existing", "endpoint": "https://fixture.invalid", "enabled": True,
                   "capabilities": [{"name": "query_metrics", "version": "prometheus-query-v1", "read_only": True}],
                   "scopes": CANONICAL}
        status, created = call(path, method="POST", body={**content, "reason": "seed"})
        assert status == 201
        item = created["mcp_integration"]
        with database.connect() as conn:
            actor = conn.execute("SELECT id FROM users WHERE username='admin'").fetchone()[0]
            before = [tuple(row) for row in conn.execute("SELECT * FROM mcp_integrations ORDER BY rowid")]
        scenarios = [
            ({**{key: value for key, value in content.items() if key != "scopes"}, "allowed_scope": LEGACY}, "reject retired scope", "reject retired scope", "invalid_request"),
            ({**content, "allowed_scope": LEGACY}, "  reject mixed scope fields  ", "reject mixed scope fields", "invalid_request"),
            ({key: value for key, value in content.items() if key != "scopes"}, "reject missing scope", "reject missing scope", "invalid_request"),
            ({**content, "unexpected": True}, "reject unknown field", "reject unknown field", "invalid_request"),
            ({key: value for key, value in content.items() if key != "capabilities"}, "reject missing field", "reject missing field", "invalid_request"),
        ]
        for reason, code in ((None, "reason_required"), (42, "reason_required"), ("", "reason_required"),
                             ("unverified-" + "x" * 1001, "invalid_request"), ("unverified\x00reason", "invalid_request")):
            scenarios.append(({**content, "allowed_scope": LEGACY}, reason,
                              "unavailable_before_authorization", code))
        for route_index, (route, method, action, target) in enumerate((
            (path, "POST", "mcp_integration_create", None),
            (path + "/" + item["id"], "PATCH", "mcp_integration_update", item["id"]),
        )):
            for index, (fields, reason, expected_reason, code) in enumerate(scenarios):
                body = dict(fields)
                if target is not None:
                    body["expected_revision"] = item["revision"]
                if reason is not None:
                    body["reason"] = reason
                request_id = f"mcp-validation-{route_index}-{index}"
                status, error = call(route, method=method, body=body, request_id=request_id)
                assert status == 400 and error["error"]["code"] == code
                with database.connect() as conn:
                    audits = conn.execute("SELECT actor_id,target_type,target_id,action,reason,result,request_id,"
                                          "before_json,after_json FROM admin_audit WHERE request_id=?", (request_id,)).fetchall()
                    assert [tuple(row) for row in audits] == [(
                        actor, "mcp_integration", target, action, expected_reason, code, request_id, None, None)]
                    assert [tuple(row) for row in conn.execute("SELECT * FROM mcp_integrations ORDER BY rowid")] == before


def test_mcp_verify_production_assembly_binds_id_and_preserves_management_guards(tmp_path, monkeypatch):
    from dataclasses import replace

    from observability_read_fixtures import v2_scene
    from test_gateway_observability_runtime import gateway_config
    from test_gateway_registry_scopes import CANONICAL
    from test_mcp_observability_runtime import IOScene, observed

    from apps.aiops_k8s_gateway import main
    from apps.aiops_k8s_gateway.observability_runtime import GatewayObservabilityRuntime

    assembly = {}
    with _registry_http(tmp_path, monkeypatch, assembly=assembly) as (database, call):
        path = '/api/v1/admin/mcp-integrations'
        policy = [{'name': 'query_metrics', 'version': 'prometheus-query-v1', 'read_only': True}]
        content = {'name': 'source', 'endpoint': 'https://mcp.test', 'enabled': True,
                   'credential': 'owned-secret', 'capabilities': policy, 'scopes': CANONICAL}
        status, created = call(path, method='POST', body={**content, 'reason': 'register source'})
        assert status == 201, created
        item = created['mcp_integration']
        detail = path + '/' + item['id']
        scene = IOScene()
        profile = replace(v2_scene()['profile'], integration_id=item['id'])
        monkeypatch.setenv('AIOPS_MCP_ENCRYPTION_KEY_PATH', str(tmp_path/'mcp-key'))
        runtime = GatewayObservabilityRuntime(database, gateway_config([profile]), **scene.seams())
        assembly['runtime'] = runtime
        # Execute the real main assembly and real Handler dispatch; this test
        # never supplies verification_probes itself and starts no application.
        adapters = main._request_http_adapters()
        [admin] = [a for a in adapters if isinstance(a, MCPRegistryHTTPAdapter)]
        assert admin.registry is runtime.registry
        assert assembly['tool_registries'] and all(r is runtime.registry for r in assembly['tool_registries'])
        health = json.dumps({'status': 'ok', 'capabilities': [{**policy[0], 'mutation': False,
                                                             'path': '/query_metrics'}]}).encode()
        scene.outbound = lambda client, kw: observed(client, kw, health)
        verify = lambda **kw: call(detail+'/verify', method='POST', body={'reason': 'verify source'}, **kw)
        try:
            assert verify(cookie=None)[0] == 401
            assert verify(csrf='wrong')[0] == 403
            status, member = call('/auth/login', method='POST', body={'username': 'member', 'password': 'admin-pass'})
            assert status == 200
            assert verify(cookie='aiops_session='+member['token'])[0] == 403
            assert call(detail+'/verify', method='POST', body={})[0] == 400
            assert call(detail+'/verify', method='POST', body={'reason': 'stale verify', 'expected_revision': 'wrong'})[0] == 400
            assert call(detail, method='PATCH', body={**content, 'expected_revision': 'wrong', 'reason': 'stale patch'})[0] == 409
            with database.connect() as conn:
                conn.execute('UPDATE sessions SET fresh_at=0')
            assert verify()[0] == 403
            assert scene.calls == []
            assert call('/auth/reauth', method='POST', body={'password': 'admin-pass'})[0] == 200
            status, result = verify(request_id='source-verified')
            assert status == 200 and result['mcp_integration']['verification']['state'] == 'verified', result
            [(origin, sent)] = scene.calls
            assert origin == content['endpoint'] and sent['url'] == origin+'/healthz'
            assert dict(sent['headers'])['Authorization'] == 'Bearer owned-secret'
            assert dict(sent['headers'])['X-Request-ID'] == 'source-verified'
            assert result['mcp_integration']['verification']['verified_revision'] == item['revision']
            # A non-source HTTP Integration retains the default urllib probe.
            status, ordinary = call(path, method='POST', body={**content, 'name': 'ordinary',
                'endpoint': 'http://ordinary.test', 'reason': 'register ordinary'})
            assert status == 201
            defaults = []
            def ordinary_health(request, **kw):
                defaults.append(request.full_url)
                return io.BytesIO(health)
            monkeypatch.setattr(urllib.request, 'urlopen', ordinary_health)
            ordinary_path = path+'/'+ordinary['mcp_integration']['id']+'/verify'
            assert call(ordinary_path, method='POST', body={'reason': 'ordinary verify'})[1]['mcp_integration']['verification']['state'] == 'verified'
            assert defaults == ['http://ordinary.test/healthz'] and len(scene.calls) == 1
            # Same endpoint as the source, but a different real ID must also
            # select the default probe rather than guess identity by endpoint.
            status, unbound = call(path, method='POST', body={**content, 'name': 'unbound', 'reason': 'register unbound'})
            assert status == 201
            assert call(path+'/'+unbound['mcp_integration']['id']+'/verify', method='POST',
                        body={'reason': 'verify unbound'})[1]['mcp_integration']['verification']['state'] == 'verified'
            assert defaults == ['http://ordinary.test/healthz', content['endpoint']+'/healthz'] and len(scene.calls) == 1
            # A selected source failure cannot reach the ordinary urllib probe.
            scene.outbound = lambda client, kw: observed(client, kw, b'[]')
            assert verify(request_id='source-failed')[1]['mcp_integration']['verification']['state'] == 'failed'
            assert len(defaults) == 2
            # A concurrent PATCH invalidates the original revision. Registry's
            # post-probe transaction must reject rather than mark the new one.
            def race(client, kw):
                status, updated = call(detail, method='PATCH', body={**content, 'enabled': False,
                    'expected_revision': item['revision'], 'reason': 'change during health'})
                assert status == 200, updated
                return observed(client, kw, health)
            scene.outbound = race
            status, error = verify(request_id='source-raced')
            assert status == 409 and error['error']['code'] == 'revision_conflict'
            current = call(detail)[1]['mcp_integration']
            assert current['revision'] != item['revision'] and current['verification']['state'] == 'unverified'
            with database.connect() as conn:
                audits = conn.execute("SELECT result,reason FROM admin_audit WHERE request_id='source-verified'").fetchall()
                assert [tuple(r) for r in audits] == [('success', 'verify source')]
                assert conn.execute("SELECT result FROM admin_audit WHERE request_id='source-failed'").fetchone()[0] == 'rejected'
                assert conn.execute('SELECT count(*) FROM mcp_verifications WHERE integration_id=? AND integration_revision=?',
                                    (item['id'], current['revision'])).fetchone()[0] == 0
            runtime.close()
            assert verify()[1]['mcp_integration']['verification']['state'] == 'failed'
            assert len(defaults) == 2
        finally:
            runtime.close()
