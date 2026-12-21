"""T07 Alert Signal to visible Incident HTTP contract."""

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
from apps.aiops_k8s_gateway import incident_runtime
from apps.aiops_k8s_gateway.connector_commands import ConnectorCommands
from apps.aiops_k8s_gateway.connector_enrollments import ConnectorEnrollments
from apps.aiops_k8s_gateway.gateway_db import GatewayDatabase
from apps.aiops_k8s_gateway.resource_catalog import DiscoveryObservation, ResourceCatalog
from apps.aiops_k8s_gateway.identity_administration import IdentityAdministration
from test_gateway_investigation_evidence import evidence  # noqa: F401 - shared real SQLite/context fixture
from test_gateway_recommendation_display import (
    allow_corruption_in,
    assert_null,
    displayed as displayed,  # noqa: PLC0414
    gate_workflow as gate_workflow,  # noqa: PLC0414
    wiring as wiring,  # noqa: PLC0414
)


def _request(
    url: str,
    *,
    body: dict[str, object] | None = None,
    cookie: str | None = None,
    authorization: str | None = None,
    headers: dict[str, str] | None = None,
    method: str | None = None,
) -> tuple[int, dict[str, object], str | None]:
    request_headers = {"Accept": "application/json", **(headers or {})}
    if body is not None:
        request_headers["Content-Type"] = "application/json"
    if cookie:
        request_headers["Cookie"] = cookie
    if authorization:
        request_headers["Authorization"] = authorization
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode() if body is not None else None,
        headers=request_headers,
        method=method or ("POST" if body is not None else "GET"),
    )
    try:
        with urllib.request.urlopen(request, timeout=3) as response:
            return response.status, json.loads(response.read()), response.headers.get("Set-Cookie")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read()), exc.headers.get("Set-Cookie")


def _validate(spec: dict[str, object], schema_name: str, payload: dict[str, object]) -> None:
    resolver = jsonschema.RefResolver.from_schema(spec)
    schema = spec["components"]["schemas"][schema_name]  # type: ignore[index]
    jsonschema.Draft202012Validator(schema, resolver=resolver).validate(payload)


def _alert(fingerprint: str, *, cluster_id: str = "cluster-prod", status: str = "firing") -> dict[str, object]:
    return {
        "alerts": [
            {
                "fingerprint": fingerprint,
                "status": status,
                "startsAt": "2026-07-11T01:00:00Z",
                "labels": {
                    "alertname": "HighErrorRate",
                    "severity": "critical",
                    "cluster": cluster_id,
                    "namespace": "payments",
                    "deployment": "checkout-api",
                },
                "annotations": {"summary": "checkout error rate is above 10%"},
            }
        ]
    }


def _register_bound_target(db_path: Path) -> None:
    database = GatewayDatabase(db_path)
    enrollments = ConnectorEnrollments(database, credential_factory=lambda: "connector-secret")
    _, credential = enrollments.create(
        connector_id="connector-prod",
        cluster_id="cluster-prod",
        actor_id="admin",
        reason="接入生产集群",
        request_id="req-enroll",
    )
    enrollments.register(
        credential, "connector-prod", "cluster-prod",
        commands=ConnectorCommands(database), request_id="req-register",
    )
    _, team = IdentityAdministration(database).mutate(
        collection="teams",
        target_id=None,
        payload={"name": "Payments", "description": "支付责任团队"},
        actor_id="admin",
        reason="建立责任团队",
        action="teams_create",
        request_id="req-team",
    )
    catalog = ResourceCatalog(db_path)
    [candidate] = catalog.refresh_discovery(
        "cluster-prod",
        [DiscoveryObservation(namespace="payments", workload_kind="Deployment", workload_name="checkout-api")],
    )
    service = catalog.create_service(
        team_id=str(team["id"]),
        name="Checkout",
        description="结账服务",
        actor_id="admin",
        reason="登记服务",
        request_id="req-service",
    )
    catalog.confirm_binding(
        candidate_id=str(candidate["id"]),
        service_id=str(service["id"]),
        actor_id="admin",
        reason="确认工作负载归属",
        request_id="req-binding",
    )


