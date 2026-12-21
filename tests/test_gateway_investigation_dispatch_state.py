"""Request persistence boundaries and unchanged real consumer behavior."""

import hashlib
import json
import sqlite3

import pytest

from apps.aiops_k8s_gateway import investigation_dispatch as dispatch
from apps.aiops_k8s_gateway.gateway_db import GatewayDatabase
from apps.aiops_k8s_gateway.investigation_events import project_latest_diagnosis_statuses
from apps.aiops_k8s_gateway.investigation_routing import is_dsh_investigation_in, is_dsh_lineage_in
from dsh_investigation_fixtures import ingest
from test_gateway_dsh_investigation_cutover import setup_evidence as setup
from test_gateway_investigation_new_round import legacy_round  # noqa: F401


@pytest.fixture
def database(tmp_path):
    return GatewayDatabase(tmp_path / "requests.db")


def round_in(conn, name, *, sequence=1, incident_id="incident", route="legacy_v1", now=100):
    conn.execute(
        "INSERT OR IGNORE INTO incidents (id,title,severity,status,created_at,updated_at) "
        "VALUES (?,'Request test','high','active',100,100)", (incident_id,),
    )
    conn.execute(
        "INSERT INTO investigations (id,incident_id,sequence,status,created_at,updated_at) "
        "VALUES (?,?,?,'completed',100,100)", (name, incident_id, sequence),
    )
    dispatch.persist_diagnosis_request(
        conn, request_id="request-" + name, investigation_id=name, now=now, ttl_seconds=30,
        routing_version=route,
    )


@pytest.mark.parametrize("status,attempt,outcome,unknown", [
    ("pending", 0, None, False), ("accepted", 0, None, True),
    ("pending", 1, None, True), ("cancelled", 1, None, True),
    ("expired", 1, None, True), ("rejected", 1, None, False),
    ("rejected", 2, None, True), ("accepted", 1, "failed", False),
    ("accepted", 1, "completed", False), ("accepted", 1, "", True),
])
def test_unknown_request_scans_all_rounds(database, status, attempt, outcome, unknown):
    with database.connect() as conn:
        round_in(conn, "old")
        round_in(conn, "latest", sequence=2)
        conn.execute("UPDATE diagnosis_requests SET status=?,attempt_count=?,outcome=? WHERE id='request-old'",
                     (status, attempt, outcome))
        conn.execute("UPDATE diagnosis_requests SET status='accepted',outcome='completed' WHERE id='request-latest'")
        assert dispatch.has_unknown_request_in(conn, "incident") is unknown
        assert not dispatch.has_unknown_request_in(conn, "missing")


def test_dsh_results_preserve_columns_and_callers_savepoints(database):
    with database.connect() as conn:
        round_in(conn, "dsh", route="dsh_alert_v1")
        round_in(conn, "legacy", incident_id="legacy")
        conn.execute("UPDATE diagnosis_requests SET last_error='keep',accepted_at=77")
        conn.execute("SAVEPOINT result")
        dispatch.store_dsh_result_in(conn, request_id="request-dsh", outcome="partial",
                                     result_json='{"provider_revision":"dsh"}', result_hash="dsh-hash", now=120)
        row = conn.execute("SELECT * FROM diagnosis_requests WHERE id='request-dsh'").fetchone()
        assert (row["status"], row["accepted_at"], row["last_error"], row["outcome"], row["updated_at"]) == (
            "accepted", 77, "keep", "partial", 120)
        assert row["result_hash"] == "dsh-hash" and row["result_json"] == '{"provider_revision":"dsh"}'
        conn.execute("ROLLBACK TO result")
        assert conn.execute("SELECT * FROM diagnosis_requests WHERE id='request-dsh'").fetchone()["status"] == "pending"
        conn.execute("RELEASE result")


def test_storage_functions_never_commit_callers_transaction(database):
    with database.connect() as conn:
        round_in(conn, "rollback")
        conn.rollback()
    with database.connect() as conn:
        assert conn.execute("SELECT 1 FROM diagnosis_requests WHERE id='request-rollback'").fetchone() is None
        round_in(conn, "committed")
    with database.connect() as conn:
        dispatch.store_dsh_result_in(conn, request_id="request-committed", outcome="partial",
                                     result_json='{}', result_hash="hash", now=150)
        conn.rollback()
        assert conn.execute("SELECT status FROM diagnosis_requests WHERE id='request-committed'").fetchone()[0] == "pending"


