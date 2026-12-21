"""Legacy terminal rounds migrate atomically to input-free explicit dsh rounds."""

import json
import sqlite3
from types import SimpleNamespace

import pytest

from apps.aiops_k8s_gateway.connector_identity import ConnectorIdentity
from apps.aiops_k8s_gateway.investigation_dispatch import persist_diagnosis_request
from apps.aiops_k8s_gateway.incident import AlertSignal, IncidentError, IncidentService
from apps.aiops_k8s_gateway.investigation_events import InvestigationEvents, append_event
from apps.aiops_k8s_gateway.investigation_routing import persist_handoff_in
from apps.aiops_k8s_gateway.resource_catalog import DiscoveryObservation
from dsh_investigation_fixtures import query_count
from test_gateway_dsh_investigation_cutover import setup_evidence as setup


@pytest.fixture
def legacy_round(tmp_path):
    state, _, core, runtime = setup(tmp_path)
    # Construct pre-cutover persisted state explicitly; production defaults are dsh.
    incidents = IncidentService(state.database, state.catalog, ConnectorIdentity(state.database), clock=lambda: state.now[0],
        persist_alert_request_in=lambda conn, trusted_ingress=None, **fields: persist_diagnosis_request(
            conn, routing_version="legacy_v1", **fields))
    incident_id = incidents.ingest(AlertSignal("old", "LegacyAlert", "firing", "high", "cluster-test", "shop",
        workload_kind="Deployment", workload_name="checkout"))["incident"]["id"]
    investigation_id = incidents.workbench(incident_id, team_ids=None, actor_capabilities=[])["investigation"]["id"]
    events = InvestigationEvents(state.database, clock=lambda: state.now[0])
    return SimpleNamespace(state=state, incidents=incidents, core=core, runtime=runtime,
                           incident_id=incident_id, old_id=investigation_id, events=events, session=state.session())


def stored(state):
    """Compare all persisted fixture state, including owner data and audit/outbox rows."""
    with state.database.connect() as conn:
        return tuple(conn.iterdump())


def terminate(env):
    env.events.control(env.old_id, action="terminate", actor_id=env.state.users["alice"], idempotency_key="terminate")


def historical_result(env, outcome):
    """Prepare accepted historical facts; no retired worker or writeback is executed."""
    from apps.aiops_k8s_gateway.investigation_results import record_result_in

    with env.state.database.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        request_id = conn.execute("SELECT id FROM diagnosis_requests WHERE investigation_id=?", (env.old_id,)).fetchone()[0]
        payload = {"request_id": request_id, "incident_id": env.incident_id, "investigation_id": env.old_id,
            "provider_revision": "legacy-model-input-marker", "status": outcome,
            "diagnosis": {"summary": "legacy-model-answer-marker"}, "missing_evidence": []}
        stored_result = record_result_in(conn, payload, created_at=env.state.now[0])
        conn.execute("UPDATE diagnosis_requests SET status='accepted',attempt_count=1,outcome=?,result_json=? WHERE id=?",
                     (outcome, json.dumps(stored_result), request_id))
    return payload


