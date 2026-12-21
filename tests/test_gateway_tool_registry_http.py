"""Management HTTP authentication, contract, state and failure audits."""
import json

import pytest

from apps.aiops_k8s_gateway.gateway_audit import GatewayAudit
from apps.aiops_k8s_gateway.tool_registry import ToolRegistry
from apps.aiops_k8s_gateway.mcp_registry import MCPRegistry
from apps.aiops_k8s_gateway.tool_builtin_adapters import builtin_adapters
from test_gateway_tool_registry import specification
from test_gateway_v1_resource_types_contract import api, login, post, validate, enabled_type
from test_gateway_v1_resource_catalog_contract import _request


PREFIX = "/api/v1/admin/tool-registrations"


def body():
    value = specification()
    value.update(provider_kind="builtin",
                 provider_ref={"adapter": "k8s.deployment_status", "adapter_version": 1}, reason="register")
    return value


def approved(base, auth):
    status, created = post(base, auth, PREFIX, body())
    assert status == 201, created
    assert post(base, auth, "/auth/reauth", {"password": "admin-test-password"})[0] == 200
    status, result = post(base, auth, PREFIX + "/netdev_interfaces@1/approve", {"expected_seq": 1, "reason": "approve"})
    assert status == 200, result
    return result


def test_management_http_authorization_fresh_auth_revision_state_contract_and_audit(api):
    base, state = api
    assert _request(base + PREFIX)[0] == 401
    auth = login(base)
    enabled_type(base, auth)
    alice = login(base, "alice")
    assert _request(base + PREFIX, cookie=alice["cookie"])[0] == 403
    assert post(base, alice, PREFIX, body())[0] == 403
    assert post(base, {"cookie": auth["cookie"]}, PREFIX, body())[0] == 403
    with state.database.connect() as conn:
        conn.execute("UPDATE sessions SET fresh_at=0 WHERE actor_id=?", (state.users["admin"],))
    assert post(base, auth, PREFIX, body())[0] == 403
    assert post(base, auth, "/auth/reauth", {"password": "admin-test-password"})[0] == 200
    status, created = post(base, auth, PREFIX, body())
    assert status == 201, created
    validate("ToolRegistrationResponse", created)
    rev = PREFIX + "/netdev_interfaces@1"
    assert post(base, auth, rev + "/approve", {"expected_seq": 1, "reason": "same fresh"})[0] == 403
    assert post(base, auth, "/auth/reauth", {"password": "admin-test-password"})[0] == 200
    status, result = post(base, auth, rev + "/approve", {"expected_seq": 1, "reason": "approve"})
    assert status == 200, result
    assert result["tool_registration"]["events"][0]["fresh_auth_ref"] != result["tool_registration"]["events"][1]["fresh_auth_ref"]
    assert post(base, auth, rev + "/enable", {"expected_seq": 1, "reason": "stale"})[0] == 409
    for bad in ({"expected_seq": True}, {"expected_seq": 2, "extra": 1}, {}):
        assert post(base, auth, rev + "/enable", {**bad, "reason": "bad"})[0] == 400
    for action, seq in (("enable", 2), ("disable", 3), ("enable", 4), ("revoke", 5)):
        status, result = post(base, auth, rev + "/" + action, {"expected_seq": seq, "reason": action})
        assert status == 200, result
        validate("ToolRegistrationResponse", result)
    assert post(base, auth, rev + "/enable", {"expected_seq": 6, "reason": "revive"})[0] == 409
    assert post(base, auth, PREFIX, body())[0] == 409
    assert _request(base + PREFIX + "/absent@1", cookie=auth["cookie"])[0] == 404
    for path, schema in ((PREFIX, "ToolRegistrationListResponse"), (rev, "ToolRegistrationResponse")):
        status, result, _ = _request(base + path, cookie=auth["cookie"])
        assert status == 200
        validate(schema, result)
    audits = GatewayAudit(state.database).recent()
    assert any(row["result"] == "tool_conflict" for row in audits)
    encoded = json.dumps(audits)
    assert auth["cookie"].split("=", 1)[1] not in encoded
    assert "admin-test-password" not in encoded


