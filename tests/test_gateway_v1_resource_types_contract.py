"""Resource registration HTTP with real authentication, SQLite and contract validation."""
from __future__ import annotations

import json
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import jsonschema
import pytest

from apps.aiops_k8s_gateway import main as gateway_main
from apps.aiops_k8s_gateway.gateway_audit import GatewayAudit
from apps.aiops_k8s_gateway.resource_catalog import DiscoveryObservation
from dsh_gateway_fixtures import gateway_state
from test_gateway_resource_type_registration import specification
from test_gateway_v1_resource_catalog_contract import _request


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("AIOPS_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("AIOPS_IDENTITY_CONFIG", raising=False)
    monkeypatch.delenv("AIOPS_IDENTITY_DB", raising=False)
    state = gateway_state(tmp_path)
    server = ThreadingHTTPServer(("0.0.0.0", 0), gateway_main.GatewayHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield base, state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def login(base, username="admin"):
    status, _, set_cookie = _request(base + "/auth/login", method="POST",
                                    body={"username": username, "password": username + "-test-password",
                                          "session_mode": "cookie"})
    assert status == 200
    cookie = set_cookie.split(";", 1)[0]
    status, csrf, _ = _request(base + "/auth/csrf", cookie=cookie)
    assert status == 200
    return {"cookie": cookie, "csrf": csrf["csrf_token"]}


def validate(name, value):
    spec = json.loads((Path(__file__).parents[1] / "api/openapi/gateway-v1.json").read_text())
    jsonschema.Draft202012Validator(spec["components"]["schemas"][name],
                                   resolver=jsonschema.RefResolver.from_schema(spec)).validate(value)


def post(base, auth, path, body):
    return _request(base + path, method="POST", body=body, **auth)[:2]


def enabled_type(base, auth):
    prefix = "/api/v1/admin/resource-types"
    status, draft = post(base, auth, prefix, specification() | {"reason": "登记网络设备"})
    assert status == 201, draft
    status, _ = post(base, auth, "/auth/reauth", {"password": "admin-test-password"})
    assert status == 200
    for action, seq in (("approve", 1), ("enable", 2)):
        status, value = post(base, auth, prefix + "/synthetic.netdevice@1/" + action,
                             {"expected_seq": seq, "reason": action})
        assert status == 200, value
        validate("ResourceTypeResponse", value)
    return draft


def test_resource_type_http_lifecycle_fresh_auth_and_strict_requests(api):
    base, state = api
    assert _request(base + "/api/v1/resource-types")[0] == 401
    assert _request(base + "/api/v1/admin/resource-types")[0] == 401
    auth = login(base)
    prefix = "/api/v1/admin/resource-types"
    status, bad = post(base, {"cookie": auth["cookie"]}, prefix, specification() | {"reason": "no csrf"})
    assert status == 403 and bad["error"]["code"] == "csrf_required"
    with state.database.connect() as conn:
        conn.execute("UPDATE sessions SET fresh_at=0")
    status, bad = post(base, auth, prefix, specification() | {"reason": "not fresh"})
    assert status == 403 and bad["error"]["code"] == "fresh_auth_required"
    assert post(base, auth, "/auth/reauth", {"password": "admin-test-password"})[0] == 200
    for body in (specification(), specification() | {"reason": "x", "unexpected": True},
                 specification() | {"reason": "x", "fingerprint_projection": "legacy_k8s_v1"}):
        assert post(base, auth, prefix, body)[0] == 400
    status, draft = post(base, auth, prefix, specification() | {"reason": "draft"})
    assert status == 201, draft
    validate("ResourceTypeResponse", draft)
    revision = "/synthetic.netdevice@1"
    status, denied = post(base, auth, prefix + revision + "/approve", {"expected_seq": 1, "reason": "same auth"})
    assert status == 403 and denied["error"]["code"] == "fresh_auth_required"
    assert post(base, auth, "/auth/reauth", {"password": "admin-test-password"})[0] == 200
    status, approved = post(base, auth, prefix + revision + "/approve", {"expected_seq": 1, "reason": "approve"})
    assert status == 200, approved
    assert approved["resource_type"]["events"][0]["fresh_auth_ref"] != approved["resource_type"]["events"][1]["fresh_auth_ref"]
    assert approved["resource_type"]["events"][0]["actor_id"] == approved["resource_type"]["events"][1]["actor_id"]
    assert post(base, auth, prefix + revision + "/enable", {"expected_seq": 1, "reason": "stale"})[0] == 409
    status, value = post(base, auth, prefix + revision + "/enable", {"expected_seq": 2, "reason": "enable"})
    assert status == 200
    for path, schema in ((prefix, "ResourceTypeListResponse"), (prefix + revision, "ResourceTypeResponse"),
                         ("/api/v1/resource-types", "ResourceTypeViewListResponse")):
        status, value, _ = _request(base + path, cookie=auth["cookie"])
        assert status == 200
        validate(schema, value)
    assert len(value["resource_types"]) == 2
    from aiops.contracts.dsh import validate as validate_dsh
    for view in value["resource_types"]:
        assert validate_dsh("DshResourceTypeView", view) == view
    for action, seq in (("disable", 3), ("enable", 4), ("revoke", 5)):
        assert post(base, auth, prefix + revision + "/" + action, {"expected_seq": seq, "reason": action})[0] == 200
    assert post(base, auth, prefix + revision + "/enable", {"expected_seq": 6, "reason": "revive"})[0] == 409
    assert _request(base + prefix + "/unknown@1", cookie=auth["cookie"])[0] == 404
    _, views, _ = _request(base + "/api/v1/resource-types", cookie=auth["cookie"])
    assert [x["type_revision"] for x in views["resource_types"]] == ["k8s.deployment@1"]
    alice = login(base, "alice")
    assert _request(base + prefix, cookie=alice["cookie"])[0] == 403
    assert post(base, alice, prefix, specification() | {"reason": "forbidden"})[0] == 403
    assert _request(base + "/api/v1/resource-types", cookie=alice["cookie"])[0] == 200
    audits = GatewayAudit(state.database).recent()
    encoded = json.dumps(audits)
    assert auth["cookie"].split("=", 1)[1] not in encoded
    assert "admin-test-password" not in encoded
    assert any(x["result"] == "resource_type_conflict" for x in audits)


def test_resource_target_http_list_compatibility_and_retirement(api):
    base, state = api
    auth = login(base)
    enabled_type(base, auth)
    prefix = "/api/v1/admin/resource-targets"
    body = {"resource_type": "synthetic.netdevice@1", "identity": {"device": "router", "site": "east"},
            "environment": "prod", "service_id": state.service_id, "reason": "登记目标"}
    status, created = post(base, auth, prefix, body)
    assert status == 201, created
    validate("ResourceTargetResponse", created)
    target = created["resource_target"]
    assert post(base, auth, prefix, body)[0] == 409
    assert post(base, auth, prefix, body | {"identity": {"device": True, "site": "east"}})[0] == 400
    assert post(base, auth, prefix, body | {"identity": {"device": "another", "site": "east"}, "service_id": "missing"})[0] == 404
    for path, schema in ((prefix, "ResourceTargetListResponse"), ("/api/v1/admin/resource-catalog", "ResourceCatalogStateResponse"),
                         ("/api/v1/resources", "ResourceWorkspaceResponse")):
        status, value, _ = _request(base + path, cookie=auth["cookie"])
        assert status == 200, value
        validate(schema, value)
        assert {x["target_id"] for x in value["resource_targets"]} == {state.target_id, target["target_id"]}
        generic = next(x for x in value["resource_targets"] if x["target_id"] == target["target_id"])
        assert generic["context"] == {"team_name": "Payments", "service_name": "Checkout"}
        if "deployment_targets" in value:
            assert [x["id"] for x in value["deployment_targets"]] == [state.target_id]
            assert set(value["deployment_targets"][0]) == {"id","candidate_id","cluster_id","namespace","workload_kind","workload_name","service_identity","created_at"}
        if path == "/api/v1/resources":
            assert "resources" not in value
            assert generic["availability"] == "unknown"
            assert next(x for x in value["resource_targets"] if x["target_id"] == state.target_id)["availability"] == "unavailable"
            assert value["resource_candidates"] == []
            k8s = next(x for x in value["resource_targets"] if x["target_id"] == state.target_id)
            assert k8s["identity"] == {"cluster_id": "cluster-test", "namespace": "shop",
                                       "workload_kind": "Deployment", "workload_name": "checkout"}
            assert (k8s["service_id"], k8s["team_id"]) == (state.service_id, state.team_id)
    alice = login(base, "alice")
    bob = login(base, "bob")
    assert post(base, alice, prefix, body)[0] == 403
    assert _request(base + "/api/v1/resources", cookie=bob["cookie"])[0] == 403
    assert state.catalog.list_for_actor(team_ids=set(), connector_status=[]) == {
        "clusters": [], "services": [], "resource_targets": [], "resource_candidates": []}
    lifecycle = "/api/v1/admin/resource-types/synthetic.netdevice@1/"
    assert post(base, auth, lifecycle + "disable", {"expected_seq": 3, "reason": "disable"})[0] == 200
    _, workspace, _ = _request(base + "/api/v1/resources", cookie=alice["cookie"])
    assert [x["target_id"] for x in workspace["resource_targets"]] == [state.target_id]
    assert post(base, auth, lifecycle + "enable", {"expected_seq": 4, "reason": "enable"})[0] == 200
    with state.database.connect() as conn:
        conn.execute("UPDATE sessions SET fresh_at=0 WHERE actor_id=?", (state.users["admin"],))
    retirement = prefix + "/" + target["target_id"] + "/retire"
    assert post(base, auth, retirement, {"reason": "stale"})[0] == 403
    assert post(base, auth, "/auth/reauth", {"password": "admin-test-password"})[0] == 200
    status, retired = post(base, auth, retirement, {"reason": "退役"})
    assert status == 200
    validate("ResourceTargetRetirementResponse", retired)
    assert post(base, auth, retirement, {"reason": "again"})[0] == 409
    _, workspace, _ = _request(base + "/api/v1/resources", cookie=alice["cookie"])
    assert [x["target_id"] for x in workspace["resource_targets"]] == [state.target_id]
    # Provider retirement does not change the remaining K8s identity or discovery rows.
    assert "resources" not in workspace
    assert workspace["resource_targets"][0]["identity"]["workload_name"] == "checkout"
    assert workspace["resource_candidates"] == []


def test_workspace_candidate_contract_keeps_authenticated_team_scope_and_visible_rows(api):
    base, state = api
    observed = state.catalog.refresh_discovery("cluster-test", [
        DiscoveryObservation(namespace="shop", workload_kind="StatefulSet", workload_name="cache"),
    ])
    alice, bob, admin = login(base, "alice"), login(base, "bob"), login(base)
    assert _request(base + "/api/v1/resources")[0] == 401
    assert _request(base + "/api/v1/resources", cookie=bob["cookie"])[0] == 403
    for auth in (alice, admin):
        status, workspace, _ = _request(base + "/api/v1/resources", cookie=auth["cookie"])
        assert status == 200
        validate("ResourceWorkspaceResponse", workspace)
        assert workspace["can_administer"] is (auth is admin)
        assert workspace["resource_targets"] == []
        candidates = {row["identity"]["workload_name"]: row for row in workspace["resource_candidates"]}
        assert set(candidates) == {"checkout", "cache"}
        assert candidates["checkout"]["target_id"] == state.target_id
        assert candidates["checkout"]["availability"] == "unavailable"
        assert candidates["cache"]["candidate_id"] == observed[0]["id"]
        assert candidates["cache"]["target_id"] is None
        assert candidates["cache"]["resource_type"] is None
        assert candidates["cache"]["context"]["team_name"] is None
        assert candidates["cache"]["context"]["service_name"] is None
        assert candidates["cache"]["availability"] == "unbound"
        assert "resources" not in workspace
        assert {row["target_id"] or row["candidate_id"] for row in workspace["resource_candidates"]} == {
            state.target_id, observed[0]["id"],
        }
    state.identities.mutate(
        collection="team-memberships", target_id=state.membership_id, payload={"active": False},
        actor_id=state.users["admin"], reason="revoke", action="team-memberships_update",
        request_id="workspace-revoke",
    )
    assert _request(base + "/api/v1/resources", cookie=alice["cookie"])[0] in (401, 403)


def test_business_write_failure_rolls_back_and_records_failure_audit(api):
    base, state = api
    auth = login(base)
    enabled_type(base, auth)
    with state.database.connect() as conn:
        conn.execute(
            "CREATE TRIGGER review_fail_event BEFORE INSERT ON resource_type_events "
            "WHEN NEW.state='disabled' BEGIN SELECT RAISE(ABORT,'review injected event failure'); END"
        )
    status, body = post(
        base, auth, "/api/v1/admin/resource-types/synthetic.netdevice@1/disable",
        {"expected_seq": 3, "reason": "review-db-failure"},
    )
    assert status == 500
    assert body["error"]["code"] == "resource_write_failed"
    with state.database.connect() as conn:
        assert conn.execute(
            "SELECT max(seq) FROM resource_type_events WHERE type_revision='synthetic.netdevice@1'"
        ).fetchone()[0] == 3
    rows = [row for row in GatewayAudit(state.database).recent() if row["request_id"] == body["request_id"]]
    assert len(rows) == 1
    assert rows[0]["actor_id"] == state.users["admin"]
    assert (rows[0]["target_type"], rows[0]["target_id"], rows[0]["action"]) == (
        "resource-type", "synthetic.netdevice@1", "resource_types_disable",
    )
    assert rows[0]["reason"] == "review-db-failure"
    assert rows[0]["result"] == "resource_write_failed"


@pytest.mark.parametrize("failure", ["business_and_audit", "audit_only", "domain_and_audit"])
def test_failure_audit_unavailable_is_controlled_and_original_error_remains(api, caplog, failure):
    base, state = api
    auth = login(base)
    enabled_type(base, auth)
    with state.database.connect() as conn:
        if failure == "business_and_audit":
            conn.execute(
                "CREATE TRIGGER review_fail_event BEFORE INSERT ON resource_type_events "
                "WHEN NEW.state='disabled' BEGIN SELECT RAISE(ABORT,'review injected event failure'); END"
            )
        conn.execute(
            "CREATE TRIGGER review_fail_audit BEFORE INSERT ON admin_audit "
            "BEGIN SELECT RAISE(ABORT,'review injected audit failure'); END"
        )
    reason = "audit-unavailable-reason\nsecond line"
    with caplog.at_level("ERROR"):
        status, body = post(
            base, auth, "/api/v1/admin/resource-types/synthetic.netdevice@1/disable",
            {"expected_seq": 2 if failure == "domain_and_audit" else 3, "reason": reason},
        )
    assert status == (409 if failure == "domain_and_audit" else 500)
    code = "resource_type_conflict" if failure == "domain_and_audit" else "resource_write_failed"
    assert body["error"]["code"] == code
    with state.database.connect() as conn:
        assert conn.execute(
            "SELECT max(seq) FROM resource_type_events WHERE type_revision='synthetic.netdevice@1'"
        ).fetchone()[0] == 3
    failure_logs = [record for record in caplog.records if record.name == "apps.aiops_k8s_gateway.gateway_audit"]
    assert len(failure_logs) == 1
    assert failure_logs[0].levelname == "ERROR" and failure_logs[0].exc_info is None
    encoded = failure_logs[0].getMessage()
    assert len(encoded.splitlines()) == 1
    assert json.loads(encoded) == {
        "event": "management_failure_audit_unavailable", "actor_id": state.users["admin"],
        "target_type": "resource-type", "target_id": "synthetic.netdevice@1",
        "action": "resource_types_disable", "reason": reason, "result": code,
        "request_id": body["request_id"], "audit_error_type": "IntegrityError",
    }
    for private in (auth["cookie"].split("=", 1)[1], "admin-test-password",
                    "review injected event failure", "review injected audit failure"):
        assert private not in caplog.text
    assert all(row["request_id"] != body["request_id"] for row in GatewayAudit(state.database).recent())


def test_validated_reason_is_retained_on_domain_rejection(api):
    base, state = api
    auth = login(base)
    enabled_type(base, auth)
    status, body = post(
        base, auth, "/api/v1/admin/resource-types/synthetic.netdevice@1/disable",
        {"expected_seq": 2, "reason": "review-specific-denial-reason"},
    )
    assert status == 409
    assert body["error"]["code"] == "resource_type_conflict"
    rows = [row for row in GatewayAudit(state.database).recent() if row["request_id"] == body["request_id"]]
    assert len(rows) == 1
    assert rows[0]["reason"] == "review-specific-denial-reason"
    for reason in ({"unvalidated": "do not audit raw"}, "x" * 1001):
        status, body = post(
            base, auth, "/api/v1/admin/resource-types/synthetic.netdevice@1/disable",
            {"expected_seq": 2, "reason": reason},
        )
        assert status == 400
        rows = [row for row in GatewayAudit(state.database).recent() if row["request_id"] == body["request_id"]]
        assert len(rows) == 1
        assert rows[0]["reason"] == "unavailable_before_authorization"
