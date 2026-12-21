"""Alert -> native execution -> atomic existing Investigation projections."""

import json

import pytest

from apps.aiops_k8s_gateway.dsh_investigations import DshInvestigationError
from apps.aiops_k8s_gateway.investigation_events import InvestigationEvents
from test_gateway_dsh_investigation_cutover import setup_evidence as setup
from dsh_investigation_fixtures import ingest, query_count, current_view, change_answer


def test_alert_loop_projects_real_facts_judgment_and_gated_recommendation(tmp_path, monkeypatch):
    state, incidents, core, runtime = setup(tmp_path)
    incident_id, investigation_id = ingest(incidents, monkeypatch)
    session = state.session()
    # GET never starts the automatic input.
    pending = core.analysis(session, investigation_id, request_id="get")
    assert pending["execution"] == "not_started" and "target" not in pending
    assert pending["resource_target"]["target_id"] == state.target_id
    assert query_count(state) == len(runtime.inputs) == 0
    assert core.reconcile_due() == 1
    assert len(runtime.inputs) == 1 and query_count(state) == 2  # status + independent preflight
    submitted = runtime.inputs[0]
    assert "spec" not in json.dumps(submitted) and "env-secret" not in json.dumps(submitted)
    assert submitted["model_revision"] == runtime.revision and submitted["profile_digest"] == runtime.digest
    view = core.analysis(session, investigation_id, request_id="result")
    catalog_target = next(target for target in state.catalog.list_for_actor(
        team_ids={state.team_id}, connector_status={})["resource_targets"]
        if target["target_id"] == state.target_id)
    # Analysis exposes the entire authorized target DTO. Workspace adds current
    # Connector availability; the supplied empty status map means unavailable.
    assert set(view["resource_target"]) == {
        "target_id", "resource_type", "identity", "environment", "service_id", "team_id", "context"}
    assert catalog_target == {**view["resource_target"], "availability": "unavailable"}
    assert "target" not in view
    assert view["resource_target"]["target_id"] == state.target_id
    assert view["execution"] == "completed" and view["result_projected"]
    assert view["allowed_actions"] == ["continue", "confirm_query"]
    snapshot = incidents.workbench(incident_id, team_ids={state.team_id}, actor_capabilities=["view_incident"])
    assert snapshot["investigation"]["status"] == "completed"
    assert snapshot["judgment"]["evidence_gate_status"] == "incomplete"
    assert snapshot["evidence_steps"][0]["evidence_references"] == [submitted["facts"][0]["fact_id"]]
    assert snapshot["recommended_actions"][0]["gate"]["status"] == "incomplete"
    assert not snapshot["recommended_actions"][0].get("approval_required")
    events = InvestigationEvents(state.database).list(investigation_id)["events"]
    assert len([event for event in events if event["type"] == "diagnosis.output"]) == 1
    before = len(events)
    for _ in range(3):
        core.analysis(session, investigation_id, request_id="pure-get")
        core.reconcile_due()
    assert len(InvestigationEvents(state.database).list(investigation_id)["events"]) == before
    assert len(runtime.inputs) == 1 and query_count(state) == 2


