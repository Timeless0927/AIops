"""Ingress proofs, exact scope, authorization, restart and migration counterexamples."""

import json

import pytest

from apps.aiops_k8s_gateway.alertmanager_webhook import handle_http_request
from apps.aiops_k8s_gateway.connector_identity import ConnectorIdentity
from apps.aiops_k8s_gateway.dsh_investigations import DshInvestigations, DshInvestigationError
from apps.aiops_k8s_gateway.incident import AlertSignal, IncidentService, IncidentError
from apps.aiops_k8s_gateway.investigation_events import InvestigationEvents, InvestigationEventError
from apps.aiops_k8s_gateway.resource_reads import ResourceReads
from dsh_investigation_fixtures import setup, ingest, query_count, current_view


@pytest.mark.parametrize("credential", ["unconfigured", "missing", "wrong"])
def test_only_real_credential_verification_can_authorize_automation(tmp_path, monkeypatch, credential):
    state, incidents, core, runtime = setup(tmp_path)
    if credential == "unconfigured":
        _, investigation_id = ingest(incidents, monkeypatch, authenticated=False,
                                     labels={"actor": "system:alert_automation", "trusted_ingress": "true", "team": state.team_id})
        core.reconcile_due()
        view = core.analysis(state.session(), investigation_id, request_id="get")
        assert view["error_code"] == "untrusted_ingress"
    else:
        monkeypatch.setenv("AIOPS_ALERTMANAGER_WEBHOOK_TOKEN", "real-secret")
        body = {"actor": "system:alert_automation", "trusted_ingress": True, "alerts": [{
            "fingerprint": "forged", "status": "firing", "labels": {"cluster": "cluster-test", "namespace": "shop",
            "deployment": "checkout", "alertname": "Forged", "actor": "system:alert_automation"}}]}
        headers = {} if credential == "missing" else {"Authorization": "Bearer incorrect"}
        assert handle_http_request(json.dumps(body).encode(), headers, incidents)[0] == 401
        core.reconcile_due()
    assert query_count(state) == len(runtime.inputs) == 0


@pytest.mark.parametrize("change", ["namespace", "unknown_target", "deleted", "binding_revision", "team_inactive", "service_inactive"])
def test_authenticated_labels_do_not_expand_exact_live_catalog_scope(tmp_path, monkeypatch, change):
    state, incidents, core, runtime = setup(tmp_path)
    labels = {"namespace": "other"} if change == "namespace" else {"deployment": "unknown"} if change == "unknown_target" else {}
    _, investigation_id = ingest(incidents, monkeypatch, labels=labels)
    with state.database.connect() as conn:
        if change == "deleted":
            conn.execute("UPDATE discovery_candidates SET deleted_at=?", (state.now[0],))
        elif change == "binding_revision":
            conn.execute("UPDATE resource_bindings SET revision=revision+1")
        elif change == "team_inactive":
            conn.execute("UPDATE teams SET active=0")
        elif change == "service_inactive":
            conn.execute("UPDATE services SET active=0")
    core.reconcile_due()
    assert query_count(state) == len(runtime.inputs) == 0
    with state.database.connect() as conn:
        assert conn.execute("SELECT error_code FROM dsh_investigations WHERE investigation_id=?", (investigation_id,)).fetchone()[0] == "scope_changed"


@pytest.mark.parametrize("change", ["rebind", "offline", "model", "profile"])
def test_change_between_read_and_dispatch_never_sends_facts(tmp_path, monkeypatch, change):
    state, incidents, core, runtime = setup(tmp_path)
    _, investigation_id = ingest(incidents, monkeypatch)
    def finish(command_id):
        result = state.finish_read(command_id)
        with state.database.connect() as conn:
            if change == "rebind":
                conn.execute("UPDATE resource_bindings SET revision=revision+1")
            elif change == "offline":
                conn.execute("UPDATE connector_enrollments SET active=0")
        if change == "model":
            runtime.revision = "model-v2"
        if change == "profile":
            runtime.digest = "b" * 64
        return result
    core.reads = ResourceReads(state.database, state.authorization, state.commands,
                               clock=lambda: state.now[0], wait_for_result=finish)
    core.reconcile_due()
    assert query_count(state) == 1 and len(runtime.inputs) == 0
    with state.database.connect() as conn:
        assert conn.execute("SELECT execution FROM dsh_investigations WHERE investigation_id=?", (investigation_id,)).fetchone()[0] == "failed"


def test_visible_admin_is_not_a_read_grant_and_revoked_sre_cannot_continue(tmp_path, monkeypatch):
    state, incidents, core, runtime = setup(tmp_path)
    _, investigation_id = ingest(incidents, monkeypatch)
    core.reconcile_due()
    alice = state.session()
    view = core.analysis(alice, investigation_id, request_id="done")
    admin = state.session("admin")
    assert core.analysis(admin, investigation_id, request_id="admin")["allowed_actions"] == []
    body = {"action": "confirm_query", "idempotency_key": "forbidden", "content": "取数", "expected_cursor": view["cursor"]}
    with pytest.raises(DshInvestigationError) as exc:
        core.submit_input(admin, investigation_id, body, request_id="admin")
    assert exc.value.code == "not_found"
    with state.database.connect() as conn:
        conn.execute("UPDATE role_bindings SET active=0 WHERE id=?", (state.role_id,))
    with pytest.raises(DshInvestigationError):
        core.submit_input(alice, investigation_id, {**body, "idempotency_key": "revoked"}, request_id="revoked")
    assert query_count(state) == len(runtime.inputs) == 1