def test_batch_only_accepted_outcomes_and_latest_left_join(database):
    with database.connect() as conn:
        round_in(conn, "old")
        round_in(conn, "new", sequence=2)
        conn.execute("UPDATE diagnosis_requests SET outcome='completed',result_json='not-json' WHERE id='request-old'")
        assert dispatch.latest_request_states_in(conn, []) == []
        assert [dict(row) for row in dispatch.latest_request_states_in(conn, ["incident", "incident"])] == [
            {"incident_id": "incident", "is_dsh": 0, "diagnosis_outcome": None, "evidence_gate_status": None}]
        conn.execute("UPDATE diagnosis_requests SET status='accepted' WHERE id='request-new'")
        assert len(dispatch.latest_request_states_in(conn, ["incident", "missing"])) == 1
        assert dispatch.latest_investigation_in(conn, "incident")["model_revision"] is None
        assert dispatch.latest_investigation_in(conn, "missing") is None
        conn.execute("UPDATE diagnosis_requests SET result_json='not-json' WHERE id='request-new'")
        with pytest.raises(sqlite3.OperationalError, match="malformed JSON"):
            dispatch.latest_investigation_in(conn, "incident")


@pytest.mark.parametrize("source,outcomes,gate,expected", [
    ("dsh", ["succeeded"], "complete", "diagnosed"),
    ("dsh", ["succeeded"], "incomplete", "diagnosed"),
    ("dsh", ["succeeded", "partial"], "incomplete", "partial"),
    ("dsh", ["unknown-outcome"], "incomplete", "unknown-outcome"),
    ("dsh", [], "incomplete", None),
    ("handoff", ["succeeded"], "complete", "diagnosed"),
    ("routing-only", ["succeeded"], "complete", "succeeded"),
    ("legacy", ["succeeded"], "incomplete", "completed"),
    ("legacy-success", [], "incomplete", "succeeded"),
    ("dsh", ["needs_human"], "incomplete", "needs_human"),
    ("dsh", ["failed"], "incomplete", "failed"),
    ("dsh", ["malformed-json"], "incomplete", None),
])
def test_incident_outcome_normalizes_only_published_dsh_success(database, source, outcomes, gate, expected):
    # Synthetic durable rows exercise the read boundary; HTTP below uses the real publisher.
    with database.connect() as conn:
        for name, sequence in (("old", 1), ("current", 2)):
            round_in(conn, name, sequence=sequence,
                route="dsh_alert_v1" if source == "routing-only" else "legacy_v1")
        conn.execute("UPDATE diagnosis_requests SET status='accepted',outcome='succeeded',"
                     "result_json='{}',result_hash=?,accepted_at=77,last_error='keep'", ("a" * 64,))
        if source == "legacy":
            conn.execute("UPDATE diagnosis_requests SET outcome='completed' WHERE id='request-current'")
        if source == "handoff":
            conn.execute("DELETE FROM diagnosis_requests WHERE id='request-current'")
        linked = source in {"dsh", "handoff"}
        for name in (["old", "current"] if linked else ["old"]):
            request = None if name == "current" and source == "handoff" else "request-" + name
            conn.execute("INSERT INTO dsh_investigations "
                         "(investigation_id,request_id,native_id,ingress_verified,target_snapshot_json,"
                         "binding_fingerprint,created_at,start_policy) VALUES (?,?,?,0,'{}','frozen',100,?)",
                         (name, request, "native-" + name, "explicit" if request is None else "automatic_alert"))
        conn.execute("INSERT INTO investigation_judgments "
                     "(investigation_id,summary,evidence_gate_status,next_evidence_guidance_json) "
                     "VALUES ('current','retained judgment',?,'[]')", (gate,))
        for name, statuses in (("old", ["succeeded"]), ("current", outcomes)):
            for event_id, status in enumerate(statuses, 1):
                payload = "not-json" if status == "malformed-json" else json.dumps({"status": status})
                conn.execute("INSERT INTO investigation_events "
                             "(investigation_id,event_id,idempotency_key,event_type,payload_json,content_hash,created_at) "
                             "VALUES (?,?,?,'diagnosis.output',?,?,100)",
                             (name, event_id, str(event_id), payload, hashlib.sha256(payload.encode()).hexdigest()))
        # A native terminal is not a published diagnosis, even with a succeeded request.
        conn.execute("INSERT INTO investigation_events "
                     "(investigation_id,event_id,idempotency_key,event_type,payload_json,content_hash,created_at) "
                     "VALUES ('current',99,'terminal','diagnosis.execution',?, ?,100)",
                     ('{"execution":"completed","terminal_reconciled":true}', "b" * 64))
        before = list(conn.iterdump())
        unknown = (dispatch.has_unknown_request_in(conn, "incident"),
                   dispatch.has_unknown_legacy_request_in(conn, "incident"))
        if outcomes == ["malformed-json"]:
            with pytest.raises(sqlite3.OperationalError, match="malformed JSON"):
                project_latest_diagnosis_statuses(conn, ["incident"])
        else:
            rows = dispatch.latest_request_states_in(conn, ["incident", "incident", "missing"])
            assert len(rows) == 1 and rows[0]["is_dsh"] == int(linked)
            assert project_latest_diagnosis_statuses(conn, ["incident", "incident", "missing"]) == {
                "incident": {"diagnosis_outcome": expected, "evidence_gate_status": gate}}
        assert list(conn.iterdump()) == before
        assert (dispatch.has_unknown_request_in(conn, "incident"),
                dispatch.has_unknown_legacy_request_in(conn, "incident")) == unknown


