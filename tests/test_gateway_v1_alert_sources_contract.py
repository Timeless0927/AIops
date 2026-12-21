"""Formal source API and real Gateway handler dispatch, without a listener."""
import io
import json
from email.message import Message
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import jsonschema
import pytest

from apps.aiops_k8s_gateway import main as gateway_main
from apps.aiops_k8s_gateway import incident_runtime
from apps.aiops_k8s_gateway.alert_source_http import AlertSourceHTTPAdapter
from apps.aiops_k8s_gateway.identity_http import IdentityHTTPAdapter
from test_gateway_alert_sources import source_scene, configure, body, counts


class Handler:
    def __init__(self, method="PUT", payload=None, *, headers=None, after_read=None):
        self.command = method
        self.headers = Message()
        for key, value in (headers or {}).items():
            self.headers[key] = value
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.headers["Content-Length"] = str(len(raw))

        class Stream(io.BytesIO):
            def read(self, size):
                if after_read is not None:
                    after_read()
                return super().read(size)

        self.rfile = Stream(raw)
        self.status, self.payload = None, None

    def write_json(self, status, payload):
        self.status, self.payload = status, payload


def adapters(s):
    identity = IdentityHTTPAdapter(s.state.sessions, s.state.identities, s.audit,
                                   lambda *_: pytest.fail("Login not used"), lambda _: "identity-test",
                                   lambda code, message, request: dict(error=dict(code=code, message=message), request_id=request))
    return identity, AlertSourceHTTPAdapter(s.sources, s.incidents, identity, s.audit)


def management(s, **changes):
    return dict(expected_revision=None, config={**s.config, **changes}, reason="test configuration")


def bearer(s):
    return {"Authorization": "Bearer " + s.admin.token}


def test_management_requires_current_admin_csrf_and_fresh_auth(tmp_path):
    s = source_scene(tmp_path)
    identity, adapter = adapters(s)
    regular = s.state.session("alice")
    for headers, code in (({}, "unauthorized"), ({"Authorization": "Bearer " + regular.token}, "forbidden"),
                          ({"Cookie": "aiops_session=" + s.admin.token}, "csrf_required")):
        h = Handler(payload=management(s), headers=headers)
        assert adapter.dispatch(h, "/api/v1/alert-sources/a")
        assert h.payload["error"]["code"] == code
        assert s.sources.get("a") is None
    csrf = Handler("GET", headers={"Cookie": "aiops_session=" + s.admin.token})
    assert identity.dispatch(csrf, "/auth/csrf")
    h = Handler(payload=management(s), headers={"Cookie": "aiops_session=" + s.admin.token,
                                               "X-CSRF-Token": csrf.payload["csrf_token"]})
    assert adapter.dispatch(h, "/api/v1/alert-sources/a") and h.status == 200
    assert set(h.payload) == {"source_id", "auth_revision", "revoked", "config"}
    assert h.payload["config"] == s.config
    s.state.now[0] += 301
    h = Handler(payload=dict(expected_revision=1, config=s.config, reason="stale"), headers=bearer(s))
    adapter.dispatch(h, "/api/v1/alert-sources/a")
    assert h.status == 403 and h.payload["error"]["code"] == "fresh_auth_required"
    get = Handler("GET", headers=bearer(s))
    before = counts(s)
    adapter.dispatch(get, "/api/v1/alert-sources/a")
    assert get.status == 200 and get.payload["auth_revision"] == 1
    assert counts(s) == before


@pytest.mark.parametrize("change", ["session", "user", "role"])
def test_transaction_rechecks_identity_after_http_authorization(tmp_path, change):
    s = source_scene(tmp_path)
    _, adapter = adapters(s)

    def revoke_after_authorization():
        if change == "session":
            s.state.sessions.revoke(s.admin.token)
        else:
            with s.state.database.connect() as conn:
                if change == "user":
                    conn.execute("UPDATE users SET disabled=1 WHERE id=?", (s.admin.actor.actor_id,))
                else:
                    conn.execute("UPDATE role_bindings SET active=0 WHERE user_id=?", (s.admin.actor.actor_id,))

    h = Handler(payload=management(s), headers=bearer(s), after_read=revoke_after_authorization)
    adapter.dispatch(h, "/api/v1/alert-sources/a")
    assert h.status in (401, 403) and s.sources.get("a") is None
    with s.state.database.connect() as conn:
        assert not conn.execute("SELECT * FROM admin_audit WHERE action='alert_source_configure' AND result='success'").fetchall()