def test_terminated_unsent_request_stays_unchanged_and_new_round_waits_without_io(legacy_round, monkeypatch):
    env, state = legacy_round, legacy_round.state
    env.events.submit_human_input(env.old_id, kind="assertion", content="legacy-human-input-marker",
        actor_id=state.users["alice"], idempotency_key="old-input")
    terminate(env)
    history = env.events.list(env.old_id)
    with state.database.connect() as conn:
        original = dict(conn.execute("SELECT * FROM diagnosis_requests").fetchone())
        target = state.catalog.read_target_in(conn, state.target_id)
    assert original["status"] == "pending" and original["attempt_count"] == 0

    def unexpected_io(*_args, **_kwargs):
        pytest.fail("New round, GET and automatic reconcile cannot call runtime/provider/Connector")

    session = state.session()
    with monkeypatch.context() as guarded:
        for method in ("health", "view", "submit"):
            guarded.setattr(env.runtime, method, unexpected_io)
        guarded.setattr(env.core, "model_status", unexpected_io)
        guarded.setattr(env.core, "admit_profile", unexpected_io)
        guarded.setattr(state.reads, "read_deployment_status", unexpected_io)
        created = env.incidents.reinvestigate(env.incident_id, session=env.session, idempotency_key="new-round")
        assert created["sequence"] == 2 and created["status"] == "queued"
        with state.database.connect() as conn:
            waiting_link = dict(conn.execute("SELECT * FROM dsh_investigations").fetchone())
        for _ in range(2):
            assert env.incidents.reinvestigate(env.incident_id, session=env.session, idempotency_key="new-round") == created
            view = env.core.analysis(session, created["id"], request_id="refresh")
            assert view["start_policy"] == "explicit" and view["execution"] == "not_started"
            assert view["latest_submission"] is None and view["cursor"] is None
            assert view["allowed_actions"] == ["confirm_query"]
            assert env.core.reconcile_due() == 0
            env.incidents.workbench(env.incident_id, team_ids=None, actor_capabilities=[])
        # Read authorization may append audit rows; native ownership/input state stays untouched.
        with state.database.connect() as conn:
            assert dict(conn.execute("SELECT * FROM dsh_investigations").fetchone()) == waiting_link
    assert env.events.list(env.old_id) == history
    assert [event["type"] for event in env.events.list(created["id"])["events"]] == ["investigation.lifecycle"]
    with state.database.connect() as conn:
        assert dict(conn.execute("SELECT * FROM diagnosis_requests").fetchone()) == original
        link = conn.execute("SELECT * FROM dsh_investigations").fetchone()
        assert link["request_id"] is None and link["ingress_verified"] == 0
        assert json.loads(link["target_snapshot_json"]) == target
        assert conn.execute("SELECT count(*) FROM dsh_investigation_inputs").fetchone()[0] == 0
    assert env.runtime.inputs == [] and query_count(state) == 0


@pytest.mark.parametrize("status", ["queued", "running", "paused", "human_led"])
def test_active_legacy_round_refuses_without_persisting(legacy_round, status):
    env = legacy_round
    with env.state.database.connect() as conn:
        conn.execute("UPDATE investigations SET status=? WHERE id=?", (status, env.old_id))
    before = stored(env.state)
    with pytest.raises(IncidentError) as error:
        env.incidents.reinvestigate(env.incident_id, session=env.session, idempotency_key="blocked")
    assert error.value.code == "investigation_active"
    assert stored(env.state) == before and env.runtime.inputs == [] and query_count(env.state) == 0


@pytest.mark.parametrize("accepted", [False, True], ids=["attempted-pending", "accepted-without-outcome"])
def test_human_termination_cannot_hide_unknown_legacy_execution(legacy_round, accepted):
    env = legacy_round
    with env.state.database.connect() as conn:
        conn.execute("UPDATE diagnosis_requests SET status=?,attempt_count=1 WHERE investigation_id=?",
                     ("accepted" if accepted else "pending", env.old_id))
    terminate(env)
    before = stored(env.state)
    with pytest.raises(IncidentError) as error:
        env.incidents.reinvestigate(env.incident_id, session=env.session, idempotency_key="unsafe")
    assert error.value.code == "diagnosis_outcome_unknown"
    assert stored(env.state) == before and env.runtime.inputs == [] and query_count(env.state) == 0


@pytest.mark.parametrize("status,attempt", [("cancelled", 1), ("expired", 1), ("rejected", 2)])
def test_historical_attempted_terminal_labels_cannot_hide_unknown_dispatch(legacy_round, status, attempt):
    env, state = legacy_round, legacy_round.state
    terminate(env)
    with state.database.connect() as conn:
        conn.execute("UPDATE diagnosis_requests SET status=?,attempt_count=? WHERE investigation_id=?",
                     (status, attempt, env.old_id))
    before = stored(state)
    with pytest.raises(IncidentError) as error:
        env.incidents.reinvestigate(env.incident_id, session=env.session, idempotency_key="still-unknown")
    assert error.value.code == "diagnosis_outcome_unknown"
    assert stored(state) == before and env.runtime.inputs == [] and query_count(state) == 0