@pytest.mark.parametrize("failure", ["event", "audit", "both", "denial_audit"])
def test_http_failure_rolls_back_and_preserves_safe_audit_boundary(api, caplog, failure):
    base, state = api
    auth = login(base)
    enabled_type(base, auth)
    approved(base, auth)
    with state.database.connect() as conn:
        if failure in {"event", "both"}:
            conn.execute("CREATE TRIGGER g24_fail_event BEFORE INSERT ON tool_registration_events "
                         "BEGIN SELECT RAISE(ABORT,'private event failure'); END")
        if failure in {"audit", "both", "denial_audit"}:
            conn.execute("CREATE TRIGGER g24_fail_audit BEFORE INSERT ON admin_audit "
                         "BEGIN SELECT RAISE(ABORT,'private audit failure'); END")
    with caplog.at_level("ERROR"):
        status, result = post(base, auth, PREFIX + "/netdev_interfaces@1/enable",
                              {"expected_seq": 1 if failure == "denial_audit" else 2, "reason": "verified reason"})
    assert status == (409 if failure == "denial_audit" else 500)
    code = "tool_conflict" if failure == "denial_audit" else "tool_write_failed"
    assert result["error"]["code"] == code
    registry = ToolRegistry(state.database, adapters=builtin_adapters(None), mcp=MCPRegistry(state.database))
    assert registry.get("netdev_interfaces@1")["seq"] == 2
    if failure == "event":
        rows = [row for row in GatewayAudit(state.database).recent() if row["request_id"] == result["request_id"]]
        assert len(rows) == 1 and rows[0]["result"] == code and rows[0]["reason"] == "verified reason"
    else:
        entries = [json.loads(r.getMessage()) for r in caplog.records if r.name.endswith("gateway_audit")]
        assert len(entries) == 1 and entries[0]["result"] == code
    assert "private event failure" not in caplog.text and "private audit failure" not in caplog.text


def test_http_approval_rejection_and_reason_validation_are_audited(api):
    base, state = api
    auth = login(base)
    enabled_type(base, auth)
    invalid = body()
    invalid["display"]["title"] = "{data.absent}"
    assert post(base, auth, PREFIX, invalid)[0] == 201
    assert post(base, auth, "/auth/reauth", {"password": "admin-test-password"})[0] == 200
    status, result = post(base, auth, PREFIX + "/netdev_interfaces@1/approve", {"expected_seq": 1, "reason": "display check"})
    assert status == 400 and result["error"]["code"] == "invalid_display"
    for reason in ({"private": "unvalidated"}, "x" * 1001):
        status, result = post(base, auth, PREFIX, {**body(), "reason": reason})
        assert status == 400
        rows = [row for row in GatewayAudit(state.database).recent() if row["request_id"] == result["request_id"]]
        assert len(rows) == 1 and rows[0]["reason"] == "unavailable_before_authorization"