def test_explicit_continue_reuses_frozen_snapshot_then_query_gets_new_fact(tmp_path, monkeypatch):
    state, incidents, core, runtime = setup(tmp_path)
    incident_id, investigation_id = ingest(incidents, monkeypatch)
    session = state.session()
    core.reconcile_due()
    first = core.analysis(session, investigation_id, request_id="first")
    first_action_id = incidents.workbench(incident_id, team_ids=None, actor_capabilities=["view_incident"])["recommended_actions"][0]["id"]
    body = {"action": "continue", "idempotency_key": "continue-1", "content": "解释原始事实", "expected_cursor": first["cursor"]}
    receipt, created = core.submit_input(session, investigation_id, body, request_id="continue")
    assert created and receipt["admission"] == "submitted"
    assert core.submit_input(session, investigation_id, body, request_id="duplicate") == (receipt, False)
    assert len(runtime.inputs) == 2 and query_count(state) == 1
    assert runtime.inputs[1]["facts"] == runtime.inputs[0]["facts"]
    second = core.analysis(session, investigation_id, request_id="second")
    assert second["result_projected"]
    snapshot = incidents.workbench(incident_id, team_ids=None, actor_capabilities=["view_incident"])
    assert len(snapshot["evidence_steps"]) == 1
    assert next(action for action in snapshot["recommended_actions"] if action["id"] == first_action_id)["stale"]
    state.now[0] += 1
    receipt, _ = core.submit_input(session, investigation_id, {
        "action": "confirm_query", "content": "确认重新取数", "idempotency_key": "query-1", "expected_cursor": second["cursor"],
    }, request_id="query")
    assert query_count(state) == 2 and len(runtime.inputs) == 3
    assert runtime.inputs[2]["facts"][0]["fact_id"] != runtime.inputs[0]["facts"][0]["fact_id"]
    assert core.analysis(session, investigation_id, request_id="third")["result_projected"]
    with pytest.raises(DshInvestigationError) as exc:
        core.submit_input(session, investigation_id, {**body, "content": "不同输入"}, request_id="conflict")
    assert exc.value.code == "idempotency_conflict"


@pytest.mark.parametrize("tamper", ["unknown_ref", "approval", "executable", "invalid_json", "old_operation", "wrong_model", "no_terminal", "old_fact"])
def test_untrusted_output_and_stale_native_completion_fail_closed(tmp_path, monkeypatch, tamper):
    state, incidents, core, runtime = setup(tmp_path)
    incident_id, investigation_id = ingest(incidents, monkeypatch)
    core.reconcile_due()
    acquired_steps = incidents.workbench(
        incident_id, team_ids=None, actor_capabilities=["view_incident"])["evidence_steps"]
    if tamper == "unknown_ref":
        change_answer(runtime, lambda value: value["fact_refs"].append("foreign-request-fact"))
    elif tamper == "approval":
        change_answer(runtime, lambda value: value.update(approval_required=False))
    elif tamper == "executable":
        change_answer(runtime, lambda value: value["recommendations"][0].update(parameters={"execute": True}))
    elif tamper == "invalid_json":
        result = current_view(runtime)["result"]
        result["text"] = "```json\n" + result["text"] + "\n```"
    elif tamper == "old_operation":
        current_view(runtime)["input_operation_id"] = "older-operation"
    elif tamper == "wrong_model":
        current_view(runtime)["model_revision"] = "other-model"
    elif tamper == "no_terminal":
        current_view(runtime)["turn_end_seq"] = -1
    else:
        initial = core.analysis(state.session(), investigation_id, request_id="first")
        old_ref = runtime.inputs[0]["facts"][0]["fact_id"]
        core.submit_input(state.session(), investigation_id, {
            "action": "confirm_query", "idempotency_key": "new-query", "content": "取新状态",
            "expected_cursor": initial["cursor"]}, request_id="new-query")
        change_answer(runtime, lambda value: value.update(fact_refs=[old_ref]))
    view = core.analysis(state.session(), investigation_id, request_id="read-invalid")
    assert not view["result_projected"]
    assert view["error_code"] in {"invalid_output", "dispatch_uncertain"}
    snapshot = incidents.workbench(incident_id, team_ids=None, actor_capabilities=["view_incident"])
    assert not snapshot["judgment"] or not snapshot["judgment"]["valid"]
    assert not snapshot["recommended_actions"] or all(action["stale"] for action in snapshot["recommended_actions"])
    if tamper == "invalid_json":
        assert view["execution"] == "failed" and view["error_code"] == "invalid_output"
        assert snapshot["judgment"] is None and snapshot["recommended_actions"] == []
        assert snapshot["evidence_steps"] == acquired_steps
        step = snapshot["evidence_steps"][0]
        assert step["state"] == "succeeded"
        assert step["evidence_references"] == [runtime.inputs[0]["facts"][0]["fact_id"]]
        assert step["observed_at"] == state.now[0]
        events = InvestigationEvents(state.database).list(investigation_id)["events"]
        assert not any(event["type"] == "diagnosis.output" for event in events)
        for _ in range(2):
            repeated = core.analysis(state.session(), investigation_id, request_id="fenced-result-get")
            assert repeated["error_code"] == "invalid_output" and not repeated["result_projected"]
            assert core.reconcile_due() == 0
        assert incidents.workbench(
            incident_id, team_ids=None, actor_capabilities=["view_incident"])["evidence_steps"] == snapshot["evidence_steps"]
        assert InvestigationEvents(state.database).list(investigation_id)["events"] == events
        assert len(runtime.inputs) == 1 and query_count(state) == 2