def test_configuration_and_audit_commit_atomically(tmp_path):
    s = source_scene(tmp_path)
    _, adapter = adapters(s)
    configure(s)
    with s.state.database.connect() as conn:
        conn.execute("""CREATE TRIGGER fail_config_audit BEFORE INSERT ON admin_audit
            WHEN NEW.action='alert_source_configure'
            BEGIN SELECT RAISE(ABORT,'configuration audit failed'); END""")
    before = counts(s)
    h = Handler(payload=dict(expected_revision=1, config={**s.config, "enabled": False}, reason="disable"), headers=bearer(s))
    adapter.dispatch(h, "/api/v1/alert-sources/a")
    assert h.status == 503 and counts(s) == before
    assert s.sources.get("a")["auth_revision"] == 1 and s.sources.get("a")["config"]["enabled"]
    conflict = Handler(payload=management(s), headers=bearer(s))
    adapter.dispatch(conflict, "/api/v1/alert-sources/a")
    assert conflict.status == 409
    with s.state.database.connect() as conn:
        conn.execute("""CREATE TRIGGER fail_denial_audit BEFORE INSERT ON admin_audit
             WHEN NEW.result='denied' BEGIN SELECT RAISE(ABORT,'denial audit failed'); END""")
    denied = Handler(payload=management(s))
    adapter.dispatch(denied, "/api/v1/alert-sources/a")
    assert denied.status == 503 and denied.payload["error"]["code"] == "audit_unavailable"


def test_public_management_and_ingress_dtos_and_zero_automation(tmp_path):
    s = source_scene(tmp_path)
    _, adapter = adapters(s)
    put = Handler(payload=management(s), headers=bearer(s))
    adapter.dispatch(put, "/api/v1/alert-sources/a")
    assert put.status == 200 and put.payload["auth_revision"] == 1
    raw = body(team="pretend-admin", source_id="b")
    headers = {"Authorization": "Bearer " + s.secrets["a1"].decode(), "X-Request-ID": "http-ingress"}
    h = Handler("POST", raw, headers=headers)
    assert adapter.dispatch(h, "/webhooks/alertmanager/a") and h.status == 200
    assert set(h.payload) == {"ok", "request_id", "receipts"}
    receipt = h.payload["receipts"][0]
    assert set(receipt) == {"event_id", "source_id", "auth_revision", "proof_ref", "request_id", "disposition", "incident_id"}
    assert receipt["source_id"] == "a" and receipt["disposition"] == "accepted"
    with s.state.database.connect() as conn:
        assert conn.execute("SELECT ingress_verified FROM dsh_investigations").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM dsh_investigation_inputs").fetchone()[0] == 0
    revoke = Handler("POST", dict(expected_revision=1, reason="withdraw"), headers=bearer(s))
    adapter.dispatch(revoke, "/api/v1/alert-sources/a/revoke")
    assert revoke.status == 200 and revoke.payload["revoked"] is True
    retry = Handler("POST", raw, headers=headers)
    adapter.dispatch(retry, "/webhooks/alertmanager/a")
    assert retry.status == 401
    assert adapter.dispatch(Handler("POST", raw), "/webhooks/alertmanager") is False


def test_bounded_body_invalid_management_and_unknown_source(tmp_path):
    s = source_scene(tmp_path)
    _, adapter = adapters(s)
    for payload in ({**management(s), "admin": True}, b"{", []):
        h = Handler(payload=payload, headers=bearer(s))
        adapter.dispatch(h, "/api/v1/alert-sources/a")
        assert h.status == 400
    h = Handler("POST", b"{}")
    del h.headers["Content-Length"]
    h.headers["Content-Length"] = "999999999"
    adapter.dispatch(h, "/webhooks/alertmanager/a")
    assert h.status == 400
    get = Handler("GET", headers=bearer(s))
    adapter.dispatch(get, "/api/v1/alert-sources/missing")
    assert get.status == 404


