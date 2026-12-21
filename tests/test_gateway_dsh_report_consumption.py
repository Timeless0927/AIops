"""Current dsh -> Report consumption; only external runtime/Connector I/O is controlled."""

import base64
import hashlib
import json
from datetime import UTC, datetime
from functools import partial

import pytest
from change_planning_fixtures import Runtime as PlanningRuntime
from change_planning_fixtures import draft
from dsh_gateway_fixtures import gateway_state
from dsh_investigation_fixtures import (
    Runtime,
    change_answer,
    configure_source,
    current_view,
    ingest,
)

from aiops.contracts.connector_journal import terminal_journal_evidence
from aiops.contracts.dsh import canonical_json
from apps.aiops_k8s_gateway import main as _migrations  # noqa: F401
from apps.aiops_k8s_gateway.change_plan_phases import ChangePlanPhases
from apps.aiops_k8s_gateway.change_planning_access import ChangePlanningAccess
from apps.aiops_k8s_gateway.change_requests import ChangeRequests
from apps.aiops_k8s_gateway.connector_identity import ConnectorIdentity
from apps.aiops_k8s_gateway.dsh_change_planning import DshChangePlanning
from apps.aiops_k8s_gateway.dsh_investigations import DshInvestigations
from apps.aiops_k8s_gateway.identity_administration import IdentityAdministration
from apps.aiops_k8s_gateway.incident import IncidentService
from apps.aiops_k8s_gateway.incident_reports import IncidentReportError, IncidentReports
from apps.aiops_k8s_gateway.investigation_events import InvestigationEvents
from apps.aiops_k8s_gateway.investigation_evidence import InvestigationEvidenceSink
from apps.aiops_k8s_gateway.investigation_routing import persist_alert_request_in
from apps.aiops_k8s_gateway.kubernetes_change_authorities import (
    KubernetesChangeAuthorities,
)
from apps.aiops_k8s_gateway.kubernetes_change_executions import (
    KubernetesChangeExecutions,
)
from apps.aiops_k8s_gateway.kubernetes_change_validation import (
    KubernetesChangeValidation,
)
from apps.aiops_k8s_gateway.kubernetes_phase_approvals import KubernetesPhaseApprovals
from apps.aiops_k8s_gateway.resource_reads import ResourceReads
from apps.aiops_k8s_gateway.secure_inputs import SecureInputs


def _model_status(runtime, _request_id):
    return {"readiness": "ready", "configuration_revision": runtime.revision,
            "runtime": {"state": "ready", "active_model_revision": runtime.revision,
                        "runtime_epoch": runtime.epoch}}


def _scene(tmp_path, monkeypatch):
    state = gateway_state(tmp_path, capabilities=["validate", "execute"])
    sources = configure_source(state, tmp_path)
    incidents = IncidentService(state.database, state.catalog, ConnectorIdentity(state.database),
        clock=lambda: state.now[0], persist_alert_request_in=persist_alert_request_in, alert_sources=sources)
    incidents.test_sources = sources
    runtime = Runtime()
    state.reads = ResourceReads(state.database, state.authorization, state.commands,
        clock=lambda: state.now[0], wait_for_result=state.finish_read,
        acquisition_sink=InvestigationEvidenceSink(DshInvestigations.evidence_context_in))
    core = DshInvestigations(state.database, state.reads, runtime, lambda: runtime.digest,
        authorization=state.authorization, process_epoch="report-test", clock=lambda: state.now[0],
        model_status=partial(_model_status, runtime), automatic_investigation_enabled=True)
    incident_id, investigation_id = ingest(incidents, monkeypatch)
    return state, incidents, core, runtime, incident_id, investigation_id