@pytest.mark.parametrize("status", ["rejected", "expired", "cancelled"])
def test_terminal_legacy_request_without_writeback_allows_new_round(legacy_round, status):
    env = legacy_round
    terminate(env)
    with env.state.database.connect() as conn:
        conn.execute("UPDATE diagnosis_requests SET status=? WHERE investigation_id=?", (status, env.old_id))
    with env.state.database.connect() as conn:
        original = dict(conn.execute("SELECT * FROM diagnosis_requests").fetchone())
    assert original["status"] == status and original["outcome"] is None
    assert env.incidents.reinvestigate(env.incident_id, session=env.session)["sequence"] == 2
    with env.state.database.connect() as conn:
        assert dict(conn.execute("SELECT * FROM diagnosis_requests").fetchone()) == original


def test_earlier_unknown_request_is_not_hidden_by_latest_terminal_round(legacy_round):
    env = legacy_round
    with env.state.database.connect() as conn:
        conn.execute("UPDATE diagnosis_requests SET attempt_count=1 WHERE investigation_id=?", (env.old_id,))
    terminate(env)
    with env.state.database.connect() as conn:
        conn.execute("INSERT INTO investigations (id,incident_id,sequence,status,created_at,updated_at) VALUES (?,?,2,'completed',?,?)",
                     ("later-terminal", env.incident_id, env.state.now[0], env.state.now[0]))
    before = stored(env.state)
    with pytest.raises(IncidentError) as error:
        env.incidents.reinvestigate(env.incident_id, session=env.session)
    assert error.value.code == "diagnosis_outcome_unknown" and stored(env.state) == before


@pytest.mark.parametrize("outcome", ["diagnosed", "partial", "needs_human", "completed", "failed"])
def test_historical_terminal_outcomes_allow_new_round_without_changing_old_facts(legacy_round, outcome):
    env = legacy_round
    historical_result(env, outcome)
    old_history = env.events.list(env.old_id)
    with env.state.database.connect() as conn:
        original = dict(conn.execute("SELECT * FROM diagnosis_requests").fetchone())
    created = env.incidents.reinvestigate(env.incident_id, session=env.session, idempotency_key="new-round")
    assert created["sequence"] == 2
    before_duplicate = stored(env.state)
    assert env.core.reconcile_due() == 0
    assert stored(env.state) == before_duplicate
    assert env.events.list(env.old_id) == old_history
    snapshot = env.incidents.workbench(env.incident_id, team_ids=None, actor_capabilities=[])
    assert snapshot["investigation"]["id"] == created["id"] and snapshot["investigation"]["status"] == "queued"
    assert snapshot["incident"]["diagnosis_outcome"] is None and snapshot["judgment"] is None
    assert snapshot["evidence_steps"] == snapshot["recommended_actions"] == []
    with env.state.database.connect() as conn:
        assert dict(conn.execute("SELECT * FROM diagnosis_requests").fetchone()) == original


def test_only_new_confirm_query_executes_without_copying_old_context_or_answer(legacy_round):
    env, state = legacy_round, legacy_round.state
    assertion = env.events.submit_human_input(env.old_id, kind="assertion", content="legacy-human-input-marker",
        actor_id=state.users["alice"], idempotency_key="old-input")
    historical_result(env, "needs_human")
    created = env.incidents.reinvestigate(env.incident_id, session=env.session, idempotency_key="new-round")
    session = state.session()
    view = env.core.analysis(session, created["id"], request_id="get")
    assert view["latest_submission"] is None and query_count(state) == len(env.runtime.inputs) == 0
    env.events.submit_human_input(env.old_id, kind="correction", content="legacy-correction-marker",
        target_event_id=assertion["id"], actor_id=state.users["alice"], idempotency_key="old-correction")
    receipt, submitted = env.core.submit_input(session, created["id"], {"action": "confirm_query",
        "content": "只分析当前资源", "idempotency_key": "confirm", "expected_cursor": None}, request_id="confirm")
    assert submitted and receipt["admission"] == "submitted"
    assert query_count(state) == 2 and len(env.runtime.inputs) == 1
    outbound = json.dumps(env.runtime.inputs[0], ensure_ascii=False)
    for marker in ("legacy-human-input-marker", "legacy-correction-marker", "legacy-model-input-marker", "legacy-model-answer-marker"):
        assert marker not in outbound
    with state.database.connect() as conn:
        frozen = json.loads(conn.execute("SELECT input_json FROM dsh_investigation_inputs").fetchone()[0])
        assert frozen["human_input"]["items"] == []
        assert conn.execute("SELECT count(*) FROM diagnosis_requests").fetchone()[0] == 1
    assert env.core.analysis(session, created["id"], request_id="result")["result_projected"]
    replay = env.incidents.reinvestigate(env.incident_id, session=env.session, idempotency_key="new-round")
    assert replay == {**created, "status": "completed"}
    assert query_count(state) == 2 and len(env.runtime.inputs) == 1