def test_request_route_is_status_independent_and_scope_is_exclusive(database):
    with database.connect() as conn:
        round_in(conn, "dsh", route="dsh_alert_v1")
        conn.execute("UPDATE diagnosis_requests SET status='cancelled'")
        assert dispatch.has_dsh_request_in(conn, investigation_id="dsh")
        assert dispatch.has_dsh_request_in(conn, incident_id="incident")
        assert not dispatch.has_dsh_request_in(conn, investigation_id="missing")
        with pytest.raises(ValueError, match="exactly one"):
            dispatch.has_dsh_request_in(conn)


@pytest.mark.parametrize("shape", ["missing", "accepted-null", "pending-bad", "accepted-good", "accepted-bad"])
def test_consumer_workbench_keeps_null_left_join_and_malformed_json(tmp_path, shape):
    from types import SimpleNamespace
    from apps.aiops_k8s_gateway.connector_identity import ConnectorIdentity
    from apps.aiops_k8s_gateway.incident import AlertSignal, IncidentService

    state, _, _, _ = setup(tmp_path)
    # Historical left-join semantics must not depend on the current default route.
    incidents = IncidentService(state.database, state.catalog, ConnectorIdentity(state.database), clock=lambda: state.now[0],
        persist_alert_request_in=lambda conn, trusted_ingress=None, **fields: dispatch.persist_diagnosis_request(
            conn, routing_version="legacy_v1", **fields))
    incident_id = incidents.ingest(AlertSignal("left-join", "Legacy", "firing", "high", "cluster-test", "shop",
        workload_kind="Deployment", workload_name="checkout"))["incident"]["id"]
    with state.database.connect() as conn:
        old_id = conn.execute("SELECT id FROM investigations WHERE incident_id=?", (incident_id,)).fetchone()[0]
    env = SimpleNamespace(state=state, incidents=incidents, incident_id=incident_id, old_id=old_id)
    with env.state.database.connect() as conn:
        if shape == "missing":
            conn.execute("DELETE FROM diagnosis_requests WHERE investigation_id=?", (env.old_id,))
        else:
            status = "pending" if shape == "pending-bad" else "accepted"
            result = None if shape == "accepted-null" else ('{"provider_revision":"exact-revision"}' if shape == "accepted-good" else 'not-json')
            conn.execute("UPDATE diagnosis_requests SET status=?,result_json=? WHERE investigation_id=?", (status, result, env.old_id))
    if shape == "accepted-bad":
        with pytest.raises(sqlite3.OperationalError, match="malformed JSON"):
            env.incidents.workbench(env.incident_id, team_ids=None, actor_capabilities=[])
    else:
        view = env.incidents.workbench(env.incident_id, team_ids=None, actor_capabilities=[])
        assert view["investigation"] is not None
        assert view["investigation"]["id"] == env.old_id
        assert view["investigation"]["model_revision"] == ("exact-revision" if shape == "accepted-good" else None)