def test_busy_recovery_is_explicit_and_dsh_keeps_request_result(tmp_path, monkeypatch):
    state, incidents, core, runtime = setup(tmp_path)
    _, investigation_id = ingest(incidents, monkeypatch)
    runtime.busy = True
    core.reconcile_due()
    view = core.analysis(state.session(), investigation_id, request_id="busy")
    assert view["error_code"] == "runtime_busy" and view["allowed_actions"] == ["confirm_query"] and view["cursor"] is None
    core.reconcile_due()
    assert len(runtime.inputs) == 0 and query_count(state) == 1
    runtime.busy = False
    core.submit_input(state.session(), investigation_id, {
        "action": "confirm_query", "idempotency_key": "recover", "content": "显式恢复", "expected_cursor": None,
    }, request_id="recover")
    assert len(runtime.inputs) == 1 and query_count(state) == 2
    view = core.analysis(state.session(), investigation_id, request_id="done")
    assert view["result_projected"]
    with state.database.connect() as conn:
        row = conn.execute("SELECT * FROM diagnosis_requests WHERE investigation_id=?", (investigation_id,)).fetchone()
    assert row["routing_version"] == "dsh_alert_v1" and row["outcome"] == "partial"


@pytest.mark.parametrize("missing_fact", [None, [], {}])
def test_k8s_start_without_valid_prefetch_is_rejected_before_runtime(tmp_path, monkeypatch, missing_fact):
    state, incidents, core, runtime = setup(tmp_path)
    _, investigation_id = ingest(incidents, monkeypatch)
    monkeypatch.setattr(state.reads, "read_deployment_status", lambda *_args, **_kwargs: missing_fact)
    assert core.reconcile_due() == 1
    assert runtime.inputs == [] and query_count(state) == 0
    view = core.analysis(state.session(), investigation_id, request_id="missing-prefetch")
    assert view["execution"] == "failed" and view["error_code"] == "invalid_output"
    assert view["latest_submission"]["admission"] == "rejected" and not view["result_projected"]


@pytest.mark.parametrize("linked", [True, False])
def test_non_k8s_investigation_unsupported_before_receipt_or_runtime(tmp_path, monkeypatch, linked):
    from aiops.contracts.dsh import canonical_json
    from apps.aiops_k8s_gateway.connector_identity import ConnectorIdentity
    from apps.aiops_k8s_gateway.incident import AlertSignal, IncidentService
    from dsh_resource_target_fixtures import register_target, business_rows, trace_business_writes

    state, incidents, core, runtime = setup(tmp_path)
    if linked:
        incident_id, investigation_id = ingest(incidents, monkeypatch)
    else:
        legacy = IncidentService(state.database, state.catalog, ConnectorIdentity(state.database), clock=lambda: state.now[0])
        incident_id = legacy.ingest(AlertSignal("legacy", "LegacyAlert", "firing", "medium", "cluster-test", "shop",
                                               workload_kind="Deployment", workload_name="checkout"))["incident"]["id"]
        investigation_id = legacy.workbench(incident_id, team_ids={state.team_id}, actor_capabilities=[])["investigation"]["id"]
    target = register_target(state)
    session = state.session()
    with state.database.connect() as conn:
        conn.execute("UPDATE incidents SET deployment_target_id=? WHERE id=?", (target["target_id"], incident_id))
        if linked:
            snapshot = {"deployment_target_id": target["target_id"]}
            conn.execute("UPDATE dsh_investigations SET target_snapshot_json=?,binding_fingerprint=? WHERE investigation_id=?",
                (canonical_json(snapshot).decode(), state.authorization.fingerprint_in(conn, target["target_id"]), investigation_id))
        else:
            assert conn.execute("SELECT 1 FROM dsh_investigations WHERE investigation_id=?", (investigation_id,)).fetchone() is None
            assert conn.execute("SELECT 1 FROM investigation_principals WHERE investigation_id=?", (investigation_id,)).fetchone() is None
    before = business_rows(state)
    writes = trace_business_writes(state, monkeypatch)
    with pytest.raises(DshInvestigationError) as error:
        core.submit_input(session, investigation_id, {"action": "confirm_query", "content": "查询设备",
            "idempotency_key": "unsupported", "expected_cursor": None}, request_id="unsupported")
    assert error.value.code == "resource_type_unsupported" and error.value.submission is None
    assert writes == [] and business_rows(state) == before and runtime.inputs == []