def _recover(state, incidents, incident_id):
    """Authenticate the actual signal's recovery; no business-table writes."""
    state.now[0] += 1
    ended = datetime.fromtimestamp(state.now[0], UTC).isoformat()
    body = {"alerts": [{"status": "resolved", "fingerprint": "signal-1",
        "startsAt": "2026-10-26T00:00:00Z", "endsAt": ended,
        "labels": {"alertname": "DeploymentUnavailable", "severity": "warning",
                   "cluster": "cluster-test", "namespace": "shop", "deployment": "checkout"},
        "annotations": {"summary": "恢复观察"}}]}
    verified = incidents.test_sources.authenticate("test-source", json.dumps(body).encode(),
        {"Authorization": "Bearer fake-dsh-investigation-only-secret"}, "report-recovery")
    received = incidents.ingest_source(verified.signals, verified_ingress=verified, request_id=verified.request_id)
    assert received["receipts"][0]["incident_id"] == incident_id
    assert incidents.workbench(incident_id, team_ids={state.team_id}, actor_capabilities=[])[
        "recovery_observation"]["status"] == "stabilizing"


def _heartbeat(state):
    state.enrollments.heartbeat("connector-test-secret", "connector-test", "cluster-test",
        status="online", failure_summary="", request_id="report-heartbeat")


def _snapshot(state):
    """Observe source facts, including nonempty governance, across Report operations."""
    tables = ("incidents", "investigations", "diagnosis_requests", "dsh_investigations",
        "dsh_investigation_inputs", "investigation_events", "evidence_steps", "investigation_judgments",
        "recommended_actions", "recovery_observations", "connector_commands", "change_requests",
        "change_plan_phases", "change_plan_revisions", "change_request_events", "kubernetes_phase_approvals",
        "kubernetes_phase_approval_audit", "kubernetes_execution_grants", "kubernetes_change_executions",
        "kubernetes_change_execution_steps", "admin_audit")
    with state.database.connect() as conn:
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        return {table: [tuple(row) for row in conn.execute(f'SELECT * FROM "{table}" ORDER BY rowid')]
                for table in tables}


def _dry_run(change):
    """Deterministic Connector validation response, accepted by the real validator."""
    canonical = {**change, "target": {**change["target"], "uid": "uid-checkout", "resource_version": "41"},
        "payload": [{"op": "test", "path": "/metadata/uid", "value": "uid-checkout"},
                    {"op": "test", "path": "/metadata/resourceVersion", "value": "41"},
                    {"op": "test", "path": "/spec/replicas", "value": 2}, *change["payload"]]}
    diff = [{"op": "replace", "path": "/spec/replicas", "before": 2, "after": 3}]
    digest = hashlib.sha256(canonical_json({"canonical_change": canonical, "diff": diff})).hexdigest()
    return {"discovery": {"api_version": "apps/v1", "kind": "Deployment", "resource": "deployments",
                          "namespaced": True, "verbs": ["get", "patch"]},
            "live": {"exists": True, "uid": "uid-checkout", "resource_version": "41"},
            "canonical_change": canonical, "dry_run": {"diff": diff, "hash": digest}}