@pytest.mark.parametrize("column", ["deployment_target_id", "resource_binding_id", "binding_revision", "team_id",
    "service_id", "cluster_id", "namespace", "workload_kind", "workload_name"])
def test_every_original_resource_identity_field_is_required(legacy_round, column):
    env = legacy_round
    terminate(env)
    with env.state.database.connect() as conn:
        conn.execute(f"UPDATE incidents SET {column}=NULL WHERE id=?", (env.incident_id,))
    before = stored(env.state)
    with pytest.raises(IncidentError) as error:
        env.incidents.reinvestigate(env.incident_id, session=env.session, idempotency_key="missing-scope")
    assert error.value.code in {"scope_changed", "not_found"}
    assert stored(env.state) == before and env.runtime.inputs == [] and query_count(env.state) == 0


@pytest.mark.parametrize("change", ["unbound", "deleted", "binding_revision", "team_inactive", "service_inactive",
    "namespace", "workload_kind", "workload_name", "candidate_mismatch", "non_deployment"])
def test_live_target_loss_drift_or_non_deployment_never_falls_back(legacy_round, change):
    env = legacy_round
    terminate(env)
    if change == "non_deployment":
        candidates = env.state.catalog.refresh_discovery("cluster-test", [
            DiscoveryObservation(namespace="shop", workload_kind=kind, workload_name="checkout")
            for kind in ("Deployment", "StatefulSet")])
        binding = env.state.catalog.confirm_binding(candidate_id=candidates[1]["id"], service_id=env.state.service_id,
            actor_id="setup", reason="non-Deployment target fixture", request_id="non-deployment")
    with env.state.database.connect() as conn:
        if change == "unbound":
            conn.execute("UPDATE incidents SET binding_status='unbound' WHERE id=?", (env.incident_id,))
        elif change == "deleted":
            conn.execute("UPDATE discovery_candidates SET deleted_at=?", (env.state.now[0],))
        elif change == "binding_revision":
            conn.execute("UPDATE resource_bindings SET revision=revision+1")
        elif change in {"team_inactive", "service_inactive"}:
            conn.execute(f"UPDATE {'teams' if change == 'team_inactive' else 'services'} SET active=0")
        elif change == "candidate_mismatch":
            conn.execute("UPDATE discovery_candidates SET workload_name='different'")
        elif change == "non_deployment":
            conn.execute("UPDATE incidents SET deployment_target_id=?,resource_binding_id=?,workload_kind='StatefulSet' WHERE id=?",
                         (binding["deployment_target_id"], binding["id"], env.incident_id))
            target = env.state.catalog.read_target_in(conn, binding["deployment_target_id"])
            assert target is not None and target["workload_kind"] == "StatefulSet"
        else:
            column = change
            value = "StatefulSet" if column == "workload_kind" else "different"
            # Targets are immutable after migration 70; a discovery identity mismatch
            # makes the live projection unavailable and exercises the same fail-closed path.
            conn.execute(f"UPDATE discovery_candidates SET {column}=?", (value,))
    before = stored(env.state)
    with pytest.raises(IncidentError) as error:
        env.incidents.reinvestigate(env.incident_id, session=env.session, idempotency_key="drift")
    assert error.value.code in {"scope_changed", "not_found"}
    assert stored(env.state) == before and env.runtime.inputs == [] and query_count(env.state) == 0


