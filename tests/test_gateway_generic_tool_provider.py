"""Generic network skill: public registrations → signed callback → durable facts."""
from tool_access_fixtures import issuing_input
import copy
import io
import json
import threading
from http.server import ThreadingHTTPServer

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import pytest

from aiops.contracts.dsh import DshContractError, canonical_json
from apps.aiops_dsh_runtime.gateway_tool_callback import ToolCallbackError
from apps.aiops_k8s_gateway.dsh_runtime_client import DshRuntimeClient
from apps.aiops_k8s_gateway.gateway_audit import GatewayAudit
from apps.aiops_k8s_gateway.tool_registry import ToolRegistryError
from synthetic_netdevice_fixtures import netdevice, stored
from test_gateway_v1_resource_types_contract import login, post


def accepted(f, ids):
    with f.state.database.connect() as conn:
        return f.core.accepted_facts_in(conn, context=f.context, fact_ids=ids, principal=f.principal, input_operation_id=issuing_input(f, f.grant))


class ReceiptOpener:
    """Only Runtime HTTP transport is replaced; submit contract/signing stay real."""
    def __init__(self):
        self.requests = []

    def open(self, request, *, timeout):
        self.requests.append(request)
        value = json.loads(request.data)
        response = io.BytesIO(canonical_json({"capacity_class": value["capacity_class"], "native_id": "bound", "operation_id": value["operation_id"],
            "runtime_epoch": value["runtime_epoch"], "model_revision": value["model_revision"], "accepted": True}))
        response.status = 202
        return response


def test_complete_grant_real_submit_signed_provider_and_original_display(netdevice):
    f = netdevice
    assert f.provider.health_requests == ["/healthz"]
    expected = [item for item in f.spec["tools"] if item["risk"] == "read"]
    assert sorted(f.grant["tools"], key=lambda item: item["name"]) == sorted([
        {"name": item["tool_id"], "version": 1, "description": item["description"],
         "input_schema": item["input_schema"]} for item in expected], key=lambda item: item["name"])
    assert len(f.grant["skills"]) == 1
    assert "Read interface state" in f.grant["skills"][0]["content"]
    opener = ReceiptOpener()
    client = DshRuntimeClient("https://runtime.synthetic.test", "test-key", Ed25519PrivateKey.generate(), opener=opener)
    value = {"capacity_class": "interactive", "operation_id": "netdev-input", "model_revision": "synthetic-revision", "action": "start",
        "content": "Inspect synthetic interfaces", "facts": [],
        "expected_cursor": None, "runtime_epoch": f.health["runtime_epoch"], "profile_digest": "a" * 64}
    assert client.submit("bound", value, tool_grant=f.grant)["accepted"]
    assert json.loads(opener.requests[0].data) == {**value, "tool_grant": f.grant}
    for invalid in ({**value, "facts": "bad"}, {**value, "expected_cursor": "forbidden-start-cursor"}):
        with pytest.raises(DshContractError):
            client.submit("bound", invalid, tool_grant=f.grant)
    with pytest.raises(DshContractError):
        client.submit("bound", value, tool_grant={**f.grant, "max_calls": 0})
    assert len(opener.requests) == 1
    f.provider.mode = "legal_gap"
    result = f.call(arguments={"interface": "eth0"})
    fact = result["fact"]
    assert fact["gaps"] == ["sample_missing"]
    assert fact["tool_revision"] == "netdev_interfaces@1"
    assert fact["source"]["verification_id"]
    assert f.provider.calls == [{"path": "/netdev_interfaces", "body": {
        "request_id": result["request_id"], "tool": "netdev_interfaces", "tool_version": 1,
        "arguments": {"interface": "eth0"}, "target": {"target_id": f.scope.deployment_target_id,
            "resource_type": "synthetic.netdevice@1", "identity": {"site": "lab", "hostname": "switch-a"}},
        "limits": f.provider.calls[0]["body"]["limits"]}}]
    assert f.provider.calls[0]["body"]["limits"]["max_result_bytes"] == 4096
    original = copy.deepcopy(f.spec["tools"][0]["display"])
    assert accepted(f, [fact["fact_id"]]) == [{"tool_revision": "netdev_interfaces@1", "fact": fact, "display": original}]
    assert len(stored(f, "tool_fact_payloads")) == 1
    assert json.loads(stored(f, "tool_session_anchors")[0]["anchor_json"]) == {"serial": "synthetic-serial-a"}
    current = f.tools.get("netdev_interfaces@1")
    f.tools.transition(current["tool_revision"], state="disabled", expected_seq=current["seq"],
        session=f.admin, reason="保留历史", request_id="disable")
    assert accepted(f, [fact["fact_id"]]) == [{"tool_revision": "netdev_interfaces@1", "fact": fact, "display": original}]