def _governed_history(state, incidents, incident_id, tmp_path):
    """One human Generic Change through real owners, separate from the incomplete RA."""
    clock = lambda: state.now[0]
    actor_id = state.users["alice"]
    authorities = KubernetesChangeAuthorities(state.database, user_active_in=IdentityAdministration.user_active_in,
        enrollments=state.enrollments, catalog=state.catalog, clock=clock)
    authority = authorities.create(user_id=actor_id, environment="prod", scope_type="cluster",
        scope={"cluster_id": "cluster-test"}, actor_id=state.users["admin"], reason="report fixture",
        request_id="report-authority")
    key_path = tmp_path / "secure.key"
    key_path.write_bytes(base64.urlsafe_b64encode(b"k" * 32))
    secure = SecureInputs(state.database, key_path=key_path, clock=clock)
    validation = KubernetesChangeValidation(commands=state.commands, enrollments=state.enrollments, secure_inputs=secure)
    approvals = KubernetesPhaseApprovals(state.database, enrollments=state.enrollments, authorities=authorities,
        phases=ChangePlanPhases(), validation=validation, clock=clock)
    access = ChangePlanningAccess(incidents, authorities, secure, clock=clock)
    changes = ChangeRequests(state.database, validation=validation, clock=clock,
        planning_actions_in=partial(access.allowed_actions_in, expired_retry_eligible=approvals.expired_retry_eligible_in))
    runtime = PlanningRuntime()
    runtime.result = draft()
    planner = DshChangePlanning(state.database, changes, access, runtime, lambda: runtime.digest,
        model_status=partial(_model_status, runtime), process_epoch="report-planning",
        expired_retry_eligible=approvals.expired_retry_eligible_in, clock=clock)
    created, request_id, _ = planner.submit(state.session(), "submit", {
        "desired_outcome": "Adjust checkout capacity", "context": "Explicit human change; not an approved RA",
        "idempotency_key": "report-plan"}, incident_id=incident_id, request_id="report-plan")
    assert created
    planner.reconcile_due()
    command = state.commands.poll("connector-test", "cluster-test", 0)
    assert command and command["action"] == "validate_kubernetes_change"
    state.commands.start(command["id"], "connector-test", "cluster-test", command["lease_id"])
    checked = _dry_run(runtime.result["plan"]["changes"][0])
    state.commands.submit_result(command["id"], "connector-test", "cluster-test", command["lease_id"],
        {"status": "succeeded", "stdout": json.dumps(checked), "stderr": "", "exit_code": 0,
         "truncated": False, "error_code": None, "error_message": None},
        request_id="report-validation", result_handler=changes.record_validation_result_in)
    review = approvals.review(request_id, actor_id=actor_id)
    approved = approvals.approve(request_id, actor_id=actor_id, revision_id=review["revision_id"],
        dry_run_hashes=[item["dry_run_hash"] for item in review["changes"]],
        target_confirmations=[item["target_confirmation"] for item in review["changes"]],
        rollback_policy="stop_only", reason="Explicitly approve bounded capacity adjustment",
        idempotency_key="report-approval", request_id="report-approval")
    approval = approved["approval"]
    assert approval["authority_ids"] == [authority["id"]]
    assert approval["frozen_changes"][0]["dry_run_hash"] == checked["dry_run"]["hash"]
    # Only this synthetic Cluster is enabled, through its real configuration owner.
    state.enrollments.update_cluster("cluster-test", payload={"mutation_enabled": True},
        actor_id=state.users["admin"], reason="Synthetic Connector execution fixture only",
        request_id="report-test-policy")
    executions = KubernetesChangeExecutions(state.database, approvals=approvals, enrollments=state.enrollments,
        commands=state.commands, secure_inputs=secure, clock=clock)
    started = executions.start(request_id, phase_id=review["phase_id"], actor_id=actor_id,
        reason="Execute explicitly approved change", idempotency_key="report-execution", request_id="report-execution")
    command = executions.dispatch_next("connector-test", "cluster-test", request_id="report-dispatch")
    assert command and command["parameters"]["grant"]["approval_id"] == approval["id"]
    state.commands.start(command["id"], "connector-test", "cluster-test", command["lease_id"],
        start_handler=executions.record_started_in)
    result = {"status": "succeeded", "stdout": "private connector stdout", "stderr": "", "exit_code": 0,
        "truncated": False, "error_code": None, "error_message": None,
        "execution": {"operation": "patch", "target": {"exists": True, "uid": "uid-checkout", "resource_version": "42"},
                      "post_checks": [{"type": "workload_rollout", "status": "succeeded"}]}}
    state.commands.submit_result(command["id"], "connector-test", "cluster-test", command["lease_id"], result,
        journal_evidence=terminal_journal_evidence(command["id"], result, recorded_at=state.now[0]),
        request_id="report-terminal", result_handler=executions.record_result_in)
    terminal = executions.for_phase(review["phase_id"])
    assert terminal["status"] == "succeeded" and terminal["id"] == started["id"]
    assert approvals.audit_history(request_id)
    return request_id, approval, terminal, runtime


