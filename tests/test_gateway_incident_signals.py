"""Incident signal public behavior and real transaction seam regression checks."""

from __future__ import annotations

import itertools
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from apps.aiops_k8s_gateway.connector_identity import ConnectorIdentity
from apps.aiops_k8s_gateway.gateway_db import GatewayDatabase
from apps.aiops_k8s_gateway.incident import AlertSignal, IncidentError, IncidentService
from apps.aiops_k8s_gateway.notification_requests import NotificationOutbox
from apps.aiops_k8s_gateway.resource_catalog import ResourceCatalog
from test_gateway_incidents import _bound_checkout


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def make_service(directory: Path, **options):
    database = GatewayDatabase(directory / "gateway.db")
    team_id, _ = _bound_checkout(database.db_path)
    clock = Clock()
    ids = itertools.count(1)
    incidents = IncidentService(
        database, ResourceCatalog(database), ConnectorIdentity(database), clock=clock,
        id_factory=lambda prefix: f"ar-{prefix}-{next(ids)}",
        stabilization_seconds=30, reopen_seconds=120, **options,
    )
    return database, incidents, clock, team_id


def signal(fingerprint="fp-a", **changes):
    value = AlertSignal(
        fingerprint=fingerprint, alertname="HighErrorRate", status="firing",
        severity="medium", cluster_id="cluster-prod", namespace="payments",
        summary="initial symptom", workload_kind="Deployment", workload_name="checkout-api",
    )
    return replace(value, **changes)


def workbench(incidents, incident_id, team_ids=None):
    return incidents.workbench(incident_id, team_ids=team_ids, actor_capabilities=["view_incident"])


def business_rows(database):
    tables = ("incidents", "alert_signals", "investigations", "diagnosis_requests",
              "investigation_events", "recovery_observations", "notification_requests", "admin_audit")
    with database.connect() as conn:
        return {name: [dict(row) for row in conn.execute(f"SELECT * FROM {name} ORDER BY rowid")]
                for name in tables}


def exercise_public_sequence(database, incidents, clock, team_id):
    results = {}
    results["unknown_recovered"] = incidents.ingest(signal("missing", status="recovered"))
    assert results["unknown_recovered"] == {"accepted": False, "reason": "unknown_fingerprint"}
    first = incidents.ingest(signal(), webhook_request_id="firing-first")
    incident_id = first["incident"]["id"]
    results["created"] = first
    assert first["created"] is True and first["incident"]["signal_count"] == 1
    results["updated"] = incidents.ingest(signal(severity="critical", summary="changed"), webhook_request_id="firing-update")
    assert results["updated"]["incident"]["id"] == incident_id
    assert results["updated"]["incident"]["severity"] == "critical"
    results["workbench"] = workbench(incidents, incident_id, {team_id})
    assert results["workbench"]["alert_signals"][0]["summary"] == "changed"
    results["correlated"] = incidents.ingest(signal("fp-b"), webhook_request_id="firing-b")
    assert results["correlated"]["incident"]["id"] == incident_id
    results["one_recovered"] = incidents.ingest(signal(status="recovered"), webhook_request_id="recovered-a")
    assert results["one_recovered"]["incident"]["lifecycle_state"] == "firing"
    results["all_recovered"] = incidents.ingest(signal("fp-b", status="recovered"), webhook_request_id="recovered-b")
    assert results["all_recovered"]["incident"]["lifecycle_state"] == "stabilizing"
    clock.now += 30
    results["resolved"] = workbench(incidents, incident_id)
    assert results["resolved"]["incident"]["status"] == "resolved"
    results["reopened"] = incidents.ingest(signal(), webhook_request_id="refiring-a")
    assert results["reopened"]["incident"]["lifecycle_state"] == "reopened"
    results["recovered_again"] = incidents.ingest(signal(status="recovered"), webhook_request_id="recovered-again")
    clock.now += 30
    results["resolved_again"] = workbench(incidents, incident_id)
    clock.now += 121
    results["after_window"] = incidents.ingest(signal(), webhook_request_id="next-occurrence")
    assert results["after_window"]["created"] is True
    assert results["after_window"]["incident"]["id"] != incident_id
    results["old_workbench"] = workbench(incidents, incident_id)
    assert results["old_workbench"]["incident"]["signal_count"] == 2
    results["invisible"] = workbench(incidents, incident_id, {"another-team"})
    assert results["invisible"] is None
    results["unbound"] = incidents.ingest(signal("unbound-a", workload_name="unknown"))
    results["unbound_second"] = incidents.ingest(signal("unbound-b", workload_name="unknown"))
    assert results["unbound"]["incident"]["id"] == results["unbound_second"]["incident"]["id"]
    results["isolated"] = [incidents.ingest(signal(fp, workload_name=None, workload_kind=None)) for fp in ("isolate-a", "isolate-b")]
    assert results["isolated"][0]["incident"]["id"] != results["isolated"][1]["incident"]["id"]
    results["errors"] = []
    for changed in (signal(alertname="Conflict"), signal(fingerprint=""), signal(status="invalid"),
                    signal(severity="invalid"), signal(summary="x" * 2001), signal(cluster_id="missing")):
        with pytest.raises(IncidentError) as caught:
            incidents.ingest(changed)
        results["errors"].append({"type": type(caught.value).__name__, "code": caught.value.code, "message": str(caught.value)})
    assert [error["code"] for error in results["errors"]] == [
        "fingerprint_conflict", "invalid_alert_signal", "invalid_alert_signal",
        "invalid_alert_signal", "invalid_alert_signal", "cluster_not_registered",
    ]
    results["list"] = incidents.list_incidents(team_ids=None)
    results["empty_team_list"] = incidents.list_incidents(team_ids=set())
    results["outbox"] = NotificationOutbox(database).list_requests()
    results["rows"] = business_rows(database)
    return results


