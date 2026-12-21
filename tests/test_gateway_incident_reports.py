"""T15 Gateway-owned immutable Incident Report behavior."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from aiops.domain.identity import SQLiteIdentityStore
from apps.aiops_k8s_gateway import main as gateway_main  # noqa: F401 - register complete schema
from apps.aiops_k8s_gateway.connector_commands import ConnectorCommands
from apps.aiops_k8s_gateway.connector_enrollments import ConnectorEnrollments
from apps.aiops_k8s_gateway.connector_identity import ConnectorIdentity
from apps.aiops_k8s_gateway.gateway_db import GatewayDatabase
from apps.aiops_k8s_gateway.incident import AlertSignal, IncidentService
from apps.aiops_k8s_gateway.incident_reports import IncidentReportError, IncidentReports
from apps.aiops_k8s_gateway.resource_catalog import DiscoveryObservation, ResourceCatalog
from apps.aiops_k8s_gateway.identity_administration import IdentityAdministration


def _incident(db_path: Path) -> tuple[GatewayDatabase, str, str, str]:
    SQLiteIdentityStore(db_path).close()
    database = GatewayDatabase(db_path)
    enrollments = ConnectorEnrollments(database, credential_factory=lambda: "connector-secret")
    _, user = IdentityAdministration(database).mutate(
        collection="users", target_id=None,
        payload={"username": "reporter", "display_name": "Reporter", "password": "strong-password"},
        actor_id="admin", reason="test", action="users_create", request_id="req-user",
    )
    _, team = IdentityAdministration(database).mutate(
        collection="teams", target_id=None, payload={"name": "Payments", "description": ""},
        actor_id="admin", reason="test", action="teams_create", request_id="req-team",
    )
    _, credential = enrollments.create(
        connector_id="connector-prod", cluster_id="cluster-prod", actor_id="admin",
        reason="test", request_id="req-enroll",
    )
    enrollments.register(
        credential, "connector-prod", "cluster-prod",
        commands=ConnectorCommands(database), request_id="req-register",
    )
    catalog = ResourceCatalog(database)
    [candidate] = catalog.refresh_discovery(
        "cluster-prod",
        [DiscoveryObservation(namespace="payments", workload_kind="Deployment", workload_name="checkout-api")],
    )
    service = catalog.create_service(
        team_id=str(team["id"]), name="Checkout", description="", actor_id="admin",
        reason="test", request_id="req-service",
    )
    catalog.confirm_binding(
        candidate_id=str(candidate["id"]), service_id=str(service["id"]), actor_id="admin",
        reason="test", request_id="req-binding",
    )
    incidents = IncidentService(database, catalog, ConnectorIdentity(database))
    created = incidents.ingest(AlertSignal(
        fingerprint="fp-report", alertname="HighErrorRate", cluster_id="cluster-prod", namespace="payments",
        status="firing", severity="critical", summary="error rate above 10%",
        workload_kind="Deployment", workload_name="checkout-api",
    ), webhook_request_id="firing-report-1")
    incident_id = str(created["incident"]["id"])
    with database.connect() as conn:
        investigation_id = str(conn.execute(
            "SELECT id FROM investigations WHERE incident_id = ?", (incident_id,)
        ).fetchone()[0])
    return database, incident_id, investigation_id, str(user["id"])


def _resolve(database: GatewayDatabase, incident_id: str, investigation_id: str) -> None:
    with database.connect() as conn:
        incident = conn.execute(
            "SELECT evidence_revision, updated_at FROM incidents WHERE id = ?", (incident_id,),
        ).fetchone()
        evidence_revision = int(incident["evidence_revision"]) + 1
        observed_at = float(incident["updated_at"]) + 1
        resolved_at = observed_at + 300
        conn.execute("UPDATE investigations SET status = 'completed', updated_at = updated_at + 1 WHERE id = ?", (investigation_id,))
        conn.execute(
            "UPDATE alert_signals SET status = 'recovered', recovered_webhook_request_id = ?, updated_at = ? WHERE incident_id = ?",
            (f"resolved-report-{evidence_revision}", observed_at, incident_id),
        )
        conn.execute(
            "INSERT INTO recovery_observations (id, incident_id, evidence_revision, observed_at, stabilizes_at, resolved_at, resolved_webhook_request_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                f"recovery-report-{evidence_revision}", incident_id, evidence_revision,
                observed_at, resolved_at, resolved_at, f"resolved-report-{evidence_revision}",
            ),
        )
        conn.execute(
            "UPDATE incidents SET status = 'resolved', lifecycle_state = 'resolved', resolved_at = ?, updated_at = ?, evidence_revision = ?, revision = revision + 1 WHERE id = ?",
            (resolved_at, resolved_at, evidence_revision, incident_id),
        )


def test_report_requires_resolved_incident_and_terminal_investigations(tmp_path: Path) -> None:
    database, incident_id, investigation_id, actor_id = _incident(tmp_path / "gateway.db")
    reports = IncidentReports(database, id_factory=lambda prefix: f"{prefix}-1")

    unavailable = reports.get(incident_id, team_ids=None, actor_id=actor_id)
    assert unavailable == {
        "availability": "not_ready", "not_ready_reason": "Incident must be resolved",
        "draft": None, "publications": [],
    }

    with database.connect() as conn:
        conn.execute(
            "UPDATE incidents SET status = 'resolved', lifecycle_state = 'resolved', resolved_at = updated_at + 1, updated_at = updated_at + 1, revision = revision + 1 WHERE id = ?",
            (incident_id,),
        )
    waiting = reports.get(incident_id, team_ids=None, actor_id=actor_id)
    assert waiting and waiting["not_ready_reason"] == "All Investigations must be terminal"

    with database.connect() as conn:
        conn.execute("UPDATE investigations SET status = 'completed' WHERE id = ?", (investigation_id,))
    blocked = reports.get(incident_id, team_ids=None, actor_id=actor_id)
    assert blocked and blocked["not_ready_reason"] == "Incident requires stable Signal recovery or an exact manual confirmation"
    _resolve(database, incident_id, investigation_id)
    ready = reports.get(incident_id, team_ids=None, actor_id=actor_id)
    assert ready and ready["availability"] == "ready"
    assert ready["draft"]["included_investigation_ids"] == [investigation_id]  # type: ignore[index]


def test_publish_freezes_version_and_reresolve_creates_new_draft(tmp_path: Path) -> None:
    database, incident_id, investigation_id, actor_id = _incident(tmp_path / "gateway.db")
    _resolve(database, incident_id, investigation_id)
    ids = iter(("report-draft-1", "report-version-1", "report-draft-2", "report-version-2"))
    reports = IncidentReports(database, clock=lambda: 2000.0, id_factory=lambda _prefix: next(ids))
    first = reports.get(incident_id, team_ids=None, actor_id=actor_id)
    assert first and first["draft"]["status"] == "draft"  # type: ignore[index]

    narrative = {
        "impact": "Checkout failed for 12 minutes.",
        "root_cause": "A bad Deployment revision saturated workers.",
        "resolution_summary": "Rolled back to revision 41.",
        "follow_up": "Add a rollout saturation alert.",
    }
    updated = reports.update(incident_id, narrative, team_ids=None, actor_id=actor_id)
    published = reports.publish(incident_id, team_ids=None, actor_id=actor_id)
    replay = reports.publish(incident_id, team_ids=None, actor_id=actor_id)
    assert published == replay
    assert published["version"] == 1 and published["narrative"] == narrative
    assert published["facts"] == updated["facts"]
    assert published["facts"]["alert_signals"][0]["firing_webhook_request_id"] == "firing-report-1"
    assert published["facts"]["alert_signals"][0]["recovered_webhook_request_id"] == "resolved-report-1"
    assert published["facts"]["recovery_observations"][0]["resolved_webhook_request_id"] == "resolved-report-1"
    assert published["facts"]["recovery_observations"][0]["stabilizes_at"] - published["facts"]["recovery_observations"][0]["observed_at"] == 300
    assert "html" not in published and "session_id" not in str(published)

    with pytest.raises(IncidentReportError, match="cannot be edited"):
        reports.update(incident_id, narrative, team_ids=None, actor_id=actor_id)
    with database.connect() as conn, pytest.raises(sqlite3.IntegrityError, match="immutable"):
        conn.execute("UPDATE incident_report_publications SET version = 9 WHERE id = ?", (published["id"],))

    with database.connect() as conn:
        conn.execute(
            "UPDATE incidents SET status = 'active', lifecycle_state = 'reopened', resolved_at = NULL, revision = revision + 1 WHERE id = ?",
            (incident_id,),
        )
    _resolve(database, incident_id, investigation_id)
    second = reports.get(incident_id, team_ids=None, actor_id=actor_id)
    assert second and second["draft"]["id"] == "report-draft-2"  # type: ignore[index]
    assert second["draft"]["narrative"] == {field: "" for field in narrative}  # type: ignore[index]
    assert [version["version"] for version in second["publications"]] == [1]  # type: ignore[union-attr]


def test_report_scope_and_narrative_field_boundary(tmp_path: Path) -> None:
    database, incident_id, investigation_id, actor_id = _incident(tmp_path / "gateway.db")
    _resolve(database, incident_id, investigation_id)
    reports = IncidentReports(database)

    assert reports.get(incident_id, team_ids=set(), actor_id=actor_id) is None
    with pytest.raises(IncidentReportError, match="Only Incident Report narrative fields"):
        reports.update(incident_id, {"impact": "edited frozen facts"}, team_ids=None, actor_id=actor_id)
    with database.connect() as conn:
        conn.execute(
            "UPDATE incidents SET binding_status = 'unbound', resource_binding_id = NULL, service_id = NULL, team_id = NULL WHERE id = ?",
            (incident_id,),
        )
    assert reports.get(incident_id, team_ids=set(), actor_id=actor_id) is not None


def test_report_library_projects_scoped_summary_and_latest_version(tmp_path: Path) -> None:
    database, incident_id, investigation_id, actor_id = _incident(tmp_path / "gateway.db")
    ids = iter(("draft-1", "publication-1", "draft-2", "publication-2"))
    reports = IncidentReports(database, clock=lambda: 2_000.0, id_factory=lambda _prefix: next(ids))
    assert reports.list_for_actor(team_ids=None) == []
    _resolve(database, incident_id, investigation_id)

    [draft_summary] = reports.list_for_actor(team_ids=None)
    assert draft_summary["state"] == "draft"
    assert draft_summary["draft"] is None
    assert draft_summary["latest_publication"] is None
    assert "narrative" not in str(draft_summary)
    assert "decision_action_history" not in str(draft_summary)
    reports.get(incident_id, team_ids=None, actor_id=actor_id)
    [persisted_draft] = reports.list_for_actor(team_ids=None)
    assert persisted_draft["draft"]["id"] == "draft-1"  # type: ignore[index]
    reports.publish(incident_id, team_ids=None, actor_id=actor_id)

    with database.connect() as conn:
        conn.execute(
            "UPDATE incidents SET status = 'active', lifecycle_state = 'reopened', "
            "resolved_at = NULL, updated_at = updated_at + 1, revision = revision + 1 WHERE id = ?",
            (incident_id,),
        )
    [reopened] = reports.list_for_actor(team_ids=None)
    assert reopened["state"] == "reopened"
    assert reopened["draft"] is None
    assert reopened["latest_publication"]["version"] == 1  # type: ignore[index]
    assert reports.list_for_actor(team_ids=set()) == []

    _resolve(database, incident_id, investigation_id)
    reports.get(incident_id, team_ids=None, actor_id=actor_id)
    reports.publish(incident_id, team_ids=None, actor_id=actor_id)
    [published] = reports.list_for_actor(team_ids=None)
    assert published["state"] == "published"
    assert published["publication_count"] == 2
    assert published["latest_publication"]["version"] == 2  # type: ignore[index]
    assert published["incident"]["id"] == incident_id  # type: ignore[index]
    assert published["service"]["name"] == "Checkout"  # type: ignore[index]


def test_report_freezes_generic_change_governance_history(tmp_path: Path) -> None:
    database, incident_id, investigation_id, actor_id = _incident(tmp_path / "gateway.db")
    change = {
        "target": {
            "api_version": "apps/v1", "kind": "Deployment", "namespace": "payments",
            "name": "checkout-api", "uid": "uid-1", "resource_version": "41",
        },
        "operation": "patch",
        "payload": [{"op": "test", "path": "/metadata/uid", "value": "uid-1"}],
        "post_checks": [{"type": "workload_rollout"}],
    }
    with database.connect() as conn:
        conn.execute(
            "INSERT INTO change_requests VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("change-1", incident_id, actor_id, "restore availability", "recommendation action-1", "idem-change", 10, 20),
        )
        conn.execute(
            "INSERT INTO change_plan_phases (id, change_request_id, sequence, status, approval_status, orchestration_status, created_at, updated_at) VALUES (?, ?, 1, 'awaiting_approval', 'approved', 'rolled_back', 10, 20)",
            ("phase-1", "change-1"),
        )
        conn.execute(
            "INSERT INTO change_plan_revisions VALUES (?, ?, ?, 1, 'validating', NULL, ?, 11, NULL)",
            ("revision-1", "change-1", "phase-1", json.dumps({"summary": "restart rollout", "changes": [change]})),
        )
        conn.execute(
            "INSERT INTO kubernetes_phase_approvals VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "approval-1", "phase-1", "revision-1", actor_id, '["authority-1"]',
                "idem-approval", "a" * 64, "restore service", "req-approval",
                "rollback_completed", '["apps/v1:Deployment:payments/checkout-api"]',
                json.dumps([{"canonical_change": change, "inverse_change": change}]), 30, 21, 40,
            ),
        )
        conn.execute(
            "INSERT INTO kubernetes_change_executions (id, change_request_id, phase_id, revision_id, approval_id, connector_id, cluster_id, actor_id, reason, request_id, idempotency_key, request_hash, execution_timeout_seconds, rollback_policy, status, result_json, created_at, started_at, completed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 300, 'rollback_completed', 'rolled_back', ?, 22, 23, 26)",
            (
                "execution-1", "change-1", "phase-1", "revision-1", "approval-1",
                "connector-prod", "cluster-prod", actor_id, "restore", "req-execution",
                "idem-execution", "b" * 64,
                json.dumps({"status": "failed", "stdout": "raw secret", "stderr": "raw error"}),
            ),
        )
        conn.execute(
            "INSERT INTO kubernetes_change_execution_steps (id, execution_id, ordinal, direction, source_step_id, command_id, change_hash, change_json, inverse_change_json, status, result_json, created_at, started_at, completed_at) VALUES (?, ?, 1, 'forward', NULL, ?, ?, ?, ?, 'failed', ?, 22, 23, 24)",
            ("step-forward", "execution-1", "command-forward", "c" * 64, json.dumps(change), json.dumps(change), json.dumps({"status": "failed", "stdout": "raw step"})),
        )
        conn.execute(
            "INSERT INTO kubernetes_change_execution_steps (id, execution_id, ordinal, direction, source_step_id, command_id, change_hash, change_json, inverse_change_json, status, result_json, created_at, started_at, completed_at) VALUES (?, ?, 1, 'rollback', ?, ?, ?, ?, NULL, 'rolled_back', ?, 24, 25, 26)",
            ("step-rollback", "execution-1", "step-forward", "command-rollback", "d" * 64, json.dumps(change), json.dumps({"status": "succeeded", "stdout": "raw rollback"})),
        )
        conn.execute(
            "INSERT INTO connector_commands (id, connector_id, cluster_id, namespace, action, parameters_json, status, result_json, created_at, updated_at) VALUES (?, ?, ?, ?, 'reconcile_kubernetes_change', '{}', 'succeeded', '{}', 27, 27)",
            ("command-observation", "connector-prod", "cluster-prod", "payments"),
        )
        conn.execute(
            "INSERT INTO kubernetes_change_reconciliations (id, execution_id, step_id, mutation_command_id, observation_command_id, classification, state, evidence_json, evidence_sha256, observed_at, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'effect_observed', 'observed', ?, ?, 27, 27, 27)",
            ("reconciliation-1", "execution-1", "step-forward", "command-forward", "command-observation", json.dumps({"post_checks_passed": True}), "e" * 64),
        )
        conn.execute(
            "INSERT INTO change_request_events (change_request_id, type, actor_id, payload_json, created_at) VALUES (?, 'change_request.rollback_finished', NULL, ?, 26)",
            ("change-1", json.dumps({"phase_id": "phase-1", "outcome": "rolled_back"})),
        )
    _resolve(database, incident_id, investigation_id)

    report = IncidentReports(database).get(incident_id, team_ids=None, actor_id=actor_id)
    history = report["draft"]["decision_action_history"]  # type: ignore[index]
    [request] = history["change_requests"]
    [phase] = request["phases"]

    assert phase["approval"]["id"] == "approval-1"
    assert phase["execution"]["status"] == "rolled_back"
    assert [step["direction"] for step in phase["execution"]["steps"]] == ["forward", "rollback"]
    assert phase["execution"]["reconciliations"][0]["classification"] == "effect_observed"
    assert "raw secret" not in json.dumps(report)
    assert "raw step" not in json.dumps(report)


def test_report_consumes_dsh_result_and_keeps_frozen_governance(tmp_path, monkeypatch):
    from dsh_investigation_fixtures import ingest
    from test_gateway_dsh_investigation_cutover import setup_evidence

    from apps.aiops_k8s_gateway.investigation_events import InvestigationEvents

    state, incidents, core, runtime = setup_evidence(tmp_path)
    incident_id, investigation_id = ingest(incidents, monkeypatch)
    actor_id = state.users["alice"]
    events = InvestigationEvents(state.database, clock=lambda: state.now[0])
    events.submit_human_input(investigation_id, kind="assertion", content="用户上下文不是Evidence或批准",
                              actor_id=actor_id, idempotency_key="report-context")
    assert core.reconcile_due() == 1
    analysis = core.analysis(state.session(), investigation_id, request_id="report-result")
    assert analysis["result_projected"] and len(runtime.inputs) == 1
    workbench = incidents.workbench(incident_id, team_ids=None, actor_capabilities=[])
    assert workbench["judgment"]["evidence_gate_status"] == "incomplete"
    assert workbench["evidence_steps"] and workbench["recommended_actions"]
    history = events.list(investigation_id)
    with state.database.connect() as conn:
        request = dict(conn.execute("SELECT * FROM diagnosis_requests").fetchone())
        assert request["routing_version"] == "dsh_alert_v1" and request["result_hash"]
        assert request["outcome"] == "partial"
        input_row = tuple(conn.execute("SELECT * FROM dsh_investigation_inputs").fetchone())
    # This fixture records local recovery only; it is no real-cluster recovery proof.
    _resolve(state.database, incident_id, investigation_id)
    reports = IncidentReports(state.database, clock=lambda: state.now[0])
    draft = reports.get(incident_id, team_ids=None, actor_id=actor_id)["draft"]
    assert draft["included_investigation_ids"] == [investigation_id]
    assert draft["decision_action_history"]["judgments"][0]["summary"] == workbench["judgment"]["summary"]
    assert draft["decision_action_history"]["judgments"][0]["evidence_gate_status"] == "incomplete"
    assert {step["id"] for step in draft["facts"]["evidence_steps"]} == {step["id"] for step in workbench["evidence_steps"]}
    assert {action["id"] for action in draft["decision_action_history"]["recommended_actions"]} == {
        action["id"] for action in workbench["recommended_actions"]}
    assert draft["evidence_references"]
    publication = reports.publish(incident_id, team_ids=None, actor_id=actor_id)
    assert reports.publish(incident_id, team_ids=None, actor_id=actor_id) == publication
    assert publication["facts"] == draft["facts"]
    assert publication["decision_action_history"] == draft["decision_action_history"]
    assert events.list(investigation_id) == history
    with state.database.connect() as conn:
        assert dict(conn.execute("SELECT * FROM diagnosis_requests").fetchone()) == request
        assert tuple(conn.execute("SELECT * FROM dsh_investigation_inputs").fetchone()) == input_row
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert len(runtime.inputs) == 1


def test_report_survives_investigation_retirement_upgrade(tmp_path, monkeypatch):
    from dsh_investigation_fixtures import ingest
    from test_diagnosis_retirement import (
        before_retirement,
        retirement_predecessors,
        retirement_seed,
        retirement_snapshot,
    )
    from test_gateway_dsh_investigation_cutover import setup_evidence

    from apps.aiops_k8s_gateway.investigation_dispatch import InvestigationDispatch
    from apps.aiops_k8s_gateway.investigation_events import InvestigationEvents

    with before_retirement(monkeypatch):
        state, incidents, core, runtime = setup_evidence(tmp_path)
        incident_id, investigation_id = ingest(incidents, monkeypatch)
        actor_id = state.users["alice"]
        events = InvestigationEvents(state.database, clock=lambda: state.now[0])
        events.submit_human_input(investigation_id, kind="assertion", content="保留用户上下文，不是批准或Evidence",
                                  actor_id=actor_id, idempotency_key="retirement-context")
        assert core.reconcile_due() == 1
        assert core.analysis(state.session(), investigation_id, request_id="before-upgrade")["result_projected"]
        workbench = incidents.workbench(incident_id, team_ids=None, actor_capabilities=[])
        assert workbench["judgment"]["evidence_gate_status"] == "incomplete"
        assert workbench["evidence_steps"] and workbench["recommended_actions"]
        with state.database.connect() as conn:
            retirement_predecessors(conn)
            retirement_seed(conn, "report-safe")
            # Structural historical governance fixture, not current approval,
            # authorization, complete Gate or real mutation evidence.
            conn.execute("INSERT INTO change_requests (id,incident_id,actor_id,desired_outcome,context,idempotency_key, "
                         "created_at,updated_at,planning_engine) VALUES ('history-change',?,?, 'restore', 'history', "
                         "'history-change',10,20,'legacy_v1')", (incident_id, actor_id))
            conn.execute("INSERT INTO change_plan_phases (id,change_request_id,sequence,status,approval_status, "
                         "orchestration_status,created_at,updated_at) VALUES ('history-phase','history-change',1, "
                         "'awaiting_approval','approved','rolled_back',10,20)")
            conn.execute("INSERT INTO change_plan_revisions (id,change_request_id,phase_id,revision,status,plan_json,created_at) "
                         "VALUES ('history-revision','history-change','history-phase',1,'validating',?,11)",
                         (json.dumps({"summary": "historical plan", "changes": []}),))
            conn.execute("INSERT INTO kubernetes_phase_approvals (id,phase_id,revision_id,approver_id,authority_ids_json, "
                         "idempotency_key,request_hash,reason,request_id,rollback_policy,target_confirmations_json, "
                         "frozen_changes_json,dry_run_expires_at,approved_at,start_expires_at) VALUES "
                         "('history-approval','history-phase','history-revision',?,'[\"historical-authority\"]', "
                         "'history-approval',?,'historical approval','history-approval','rollback_completed','[]','[]',30,21,40)",
                         (actor_id, "a" * 64))
            conn.execute("INSERT INTO kubernetes_change_executions (id,change_request_id,phase_id,revision_id,approval_id, "
                         "connector_id,cluster_id,actor_id,reason,request_id,idempotency_key,request_hash, "
                         "execution_timeout_seconds,rollback_policy,status,result_json,created_at,started_at,completed_at) "
                         "VALUES ('history-execution','history-change','history-phase','history-revision','history-approval', "
                         "'connector-test','cluster-test',?,'historical','history-execution','history-execution',?,300, "
                         "'rollback_completed','rolled_back','{}',22,23,26)", (actor_id, "b" * 64))
            conn.execute("INSERT INTO change_request_events (change_request_id,type,actor_id,payload_json,created_at) "
                         "VALUES ('history-change','change_request.rollback_finished',?,'{}',26)", (actor_id,))
            conn.execute("INSERT INTO kubernetes_phase_approval_audit (change_request_id,phase_id,actor_id,result,reason, "
                         "request_id,created_at) VALUES ('history-change','history-phase',?,'approved','historical', "
                         "'history-audit',21)", (actor_id,))
        _resolve(state.database, incident_id, investigation_id)
        reports = IncidentReports(state.database, clock=lambda: state.now[0])
        draft = reports.get(incident_id, team_ids=None, actor_id=actor_id)["draft"]
        publication = reports.publish(incident_id, team_ids=None, actor_id=actor_id)
        assert publication["facts"] == draft["facts"]
        assert publication["decision_action_history"] == draft["decision_action_history"]
        phase = publication["decision_action_history"]["change_requests"][0]["phases"][0]
        assert phase["approval"]["id"] == "history-approval"
        assert phase["execution"]["id"] == "history-execution" and phase["execution"]["status"] == "rolled_back"
        assert publication["decision_action_history"]["judgments"][0]["evidence_gate_status"] == "incomplete"
        assert publication["evidence_references"]
        assert {step["id"] for step in publication["facts"]["evidence_steps"]} == {
            step["id"] for step in workbench["evidence_steps"]}
        before_report = reports.get(incident_id, team_ids=None, actor_id=actor_id)
        history = events.list(investigation_id)
        dispatch = InvestigationDispatch(state.database, clock=lambda: state.now[0])
        dispatch_metrics = dispatch.metrics()
        with state.database.connect() as conn:
            before = retirement_snapshot(conn)
            dsh_request = dict(conn.execute("SELECT * FROM diagnosis_requests WHERE investigation_id=?",
                                           (investigation_id,)).fetchone())
            assert dsh_request["routing_version"] == "dsh_alert_v1" and dsh_request["outcome"] == "partial"
            assert dsh_request["result_hash"]
    # First public Report read applies the real pending migration.
    after_report = reports.get(incident_id, team_ids=None, actor_id=actor_id)
    assert after_report == before_report
    assert after_report["publications"] == [publication]
    assert reports.publish(incident_id, team_ids=None, actor_id=actor_id) == publication
    assert events.list(investigation_id) == history
    # The only pending row was the retired unsent request, so its metric exits;
    # all dsh result/input state and Report facts are preserved.
    assert "aiops_gateway_diagnosis_requests 1\n" in dispatch_metrics
    assert "aiops_gateway_diagnosis_requests 0\n" in dispatch.metrics()
    with state.database.connect() as conn:
        after = retirement_snapshot(conn)
        before["diagnosis_requests"] = [row for row in before["diagnosis_requests"] if row[0] != "request-report-safe"]
        before["schema_migrations"] = after["schema_migrations"]
        assert after == before
        assert dict(conn.execute("SELECT * FROM diagnosis_requests WHERE investigation_id=?", (investigation_id,)).fetchone()) == dsh_request
        assert conn.execute("SELECT planning_engine FROM change_requests WHERE id='history-change'").fetchone()[0] == "legacy_v1"
        assert conn.execute("SELECT count(*) FROM schema_migrations WHERE version=99").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert len(runtime.inputs) == 1