def test_committed_legacy_round_receipt_replays_before_later_dsh_lineage_guards(legacy_round):
    env = legacy_round
    terminate(env)
    with env.state.database.connect() as conn:
        conn.execute("INSERT INTO investigations (id,incident_id,sequence,status,created_at,updated_at) VALUES (?,?,2,'terminated',?,?)",
                     ("legacy-round-two", env.incident_id, env.state.now[0], env.state.now[0]))
        append_event(conn, investigation_id="legacy-round-two", event_type="investigation.lifecycle",
            idempotency_key="reinvestigate:committed-legacy", payload={"from": None, "to": "queued", "reason": "reinvestigate"},
            created_at=env.state.now[0])
        persist_diagnosis_request(conn, investigation_id="legacy-round-two", request_id="old-round-two-request",
                                 now=env.state.now[0], ttl_seconds=900)
    legacy_receipt = env.incidents.reinvestigate(env.incident_id, session=env.session, idempotency_key="committed-legacy")
    assert legacy_receipt["id"] == "legacy-round-two" and legacy_receipt["sequence"] == 2
    created = env.incidents.reinvestigate(env.incident_id, session=env.session, idempotency_key="new-explicit")
    assert created["sequence"] == 3
    with env.state.database.connect() as conn:
        conn.execute("UPDATE resource_bindings SET revision=revision+1")
    before = stored(env.state)
    assert env.incidents.reinvestigate(env.incident_id, session=env.session, idempotency_key="committed-legacy") == legacy_receipt
    assert env.incidents.reinvestigate(env.incident_id, session=env.session, idempotency_key="new-explicit") == created
    with pytest.raises(IncidentError) as error:
        env.incidents.reinvestigate(env.incident_id, session=env.session, idempotency_key="another-key")
    assert error.value.code == "investigation_active"
    assert stored(env.state) == before and env.runtime.inputs == [] and query_count(env.state) == 0


def test_late_persistence_failure_rolls_back_investigation_and_event(legacy_round):
    env = legacy_round
    terminate(env)
    other = env.incidents.ingest(AlertSignal("other", "OtherAlert", "firing", "high", "cluster-test", "shop",
        workload_kind="Deployment", workload_name="checkout"))["incident"]["id"]
    other_id = env.incidents.workbench(other, team_ids=None, actor_capabilities=[])["investigation"]["id"]
    with env.state.database.connect() as conn:
        persist_handoff_in(conn, investigation_id=other_id, deployment_target_id=env.state.target_id,
                           native_id="occupied-native", now=env.state.now[0])
    incidents = IncidentService(env.state.database, env.state.catalog, ConnectorIdentity(env.state.database),
        clock=lambda: env.state.now[0], id_factory=lambda prefix: "occupied-native" if prefix == "native" else f"{prefix}-new")
    before = stored(env.state)
    with pytest.raises(sqlite3.IntegrityError, match="native_id"):
        incidents.reinvestigate(env.incident_id, session=env.session, idempotency_key="rollback")
    assert stored(env.state) == before and env.runtime.inputs == [] and query_count(env.state) == 0


@pytest.mark.parametrize("execution", [None, "dsh_explicit", "legacy"])
def test_user_incident_creation_has_no_legacy_execution_path(tmp_path, execution):
    from apps.aiops_k8s_gateway.user_incidents import create_user_incident_in

    state, _, _, runtime = setup(tmp_path)
    with state.database.connect() as conn:
        target = state.catalog.read_target_in(conn, state.target_id)
        resource = {key: target[key] for key in ("deployment_target_id", "cluster_id", "namespace",
            "service_id", "workload_kind", "workload_name")}
        resource["service_name"] = conn.execute("SELECT name FROM services WHERE id=?", (state.service_id,)).fetchone()[0]
    before = stored(state)

    def create():
        with state.database.connect() as conn:
            return create_user_incident_in(conn, problem_summary="本轮用户交接", resource=resource,
                team_ids={target["team_id"]}, now=state.now[0], id_factory=lambda prefix: prefix + "-new",
                **({"execution": execution} if execution is not None else {}))

    if execution == "legacy":
        with pytest.raises(IncidentError) as denied:
            create()
        assert denied.value.code == "invalid_handoff"
        assert stored(state) == before
    else:
        incident_id, investigation_id = create()
        with state.database.connect() as conn:
            assert conn.execute("SELECT origin FROM incidents WHERE id=?", (incident_id,)).fetchone()[0] == "user"
            assert conn.execute("SELECT status FROM investigations WHERE id=?", (investigation_id,)).fetchone()[0] == "queued"
            link = conn.execute("SELECT * FROM dsh_investigations WHERE investigation_id=?", (investigation_id,)).fetchone()
            assert link["start_policy"] == "explicit" and link["request_id"] is None
            assert conn.execute("SELECT count(*) FROM diagnosis_requests").fetchone()[0] == 0
            assert conn.execute("SELECT count(*) FROM dsh_investigation_inputs").fetchone()[0] == 0
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert runtime.inputs == [] and query_count(state) == 0