def test_public_ingest_and_workbench_match_parent(tmp_path):
    exercise_public_sequence(*make_service(tmp_path))


@pytest.mark.parametrize("existing", [False, True])
def test_late_persistence_failure_rolls_back_signal_incident_request_and_outbox(tmp_path, existing):
    database, incidents, _, _ = make_service(tmp_path)
    if existing:
        incidents.ingest(signal())
    before = business_rows(database)
    with database.connect() as conn:
        conn.execute("CREATE TRIGGER ar_late_failure BEFORE INSERT ON notification_requests "
                     "BEGIN SELECT RAISE(ABORT, 'late outbox write failed'); END")
    with pytest.raises(sqlite3.IntegrityError, match="late outbox write failed"):
        incidents.ingest(signal(severity="critical", summary="must roll back"), webhook_request_id="failed-ingress")
    assert business_rows(database) == before
    with database.connect() as conn:
        conn.execute("DROP TRIGGER ar_late_failure")
    result = incidents.ingest(signal(severity="critical", summary="committed"), webhook_request_id="retry-ingress")
    snapshot = workbench(incidents, result["incident"]["id"])
    assert result["created"] is (not existing)
    assert snapshot["alert_signals"][0]["summary"] == "committed"
    assert len(business_rows(database)["diagnosis_requests"]) == 1


def test_cross_source_fingerprint_and_unbound_correlation_are_independent(tmp_path):
    from test_gateway_alert_sources import source_scene, configure, receive, body
    s = source_scene(tmp_path)
    configure(s)
    configure(s, "b")
    a = receive(s)["receipts"][0]
    b = receive(s, source="b")["receipts"][0]
    assert a["incident_id"] == b["incident_id"]
    receive(s, body(status="resolved"))
    snapshot = workbench(s.incidents, a["incident_id"])
    assert sorted(row["status"] for row in snapshot["alert_signals"]) == ["firing", "recovered"]
    assert snapshot["recovery_observation"] is None
    receive(s, body(status="resolved"), source="b")
    assert workbench(s.incidents, a["incident_id"])["incident"]["lifecycle_state"] == "stabilizing"
    s.state.now[0] += 30
    assert workbench(s.incidents, a["incident_id"])["incident"]["status"] == "resolved"
    for name in ("unknown", None):
        aa = receive(s, body(workload=name, fingerprint="unbound-" + str(name)))["receipts"][0]
        bb = receive(s, body(workload=name, fingerprint="unbound-" + str(name)), source="b")["receipts"][0]
        assert aa["incident_id"] != bb["incident_id"]


def test_occurrence_high_water_and_recovered_terminal_reject_late_events(tmp_path):
    from test_gateway_alert_sources import source_scene, configure, receive, body, counts
    import json
    s = source_scene(tmp_path)
    configure(s)
    receipt = receive(s)["receipts"][0]
    receive(s, body(status="resolved"))
    receive(s, body(start="2026-10-26T00:03:00Z"))
    before = counts(s)
    late = receive(s, body(status="resolved", end="2026-10-26T00:02:01Z"))["receipts"][0]
    assert late["disposition"] == "stale"
    snapshot = workbench(s.incidents, receipt["incident_id"])
    assert snapshot["alert_signals"][0]["status"] == "firing"
    assert snapshot["alert_signals"][0]["started_at"] == "2026-10-26T00:03:00.000000Z"
    for key in ("incidents", "alert_signals", "investigations", "diagnosis_requests", "investigation_events", "notification_requests"):
        assert counts(s)[key] == before[key]
    recovered = body(fingerprint="early-resolved", status="resolved")
    assert receive(s, recovered)["receipts"][0]["disposition"] == "unknown_recovered"
    assert receive(s, body(fingerprint="early-resolved"))["receipts"][0]["disposition"] == "terminal"
    assert counts(s)["incidents"] == before["incidents"]
    batch = {"alerts": [json.loads(recovered)["alerts"][0],
                        json.loads(body(fingerprint="early-resolved"))["alerts"][0]]}
    assert [r["disposition"] for r in receive(s, json.dumps(batch).encode())["receipts"]] == ["unknown_recovered", "terminal"]