@pytest.mark.parametrize("field,value", [("status", []), ("labels", None), ("startsAt", 1)])
def test_malformed_alerts_are_controlled_rejections(tmp_path, field, value):
    s = source_scene(tmp_path)
    configure(s)
    _, adapter = adapters(s)
    payload = json.loads(body())
    payload["alerts"][0][field] = value
    h = Handler("POST", payload, headers={"Authorization": "Bearer " + s.secrets["a1"].decode()})
    adapter.dispatch(h, "/webhooks/alertmanager/a")
    assert h.status == 400
    assert counts(s)["incidents"] == counts(s)["alert_source_proofs"] == 0


class MainHandler(Handler, gateway_main.GatewayHandler):
    """Keep public do_* and _dispatch real; replace only socket-backed input/output."""
    def __init__(self, method, route, payload=None, *, headers=None):
        super().__init__(method, payload, headers=headers)
        self.path = route


@pytest.fixture
def main_scene(tmp_path, monkeypatch):
    s = source_scene(tmp_path)
    monkeypatch.setattr(gateway_main, "_DATABASE", s.state.database)
    monkeypatch.setattr(gateway_main, "_CONNECTOR_ENROLLMENTS", s.state.enrollments)
    monkeypatch.setattr(gateway_main, "_CONNECTOR_COMMANDS", s.state.commands)
    monkeypatch.setattr(gateway_main, "time", SimpleNamespace(time=lambda: s.state.now[0]))
    # Keep the runtime factory and actual owner constructor; control its clock
    # through the owner's public constructor rather than replacing main assembly.
    monkeypatch.setattr(incident_runtime, "IncidentService",
                        partial(incident_runtime.IncidentService, clock=lambda: s.state.now[0]))
    monkeypatch.setenv("AIOPS_IDENTITY_DB", str(s.state.database.db_path))
    monkeypatch.delenv("AIOPS_IDENTITY_CONFIG", raising=False)
    monkeypatch.setenv("AIOPS_ALERT_SOURCE_CREDENTIALS_FILE", str(s.manifest))
    gateway_main._alert_source_http.cache_clear()
    try:
        yield s
    finally:
        gateway_main._alert_source_http.cache_clear()


def main_request(s, method, route, payload=None, *, headers=None):
    h = MainHandler(method, route, payload, headers=headers)
    getattr(h, "do_" + method)()
    return h


def validate_formal(method, route, handler, request=None):
    spec = json.loads(Path("api/openapi/gateway-v1.json").read_text())
    operation = spec["paths"][route][method.lower()]
    resolver = jsonschema.RefResolver.from_schema(spec)
    schema = operation["responses"][str(handler.status)]["content"]["application/json"]["schema"]
    jsonschema.Draft202012Validator(schema, resolver=resolver, format_checker=jsonschema.FormatChecker()).validate(handler.payload)
    if request is not None:
        request_schema = operation["requestBody"]["content"]["application/json"]["schema"]
        jsonschema.Draft202012Validator(request_schema, resolver=resolver, format_checker=jsonschema.FormatChecker()).validate(request)