@pytest.fixture
def governed_offline(tmp_path):
    """Real identity/registry HTTP boundaries with an in-memory transport only."""
    from types import SimpleNamespace
    from apps.aiops_k8s_gateway.identity_http import IdentityHTTPAdapter
    from apps.aiops_k8s_gateway.tool_registry_http import ToolRegistryHTTPAdapter
    from test_gateway_tool_registry import setup_registry, governed_registry, context
    state, registry, _, _ = setup_registry(tmp_path)
    registry, action = governed_registry(registry)
    audit = GatewayAudit(state.database, clock=lambda: state.now[0])
    def error(code, message, request):
        return {"request_id": request, "error": {"code": code, "message": message}}
    identity = IdentityHTTPAdapter(state.sessions, state.identities, audit, None, lambda h: h.request, error)
    adapter = ToolRegistryHTTPAdapter(registry, audit, identity.require_admin_session, lambda h: h.request, error)
    class Handler:
        def __init__(self, method, payload, headers, request):
            self.command, self.payload, self.headers, self.request = method, payload, headers, request
            self.writes = []
        def read_json_body(self):
            return json.loads(json.dumps(self.payload))
        def write_json(self, status, value):
            self.writes.append((int(status), json.loads(json.dumps(value))))
    def send(path=PREFIX, payload=None, *, method="POST", session=None, csrf=True, request="offline", gate=None):
        session = state.registry_session if session is None else session
        headers = {} if session is False else {"Cookie": "aiops_session=" + session.token}
        if session is not False and csrf:
            query = Handler("GET", None, headers, request)
            assert identity.dispatch(query, "/auth/csrf")
            if query.writes[0][0] == 200:
                headers["X-CSRF-Token"] = query.writes[0][1]["csrf_token"]
        handler = Handler(method, payload, headers, request)
        selected = adapter
        if gate:
            from dataclasses import replace
            def require(h):
                current = identity.require_admin_session(h)
                gate()
                return current
            selected = replace(adapter, require_admin_session=require)
        assert selected.dispatch(handler, path)
        assert len(handler.writes) == 1
        return handler.writes[0]
    return SimpleNamespace(state=state, registry=registry, action=action, audit=audit,
                           send=send, context=lambda: context(registry))


def test_governed_offline_management_projection_request_and_response_contract(governed_offline):
    from pathlib import Path
    import copy
    import jsonschema
    f = governed_offline
    spec = json.loads((Path(__file__).parents[1] / "api/openapi/gateway-v1.json").read_text())
    def check(name, value):
        jsonschema.Draft202012Validator(spec["components"]["schemas"][name],
            resolver=jsonschema.RefResolver.from_schema(spec)).validate(value)
    payload = {**copy.deepcopy(f.action), "reason": "register action"}
    check("ToolRegistrationRequest", payload)
    status, created = f.send(payload=payload)
    assert status == 201, created
    expected = payload["governed_action"]
    check("ToolRegistrationResponse", created)
    assert created["tool_registration"]["governed_action"] == expected
    f.state.now[0] += .01
    f.state.sessions.mark_fresh(f.state.registry_session.token)
    status, approved = f.send(PREFIX + "/netdev_change@1/approve", {"reason": "approve", "expected_seq": 1})
    assert status == 200, approved
    check("ToolRegistrationResponse", approved)
    assert approved["tool_registration"]["governed_action"] == expected
    for path, schema in ((PREFIX, "ToolRegistrationListResponse"), (PREFIX + "/netdev_change@1", "ToolRegistrationResponse")):
        status, value = f.send(path, method="GET")
        assert status == 200
        check(schema, value)
        entries = value.get("tool_registrations", [value.get("tool_registration")])
        assert next(item for item in entries if item["tool_revision"] == "netdev_change@1")["governed_action"] == expected
    for mutation in (lambda p: p.pop("governed_action"), lambda p: p.update(governed_action=None),
                     lambda p: p["governed_action"].update(extra=True)):
        value = copy.deepcopy(payload)
        mutation(value)
        with pytest.raises(jsonschema.ValidationError):
            check("ToolRegistrationRequest", value)
    read = body()
    read.update(governed_action=None)
    with pytest.raises(jsonschema.ValidationError):
        check("ToolRegistrationRequest", read)