def test_current_dsh_result_freezes_report_and_owner_governance(tmp_path, monkeypatch):
    state, incidents, core, runtime, incident_id, inv = _scene(tmp_path, monkeypatch)
    actor_id = state.users["alice"]
    events = InvestigationEvents(state.database, clock=lambda: state.now[0])
    events.submit_human_input(inv, kind="assertion", content="用户上下文不是Evidence或批准", actor_id=actor_id,
        idempotency_key="report-context")
    assert core.reconcile_due() == 1
    analysis = core.analysis(state.session(), inv, request_id="report-result")
    assert analysis["result_projected"] and analysis["latest_submission"]["publication"] == "published"
    workbench = incidents.workbench(incident_id, team_ids={state.team_id}, actor_capabilities=[])
    assert workbench["investigation"]["status"] == "completed"
    assert workbench["judgment"]["evidence_gate_status"] == "incomplete"
    assert workbench["recommended_actions"][0]["gate"]["status"] == "incomplete"
    request_id, approval, execution, planning_runtime = _governed_history(state, incidents, incident_id, tmp_path)
    assert len(planning_runtime.calls) == 1
    _recover(state, incidents, incident_id)
    reports = IncidentReports(state.database, clock=lambda: state.now[0])
    arguments = {"team_ids": {state.team_id}, "actor_id": actor_id}
    state.now[0] += 299
    assert incidents.reconcile_due() == 0
    assert reports.get(incident_id, **arguments)["availability"] == "not_ready"
    with pytest.raises(IncidentReportError) as waiting:
        reports.publish(incident_id, **arguments)
    assert waiting.value.code == "report_not_ready"
    state.now[0] += 1
    assert incidents.reconcile_due() == 1
    _heartbeat(state)
    history = events.list(inv)
    before = _snapshot(state)
    draft_report = reports.get(incident_id, **arguments)["draft"]
    assert draft_report["included_investigation_ids"] == [inv]
    assert draft_report["facts"]["investigations"][0]["status"] == "completed"
    frozen = draft_report["decision_action_history"]
    assert frozen["judgments"][0]["summary"] == workbench["judgment"]["summary"]
    assert frozen["judgments"][0]["evidence_gate_status"] == "incomplete"
    assert {step["id"] for step in draft_report["facts"]["evidence_steps"]} == {
        step["id"] for step in workbench["evidence_steps"]}
    assert set(draft_report["evidence_references"]) == {
        ref for step in workbench["evidence_steps"] for ref in step["evidence_references"]}
    assert {action["id"] for action in frozen["recommended_actions"]} == {
        action["id"] for action in workbench["recommended_actions"]}
    assert all(action["stale"] and action["gate_status"] == "incomplete" for action in frozen["recommended_actions"])
    [change] = frozen["change_requests"]
    assert change["id"] == request_id
    [phase] = change["phases"]
    assert phase["approval"]["id"] == approval["id"]
    assert phase["approval"]["authority_ids"] == approval["authority_ids"]
    assert phase["approval"]["frozen_changes"] == approval["frozen_changes"]
    assert phase["execution"]["id"] == execution["id"] and phase["execution"]["status"] == "succeeded"
    assert phase["execution"]["steps"][0]["command_id"] == execution["steps"][0]["command_id"]
    assert "private connector stdout" not in json.dumps(draft_report)
    narrative = {"impact": "Checkout副本不足", "root_cause": "尚需补充metrics/logs",
                 "resolution_summary": "告警恢复，记录已批准的独立变更", "follow_up": "补充证据"}
    updated = reports.update(incident_id, narrative, **arguments)
    assert updated["facts"] == draft_report["facts"] and updated["decision_action_history"] == frozen
    with pytest.raises(IncidentReportError) as invalid:
        reports.update(incident_id, {**narrative, "facts": {}}, **arguments)
    assert invalid.value.code == "invalid_report"
    assert reports.get(incident_id, team_ids=set(), actor_id=actor_id) is None
    publication = reports.publish(incident_id, **arguments)
    assert reports.publish(incident_id, **arguments) == publication
    assert publication["facts"] == draft_report["facts"] and publication["decision_action_history"] == frozen
    assert publication["narrative"] == narrative and publication["version"] == 1
    assert reports.get(incident_id, **arguments)["publications"] == [publication]
    with pytest.raises(IncidentReportError) as published:
        reports.update(incident_id, narrative, **arguments)
    assert published.value.code == "report_published"
    assert events.list(inv) == history
    assert _snapshot(state) == before
    assert len(runtime.inputs) == len(planning_runtime.calls) == 1