def test_formal_schema_matches_management_and_ingress_producers(main_scene):
    s = main_scene
    source = "/api/v1/alert-sources/a"
    template = "/api/v1/alert-sources/{source_id}"
    request = management(s)
    put = main_request(s, "PUT", source, request, headers=bearer(s))
    assert put.status == 200
    validate_formal("PUT", template, put, request)
    get = main_request(s, "GET", source, headers=bearer(s))
    assert get.status == 200 and get.payload == put.payload
    validate_formal("GET", template, get)
    open_firing = json.loads(body(fingerprint="null-end"))
    open_firing["alerts"][0]["endsAt"] = None
    for raw in (body(), body(status="resolved", fingerprint="no-firing"), json.dumps(open_firing).encode()):
        h = main_request(s, "POST", "/webhooks/alertmanager/a", raw,
                         headers={"Authorization": "Bearer " + s.secrets["a1"].decode()})
        assert h.status == 200
        validate_formal("POST", "/webhooks/alertmanager/{source_id}", h, json.loads(raw))
    conflict = main_request(s, "PUT", source, request, headers=bearer(s))
    assert conflict.status == 409
    validate_formal("PUT", template, conflict)
    denied = main_request(s, "GET", source)
    assert denied.status == 401
    validate_formal("GET", template, denied)
    missing = main_request(s, "GET", "/api/v1/alert-sources/missing", headers=bearer(s))
    assert missing.status == 404
    validate_formal("GET", template, missing)
    s.state.now[0] += 301
    stale = main_request(s, "PUT", source, {**request, "expected_revision": 1}, headers=bearer(s))
    assert stale.status == 403
    validate_formal("PUT", template, stale)
    s.state.sessions.mark_fresh(s.admin.token)
    revoke_request = dict(expected_revision=1, reason="withdraw")
    revoke = main_request(s, "POST", source + "/revoke", revoke_request, headers=bearer(s))
    assert revoke.status == 200
    validate_formal("POST", template + "/revoke", revoke, revoke_request)
    retry = main_request(s, "POST", "/webhooks/alertmanager/a", body(),
                         headers={"Authorization": "Bearer " + s.secrets["a1"].decode()})
    assert retry.status == 401
    validate_formal("POST", "/webhooks/alertmanager/{source_id}", retry)
    spec = json.loads(Path("api/openapi/gateway-v1.json").read_text())
    jsonschema.Draft202012Validator.check_schema({"$defs": spec["components"]["schemas"]})
    validator = jsonschema.Draft202012Validator(spec["components"]["schemas"]["AlertSourceConfigureRequest"],
                                               resolver=jsonschema.RefResolver.from_schema(spec))
    with pytest.raises(jsonschema.ValidationError):
        validator.validate({"config": s.config, "reason": "missing CAS"})


def test_main_dispatches_source_management_and_ingress(main_scene, monkeypatch):
    s = main_scene
    # Source routes must use their real assembly, without constructing unrelated clients.
    monkeypatch.setattr(gateway_main, "_request_http_adapters", lambda: pytest.fail("Unrelated adapter assembly"))
    source = "/api/v1/alert-sources/a"
    denied = main_request(s, "PUT", source, management(s))
    assert denied.status == 401
    cookie = {"Cookie": "aiops_session=" + s.admin.token}
    csrf_denied = main_request(s, "PUT", source, management(s), headers=cookie)
    assert csrf_denied.status == 403 and csrf_denied.payload["error"]["code"] == "csrf_required"
    put = main_request(s, "PUT", source, management(s), headers=bearer(s))
    assert put.status == 200
    get = main_request(s, "GET", source, headers=bearer(s))
    assert get.status == 200 and get.payload["source_id"] == "a"
    raw = body(team="claimed-admin", source_id="b")
    received = main_request(s, "POST", "/webhooks/alertmanager/a", raw,
                            headers={"Authorization": "Bearer " + s.secrets["a1"].decode(), "X-Request-ID": "main-ingress"})
    assert received.status == 200 and received.payload["request_id"] == "main-ingress"
    assert received.payload["receipts"][0]["source_id"] == "a"
    b_config = {**s.config, "auth_mode": "hmac", "credential_ref": "b1"}
    assert main_request(s, "PUT", "/api/v1/alert-sources/b", {**management(s), "config": b_config}, headers=bearer(s)).status == 200
    import hashlib
    import hmac
    signature = hmac.new(s.secrets["b1"], raw, hashlib.sha256).hexdigest()
    assert main_request(s, "POST", "/webhooks/alertmanager/b", raw, headers={"X-Hub-Signature-256": signature}).status == 200
    revoke = main_request(s, "POST", source + "/revoke", dict(expected_revision=1, reason="withdraw"), headers=bearer(s))
    assert revoke.status == 200 and revoke.payload["revoked"]