def test_consumer_explicit_handoff_and_batch_projection_keep_owners(legacy_round):
    env = legacy_round
    with env.state.database.connect() as conn:
        conn.execute("UPDATE investigations SET status='terminated' WHERE id=?", (env.old_id,))
    new = env.incidents.reinvestigate(env.incident_id, session=env.session, idempotency_key="explicit")
    with env.state.database.connect() as conn:
        assert conn.execute("SELECT 1 FROM diagnosis_requests WHERE investigation_id=?", (new["id"],)).fetchone() is None
        assert is_dsh_investigation_in(conn, new["id"]) and is_dsh_lineage_in(conn, env.incident_id)
        assert not is_dsh_investigation_in(conn, "missing") and not is_dsh_lineage_in(conn, "missing")
        # A request outcome from the old round never replaces the latest explicit round.
        conn.execute("UPDATE diagnosis_requests SET status='accepted',outcome='completed' WHERE investigation_id=?", (env.old_id,))
        assert project_latest_diagnosis_statuses(conn, [env.incident_id, env.incident_id, "missing"]) == {
            env.incident_id: {"diagnosis_outcome": None, "evidence_gate_status": None}}
        assert project_latest_diagnosis_statuses(conn, []) == {}


def test_consumer_dsh_reconcile_keeps_accepted_at_and_last_error(tmp_path, monkeypatch):
    state, incidents, core, runtime = setup(tmp_path)
    incident_id, investigation_id = ingest(incidents, monkeypatch)
    with state.database.connect() as conn:
        conn.execute("UPDATE diagnosis_requests SET accepted_at=77,last_error='retained' WHERE investigation_id=?", (investigation_id,))
    assert core.reconcile_due() == 1
    assert core.analysis(state.session(), investigation_id, request_id="result")["result_projected"]
    with state.database.connect() as conn:
        row = conn.execute("SELECT * FROM diagnosis_requests WHERE investigation_id=?", (investigation_id,)).fetchone()
        assert row["accepted_at"] == 77 and row["last_error"] == "retained"
        assert row["status"] == "accepted" and row["outcome"] == "partial"
        # dsh event output owns its status even if a request row carries another value.
        conn.execute("UPDATE diagnosis_requests SET outcome='failed' WHERE investigation_id=?", (investigation_id,))
        assert project_latest_diagnosis_statuses(conn, [incident_id])[incident_id]["diagnosis_outcome"] == "partial"
    assert len(runtime.inputs) == 1


def test_consumer_http_adapters_serialize_real_read_models_without_socket(legacy_round):
    import json
    from types import SimpleNamespace
    from apps.aiops_k8s_gateway.incident_http import IncidentHTTPAdapter
    from apps.aiops_k8s_gateway.dsh_investigation_http import DshInvestigationHTTPAdapter

    env = legacy_round
    session = env.state.session()
    responses = []
    handler = SimpleNamespace(command="GET", path="", headers={},
        write_json=lambda status, value: responses.append((int(status), json.dumps(value, sort_keys=True).encode())))
    error = lambda code, message, request_id: {"error": code, "message": message, "request_id": request_id}
    identity = lambda _: (session, "bearer")
    request_id = lambda _: "adapter-read"
    incidents = IncidentHTTPAdapter(env.state.sessions.actor_view, env.incidents,
        SimpleNamespace(list_for_incident_for_actor=lambda *args, **kwargs: []),
        SimpleNamespace(access_for_projection=lambda *args, **kwargs: True), identity, request_id, error)
    handler.path = f"/api/v1/incidents/{env.incident_id}/workbench"
    assert incidents.dispatch(handler, handler.path)
    assert responses[-1][0] == 200
    assert json.loads(responses[-1][1])["investigation"]["model_revision"] is None
    analysis = DshInvestigationHTTPAdapter(env.core, identity, lambda *_: True, request_id, error)
    handler.path = f"/api/v1/investigations/{env.old_id}/analysis"
    assert analysis.dispatch(handler, handler.path)
    assert responses[-1][0] == 200 and json.loads(responses[-1][1])["analysis"]["engine"] == "diagnosis"
    handler.path = "/api/v1/investigations/missing/analysis"
    assert analysis.dispatch(handler, handler.path)
    assert responses[-1][0] == 404 and json.loads(responses[-1][1])["error"] == "not_found"


