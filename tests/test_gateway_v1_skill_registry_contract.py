from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import jsonschema
import pytest

from apps.aiops_k8s_gateway import main as gateway_main
from apps.aiops_k8s_gateway.connector_commands import ConnectorCommands
from apps.aiops_k8s_gateway.connector_enrollments import ConnectorEnrollments
from apps.aiops_k8s_gateway.mcp_registry import MCPRegistry
from apps.aiops_k8s_gateway.gateway_db import GatewayDatabase


def _request(
    url: str,
    *,
    method: str = "GET",
    body: dict[str, object] | None = None,
    cookie: str | None = None,
    csrf: str | None = None,
    request_id: str | None = None,
) -> tuple[int, dict[str, object], str | None]:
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
        url,
        data=json.dumps(body).encode() if body is not None else None,
        headers=headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(outbound, timeout=3) as response:
            return response.status, json.loads(response.read()), response.headers.get("Set-Cookie")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read()), exc.headers.get("Set-Cookie")


def _login(base_url: str) -> tuple[str, str]:
    status, _, set_cookie = _request(
        f"{base_url}/auth/login",
        method="POST",
        body={"username": "admin", "password": "admin-pass", "session_mode": "cookie"},
    )
    assert status == 200 and set_cookie
    cookie = set_cookie.split(";", 1)[0]
    status, payload, _ = _request(f"{base_url}/auth/csrf", cookie=cookie)
    assert status == 200
    return cookie, str(payload["csrf_token"])