def test_canonical_replay_returns_original_receipt_without_business_effects(tmp_path):
    from test_gateway_alert_sources import source_scene, configure, receive, body, counts
    import json
    s = source_scene(tmp_path)
    configure(s)
    first = receive(s)
    before = counts(s)
    raw = body(start="2026-10-26T01:00:00+01:00")
    assert receive(s, raw, request_id="different-request")["receipts"] == first["receipts"]
    after = counts(s)
    assert {k: v for k, v in after.items() if k != "alert_source_proofs"} == {
        k: v for k, v in before.items() if k != "alert_source_proofs"}
    changed = json.loads(body())
    changed["alerts"][0]["annotations"]["summary"] = "display changed"
    second = receive(s, json.dumps(changed).encode())["receipts"][0]
    assert second["event_id"] != first["receipts"][0]["event_id"]
    assert counts(s)["investigations"] == 1
    assert workbench(s.incidents, second["incident_id"])["alert_signals"][0]["summary"] == "display changed"


def test_source_batch_audit_failure_rolls_back_all_reception_and_business(tmp_path):
    from test_gateway_alert_sources import source_scene, configure, receive, body, counts
    import json
    s = source_scene(tmp_path)
    configure(s)
    with s.state.database.connect() as conn:
        conn.execute("""CREATE TRIGGER fail_last_receive BEFORE INSERT ON admin_audit
            WHEN NEW.action='alert_source_receive' AND
                 (SELECT count(*) FROM alert_source_events)=2
            BEGIN SELECT RAISE(ABORT,'last receive audit failed'); END""")
    before = counts(s)
    batch = {"alerts": [json.loads(body())["alerts"][0], json.loads(body(fingerprint="second", workload="unknown"))["alerts"][0]]}
    with pytest.raises(sqlite3.IntegrityError, match="last receive audit"):
        receive(s, json.dumps(batch).encode())
    assert counts(s) == before


def test_legacy_partition_and_source_identity_conflicts(tmp_path):
    from aiops.contracts.alert_sources import AlertSourceError
    from test_gateway_alert_sources import source_scene, configure, receive, body, counts
    s = source_scene(tmp_path)
    configure(s)
    s.incidents.ingest(AlertSignal("fp", "HighErrors", "firing", "medium", "cluster-test", "shop",
                                  workload_kind="Deployment", workload_name="checkout"))
    receipt = receive(s)["receipts"][0]
    assert len(workbench(s.incidents, receipt["incident_id"])["alert_signals"]) == 2
    before = counts(s)
    with pytest.raises(AlertSourceError, match="identity changed"):
        receive(s, body(workload="unknown"))
    assert counts(s) == before


@pytest.mark.parametrize("existing", [False, True])
def test_ingest_projection_preserves_original_commit_snapshot(tmp_path, monkeypatch, existing):
    database, incidents, _, _ = make_service(tmp_path)
    if existing:
        incidents.ingest(signal())
    with database.connect() as conn:
        before_name = conn.execute("SELECT display_name FROM clusters WHERE cluster_id='cluster-prod'").fetchone()[0]
    original_connect = sqlite3.connect
    committed = []

    class CommitBoundary(sqlite3.Connection):
        signal_written = False

        def execute(self, sql, *args, **kwargs):
            normalized = " ".join(sql.upper().split())
            if normalized.startswith(("UPDATE ALERT_SIGNALS", "INSERT INTO ALERT_SIGNALS")):
                self.signal_written = True
            return super().execute(sql, *args, **kwargs)

        def commit(self):
            super().commit()
            if self.signal_written:
                self.signal_written = False
                with original_connect(str(database.db_path)) as other:
                    other.execute("UPDATE clusters SET display_name='after-commit' WHERE cluster_id='cluster-prod'")
                other.close()
                committed.append(True)

    def connect(path, *args, **kwargs):
        if str(path) == str(database.db_path):
            kwargs["factory"] = CommitBoundary
        return original_connect(path, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", connect)
    result = incidents.ingest(signal(summary="updated"))
    assert committed == [True]
    # Existing-signal return was projected before commit; new-signal return after commit.
    assert result["incident"]["cluster_name"] == (before_name if existing else "after-commit")
    assert workbench(incidents, result["incident"]["id"])["incident"]["cluster_name"] == "after-commit"


def test_injected_request_persister_keeps_trusted_value_and_transaction(tmp_path):
    from apps.aiops_k8s_gateway.investigation_dispatch import persist_diagnosis_request
    proof = object()
    observations = []

    def persist(conn, *, trusted_ingress, **fields):
        assert trusted_ingress is proof
        assert conn.in_transaction
        persist_diagnosis_request(conn, **fields)
        observations.append(conn.execute("SELECT COUNT(*) FROM investigations").fetchone()[0])

    database, incidents, _, _ = make_service(tmp_path, persist_alert_request_in=persist)
    result = incidents.ingest(signal(), trusted_ingress=proof)
    assert result["accepted"] is True and observations == [1]
    assert len(business_rows(database)["diagnosis_requests"]) == 1