@pytest.mark.parametrize("mapping", ["unset", "missing-file", "malformed"])
def test_main_assembly_fails_closed_without_credential_mapping(main_scene, monkeypatch, mapping):
    s = main_scene
    configure(s)
    if mapping == "unset":
        monkeypatch.delenv("AIOPS_ALERT_SOURCE_CREDENTIALS_FILE")
    elif mapping == "missing-file":
        monkeypatch.setenv("AIOPS_ALERT_SOURCE_CREDENTIALS_FILE", str(s.manifest.parent / "absent.json"))
    else:
        s.manifest.write_text("{broken")
    monkeypatch.setenv("AIOPS_ALERTMANAGER_WEBHOOK_TOKEN", "fake-legacy-only")
    before = counts(s)
    put = main_request(s, "PUT", "/api/v1/alert-sources/a", {**management(s), "expected_revision": 1}, headers=bearer(s))
    assert put.status == 503
    ingress = main_request(s, "POST", "/webhooks/alertmanager/a", body(),
                           headers={"Authorization": "Bearer fake-legacy-only"})
    assert ingress.status == 503
    validate_formal("PUT", "/api/v1/alert-sources/{source_id}", put)
    validate_formal("POST", "/webhooks/alertmanager/{source_id}", ingress)
    after = counts(s)
    assert {k: v for k, v in after.items() if k != "admin_audit"} == {k: v for k, v in before.items() if k != "admin_audit"}
    assert s.sources.get("a")["auth_revision"] == 1


def test_main_ingress_preserves_legacy_contract_and_zero_automation(main_scene, monkeypatch):
    s = main_scene
    put = main_request(s, "PUT", "/api/v1/alert-sources/a", management(s), headers=bearer(s))
    assert put.status == 200
    # Only the unrelated registry is omitted for legacy fallback; actual do_POST,
    # legacy HTTP adapter, authentication, IncidentService and routing stay real.
    monkeypatch.setattr(gateway_main, "_request_http_adapters", lambda: ())
    monkeypatch.setenv("AIOPS_ALERTMANAGER_WEBHOOK_TOKEN", "fake-legacy-only")
    monkeypatch.setenv("AIOPS_ALERTMANAGER_WEBHOOK_SECRET", "fake-unused-hmac")
    monkeypatch.delenv("ALERTMANAGER_WEBHOOK_SECRET", raising=False)
    legacy_body = json.loads(body(fingerprint="legacy"))
    del legacy_body["alerts"][0]["startsAt"]
    legacy = main_request(s, "POST", "/webhooks/alertmanager", legacy_body,
                          headers={"Authorization": "Bearer fake-legacy-only", "X-Request-ID": "legacy-main"})
    assert legacy.status == 200 and legacy.payload["request_id"] == "legacy-main"
    assert set(legacy.payload) == {"ok", "request_id", "processed", "skipped", "incidents"}
    assert legacy.payload["processed"] == 1 and legacy.payload["skipped"] == 0
    before = counts(s)
    denied = main_request(s, "POST", "/webhooks/alertmanager", legacy_body, headers={"Authorization": "Bearer wrong"})
    assert denied.status == 401 and counts(s) == before
    denied_source = main_request(s, "POST", "/webhooks/alertmanager/a", body(),
                                 headers={"Authorization": "Bearer fake-legacy-only"})
    assert denied_source.status == 401
    accepted = main_request(s, "POST", "/webhooks/alertmanager/a", body(),
                            headers={"Authorization": "Bearer " + s.secrets["a1"].decode()})
    assert accepted.status == 200
    with s.state.database.connect() as conn:
        assert [row[0] for row in conn.execute("SELECT ingress_verified FROM dsh_investigations")] == [0]
        assert conn.execute("SELECT count(*) FROM dsh_investigation_inputs").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM governed_executions").fetchone()[0] == 0