@pytest.mark.parametrize("arguments", [{"target_id": "foreign"}, {"identity": {}}, {"hostname": "foreign"},
    {"site": "other"}, {"interface": "eth0;shutdown"}])
def test_model_target_and_input_limits_never_reach_provider(netdevice, arguments):
    f = netdevice
    with pytest.raises(ToolCallbackError) as exc:
        f.call(arguments=arguments)
    assert exc.value.code == "invalid_request"
    assert f.provider.calls == [] and stored(f, "tool_fact_payloads") == []


@pytest.mark.parametrize("mode,code", [("target", "scope_unverifiable"), ("schema", "scope_unverifiable"),
    ("oversized", "budget_exhausted"), ("illegal_gap", "scope_unverifiable"),
    ("missing_anchor", "anchor_invalid"), ("invalid_anchor", "anchor_invalid")])
def test_result_rules_reject_after_real_provider_without_payload(netdevice, mode, code):
    f = netdevice
    f.provider.mode = mode
    with pytest.raises(ToolCallbackError) as exc:
        f.call()
    assert exc.value.code == code
    assert len(f.provider.calls) == 1
    assert stored(f, "tool_fact_payloads") == stored(f, "tool_session_anchors") == []
    assert stored(f, "tool_calls")[-1]["state"] == "failed"


def test_result_rules_changed_anchor_withheld_and_revokes(netdevice):
    f = netdevice
    first = f.call()["fact"]
    f.provider.serial = "synthetic-serial-b"
    with pytest.raises(ToolCallbackError) as exc:
        f.call()
    assert exc.value.code == "result_withheld"
    assert len(f.provider.calls) == 2
    assert f.provider.calls[-1]["body"]["target"]["anchor"] == {"serial": "synthetic-serial-a"}
    assert stored(f, "tool_sessions")[-1]["revoke_reason"] == "scope_changed"
    assert stored(f, "tool_calls")[-1]["state"] == "withheld"
    assert accepted(f, [first["fact_id"]])[0]["fact"] == first
    assert len(stored(f, "tool_fact_payloads")) == 1


def test_cross_type_and_closed_mutation_not_issued_or_dispatched(netdevice):
    f = netdevice
    action = next(item for item in f.spec["tools"] if item["risk"] == "mutate")
    with pytest.raises(ToolRegistryError) as exc:
        f.tools.register(specification=action, session=f.admin, reason="验证边界", request_id="reject-mutate")
    assert exc.value.code == "mutation_transport_closed"
    assert all(item["tool_revision"] != "netdev_bounce_interface@1" for item in f.tools.list())
    assert f.issue(("netdev_bounce_interface@1",)) is None
    assert f.issue(("k8s_deployment_status@1",)) is None
    assert {item["name"] for item in f.grant["tools"]} == {"netdev_interfaces", "netdev_bounce_receipt"}
    for name in ("k8s_deployment_status", "netdev_bounce_interface"):
        f.grant = f.issue()
        with pytest.raises(ToolCallbackError) as exc:
            f.call(tool=name)
        assert exc.value.code == "tool_not_allowed"
    assert f.provider.calls == []
    assert stored(f, "tool_fact_payloads") == []