def test_consumer_dsh_publication_failure_rolls_back_request(tmp_path, monkeypatch):
    state, incidents, core, runtime = setup(tmp_path)
    incident_id, investigation_id = ingest(incidents, monkeypatch)
    assert core.reconcile_due() == 1
    with state.database.connect() as conn:
        before = dict(conn.execute("SELECT * FROM diagnosis_requests WHERE investigation_id=?", (investigation_id,)).fetchone())
        # Abort after projector effects, at the migrated request writeback.
        conn.execute("CREATE TRIGGER abort_request BEFORE UPDATE OF result_json ON diagnosis_requests "
                     "BEGIN SELECT RAISE(ABORT,'audit boundary failed'); END")
    with pytest.raises(sqlite3.IntegrityError, match="audit boundary failed"):
        core.analysis(state.session(), investigation_id, request_id="audit-failure")
    with state.database.connect() as conn:
        assert dict(conn.execute("SELECT * FROM diagnosis_requests WHERE investigation_id=?", (investigation_id,)).fetchone()) == before
        assert conn.execute("SELECT projected FROM dsh_investigation_inputs WHERE investigation_id=?", (investigation_id,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM investigation_judgments WHERE investigation_id=?", (investigation_id,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM investigation_events WHERE investigation_id=? AND event_type='diagnosis.output'", (investigation_id,)).fetchone()[0] == 0
    assert len(runtime.inputs) == 1


def test_legacy_only_unknown_guard_keeps_original_query_and_scans_earlier_rounds(database):
    with database.connect() as conn:
        round_in(conn,'dsh-round',sequence=2,route='dsh_alert_v1')
        conn.execute("UPDATE diagnosis_requests SET status='accepted',attempt_count=1 WHERE investigation_id='dsh-round'")
        assert dispatch.has_unknown_request_in(conn,'incident')
        assert not dispatch.has_unknown_legacy_request_in(conn,'incident')
        round_in(conn,'legacy-round',sequence=1)
        conn.execute("UPDATE diagnosis_requests SET status='accepted',attempt_count=1 WHERE investigation_id='legacy-round'")
        assert dispatch.has_unknown_legacy_request_in(conn,'incident')
        conn.execute("UPDATE diagnosis_requests SET outcome='partial' WHERE investigation_id='legacy-round'")
        assert not dispatch.has_unknown_legacy_request_in(conn,'incident')
        assert dispatch.has_unknown_request_in(conn,'incident')


def test_default_incident_service_creates_dsh_route_without_granting_alert_authority(tmp_path):
    from apps.aiops_k8s_gateway.connector_identity import ConnectorIdentity
    from apps.aiops_k8s_gateway.incident import AlertSignal, IncidentService
    from apps.aiops_k8s_gateway.resource_authorization import ResourceReadError

    state, _, core, runtime = setup(tmp_path)
    incidents = IncidentService(state.database, state.catalog, ConnectorIdentity(state.database),
                               clock=lambda: state.now[0])
    with state.database.connect() as conn:
        commands_before = [tuple(row) for row in conn.execute("SELECT * FROM connector_commands ORDER BY rowid")]
    created = incidents.ingest(AlertSignal("default-route", "DefaultRoute", "firing", "high",
        "cluster-test", "shop", workload_kind="Deployment", workload_name="checkout"))
    view = incidents.workbench(created["incident"]["id"], team_ids=None, actor_capabilities=[])
    investigation_id = view["investigation"]["id"]
    with state.database.connect() as conn:
        request = conn.execute("SELECT * FROM diagnosis_requests WHERE investigation_id=?", (investigation_id,)).fetchone()
        link = conn.execute("SELECT * FROM dsh_investigations WHERE investigation_id=?", (investigation_id,)).fetchone()
        assert request["routing_version"] == "dsh_alert_v1"
        assert link["request_id"] == request["id"] and link["ingress_verified"] == 0
        assert conn.execute("SELECT count(*) FROM investigation_principals").fetchone()[0] == 0
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    with pytest.raises(ResourceReadError) as denied:
        state.authorization.authorize_alert_read(investigation_id, request_id="no-source-proof")
    assert denied.value.code == "untrusted_ingress"
    assert runtime.inputs == []
    assert core.reconcile_due() == 1
    assert runtime.inputs == []
    with state.database.connect() as conn:
        assert [tuple(row) for row in conn.execute("SELECT * FROM connector_commands ORDER BY rowid")] == commands_before
        assert conn.execute("SELECT error_code FROM dsh_investigations WHERE investigation_id=?", (investigation_id,)).fetchone()[0] == "untrusted_ingress"
        assert conn.execute("SELECT count(*) FROM dsh_investigation_inputs").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM investigation_events WHERE investigation_id=? AND event_type='diagnosis.execution' AND json_extract(payload_json,'$.error_code')='untrusted_ingress'", (investigation_id,)).fetchone()[0] == 1



def test_default_dsh_alert_uses_current_permissions_and_durable_audit(tmp_path, monkeypatch):
    from apps.aiops_k8s_gateway.connector_identity import ConnectorIdentity
    from apps.aiops_k8s_gateway.incident import IncidentService
    from apps.aiops_k8s_gateway.resource_authorization import ResourceReadError

    state, configured, core, runtime = setup(tmp_path)
    incidents = IncidentService(state.database, state.catalog, ConnectorIdentity(state.database),
        clock=lambda: state.now[0], alert_sources=configured.test_sources)
    incidents.test_sources = configured.test_sources
    incident_id, investigation_id = ingest(incidents, monkeypatch)
    assert runtime.inputs == []
    scope = state.authorization.authorize_resource_read(state.session(), state.target_id, request_id="default-user-allow")
    assert scope.actor_id == state.users["alice"]
    with pytest.raises(ResourceReadError) as denied:
        state.authorization.authorize_resource_read(state.session("admin"), state.target_id, request_id="default-admin-deny")
    assert denied.value.code == "not_found"
    assert runtime.inputs == []
    with state.database.connect() as conn:
        request_id = conn.execute("SELECT id FROM diagnosis_requests WHERE investigation_id=? AND routing_version='dsh_alert_v1'", (investigation_id,)).fetchone()[0]
        assert conn.execute("SELECT count(*) FROM dsh_investigation_inputs").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM connector_commands WHERE json_extract(parameters_json,'$.resource_kind')='deployments'").fetchone()[0] == 0
    assert core.reconcile_due() == 1 and len(runtime.inputs) == 1
    assert core.analysis(state.session(), investigation_id, request_id="default-result")["result_projected"]
    with state.database.connect() as conn:
        allowed = conn.execute("SELECT actor_id,result FROM admin_audit WHERE request_id='default-user-allow' AND action='resource_read_authorize'").fetchone()
        rejected = conn.execute("SELECT actor_id,result FROM admin_audit WHERE request_id='default-admin-deny' AND action='resource_read_denied'").fetchone()
        dispatched = conn.execute("SELECT actor_id,result FROM admin_audit WHERE request_id=? AND action='dsh_input_dispatch'", (request_id,)).fetchone()
        assert tuple(allowed) == (state.users["alice"], "authorized")
        assert tuple(rejected) == (state.users["admin"], "not_found")
        assert tuple(dispatched) == ("system:alert_automation", "authorized")
        assert conn.execute("SELECT count(*) FROM admin_audit WHERE action='resource_read_authorize' AND actor_id=?", ("alert:"+investigation_id,)).fetchone()[0] >= 1
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert incidents.workbench(incident_id, team_ids=None, actor_capabilities=[])["investigation"]["status"] == "completed"