def test_persisted_reservation_restart_and_unknown_never_replay(tmp_path, monkeypatch):
    state, incidents, core, runtime = setup(tmp_path)
    _, investigation_id = ingest(incidents, monkeypatch)
    class ProcessDeath(BaseException):
        pass
    runtime.before_submit = lambda: (_ for _ in ()).throw(ProcessDeath())
    with pytest.raises(ProcessDeath):
        core.reconcile_due()
    runtime.before_submit = None
    restarted = DshInvestigations(state.database, state.reads, runtime, lambda: runtime.digest,
                                  authorization=state.authorization, process_epoch="gateway-restarted", model_status=core.model_status, clock=lambda: state.now[0])
    for _ in range(3):
        restarted.reconcile_due()
        view = restarted.analysis(state.session(), investigation_id, request_id="refresh")
        assert view["execution"] == "unknown" and view["allowed_actions"] == []
        assert view["latest_submission"]["admission"] == "uncertain"
    assert query_count(state) == 1 and len(runtime.inputs) == 0
    with pytest.raises(DshInvestigationError) as exc:
        restarted.submit_input(state.session(), investigation_id, {
            "action": "confirm_query", "idempotency_key": "do-not-replay", "content": "不自动重放", "expected_cursor": None,
        }, request_id="retry")
    assert exc.value.code == "input_in_progress"


def test_lost_receipt_is_reconciled_by_exact_native_input_without_second_prompt(tmp_path, monkeypatch):
    state, incidents, core, runtime = setup(tmp_path)
    incident_id, investigation_id = ingest(incidents, monkeypatch)
    runtime.lose_receipt = True
    core.reconcile_due()
    assert len(runtime.inputs) == 1
    view = core.analysis(state.session(), investigation_id, request_id="read-proof")
    assert view["result_projected"] and view["latest_submission"]["admission"] == "submitted"
    assert incidents.workbench(incident_id, team_ids=None, actor_capabilities=["view_incident"])["investigation"]["status"] == "completed"
    core.reconcile_due()
    assert len(runtime.inputs) == query_count(state) == 1


def test_dsh_legacy_controls_reinvestigate_and_body_actor_are_rejected(tmp_path, monkeypatch):
    state, incidents, core, runtime = setup(tmp_path)
    incident_id, investigation_id = ingest(incidents, monkeypatch)
    for action in ("pause", "takeover", "terminate"):
        with pytest.raises(InvestigationEventError) as exc:
            InvestigationEvents(state.database).control(investigation_id, action=action,
                actor_id=state.users["alice"], idempotency_key=action)
        assert exc.value.code == "dsh_operation_not_supported"
    with pytest.raises(IncidentError) as exc:
        incidents.reinvestigate(incident_id)
    assert exc.value.code == "unauthorized"
    for field in ("actor", "trusted_ingress", "target", "profile_digest", "model_revision"):
        with pytest.raises(ValueError):
            core.submit_input(state.session(), investigation_id, {
                "action": "confirm_query", "idempotency_key": "forged", "content": "fake",
                "expected_cursor": None, field: "system:alert_automation"}, request_id="forged")
    assert query_count(state) == len(runtime.inputs) == 0
    # Pure feedback persists as an event and cannot trigger either engine.
    InvestigationEvents(state.database).submit_human_input(
        investigation_id, kind="assertion", content="人工注释", actor_id=state.users["alice"], idempotency_key="comment")
    assert query_count(state) == len(runtime.inputs) == 0


def test_legacy_pending_and_new_round_keep_their_original_owner(tmp_path):
    state, _, core, runtime = setup(tmp_path)
    legacy = IncidentService(state.database, state.catalog, ConnectorIdentity(state.database), clock=lambda: state.now[0])
    incident_id = legacy.ingest(AlertSignal("old", "OldAlert", "firing", "high", "cluster-test", "shop",
                                           workload_kind="Deployment", workload_name="checkout"))["incident"]["id"]
    inv = legacy.workbench(incident_id, team_ids=None, actor_capabilities=["view_incident"])["investigation"]["id"]
    assert not core.analysis(state.session(), inv, request_id="legacy")["applicable"]
    assert core.reconcile_due() == 0 and runtime.inputs == []
    InvestigationEvents(state.database).control(inv, action="terminate", actor_id=state.users["alice"], idempotency_key="old-terminal")
    created = legacy.reinvestigate(incident_id, session=state.session(), idempotency_key="new-round")
    assert core.reconcile_due() == 0
    view = core.analysis(state.session(), created["id"], request_id="new-round")
    assert view["start_policy"] == "explicit" and view["allowed_actions"] == ["confirm_query"]
    assert len(runtime.inputs) == query_count(state) == 0
    with state.database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM diagnosis_requests").fetchone()[0] == 1
        assert {row[0] for row in conn.execute("SELECT routing_version FROM diagnosis_requests")} == {"legacy_v1"}
        assert conn.execute("SELECT investigation_id FROM dsh_investigations").fetchone()[0] == created["id"]