def test_skill_admin_versions_switches_dependencies_and_audit(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AIOPS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AIOPS_BOOTSTRAP_ADMIN_PASSWORD", "admin-pass")
    monkeypatch.delenv("AIOPS_IDENTITY_CONFIG", raising=False)
    store = GatewayDatabase(tmp_path / "gateway.db")
    mcp = MCPRegistry(
        store,
        id_factory=lambda: "mcp-metrics",
        revision_id=lambda: "mcp-revision:metrics",
    )
    mcp.create(
        name="Prometheus",
        endpoint="https://mcp.example.test",
        credential=None,
        capabilities=[{"name": "query_metrics", "version": "prometheus-query-v1", "read_only": True}],
        scopes=[{"resource_type": "k8s.deployment@1", "match": {**entry, "workload_kind": None, "workload_name": None}} for entry in [{"cluster_id": "cluster-prod", "namespace": "payments"}]],
        enabled=True,
        actor_id="admin",
        reason="register metrics",
        request_id="mcp-create",
    )
    mcp.verify(
        "mcp-metrics",
        actor_id="admin",
        reason="verify metrics",
        request_id="mcp-verify",
        probe=lambda *_args: {
            "status": "ok",
            "capabilities": [{
                "name": "query_metrics", "version": "prometheus-query-v1",
                "read_only": True, "mutation": False, "path": "/query_metrics",
            }],
        },
    )
    enrollments = ConnectorEnrollments(store)
    monkeypatch.setattr(gateway_main, "_DATABASE", store)
    monkeypatch.setattr(gateway_main, "_CONNECTOR_ENROLLMENTS", enrollments)
    monkeypatch.setattr(
        gateway_main,
        "_CONNECTOR_COMMANDS",
        ConnectorCommands(
            store,
            available_connector_in=enrollments.require_available_connector_in,
            lease_identity_matches_in=enrollments.lease_identity_matches_in,
        ),
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), gateway_main.GatewayHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    reference = {
        "integration_id": "mcp-metrics",
        "integration_revision": "mcp-revision:metrics",
        "name": "query_metrics",
        "version": "prometheus-query-v1",
    }
    create_body = {
        "name": "Payments triage",
        "instruction": "Check error-rate Observation before concluding.",
        "workflow": ["Query metrics", "Cite accepted Evidence"],
        "scopes": [{"resource_type": "k8s.deployment@1", "match": {"cluster_id": "cluster-prod", "namespace": "payments", "workload_kind": None, "workload_name": None}}],
        "required_mcp": [reference],
        "reason": "capture reviewed triage practice",
    }
    try:
        unauthorized_status, _, _ = _request(f"{base_url}/api/v1/admin/skills")
        cookie, csrf = _login(base_url)
        with store.connect() as conn:
            conn.execute("UPDATE sessions SET fresh_at = 0")
        stale_status, stale, _ = _request(
            f"{base_url}/api/v1/admin/skills",
            method="POST",
            body=create_body,
            cookie=cookie,
            csrf=csrf,
            request_id="skill-stale-create",
        )
        reauth_status, _, _ = _request(
            f"{base_url}/auth/reauth",
            method="POST",
            body={"password": "admin-pass"},
            cookie=cookie,
            csrf=csrf,
        )
        create_status, created, _ = _request(
            f"{base_url}/api/v1/admin/skills",
            method="POST",
            body=create_body,
            cookie=cookie,
            csrf=csrf,
            request_id="skill-create-contract",
        )
        skill_id = str(created["skill"]["id"])  # type: ignore[index]
        version_status, versioned, _ = _request(
            f"{base_url}/api/v1/admin/skills/{skill_id}/versions",
            method="POST",
            body={
                **{key: value for key, value in create_body.items() if key != "name"},
                "instruction": "Check saturation before concluding.",
                "reason": "refine first check",
            },
            cookie=cookie,
            csrf=csrf,
            request_id="skill-version-contract",
        )
        enable_v1_status, enabled_v1, _ = _request(
            f"{base_url}/api/v1/admin/skills/{skill_id}/enable",
            method="POST",
            body={"version": 1, "expected_active_version": None, "reason": "enable reviewed v1"},
            cookie=cookie,
            csrf=csrf,
            request_id="skill-enable-v1-contract",
        )
        enable_v2_status, enabled_v2, _ = _request(
            f"{base_url}/api/v1/admin/skills/{skill_id}/enable",
            method="POST",
            body={"version": 2, "expected_active_version": 1, "reason": "switch to reviewed v2"},
            cookie=cookie,
            csrf=csrf,
            request_id="skill-enable-v2-contract",
        )
        bad_version_status, bad_version, _ = _request(
            f"{base_url}/api/v1/admin/skills/{skill_id}/versions",
            method="POST",
            body={
                **{key: value for key, value in create_body.items() if key != "name"},
                "required_mcp": [{**reference, "integration_revision": "stale-revision"}],
                "reason": "record dependency update",
            },
            cookie=cookie,
            csrf=csrf,
            request_id="skill-version-stale-contract",
        )
        denied_status, denied, _ = _request(
            f"{base_url}/api/v1/admin/skills/{skill_id}/enable",
            method="POST",
            body={"version": 3, "expected_active_version": 2, "reason": "attempt stale dependency"},
            cookie=cookie,
            csrf=csrf,
            request_id="skill-enable-denied-contract",
        )
        disable_status, disabled, _ = _request(
            f"{base_url}/api/v1/admin/skills/{skill_id}/disable",
            method="POST",
            body={"expected_active_version": 2, "reason": "disable practice"},
            cookie=cookie,
            csrf=csrf,
            request_id="skill-disable-contract",
        )
        invalid_status, invalid, _ = _request(
            f"{base_url}/api/v1/admin/skills",
            method="POST",
            body={**create_body, "script": "kubectl delete deployment checkout-api"},
            cookie=cookie,
            csrf=csrf,
            request_id="skill-script-contract",
        )
        list_status, listed, _ = _request(f"{base_url}/api/v1/admin/skills", cookie=cookie)
        detail_status, detail, _ = _request(f"{base_url}/api/v1/admin/skills/{skill_id}", cookie=cookie)
        _, audit, _ = _request(f"{base_url}/api/v1/admin/audit", cookie=cookie)

        assert unauthorized_status == 401
        assert stale_status == 403 and stale["error"]["code"] == "fresh_auth_required"  # type: ignore[index]
        assert reauth_status == 200 and create_status == version_status == bad_version_status == 201
        assert enable_v1_status == enable_v2_status == disable_status == list_status == detail_status == 200
        assert denied_status == 409 and denied["error"]["code"] == "skill_dependency_unavailable"  # type: ignore[index]
        assert invalid_status == 400 and invalid["error"]["code"] == "invalid_request"  # type: ignore[index]
        assert created["skill"]["enabled"] is False  # type: ignore[index]
        assert versioned["skill"]["latest_version"] == 2  # type: ignore[index]
        assert enabled_v1["skill"]["active_version"] == 1  # type: ignore[index]
        assert enabled_v2["skill"]["active_version"] == 2  # type: ignore[index]
        assert bad_version["skill"]["versions"][2]["dependency"]["state"] == "unavailable"  # type: ignore[index]
        assert disabled["skill"]["enabled"] is False  # type: ignore[index]
        assert listed["skills"] == [detail["skill"]]
        assert {item["action"] for item in audit["audit"]} >= {  # type: ignore[index]
            "skill_create", "skill_version_create", "skill_enable",
            "skill_enable_denied", "skill_disable",
        }

        spec = json.loads(Path("api/openapi/gateway-v1.json").read_text())
        resolver = jsonschema.RefResolver.from_schema(spec)
        for schema_name, payload in (
            ("SkillCreateRequest", create_body),
            ("SkillVersionCreateRequest", {
                **{key: value for key, value in create_body.items() if key != "name"},
                "instruction": "Check saturation before concluding.",
            }),
            ("SkillEnableRequest", {
                "version": 2, "expected_active_version": 1, "reason": "switch to reviewed v2",
            }),
            ("SkillDisableRequest", {
                "expected_active_version": 2, "reason": "disable practice",
            }),
        ):
            jsonschema.Draft202012Validator(
                spec["components"]["schemas"][schema_name], resolver=resolver,
            ).validate(payload)
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.Draft202012Validator(
                spec["components"]["schemas"]["SkillCreateRequest"], resolver=resolver,
            ).validate({**create_body, "script": "kubectl delete deployment checkout-api"})
        for schema_name, payload in (
            ("SkillResponse", created),
            ("SkillResponse", versioned),
            ("SkillResponse", enabled_v1),
            ("SkillResponse", enabled_v2),
            ("SkillResponse", bad_version),
            ("SkillResponse", disabled),
            ("SkillListResponse", listed),
            ("SkillResponse", detail),
        ):
            jsonschema.Draft202012Validator(
                spec["components"]["schemas"][schema_name], resolver=resolver,
            ).validate(payload)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_skill_retired_field_rejected_and_canonical_versions_preserve_auth_history_and_audit(tmp_path, monkeypatch):
    from registry_scope_contract_fixtures import registry_http, CANONICAL, LEGACY, validate
    with registry_http(tmp_path, monkeypatch) as (database, call):
        path = "/api/v1/admin/skills"
        body = {"name": "generic", "instruction": "triage", "workflow": [], "required_mcp": [],
                "scopes": CANONICAL, "reason": "review generic skill"}
        validate("SkillCreateRequest", body)
        status, created = call(path, method="POST", body=body)
        assert status == 201
        validate("SkillResponse", created)
        item = created["skill"]
        assert "applicable_scope" not in item["versions"][0]
        assert item["versions"][0]["scopes"] == CANONICAL
        detail = path + "/" + item["id"]
        version = {k:v for k,v in body.items() if k != "name"}
        legacy = {k:v for k,v in version.items() if k != "scopes"}
        legacy["applicable_scope"] = LEGACY
        validate("SkillVersionCreateRequest", version)
        with database.connect() as conn:
            conn.execute("UPDATE sessions SET fresh_at=0")
        status, error = call(detail + "/versions", method="POST", body=legacy)
        assert status == 403 and error["error"]["code"] == "fresh_auth_required"
        assert call("/auth/reauth", method="POST", body={"password": "admin-pass"})[0] == 200
        status, error = call(detail + "/versions", method="POST", body=legacy, request_id="retired-skill")
        assert status == 400 and error["error"]["code"] == "invalid_request"
        assert call(detail)[1]["skill"] == item
        with database.connect() as conn:
            audit = conn.execute("SELECT * FROM admin_audit WHERE request_id='retired-skill'").fetchall()
            assert len(audit) == 1 and audit[0]["result"] == "invalid_request"
            assert audit[0]["reason"] == body["reason"] and audit[0]["actor_id"] == conn.execute("SELECT id FROM users WHERE username='admin'").fetchone()[0]
        status, updated = call(detail + "/versions", method="POST", body=version)
        assert status == 201 and updated["skill"]["latest_version"] == 2
        validate("SkillResponse", updated)
        status, enabled = call(detail + "/enable", method="POST", body={"version": 2,
            "expected_active_version": None, "reason": "enable reviewed generic version"})
        assert status == 200 and enabled["skill"]["active_version"] == 2
        assert call(detail + "/enable", method="POST", body={"version": 1,
            "expected_active_version": None, "reason": "stale enable"})[0] == 409
        for bad in ([{**CANONICAL[0], "match": {}}], [{**CANONICAL[0], "resource_type": "unknown@99"}]):
            assert call(detail + "/versions", method="POST", body={**version, "scopes": bad})[0] == 400
        assert call(detail + "/versions", method="POST", body={**version, "applicable_scope": LEGACY})[0] == 400


def test_skill_scope_field_validation_denials_are_audited_once_without_business_changes(tmp_path, monkeypatch):
    from registry_scope_contract_fixtures import registry_http, CANONICAL, LEGACY
    with registry_http(tmp_path, monkeypatch) as (database, call):
        path = "/api/v1/admin/skills"
        content = {"instruction": "read", "workflow": [], "required_mcp": [], "scopes": CANONICAL}
        status, created = call(path, method="POST", body={"name": "existing", **content, "reason": "seed"})
        assert status == 201
        identifier = created["skill"]["id"]
        with database.connect() as conn:
            actor = conn.execute("SELECT id FROM users WHERE username='admin'").fetchone()[0]
            before = {table: [tuple(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]
                      for table in ("skills", "skill_versions")}
        scenarios = [
            ({**{key: value for key, value in content.items() if key != "scopes"}, "applicable_scope": LEGACY}, "reject retired scope", "reject retired scope", "invalid_request"),
            ({**content, "applicable_scope": LEGACY}, "  reject mixed scope fields  ", "reject mixed scope fields", "invalid_request"),
            ({key: value for key, value in content.items() if key != "scopes"}, "reject missing scope", "reject missing scope", "invalid_request"),
            ({**content, "unexpected": True}, "reject unknown field", "reject unknown field", "invalid_request"),
            ({key: value for key, value in content.items() if key != "workflow"}, "reject missing field", "reject missing field", "invalid_request"),
        ]
        for reason, code in ((None, "reason_required"), (42, "reason_required"), ("", "reason_required"),
                             ("unverified-" + "x" * 1001, "invalid_request"), ("unverified\x00reason", "invalid_request")):
            scenarios.append(({**content, "applicable_scope": LEGACY}, reason,
                              "unavailable_before_authorization", code))
        for route_index, (route, action, target) in enumerate((
            (path, "skill_create", None), (path + "/" + identifier + "/versions", "skill_version_create", identifier),
        )):
            for index, (fields, reason, expected_reason, code) in enumerate(scenarios):
                body = dict(fields)
                if target is None:
                    body["name"] = "must not create"
                if reason is not None:
                    body["reason"] = reason
                request_id = f"skill-validation-{route_index}-{index}"
                status, error = call(route, method="POST", body=body, request_id=request_id)
                assert status == 400 and error["error"]["code"] == code
                with database.connect() as conn:
                    audits = conn.execute("SELECT actor_id,target_type,target_id,action,reason,result,request_id,"
                                          "before_json,after_json FROM admin_audit WHERE request_id=?", (request_id,)).fetchall()
                    assert [tuple(row) for row in audits] == [(
                        actor, "skill", target, action, expected_reason, code, request_id, None, None)]
                    assert {table: [tuple(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]
                            for table in before} == before
