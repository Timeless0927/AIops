"""Real identity and registry behavior across the management write boundary."""
import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from apps.aiops_k8s_gateway import main
from apps.aiops_k8s_gateway.gateway_audit import GatewayAudit
from apps.aiops_k8s_gateway.tool_registry import ToolRegistry
from test_gateway_tool_registry_http import PREFIX, body
from test_gateway_v1_resource_types_contract import api, enabled_type, login, post


@pytest.mark.parametrize("mutation", ["register", "approve", "enable", "disable", "revoke"])
def test_session_revoked_before_registry_write_transaction_rejects_every_mutation(api, monkeypatch, mutation):
    base, state = api
    auth = login(base)
    enabled_type(base, auth)
    seq = 0
    if mutation != "register":
        assert post(base, auth, PREFIX, body())[0] == 201
        seq = 1
        assert post(base, auth, "/auth/reauth", {"password": "admin-test-password"})[0] == 200
        if mutation in {"enable", "disable"}:
            assert post(base, auth, PREFIX + "/netdev_interfaces@1/approve", {"expected_seq": seq, "reason": "approve"})[0] == 200
            seq += 1
        if mutation == "disable":
            assert post(base, auth, PREFIX + "/netdev_interfaces@1/enable", {"expected_seq": seq, "reason": "enable"})[0] == 200
            seq += 1
    entered, resume = threading.Event(), threading.Event()
    method = "register" if mutation == "register" else "transition"
    original = getattr(ToolRegistry, method)

    def delayed(self, *args, **kwargs):
        entered.set()
        assert resume.wait(5)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(ToolRegistry, method, delayed)
    path = PREFIX if mutation == "register" else PREFIX + "/netdev_interfaces@1/" + mutation
    payload = body() if mutation == "register" else {"expected_seq": seq, "reason": "review race"}
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(post, base, auth, path, payload)
        assert entered.wait(5)
        token = auth["cookie"].split("=", 1)[1]
        state.sessions.revoke(token)
        assert state.sessions.lookup(token) is None
        resume.set()
        status, result = future.result(timeout=5)
    assert status == 401 and result["error"]["code"] == "unauthorized"
    with state.database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM tool_registration_events WHERE tool_revision='netdev_interfaces@1'").fetchone()[0] == seq
    audits = [r for r in GatewayAudit(state.database).recent() if r["request_id"] == result["request_id"]]
    assert len(audits) == 1 and audits[0]["result"] == "unauthorized"
    assert all(r["result"] != "success" for r in audits)


@pytest.mark.parametrize("loss,code", [("role", "forbidden"), ("fresh", "fresh_auth_required")])
def test_current_authorization_and_freshness_are_rechecked_after_http_gate(api, monkeypatch, loss, code):
    base, state = api
    auth = login(base)
    enabled_type(base, auth)
    original = ToolRegistry.register

    def changed_before_transaction(self, *args, **kwargs):
        with state.database.connect() as conn:
            if loss == "role":
                conn.execute("UPDATE role_bindings SET active=0 WHERE user_id=?", (state.users["admin"],))
            else:
                conn.execute("UPDATE sessions SET fresh_at=0 WHERE actor_id=?", (state.users["admin"],))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(ToolRegistry, "register", changed_before_transaction)
    status, result = post(base, auth, PREFIX, body())
    assert status == 403 and result["error"]["code"] == code
    with state.database.connect() as conn:
        assert not conn.execute("SELECT 1 FROM tool_registrations WHERE tool_revision='netdev_interfaces@1'").fetchone()
    audits = [r for r in GatewayAudit(state.database).recent() if r["request_id"] == result["request_id"]]
    assert len(audits) == 1 and audits[0]["result"] == code


@pytest.mark.parametrize("denial,status,code", [("anonymous", 401, "unauthorized"), ("csrf", 403, "csrf_required"), ("role", 403, "forbidden")])
def test_auth_denial_audit_failure_has_controlled_response_and_safe_fallback(api, caplog, denial, status, code):
    base, state = api
    auth = None if denial == "anonymous" else login(base, "alice" if denial == "role" else "admin")
    adapter = next(a for a in main._request_http_adapters() if isinstance(a, main.ToolRegistryHTTPAdapter))

    class Handler:
        command = "POST"
        headers = {} if auth is None else {"Cookie": auth["cookie"]}
        writes = []

        def request_id(self):
            return "g24-denial-" + denial

        def write_json(self, *args):
            self.writes.append(args)

    if denial == "role":
        Handler.headers["X-CSRF-Token"] = auth["csrf"]
    with state.database.connect() as conn:
        conn.execute("CREATE TRIGGER g24_deny_audit BEFORE INSERT ON admin_audit BEGIN SELECT RAISE(ABORT,'private audit failure'); END")
    handler = Handler()
    with caplog.at_level("ERROR"):
        assert adapter.dispatch(handler, PREFIX)
    assert len(handler.writes) == 1
    assert handler.writes[0][0] == status and handler.writes[0][1]["error"]["code"] == code
    logs = [json.loads(r.getMessage()) for r in caplog.records if r.name.endswith("gateway_audit")]
    assert len(logs) == 1 and logs[0]["result"] == code
    assert logs[0]["reason"] == "unavailable_before_authorization"
    assert logs[0]["actor_id"] == (None if auth is None else state.users["alice" if denial == "role" else "admin"])
    assert "private audit failure" not in caplog.text
    if auth:
        assert auth["cookie"].split("=", 1)[1] not in caplog.text