def test_alertmanager_ingress_lists_incident_and_returns_workbench_snapshot(tmp_path: Path, monkeypatch) -> None:
    # Preserve the legacy consumer contract; new production alerts use dsh_alert_v1.
    monkeypatch.setattr(incident_runtime, "persist_alert_request_in", None)
    monkeypatch.setenv("AIOPS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AIOPS_BOOTSTRAP_ADMIN_PASSWORD", "correct-horse-battery-staple")
    monkeypatch.setenv("AIOPS_ALERTMANAGER_WEBHOOK_TOKEN", "alert-token")
    monkeypatch.setenv("AIOPS_INCIDENT_STABILIZATION_SECONDS", "0")
    monkeypatch.setenv("AIOPS_INCIDENT_REOPEN_SECONDS", "120")
    monkeypatch.delenv("AIOPS_IDENTITY_CONFIG", raising=False)
    server = ThreadingHTTPServer(("127.0.0.1", 0), gateway_main.GatewayHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    spec = json.loads(Path("api/openapi/gateway-v1.json").read_text())

    try:
        hidden_status, hidden, _ = _request(f"{base_url}/api/v1/investigations/not-real/events")
        login_status, _, set_cookie = _request(
            f"{base_url}/auth/login",
            body={"username": "admin", "password": "correct-horse-battery-staple", "session_mode": "cookie"},
        )
        assert login_status == 200
        assert hidden_status == 401
        assert hidden["error"]["code"] == "unauthorized"  # type: ignore[index]
        cookie = set_cookie.split(";", 1)[0] if set_cookie else ""
        _register_bound_target(tmp_path / "gateway.db")

        first_status, first, _ = _request(
            f"{base_url}/webhooks/alertmanager",
            body=_alert("fp-pod-a"),
            authorization="Bearer alert-token",
        )
        second_status, second, _ = _request(
            f"{base_url}/webhooks/alertmanager",
            body=_alert("fp-pod-b"),
            authorization="Bearer alert-token",
        )
        list_status, listing, _ = _request(f"{base_url}/api/v1/incidents", cookie=cookie)

        assert first_status == second_status == list_status == 200
        assert first["incidents"][0]["created"] is True  # type: ignore[index]
        assert second["incidents"][0]["created"] is False  # type: ignore[index]
        assert len(listing["incidents"]) == 1  # type: ignore[arg-type]
        incident = listing["incidents"][0]  # type: ignore[index]
        assert incident["binding_status"] == "bound"
        assert incident["status"] == "active"
        assert incident["signal_count"] == 2
        assert incident["diagnosis_outcome"] is None
        assert incident["evidence_gate_status"] is None

        workbench_status, workbench, _ = _request(
            f"{base_url}/api/v1/incidents/{incident['id']}/workbench",
            cookie=cookie,
        )
        assert workbench_status == 200
        assert [signal["fingerprint"] for signal in workbench["alert_signals"]] == ["fp-pod-a", "fp-pod-b"]  # type: ignore[index]
        assert workbench["investigation"]["status"] == "queued"  # type: ignore[index]
        assert workbench["resource_context"]["service_name"] == "Checkout"  # type: ignore[index]
        assert len(workbench["snapshot_revision"]) == 16
        assert "session_id" not in json.dumps(workbench)
        _validate(spec, "IncidentListResponse", listing)
        _validate(spec, "WorkbenchResponse", workbench)

        _, csrf, _ = _request(f"{base_url}/auth/csrf", cookie=cookie)
        investigation_id = workbench["investigation"]["id"]  # type: ignore[index]
        extra_status, _, _ = _request(
            f"{base_url}/api/v1/investigations/{investigation_id}/human-input",
            body={"kind": "assertion", "content": "发布发生在告警前", "idempotency_key": "input-extra", "admin": True},
            cookie=cookie,
            headers={"X-CSRF-Token": str(csrf["csrf_token"])},
        )
        denied_status, _, _ = _request(
            f"{base_url}/api/v1/investigations/{investigation_id}/human-input",
            body={"kind": "assertion", "content": "发布发生在告警前", "idempotency_key": "input-denied"},
            cookie=cookie,
        )
        input_status, human_input, _ = _request(
            f"{base_url}/api/v1/investigations/{investigation_id}/human-input",
            body={"kind": "assertion", "content": "发布发生在告警前", "idempotency_key": "input-1"},
            cookie=cookie,
            headers={"X-CSRF-Token": str(csrf["csrf_token"])},
        )
        events_status, replay, _ = _request(
            f"{base_url}/api/v1/investigations/{investigation_id}/events?after=1&limit=10",
            cookie=cookie,
        )
        assert denied_status == 403
        assert extra_status == 400
        assert input_status == events_status == 200
        assert human_input["event"]["type"] == "human_input.assertion"  # type: ignore[index]
        assert [event["id"] for event in replay["events"]] == [2]  # type: ignore[index]
        _validate(spec, "InvestigationEventResponse", human_input)
        _validate(spec, "InvestigationEventsResponse", replay)

        stream_request = urllib.request.Request(
            f"{base_url}/api/v1/investigations/{investigation_id}/events/stream",
            headers={"Cookie": cookie, "Last-Event-ID": "1", "Accept": "text/event-stream"},
        )
        with urllib.request.urlopen(stream_request, timeout=3) as stream:
            lines = [stream.readline().decode().strip() for _ in range(3)]
        assert lines[0] == "id: 2"
        assert lines[1] == "event: investigation"
        assert json.loads(lines[2].removeprefix("data: "))["type"] == "human_input.assertion"

        control_status, control, _ = _request(
            f"{base_url}/api/v1/investigations/{investigation_id}/controls",
            body={"action": "terminate", "idempotency_key": "control-1"},
            cookie=cookie,
            headers={"X-CSRF-Token": str(csrf["csrf_token"])},
        )
        reinvestigate_status, reinvestigated, _ = _request(
            f"{base_url}/api/v1/incidents/{incident['id']}/reinvestigate",
            body={"idempotency_key": "reinvestigate-1"},
            cookie=cookie,
            headers={"X-CSRF-Token": str(csrf["csrf_token"])},
        )
        assert control_status == reinvestigate_status == 200
        assert control["event"]["payload"]["to"] == "terminated"  # type: ignore[index]
        assert reinvestigated["investigation"]["sequence"] == 2  # type: ignore[index]
        _validate(spec, "InvestigationResponse", reinvestigated)
        duplicate_status, duplicate, _ = _request(
            f"{base_url}/api/v1/incidents/{incident['id']}/reinvestigate",
            body={"idempotency_key": "reinvestigate-1"}, cookie=cookie,
            headers={"X-CSRF-Token": str(csrf["csrf_token"])},
        )
        assert duplicate_status == 200 and duplicate["investigation"] == reinvestigated["investigation"]
        with GatewayDatabase(tmp_path / "gateway.db").connect() as conn:
            assert conn.execute("SELECT count(*) FROM diagnosis_requests").fetchone()[0] == 1
            assert conn.execute("SELECT start_policy FROM dsh_investigations").fetchone()[0] == "explicit"
            assert conn.execute("SELECT count(*) FROM dsh_investigation_inputs").fetchone()[0] == 0

        _request(
            f"{base_url}/webhooks/alertmanager",
            body=_alert("fp-pod-a", status="resolved"),
            authorization="Bearer alert-token",
        )
        _request(
            f"{base_url}/webhooks/alertmanager",
            body=_alert("fp-pod-b", status="resolved"),
            authorization="Bearer alert-token",
        )
        _, recovered, _ = _request(
            f"{base_url}/api/v1/incidents/{incident['id']}/workbench",
            cookie=cookie,
        )
        assert recovered["incident"]["lifecycle_state"] == "resolved"  # type: ignore[index]
        assert recovered["recovery_observation"]["status"] == "resolved"  # type: ignore[index]
        _validate(spec, "WorkbenchResponse", recovered)

        _, refired, _ = _request(
            f"{base_url}/webhooks/alertmanager",
            body=_alert("fp-pod-a"),
            authorization="Bearer alert-token",
        )
        assert refired["incidents"][0]["incident_id"] == incident["id"]  # type: ignore[index]
        _, reopened, _ = _request(
            f"{base_url}/api/v1/incidents/{incident['id']}/workbench",
            cookie=cookie,
        )
        assert reopened["incident"]["lifecycle_state"] == "reopened"  # type: ignore[index]
        _validate(spec, "WorkbenchResponse", reopened)

        rejected_status, rejected, _ = _request(
            f"{base_url}/webhooks/alertmanager",
            body=_alert("fp-unknown", cluster_id="cluster-missing"),
            authorization="Bearer alert-token",
        )
        assert rejected_status == 422
        assert rejected["error"]["code"] == "cluster_not_registered"  # type: ignore[index]

        current_investigation_id = reinvestigated["investigation"]["id"]  # type: ignore[index]
        revoked_stream_request = urllib.request.Request(
            f"{base_url}/api/v1/investigations/{current_investigation_id}/events/stream?after=1",
            headers={"Cookie": cookie, "Accept": "text/event-stream"},
        )
        with urllib.request.urlopen(revoked_stream_request, timeout=3) as revoked_stream:
            logout_status, _, _ = _request(
                f"{base_url}/auth/logout",
                cookie=cookie,
                headers={"X-CSRF-Token": str(csrf["csrf_token"])},
                method="POST",
            )
            revoked_lines = [revoked_stream.readline().decode().strip() for _ in range(2)]
        assert logout_status == 200
        assert revoked_lines == ["event: permission_denied", "data: {}"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_nullable_evidence_workbench_contract_without_listener(evidence):
    from apps.aiops_k8s_gateway.investigation_evidence import record_gateway_evidence_step_in
    state, incidents, incident_id, investigation_id, acquisition = evidence
    from types import SimpleNamespace
    from apps.aiops_k8s_gateway.change_requests import ChangeRequests
    from apps.aiops_k8s_gateway.incident_http import IncidentHTTPAdapter

    spec = json.loads(Path("api/openapi/gateway-v1.json").read_text())
    responses = []
    handler = SimpleNamespace(write_json=lambda status, payload: responses.append((status, payload)))
    adapter = IncidentHTTPAdapter(state.sessions.actor_view, incidents, ChangeRequests(state.database),
        SimpleNamespace(access_for_projection=lambda *_args, **_kwargs: (False, None)),
        lambda _: (state.session(), None), lambda _: "nullable-evidence",
        lambda code, message, request: {"error": {"code": code, "message": message}, "request_id": request})
    with state.database.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        record_gateway_evidence_step_in(conn, investigation_id, acquisition, now=state.now[0])
    snapshot = incidents.workbench(incident_id, team_ids=None, actor_capabilities=[])
    assert adapter.dispatch(handler, f"/api/v1/incidents/{incident_id}/workbench")
    assert responses[-1][0] == 200
    _validate(spec, "WorkbenchResponse", responses[-1][1])
    step = snapshot["evidence_steps"][0]
    assert step["attempt_started_at"] == state.now[0]
    assert step["observed_at"] is None and step["expires_at"] is None and step["attempt_finished_at"] is None
    with state.database.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        record_gateway_evidence_step_in(conn, investigation_id, acquisition, now=state.now[0], state="failed", reason="读取未发送")
    failed = incidents.workbench(incident_id, team_ids=None, actor_capabilities=[])
    assert adapter.dispatch(handler, f"/api/v1/incidents/{incident_id}/workbench")
    assert responses[-1][0] == 200
    _validate(spec, "WorkbenchResponse", responses[-1][1])
    assert failed["evidence_steps"][0]["result"] is None


def test_dsh_result_reaches_workbench_without_mutation_command(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from dsh_investigation_fixtures import ingest
    from test_gateway_dsh_investigation_cutover import setup_evidence

    from apps.aiops_k8s_gateway.change_requests import ChangeRequests
    from apps.aiops_k8s_gateway.incident_http import IncidentHTTPAdapter

    state, incidents, core, runtime = setup_evidence(tmp_path)
    incident_id, investigation_id = ingest(incidents, monkeypatch)
    assert core.reconcile_due() == 1
    assert core.analysis(state.session(), investigation_id, request_id="result")["result_projected"]
    responses = []
    adapter = IncidentHTTPAdapter(
        state.sessions.actor_view, incidents, ChangeRequests(state.database),
        SimpleNamespace(access_for_projection=lambda *args, **kwargs: (False, None)),
        lambda _: (state.session(), None), lambda _: "dsh-workbench",
        lambda code, message, request: {"error": {"code": code}, "request_id": request},
    )
    handler = SimpleNamespace(write_json=lambda status, payload: responses.append((status, payload)))
    assert adapter.dispatch(handler, f"/api/v1/incidents/{incident_id}/workbench")
    status, workbench = responses[-1]
    assert status == 200 and workbench["investigation"]["status"] == "completed"
    assert workbench["investigation"]["model_revision"] == runtime.revision
    assert workbench["recommended_actions"][0]["gate"]["status"] == "incomplete"
    assert not workbench["recommended_actions"][0].get("approval_required")
    spec = json.loads(Path("api/openapi/gateway-v1.json").read_text())
    _validate(spec, "WorkbenchResponse", workbench)
    with state.database.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM connector_commands WHERE action != 'get_resource'").fetchone()[0] == 0


@pytest.mark.parametrize("case,status", [
    ("visible", 200), ("original_revoke", 200), ("missing", 200), ("bad_registry", 500), ("projection_db", 500),
    ("viewer_revoke", 401), ("viewer_inactive", 401), ("viewer_expire", 401),
    ("empty_revoke", 401), ("null_revoke", 401),
])
def test_recommendation_display_http_error_boundaries(displayed, case, status):
    from types import SimpleNamespace

    from apps.aiops_k8s_gateway.change_requests import ChangeRequests
    from apps.aiops_k8s_gateway.incident_http import IncidentHTTPAdapter

    f = displayed
    if case == "original_revoke":
        f.incidents.test_sources.revoke("test-source", expected_revision=1, session=f.state.session("admin"),
            reason="withdraw source", request_id="withdraw")
    with f.state.database.connect() as conn:
        if case == "projection_db":
            allow_corruption_in(conn, "evidence_steps")
            conn.execute("DROP TABLE evidence_steps")
        elif case in {"missing", "bad_registry"}:
            allow_corruption_in(conn, "tool_registrations")
            if case == "missing":
                conn.execute("UPDATE tool_registrations SET tool_revision='missing@1' WHERE tool_revision=?",
                    (f.action_reference["action_revision"],))
            else:
                conn.execute("UPDATE tool_registrations SET action_display_json='private broken json' WHERE tool_revision=?",
                    (f.action_reference["action_revision"],))
        elif case == "viewer_inactive":
            conn.execute("UPDATE users SET disabled=1 WHERE id=?", (f.viewer.actor.actor_id,))
        elif case == "viewer_expire":
            conn.execute("UPDATE sessions SET expires_at=created_at+0.001")
            f.state.now[0] += 1
        elif case in {"empty_revoke", "null_revoke"}:
            allow_corruption_in(conn, "recommended_actions", "investigation_action_candidates")
            if case == "empty_revoke":
                conn.execute("DELETE FROM investigation_action_candidates")
                conn.execute("DELETE FROM recommended_actions")
            else:
                conn.execute("UPDATE recommended_actions SET action_reference_json=NULL")
    if case in {"viewer_revoke", "empty_revoke", "null_revoke"}:
        f.state.sessions.revoke(f.viewer.token)
    responses = []
    adapter = IncidentHTTPAdapter(f.state.sessions.actor_view, f.incidents, ChangeRequests(f.state.database),
        SimpleNamespace(access_for_projection=lambda *args, **kwargs: (False, None)),
        lambda _: (f.viewer, None), lambda _: "display-contract",
        lambda code, message, request: {"status": "failed", "error": {"code": code, "message": message}, "request_id": request})
    handler = SimpleNamespace(write_json=lambda code, payload: responses.append((code, payload)))
    assert adapter.dispatch(handler, f"/api/v1/incidents/{f.incident}/workbench")
    actual, payload = responses[-1]
    assert actual == status
    spec = json.loads(Path("api/openapi/gateway-v1.json").read_text())
    if status != 200:
        _validate(spec, "ErrorResponse", payload)
        assert payload["error"]["code"] == ("unauthorized" if status == 401 else "recommendation_display_failed")
        assert "private broken json" not in json.dumps(payload)
        return
    _validate(spec, "WorkbenchResponse", payload)
    action = payload["recommended_actions"][0]
    _validate(spec, "WorkbenchRecommendedAction", action)
    if case != "visible":
        assert_null(action)
        return
    assert payload["incident"]["diagnosis_outcome"] == "diagnosed"
    assert payload["incident"]["evidence_gate_status"] == f.original["gate"]["status"]
    assert payload["judgment"]["evidence_gate_status"] == f.original["gate"]["status"]
    assert action["gate"] == f.original["gate"]
    assert adapter.dispatch(handler, "/api/v1/incidents")
    list_status, listing = responses[-1]
    assert list_status == 200
    _validate(spec, "IncidentListResponse", listing)
    incident = next(item for item in listing["incidents"] if item["id"] == f.incident)
    assert incident["diagnosis_outcome"] == "diagnosed"
    assert incident["evidence_gate_status"] == payload["incident"]["evidence_gate_status"]
    assert action["action_display"]["label"] == "Restart"
    for schema, bad in (("RecommendedAction", action),
                        ("WorkbenchRecommendedAction", {**action, "unknown": True}),
                        ("WorkbenchRecommendedAction", {key: value for key, value in action.items()
                                                        if key != "action_constraints"}),
                        ("WorkbenchRecommendationTarget", {**action["resource_target"], "context": {}}),
                        ("WorkbenchRecommendationTarget", {**action["resource_target"], "identity": {}}),
                        ("WorkbenchRecommendationConstraints", {**action["action_constraints"], "reversible": True})):
        with pytest.raises(jsonschema.ValidationError):
            _validate(spec, schema, bad)