def retirement_legacy_round(tmp_path):
    """Historical legacy persistence through the same public fixture owners."""
    state, _, core, runtime = setup(tmp_path)
    incidents = IncidentService(state.database, state.catalog, ConnectorIdentity(state.database), clock=lambda: state.now[0],
        persist_alert_request_in=lambda conn, trusted_ingress=None, **fields: persist_diagnosis_request(
            conn, routing_version="legacy_v1", **fields))
    incident_id = incidents.ingest(AlertSignal("retirement", "RetirementAlert", "firing", "high", "cluster-test", "shop",
        workload_kind="Deployment", workload_name="checkout"))["incident"]["id"]
    old_id = incidents.workbench(incident_id, team_ids=None, actor_capabilities=[])["investigation"]["id"]
    return SimpleNamespace(state=state, incidents=incidents, core=core, runtime=runtime, incident_id=incident_id,
                           old_id=old_id, events=InvestigationEvents(state.database, clock=lambda: state.now[0]),
                           session=state.session())


def test_retirement_upgrade_keeps_unknown_and_new_round_authority(tmp_path, monkeypatch):
    from test_diagnosis_retirement import (
        before_retirement,
        retirement_predecessors,
        retirement_seed,
        retirement_snapshot,
    )

    safe_path = tmp_path / "safe"
    safe_path.mkdir()
    with before_retirement(monkeypatch):
        env = retirement_legacy_round(safe_path)
        state = env.state
        env.events.submit_human_input(env.old_id, kind="assertion", content="old-human-context-marker",
            actor_id=state.users["alice"], idempotency_key="old-input")
        historical_result(env, "needs_human")
        history = env.events.list(env.old_id)
        denied_session = state.session("bob")
        with state.database.connect() as conn:
            retirement_predecessors(conn)
            before = retirement_snapshot(conn)
    # The first public consumer opens the pending upgrade, then still denies an
    # unauthorized user. Upgrade authorization never becomes new-round authority.
    with pytest.raises(IncidentError) as denied:
        env.incidents.reinvestigate(env.incident_id, session=denied_session, idempotency_key="new")
    assert denied.value.code == "not_found"
    with state.database.connect() as conn:
        after = retirement_snapshot(conn)
        before["diagnosis_requests"] = []
        before["schema_migrations"] = after["schema_migrations"]
        assert after == before
        assert conn.execute("SELECT count(*) FROM schema_migrations WHERE version=99").fetchone()[0] == 1
    created = env.incidents.reinvestigate(env.incident_id, session=env.session, idempotency_key="new")
    assert created["sequence"] == 2 and created["status"] == "queued"
    assert env.incidents.reinvestigate(env.incident_id, session=env.session, idempotency_key="new") == created
    assert env.core.analysis(env.session, created["id"], request_id="wait")["execution"] == "not_started"
    assert env.core.reconcile_due() == 0 and query_count(state) == len(env.runtime.inputs) == 0
    receipt, submitted = env.core.submit_input(env.session, created["id"], {
        "action": "confirm_query", "content": "只分析现在", "idempotency_key": "confirm", "expected_cursor": None},
        request_id="confirm")
    assert submitted and receipt["admission"] == "submitted"
    assert query_count(state) == 2 and len(env.runtime.inputs) == 1
    outbound = json.dumps(env.runtime.inputs[0], ensure_ascii=False)
    for marker in ("old-human-context-marker", "legacy-model-input-marker", "legacy-model-answer-marker"):
        assert marker not in outbound
    assert env.core.analysis(env.session, created["id"], request_id="result")["result_projected"]
    assert env.events.list(env.old_id) == history
    with state.database.connect() as conn:
        frozen = json.loads(conn.execute("SELECT input_json FROM dsh_investigation_inputs").fetchone()[0])
        assert frozen["human_input"]["items"] == []
        assert conn.execute("SELECT count(*) FROM diagnosis_requests").fetchone()[0] == 0
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        conn.execute("UPDATE role_bindings SET active=0 WHERE id=?", (state.role_id,))
    before_replay = stored(state)
    with pytest.raises(IncidentError) as revoked:
        env.incidents.reinvestigate(env.incident_id, session=env.session, idempotency_key="new")
    assert revoked.value.code == "not_found" and stored(state) == before_replay
    assert query_count(state) == 2 and len(env.runtime.inputs) == 1

    unknown_path = tmp_path / "unknown"
    unknown_path.mkdir()
    with before_retirement(monkeypatch):
        env = retirement_legacy_round(unknown_path)
        terminate(env)
        with env.state.database.connect() as conn:
            retirement_predecessors(conn)
            conn.execute("UPDATE diagnosis_requests SET status='accepted',attempt_count=1 WHERE investigation_id=?",
                         (env.old_id,))
            retirement_seed(conn, "later-safe", incident_id=env.incident_id, sequence=2)
            old_request = tuple(conn.execute("SELECT * FROM diagnosis_requests WHERE investigation_id=?", (env.old_id,)).fetchone())
            before = retirement_snapshot(conn)
    with pytest.raises(IncidentError) as unknown:
        env.incidents.reinvestigate(env.incident_id, session=env.session, idempotency_key="blocked")
    assert unknown.value.code == "diagnosis_outcome_unknown"
    with env.state.database.connect() as conn:
        after = retirement_snapshot(conn)
        before["schema_migrations"] = after["schema_migrations"]
        before["diagnosis_requests"] = [old_request]
        assert after == before
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert env.runtime.inputs == [] and query_count(env.state) == 0


    from dsh_investigation_fixtures import current_view, ingest

    from apps.aiops_k8s_gateway.dsh_investigations import DshInvestigationError

    dsh_path = tmp_path / "dsh-unknown"
    dsh_path.mkdir()
    with before_retirement(monkeypatch):
        state, incidents, core, runtime = setup(dsh_path)
        incident_id, inv = ingest(incidents, monkeypatch)
        session = state.session()
        runtime.lose_receipt = True
        core.reconcile_due()
        current_view(runtime)["input_operation_id"] = "unrelated-operation"
        with state.database.connect() as conn:
            # A terminal business label cannot clear a real uncertain receipt.
            conn.execute("UPDATE investigations SET status='failed' WHERE id=?", (inv,))
            before = retirement_snapshot(conn)
        assert len(runtime.inputs) == 1 and query_count(state) == 2
    with pytest.raises(IncidentError) as dsh_unknown:
        incidents.reinvestigate(incident_id, session=session, idempotency_key="dsh-blocked")
    assert dsh_unknown.value.code == "diagnosis_outcome_unknown"
    with state.database.connect() as conn:
        after = retirement_snapshot(conn)
        before["schema_migrations"] = after["schema_migrations"]
        assert before == after
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    with pytest.raises(DshInvestigationError) as input_unknown:
        core.submit_input(session, inv, {"action": "confirm_query", "content": "retry", "idempotency_key": "retry",
                          "expected_cursor": None}, request_id="retry")
    assert input_unknown.value.code == "input_in_progress"
    assert len(runtime.inputs) == 1 and query_count(state) == 2


