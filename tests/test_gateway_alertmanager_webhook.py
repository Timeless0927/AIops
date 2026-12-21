"""Split Gateway Alertmanager webhook vertical slice tests."""

from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path

import pytest

from apps.aiops_k8s_gateway import alertmanager_webhook as webhook
from apps.aiops_k8s_gateway.connector_commands import ConnectorCommands
from apps.aiops_k8s_gateway.connector_enrollments import ConnectorEnrollments
from apps.aiops_k8s_gateway.connector_identity import ConnectorIdentity
from apps.aiops_k8s_gateway.gateway_db import GatewayDatabase
from apps.aiops_k8s_gateway.incident import IncidentService
from apps.aiops_k8s_gateway.resource_catalog import ResourceCatalog


def _payload(status: str = "firing") -> dict[str, object]:
    return {
        "alerts": [
            {
                "status": status,
                "fingerprint": "fp-pod-crash",
                "labels": {
                    "alertname": "PodCrashLooping",
                    "severity": "critical",
                    "namespace": "default",
                    "cluster": "prod-a",
                    "pod": "api-123",
                    "deployment": "api",
                },
                "annotations": {"description": "pod restart count is increasing"},
            }
        ]
    }


@pytest.fixture
def v1_incidents(tmp_path: Path) -> IncidentService:
    database = GatewayDatabase(tmp_path / "gateway.db")
    enrollments = ConnectorEnrollments(database, credential_factory=lambda: "connector-secret")
    _, credential = enrollments.create(
        connector_id="connector-prod",
        cluster_id="prod-a",
        actor_id="admin",
        reason="test setup",
        request_id="req-enroll",
    )
    enrollments.register(
        credential, "connector-prod", "prod-a",
        commands=ConnectorCommands(database), request_id="req-register",
    )
    return IncidentService(database, ResourceCatalog(database), ConnectorIdentity(database))