def test_rebind_same_user_still_authorized_but_frozen_scope_revoked(netdevice):
    f = netdevice
    other = f.state.catalog.create_service(team_id=f.state.team_id, name="Other service", description="",
        actor_id=f.admin.actor.actor_id, reason="合成改绑", request_id="service")
    f.state.catalog.correct_binding(binding_id=f.target["binding_id"], service_id=other["id"],
        actor_id=f.admin.actor.actor_id, reason="合成改绑", request_id="rebind")
    assert f.state.authorization.authorize_resource_read(f.session, f.scope.deployment_target_id,
        request_id="still-authorized").service_id == other["id"]
    with pytest.raises(ToolCallbackError) as exc:
        f.call()
    assert exc.value.code == "scope_changed"
    assert stored(f, "tool_sessions")[-1]["revoke_reason"] == "scope_changed"
    assert f.provider.calls == []


def test_verification_path_restore_does_not_resurrect_old_grant(netdevice):
    f = netdevice
    def verify():
        f.mcp.verify(f.integration["id"], actor_id=f.admin.actor.actor_id,
            reason="重新验证", request_id="reverify")
        return f.core.grant_snapshot(f.scope, actor_id=f.principal.actor_id,
            request_id="snapshot")["netdev_interfaces"]
    first = verify()["verification_id"]
    f.provider.path = "/netdev_interfaces_changed"
    changed = verify()["verification_id"]
    f.provider.path = "/netdev_interfaces"
    restored = verify()["verification_id"]
    assert len({first, changed, restored}) == 3
    with pytest.raises(ToolCallbackError) as exc:
        f.call()
    assert exc.value.code == "verification_changed"
    assert f.provider.calls == [] and len(f.provider.health_requests) == 4
    f.grant = f.issue()
    assert f.grant and f.call()["status"] == "fetched"
    assert len(f.provider.calls) == 1


@pytest.mark.parametrize("change,code", [("native", "capability_denied"), ("epoch", "stale_epoch")])
def test_scope_epoch_isolation_before_provider(netdevice, change, code):
    f = netdevice
    with pytest.raises(ToolCallbackError) as exc:
        f.call(**({"native_id": "unrelated"} if change == "native" else {"epoch": "other-epoch"}))
    assert exc.value.code == code
    assert f.provider.calls == [] and stored(f, "tool_fact_payloads") == []


def test_real_management_http_fresh_auth_and_audit(netdevice, monkeypatch):
    from apps.aiops_k8s_gateway import main
    f = netdevice
    monkeypatch.setenv("AIOPS_DATA_DIR", str(f.state.database.db_path.parent))
    monkeypatch.delenv("AIOPS_IDENTITY_CONFIG", raising=False)
    monkeypatch.delenv("AIOPS_IDENTITY_DB", raising=False)
    server = ThreadingHTTPServer(("0.0.0.0", 0), main.GatewayHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        auth = login(base)
        prefix = "/api/v1/admin/tool-registrations"
        spec = copy.deepcopy(f.spec["tools"][0])
        spec["version"] = 2
        spec["reason"] = "合成HTTP登记"
        status, result = post(base, auth, prefix, spec)
        assert status == 201, result
        path = prefix + "/netdev_interfaces@2/approve"
        status, denied = post(base, auth, path, {"expected_seq": 1, "reason": "same-auth"})
        assert status == 403 and denied["error"]["code"] == "fresh_auth_required"
        assert post(base, auth, "/auth/reauth", {"password": "admin-test-password"})[0] == 200
        status, approved = post(base, auth, path, {"expected_seq": 1, "reason": "separate-auth"})
        assert status == 200, approved
        events = approved["tool_registration"]["events"]
        assert events[0]["fresh_auth_ref"] != events[1]["fresh_auth_ref"]
        audits = GatewayAudit(f.state.database).recent()
        matching = [row for row in audits if row["request_id"] == denied["request_id"]]
        assert len(matching) == 1 and matching[0]["result"] == "fresh_auth_required"
        assert any(row["action"] == "tool_approved" and row["result"] == "success" for row in audits)
        assert f.provider.calls == []
    finally:
        server.shutdown()
        server.server_close()
        thread.join(3)