@pytest.mark.parametrize("failure", ["invalid_output", "unknown_terminal"])
def test_unpublished_dsh_result_is_not_promoted_into_report(tmp_path, monkeypatch, failure):
    state, incidents, core, runtime, incident_id, inv = _scene(tmp_path, monkeypatch)
    assert core.reconcile_due() == 1
    if failure == "invalid_output":
        change_answer(runtime, lambda value: value.update(approval_required=True))
    else:
        first = core.analysis(state.session(), inv, request_id="prior-published")
        assert first["result_projected"]
        prior = incidents.workbench(incident_id, team_ids={state.team_id}, actor_capabilities=[])
        core.submit_input(state.session(), inv, {"action": "continue", "content": "解释原快照",
            "idempotency_key": "later-unknown", "expected_cursor": first["cursor"]}, request_id="later-input")
        change_answer(runtime, lambda value: value.update(summary="unpublished later answer"))
        current_view(runtime)["input_operation_id"] = "another-input"
    analysis = core.analysis(state.session(), inv, request_id="untrusted-result")
    assert not analysis["result_projected"]
    assert analysis["error_code"] == ("invalid_output" if failure == "invalid_output" else "dispatch_uncertain")
    assert analysis["execution"] == ("failed" if failure == "invalid_output" else "unknown")
    _recover(state, incidents, incident_id)
    state.now[0] += 300
    assert incidents.reconcile_due() == 1
    _heartbeat(state)
    reports = IncidentReports(state.database, clock=lambda: state.now[0])
    arguments = {"team_ids": {state.team_id}, "actor_id": state.users["alice"]}
    before = _snapshot(state)
    for _ in range(2):
        view = reports.get(incident_id, **arguments)
        # Report eligibility follows business lifecycle, not the input admission label.
        # Unknown stops new work; it does not erase previously published facts.
        assert view["availability"] == "ready"
        frozen = view["draft"]
        assert frozen["facts"]["investigations"][0]["status"] == "failed"
        assert frozen["facts"]["evidence_steps"] and frozen["evidence_references"]
        if failure == "invalid_output":
            assert frozen["decision_action_history"] == {"judgments": [], "recommended_actions": [], "change_requests": []}
        else:
            historical = frozen["decision_action_history"]
            assert historical["judgments"][0]["summary"] == prior["judgment"]["summary"]
            assert {action["id"] for action in historical["recommended_actions"]} == {
                action["id"] for action in prior["recommended_actions"]}
            assert "unpublished later answer" not in json.dumps(frozen)
        assert reports.publish(incident_id, **arguments)["decision_action_history"] == frozen["decision_action_history"]
    assert _snapshot(state) == before
    stable = core.analysis(state.session(), inv, request_id="still-unpublished")
    assert not stable["result_projected"] and stable["error_code"] == analysis["error_code"]
    assert len(runtime.inputs) == (1 if failure == "invalid_output" else 2)
    with state.database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM investigation_events WHERE event_type='diagnosis.output'").fetchone()[0] == (
            0 if failure == "invalid_output" else 1)
        if failure == "unknown_terminal":
            assert DshInvestigations.has_unresolved_in(conn, incident_id)
        assert conn.execute("SELECT count(*) FROM kubernetes_phase_approvals").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM kubernetes_change_executions").fetchone()[0] == 0