def test_gateway_rejects_invalid_payload_and_hmac(
    v1_incidents: IncidentService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ALERTMANAGER_WEBHOOK_SECRET", "top-secret")
    body = json.dumps(_payload()).encode("utf-8")
    invalid_body = json.dumps({"alerts": {}}).encode("utf-8")
    good_sig = hmac.new(b"top-secret", body, hashlib.sha256).hexdigest()
    invalid_sig = hmac.new(b"top-secret", invalid_body, hashlib.sha256).hexdigest()

    bad_status, bad_result = webhook.handle_http_request(body, {"X-Signature": "bad"}, v1_incidents)
    invalid_status, invalid_result = webhook.handle_http_request(
        invalid_body,
        {"X-Signature": "sha256=" + invalid_sig},
        v1_incidents,
    )
    ok_status, ok_result = webhook.handle_http_request(body, {"X-Signature": "sha256=" + good_sig}, v1_incidents)

    assert bad_status == 401
    assert bad_result["ok"] is False
    assert invalid_status == 400
    assert invalid_result["ok"] is False
    assert ok_status == 200
    assert ok_result["processed"] == 1


def test_gateway_alertmanager_bearer_token_fails_closed(
    v1_incidents: IncidentService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AIOPS_ALERTMANAGER_WEBHOOK_TOKEN", "alert-token")
    body = json.dumps(_payload()).encode("utf-8")

    missing_status, missing_result = webhook.handle_http_request(body, {}, v1_incidents)
    bad_status, bad_result = webhook.handle_http_request(body, {"Authorization": "Bearer wrong"}, v1_incidents)
    basic_status, basic_result = webhook.handle_http_request(body, {"Authorization": "Basic alert-token"}, v1_incidents)
    ok_status, ok_result = webhook.handle_http_request(body, {"Authorization": "Bearer alert-token"}, v1_incidents)

    assert missing_status == 401
    assert missing_result == {"ok": False, "message": "alertmanager bearer token verification failed"}
    assert bad_status == 401
    assert bad_result["ok"] is False
    assert basic_status == 401
    assert basic_result["ok"] is False
    assert ok_status == 200
    assert ok_result["processed"] == 1


def test_gateway_alertmanager_bearer_token_is_route_contract_when_hmac_secret_exists(
    v1_incidents: IncidentService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AIOPS_ALERTMANAGER_WEBHOOK_TOKEN", "alert-token")
    monkeypatch.setenv("ALERTMANAGER_WEBHOOK_SECRET", "top-secret")
    body = json.dumps(_payload()).encode("utf-8")

    status, result = webhook.handle_http_request(body, {"Authorization": "Bearer alert-token"}, v1_incidents)

    assert status == 200
    assert result["processed"] == 1


@pytest.mark.parametrize("k8s_identity", [False, True])
def test_alertmanager_non_k8s_labels_cannot_select_generic_target(tmp_path, monkeypatch, k8s_identity):
    from dsh_investigation_fixtures import setup
    from dsh_resource_target_fixtures import register_target

    state, incidents, _, runtime = setup(tmp_path)
    target = register_target(state)
    monkeypatch.setenv("AIOPS_ALERTMANAGER_WEBHOOK_TOKEN", "ingress-secret")
    labels = {"alertname": "DeviceUnavailable", "cluster": "cluster-test", "namespace": "shop",
              "resource_type": "synthetic.netdevice@1", "target_id": target["target_id"],
              "deployment_target_id": target["target_id"], "device": "设备-a", "site": "east",
              "service": "network-only"}
    if k8s_identity:
        labels["deployment"] = "checkout"
    body = {"alerts": [{"status": "firing", "fingerprint": "device-alert", "labels": labels}]}
    status, result = webhook.handle_http_request(json.dumps(body).encode(),
        {"Authorization": "Bearer ingress-secret", "X-Request-ID": "non-k8s-labels"}, incidents)
    assert status == 200 and result["processed"] == 1
    incident_id = result["incidents"][0]["incident_id"]
    with state.database.connect() as conn:
        incident = conn.execute("SELECT deployment_target_id,binding_status FROM incidents WHERE id=?", (incident_id,)).fetchone()
        link = conn.execute("SELECT target_snapshot_json FROM dsh_investigations").fetchone()
        assert incident["deployment_target_id"] == (state.target_id if k8s_identity else None)
        assert incident["binding_status"] == ("bound" if k8s_identity else "unbound")
        frozen = json.loads(link[0]) if link[0] else None
        assert (frozen["deployment_target_id"] if frozen else None) == (state.target_id if k8s_identity else None)
        assert state.catalog.resolve_alert_resource_in(conn, cluster_id="cluster-test", namespace="shop",
            workload_kind=None, workload_name=None, service_hint="network-only") is None
    assert runtime.inputs == []


def test_gateway_retains_firing_and_recovered_request_ids_with_the_public_signal(
    v1_incidents: IncidentService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AIOPS_ALERTMANAGER_WEBHOOK_TOKEN", "alert-token")

    firing_status, firing = webhook.handle_http_request(
        json.dumps(_payload()).encode(),
        {"Authorization": "Bearer alert-token", "X-Request-ID": "alertmanager-firing-1"},
        v1_incidents,
    )
    recovered_status, recovered = webhook.handle_http_request(
        json.dumps(_payload("resolved")).encode(),
        {"Authorization": "Bearer alert-token", "X-Request-ID": "alertmanager-recovered-1"},
        v1_incidents,
    )
    refiring_status, refiring = webhook.handle_http_request(
        json.dumps(_payload()).encode(),
        {"Authorization": "Bearer alert-token", "X-Request-ID": "alertmanager-firing-2"},
        v1_incidents,
    )

    incident_id = str(firing["incidents"][0]["incident_id"])
    workbench = v1_incidents.workbench(incident_id, team_ids=None, actor_capabilities=[])
    assert firing_status == recovered_status == refiring_status == 200
    assert firing["request_id"] == "alertmanager-firing-1"
    assert recovered["request_id"] == "alertmanager-recovered-1"
    assert refiring["request_id"] == "alertmanager-firing-2"
    assert workbench is not None
    signal = workbench["alert_signals"][0]
    assert signal["firing_webhook_request_id"] == "alertmanager-firing-2"
    assert signal["recovered_webhook_request_id"] == "alertmanager-recovered-1"


def test_gateway_rejects_unbounded_alertmanager_request_id(
    v1_incidents: IncidentService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AIOPS_ALERTMANAGER_WEBHOOK_TOKEN", "alert-token")

    status, result = webhook.handle_http_request(
        json.dumps(_payload()).encode(),
        {"Authorization": "Bearer alert-token", "X-Request-ID": "x" * 129},
        v1_incidents,
    )

    assert status == 400
    assert result == {"ok": False, "message": "X-Request-ID must be a bounded identifier"}


def test_gateway_accepts_lowercase_hmac_header(
    v1_incidents: IncidentService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ALERTMANAGER_WEBHOOK_SECRET", "top-secret")
    body = json.dumps(_payload()).encode("utf-8")
    good_sig = hmac.new(b"top-secret", body, hashlib.sha256).hexdigest()

    status, result = webhook.handle_http_request(body, {"x-signature": "sha256=" + good_sig}, v1_incidents)

    assert status == 200
    assert result["processed"] == 1


@pytest.mark.parametrize("auth", ["bearer", "hmac", "none"])
def test_legacy_ingress_rejects_without_business_writes(v1_incidents, tmp_path, monkeypatch, auth):
    for key in ("AIOPS_ALERTMANAGER_WEBHOOK_TOKEN", "ALERTMANAGER_WEBHOOK_SECRET", "AIOPS_ALERTMANAGER_WEBHOOK_SECRET"):
        monkeypatch.delenv(key, raising=False)
    body = json.dumps(_payload()).encode()
    signature = hmac.new(b"test-secret", body, hashlib.sha256).hexdigest()
    headers = {"X-Request-ID": "a0-rejected"}
    rejected = []
    if auth == "bearer":
        monkeypatch.setenv("AIOPS_ALERTMANAGER_WEBHOOK_TOKEN", "test-token")
        monkeypatch.setenv("ALERTMANAGER_WEBHOOK_SECRET", "test-secret")
        headers["Authorization"] = "Bearer test-token"
        rejected = [{}, {"Authorization": "Bearer wrong"}, {"Authorization": "Basic test-token"},
                    {"X-Signature": "sha256=" + signature}]
    elif auth == "hmac":
        monkeypatch.setenv("ALERTMANAGER_WEBHOOK_SECRET", "test-secret")
        headers["X-Signature"] = "sha256=" + signature
        rejected = [{}, {"X-Signature": "wrong"}]
    database = GatewayDatabase(tmp_path / "gateway.db")
    tables = ("incidents", "alert_signals", "investigations", "diagnosis_requests",
              "investigation_events", "recovery_observations", "notification_requests", "admin_audit")
    with database.connect() as conn:
        before = {table: [tuple(row) for row in conn.execute(f"SELECT * FROM {table}")] for table in tables}
    for invalid_headers in rejected:
        status, result = webhook.handle_http_request(body, invalid_headers, v1_incidents)
        assert status == 401 and result["ok"] is False
    invalid = json.dumps({"alerts": {}}).encode()
    invalid_headers = dict(headers)
    if auth == "hmac":
        invalid_headers["X-Signature"] = hmac.new(b"test-secret", invalid, hashlib.sha256).hexdigest()
    status, result = webhook.handle_http_request(invalid, invalid_headers, v1_incidents)
    assert status == 400 and result == {"ok": False, "message": "payload.alerts must be a list of objects"}
    status, result = webhook.handle_http_request(body, {**headers, "X-Request-ID": "x" * 129}, v1_incidents)
    assert status == 400 and result["ok"] is False
    with database.connect() as conn:
        after = {table: [tuple(row) for row in conn.execute(f"SELECT * FROM {table}")] for table in tables}
    assert after == before


@pytest.mark.parametrize("ingress", ["bearer", "hmac", "none", "legacy-object"])
def test_legacy_ingress_persists_zero_bit_and_cannot_authorize_alert_read(tmp_path, monkeypatch, ingress):
    from dsh_gateway_fixtures import gateway_state
    from apps.aiops_k8s_gateway.incident_runtime import incident_service
    from apps.aiops_k8s_gateway.resource_authorization import ResourceReadError

    state = gateway_state(tmp_path)
    incidents = incident_service(state.database)
    for key in ("AIOPS_ALERTMANAGER_WEBHOOK_TOKEN", "ALERTMANAGER_WEBHOOK_SECRET", "AIOPS_ALERTMANAGER_WEBHOOK_SECRET"):
        monkeypatch.delenv(key, raising=False)
    payload = _payload()
    payload["alerts"][0]["labels"].update(cluster="cluster-test", namespace="shop", deployment="checkout")
    body = json.dumps(payload).encode()
    request_id = "a0-" + ingress
    headers = {"X-Request-ID": request_id}
    if ingress == "bearer":
        monkeypatch.setenv("AIOPS_ALERTMANAGER_WEBHOOK_TOKEN", "test-token")
        headers["Authorization"] = "Bearer test-token"
    elif ingress == "hmac":
        monkeypatch.setenv("ALERTMANAGER_WEBHOOK_SECRET", "test-secret")
        headers["X-Signature"] = hmac.new(b"test-secret", body, hashlib.sha256).hexdigest()
    if ingress == "legacy-object":
        result = webhook.process_payload(payload, incidents, request_id=request_id, trusted_ingress=object())
    else:
        status, result = webhook.handle_http_request(body, headers, incidents)
        assert status == 200
    assert result["ok"] is True and result["processed"] == 1 and result["skipped"] == 0
    assert result["request_id"] == request_id
    incident_id = result["incidents"][0]["incident_id"]
    snapshot = incidents.workbench(incident_id, team_ids={state.team_id}, actor_capabilities=["view_incident"])
    assert snapshot is not None and snapshot["incident"]["binding_status"] == "bound"
    assert snapshot["resource_context"]["deployment_target_id"] == state.target_id
    assert snapshot["alert_signals"][0]["firing_webhook_request_id"] == request_id
    investigation_id = snapshot["investigation"]["id"]
    assert snapshot["investigation"]["sequence"] == 1 and snapshot["investigation"]["status"] == "queued"
    with state.database.connect() as conn:
        rows = conn.execute("""SELECT d.ingress_verified,d.target_snapshot_json,d.request_id,q.id,q.investigation_id,q.routing_version
            FROM dsh_investigations d JOIN diagnosis_requests q ON q.id=d.request_id""").fetchall()
        assert len(rows) == 1
        row = rows[0]
        assert row["request_id"] == row["id"] and row["investigation_id"] == investigation_id
        assert row["routing_version"] == "dsh_alert_v1"
        assert json.loads(row["target_snapshot_json"])["deployment_target_id"] == state.target_id
        assert row["ingress_verified"] == 0
    with pytest.raises(ResourceReadError) as denied:
        state.authorization.authorize_alert_read(investigation_id, request_id="a0-denied-read")
    assert denied.value.code == "untrusted_ingress"