def test_retirement_upgrade_serializes_two_new_round_creators(tmp_path, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from test_diagnosis_retirement import before_retirement, retirement_predecessors

    with before_retirement(monkeypatch):
        env = retirement_legacy_round(tmp_path)
        terminate(env)
        with env.state.database.connect() as conn:
            retirement_predecessors(conn)
            assert conn.execute("SELECT count(*) FROM diagnosis_requests").fetchone()[0] == 1
    barrier = threading.Barrier(2)
    thread_ids = set()
    def create():
        thread_ids.add(threading.get_ident())
        barrier.wait(timeout=10)
        return env.incidents.reinvestigate(env.incident_id, session=env.session, idempotency_key="concurrent")
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(create) for _ in range(2)]
        results = [future.result(timeout=15) for future in futures]
    assert len(thread_ids) == 2 and results[0] == results[1]
    assert results[0]["sequence"] == 2 and results[0]["status"] == "queued"
    with env.state.database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM schema_migrations WHERE version=99").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM diagnosis_requests").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM investigations WHERE incident_id=?", (env.incident_id,)).fetchone()[0] == 2
        assert conn.execute("SELECT count(*) FROM dsh_investigations WHERE investigation_id=?", (results[0]["id"],)).fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM investigation_events WHERE idempotency_key='reinvestigate:concurrent'").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert env.runtime.inputs == [] and query_count(env.state) == 0