@pytest.mark.parametrize("denial,code,status", [
    ("anonymous", "unauthorized", 401), ("role", "forbidden", 403),
    ("csrf", "csrf_required", 403), ("fresh", "fresh_auth_required", 403),
    ("session_race", "unauthorized", 401), ("role_race", "forbidden", 403),
    ("fresh_race", "fresh_auth_required", 403),
])
def test_governed_offline_authorization_and_transaction_races(governed_offline, denial, code, status):
    from contextlib import closing
    f = governed_offline
    def lose():
        if denial == "session_race":
            f.state.sessions.revoke(f.state.registry_session.token)
        else:
            with closing(f.state.database.connect()) as conn:
                if denial == "role_race":
                    conn.execute("UPDATE role_bindings SET active=0 WHERE user_id=?", (f.state.users["admin"],))
                else:
                    conn.execute("UPDATE sessions SET fresh_at=0 WHERE actor_id=?", (f.state.users["admin"],))
                conn.commit()
    if denial == "fresh":
        with closing(f.state.database.connect()) as conn:
            conn.execute("UPDATE sessions SET fresh_at=0 WHERE actor_id=?", (f.state.users["admin"],))
            conn.commit()
    session = False if denial == "anonymous" else f.state.session("alice") if denial == "role" else None
    actual, result = f.send(payload={**f.action, "reason": "checked"}, session=session,
        csrf=denial != "csrf", gate=lose if denial.endswith("_race") else None)
    assert (actual, result["error"]["code"]) == (status, code)
    assert all(item["tool_revision"] != "netdev_change@1" for item in f.registry.list())
    rows = [row for row in f.audit.recent() if row["request_id"] == result["request_id"]]
    assert len(rows) == 1 and rows[0]["result"] == code
    encoded = json.dumps(rows)
    assert f.state.registry_session.token not in encoded and "admin-test-password" not in encoded


@pytest.mark.parametrize("point", ["spec", "event", "audit"])
def test_governed_offline_write_failure_rolls_back_and_audits_safely(governed_offline, point):
    from contextlib import closing
    f = governed_offline
    table = {"spec": "governed_action_specs", "event": "tool_registration_events", "audit": "admin_audit"}[point]
    with closing(f.state.database.connect()) as conn:
        conn.execute("CREATE TRIGGER fail_http_governed BEFORE INSERT ON " + table +
                     " BEGIN SELECT RAISE(ABORT,'private controlled fault'); END")
        conn.commit()
    # Logger capture is explicit and local; the guarded runner disables logging's pytest plugin.
    import logging
    class Capture(logging.Handler):
        def emit(self, record):
            captured.append(record.getMessage())
    captured = []
    logger = logging.getLogger("apps.aiops_k8s_gateway.gateway_audit")
    handler = Capture()
    logger.addHandler(handler)
    try:
        status, result = f.send(payload={**f.action, "reason": "controlled write"})
    finally:
        logger.removeHandler(handler)
        handler.close()
    assert status == 500 and result["error"]["code"] == "tool_write_failed"
    assert all(item["tool_revision"] != "netdev_change@1" for item in f.registry.list())
    with closing(f.state.database.connect()) as conn:
        assert conn.execute("SELECT count(*) FROM governed_action_specs").fetchone()[0] == 0
    if point == "audit":
        assert len(captured) == 1 and json.loads(captured[0])["result"] == "tool_write_failed"
        assert "private controlled fault" not in captured[0]
    else:
        rows = [row for row in f.audit.recent() if row["request_id"] == result["request_id"]]
        assert len(rows) == 1 and rows[0]["result"] == "tool_write_failed"


def test_governed_offline_outcome_denial_audit_fallback(governed_offline):
    from contextlib import closing
    f = governed_offline
    status, result = f.send(PREFIX + "/governed_outcome@1/enable", {"expected_seq": 2, "reason": "deny outcome"})
    assert status == 400 and result["error"]["code"] == "outcome_tool_not_grantable"
    assert f.registry.get("governed_outcome@1")["state"] == "approved"
    with closing(f.state.database.connect()) as conn:
        conn.execute("CREATE TRIGGER fail_denial BEFORE INSERT ON admin_audit "
                     "BEGIN SELECT RAISE(ABORT,'private denial fault'); END")
        conn.commit()
    import logging
    captured = []
    class Capture(logging.Handler):
        def emit(self, record):
            captured.append(record.getMessage())
    logger = logging.getLogger("apps.aiops_k8s_gateway.gateway_audit")
    handler = Capture()
    logger.addHandler(handler)
    try:
        status, result = f.send(payload={**f.action, "reason": "denied"}, session=False)
    finally:
        logger.removeHandler(handler)
        handler.close()
    assert status == 401 and result["error"]["code"] == "unauthorized"
    assert len(captured) == 1 and json.loads(captured[0])["actor_id"] is None
    assert "private denial fault" not in captured[0]