@pytest.mark.parametrize("entry", ["confirm", "continue", "replay", "analysis", "old_reserved"])
def test_frozen_non_k8s_manual_entry_rejects_before_rotation_or_reconcile(tmp_path, monkeypatch, entry):
    from aiops.contracts.dsh import canonical_json
    from dsh_resource_target_fixtures import register_target, expired_candidate, business_rows, trace_business_writes

    state, incidents, core, runtime = setup(tmp_path)
    incident_id, investigation_id = ingest(incidents, monkeypatch)
    session = state.session()
    target = register_target(state)
    payload = {"action": "confirm_query", "content": "手动调查",
               "idempotency_key": "manual", "expected_cursor": None}
    if entry != "confirm":
        core.submit_input(session, investigation_id, payload, request_id="seed")
        view = core.analysis(session, investigation_id, request_id="seed-view")
        if entry == "continue":
            payload = {**payload, "action": "continue", "idempotency_key": "next", "expected_cursor": view["cursor"]}
    with state.database.connect() as conn:
        conn.execute("UPDATE dsh_investigations SET target_snapshot_json=? WHERE investigation_id=?",
            (canonical_json({"deployment_target_id": target["target_id"]}).decode(), investigation_id))
        assert conn.execute("SELECT deployment_target_id FROM incidents WHERE id=?", (incident_id,)).fetchone()[0] == state.target_id
        if entry == "old_reserved":
            conn.execute("UPDATE dsh_investigation_inputs SET admission='reserved',process_epoch='old-epoch'")
    expired_candidate(state)
    before, submitted = business_rows(state), len(runtime.inputs)
    writes = trace_business_writes(state, monkeypatch)
    with pytest.raises((DshInvestigationError, ValueError)) as error:
        if entry in {"analysis", "old_reserved"}:
            core.analysis(session, investigation_id, request_id="unsupported")
        else:
            core.submit_input(session, investigation_id, payload, request_id="unsupported")
    assert error.value.code == "resource_type_unsupported"
    assert writes == [] and business_rows(state) == before and len(runtime.inputs) == submitted


@pytest.mark.parametrize("association", ["incident", "frozen_target"])
def test_non_k8s_automatic_investigation_unsupported_before_business_writes(tmp_path, monkeypatch, association):
    from aiops.contracts.dsh import canonical_json
    from dsh_resource_target_fixtures import register_target, business_rows, trace_business_writes

    state, incidents, core, runtime = setup(tmp_path)
    incident_id, investigation_id = ingest(incidents, monkeypatch)
    target = register_target(state)
    with state.database.connect() as conn:
        if association == "incident":
            conn.execute("UPDATE incidents SET deployment_target_id=? WHERE id=?", (target["target_id"], incident_id))
        else:
            conn.execute("UPDATE dsh_investigations SET target_snapshot_json=? WHERE investigation_id=?",
                (canonical_json({"deployment_target_id": target["target_id"]}).decode(), investigation_id))
    before = business_rows(state)
    writes = trace_business_writes(state, monkeypatch)
    with pytest.raises(DshInvestigationError) as error:
        core.reconcile_due()
    assert error.value.code == "resource_type_unsupported"
    assert writes == [] and business_rows(state) == before and runtime.inputs == []
