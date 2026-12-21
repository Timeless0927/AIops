"""Bounded native reconciliation progresses past old terminal/unknown inputs."""

import json

import pytest

from apps.aiops_k8s_gateway.dsh_investigations import DshInvestigations
from apps.aiops_k8s_gateway.gateway_db import GatewayDatabase
from test_gateway_dsh_investigation_cutover import setup_evidence as setup
from dsh_investigation_fixtures import query_count


def _batch(incidents, monkeypatch, count=21):
    body = {"alerts": [{"fingerprint": f"batch-{index}", "status": "firing", "startsAt": "2026-10-26T00:00:00Z", "labels": {
        "alertname": f"Alert-{index}", "cluster": "cluster-test", "namespace": "shop", "deployment": "checkout",
    }} for index in range(count)]}
    sources = incidents.test_sources
    verified = sources.authenticate("test-source", json.dumps(body).encode(),
        {"Authorization": "Bearer fake-dsh-investigation-only-secret"}, "batch-source")
    result = incidents.ingest_source(verified.signals, verified_ingress=verified, request_id=verified.request_id)
    assert len(result["receipts"]) == count
    return [incidents.workbench(item["incident_id"], team_ids=None,
        actor_capabilities=["view_incident"])["investigation"]["id"] for item in result["receipts"]]


def _published(database, investigation_id):
    with database.connect() as conn:
        execution = conn.execute("SELECT execution FROM dsh_investigations WHERE investigation_id=?", (investigation_id,)).fetchone()[0]
        projected = conn.execute("SELECT projected FROM dsh_investigation_inputs WHERE investigation_id=? ORDER BY rowid DESC LIMIT 1",
                                 (investigation_id,)).fetchone()[0]
        notifications = conn.execute("""SELECT count(*) FROM notification_requests
            WHERE json_extract(request_json,'$.event_type')='investigation.partial'
              AND json_extract(request_json,'$.subject.id')=?""", (investigation_id,)).fetchone()[0]
    return execution, projected, notifications


def _counts(state):
    with state.database.connect() as conn:
        return tuple(conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                     for table in ("investigation_events", "notification_requests"))


def _old_rows(database, ids):
    with database.connect() as conn:
        return {table: [tuple(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")
                        if row[key] in ids]
                for table, key in (("investigations", "id"), ("dsh_investigations", "investigation_id"),
                                   ("dsh_investigation_inputs", "investigation_id"),
                                   ("investigation_events", "investigation_id"),
                                   ("diagnosis_requests", "investigation_id"))}


@pytest.mark.parametrize("scope", ["ids", "boundary"])
def test_scoped_first_input_and_completion_leave_old_rows_unchanged(tmp_path, monkeypatch, scope):
    state, incidents, core, runtime = setup(tmp_path)
    old = _batch(incidents, monkeypatch, count=3)
    core.reconcile_due(investigation_ids=frozenset(old[:2]))
    with state.database.connect() as conn:
        conn.execute("UPDATE dsh_investigation_inputs SET admission='uncertain' WHERE investigation_id=?", (old[0],))
    # The fresh Runtime has no old native history; visiting an old latest would alter it.
    runtime.views.clear()
    cutoff = state.now[0]
    state.now[0] += 1
    new = _batch(incidents, monkeypatch, count=4)[-1]
    before = _old_rows(state.database, old)
    options = ({"investigation_ids": frozenset({new})} if scope == "ids" else
               {"created_after": cutoff, "deployment_target_id": state.target_id})
    assert core.reconcile_due(limit=1, **options) == 1
    assert len(runtime.inputs) == 3
    assert _old_rows(state.database, old) == before
    assert core.reconcile_due(limit=1, **options) == 1
    assert _published(state.database, new) == ("completed", 1, 1)
    assert _old_rows(state.database, old) == before
    assert core.reconcile_due(limit=1, **options) == 0
    assert len(runtime.inputs) == 3


def test_empty_scope_never_connects_or_calls_runtime():
    class NoDatabase:
        def connect(self):
            raise AssertionError("empty scope must not connect")
    core = object.__new__(DshInvestigations)
    core.db = NoDatabase()
    assert core.reconcile_due(investigation_ids=frozenset()) == 0


def test_default_automatic_investigation_does_not_dispatch(tmp_path, monkeypatch):
    state, incidents, configured, runtime = setup(tmp_path)
    _batch(incidents, monkeypatch, count=1)
    core = DshInvestigations(state.database, state.reads, runtime, lambda: runtime.digest,
        authorization=state.authorization, process_epoch="default-auto-disabled", model_status=configured.model_status)
    before = _counts(state)
    assert core.reconcile_due() == 0
    assert not runtime.inputs and _counts(state) == before


def test_boundary_excludes_equal_cutoff_and_other_target(tmp_path, monkeypatch):
    state, incidents, core, runtime = setup(tmp_path)
    ids = _batch(incidents, monkeypatch, count=2)
    cutoff = state.now[0]
    with state.database.connect() as conn:
        row = conn.execute("SELECT target_snapshot_json FROM dsh_investigations WHERE investigation_id=?", (ids[1],)).fetchone()
        target = json.loads(row[0])
        target["deployment_target_id"] = "another-target"
        conn.execute("UPDATE dsh_investigations SET created_at=?,target_snapshot_json=? WHERE investigation_id=?",
                     (cutoff + 1, json.dumps(target), ids[1]))
    before = _old_rows(state.database, ids)
    assert core.reconcile_due(created_after=cutoff, deployment_target_id=state.target_id) == 0
    assert _old_rows(state.database, ids) == before and not runtime.inputs


@pytest.mark.parametrize("terminal", ["failed", "interrupted", "invalid_output"])
def test_twenty_settled_inputs_do_not_starve_the_next_result(tmp_path, monkeypatch, terminal):
    state, incidents, core, runtime = setup(tmp_path)
    ids = _batch(incidents, monkeypatch)
    assert core.reconcile_due() == 20
    for view in runtime.views.values():
        if terminal == "invalid_output":
            view["result"]["text"] = "invalid JSON"
        else:
            view["execution"] = terminal
    for _ in range(4):
        assert core.reconcile_due() <= 20
    # Inspect the business projection directly; analysis GET would bypass the worker bug.
    assert _published(state.database, ids[-1]) == ("completed", 1, 1)
    counts = _counts(state)
    assert core.reconcile_due() == 0
    assert _counts(state) == counts
    assert query_count(state) == len(runtime.inputs) == 21


def test_unknown_and_reserved_rotate_persistently_without_replay(tmp_path, monkeypatch):
    state, incidents, core, runtime = setup(tmp_path)
    ids = _batch(incidents, monkeypatch)
    core.reconcile_due()
    old_native_ids = list(runtime.views)
    for index, native_id in enumerate(old_native_ids):
        view = runtime.views[native_id]
        if index % 2 == 0:
            view["execution"] = "unknown"
        else:
            with state.database.connect() as conn:
                conn.execute("UPDATE dsh_investigation_inputs SET admission='reserved',process_epoch='dead-process' WHERE investigation_id=?", (ids[index],))
            view.update(execution="not_started", input_operation_id=None, model_revision=None)

    def restart():
        return DshInvestigations(GatewayDatabase(state.database.db_path), state.reads, runtime, lambda: runtime.digest,
            authorization=state.authorization, process_epoch="rebuilt-gateway", model_status=core.model_status,
            clock=lambda: state.now[0], automatic_investigation_enabled=True)

    # Rebuild for every batch with a fixed clock; fairness cannot live in memory or wall-clock ties.
    for _ in range(4):
        assert restart().reconcile_due() <= 20
    assert _published(state.database, ids[-1]) == ("completed", 1, 1)
    assert query_count(state) == len(runtime.inputs) == 21
    with state.database.connect() as conn:
        assert {row[0] for row in conn.execute("SELECT execution FROM dsh_investigations WHERE investigation_id != ?", (ids[-1],))} == {"unknown"}
    # A previously unknown native result can still finish through read-only reconciliation.
    runtime.views[old_native_ids[0]]["execution"] = "completed"
    for _ in range(2):
        restart().reconcile_due()
    assert _published(state.database, ids[0]) == ("completed", 1, 1)
    counts = _counts(state)
    for _ in range(2):
        restart().reconcile_due()
    assert _counts(state) == counts
    assert query_count(state) == len(runtime.inputs) == 21


def test_deep_model_json_fails_closed_without_stopping_later_results_or_get(tmp_path, monkeypatch):
    state, incidents, core, runtime = setup(tmp_path)
    ids = _batch(incidents, monkeypatch, count=2)
    assert core.reconcile_due() == 2
    # Valid native operation/terminal proof with an untrusted body below the 16k text bound.
    next(iter(runtime.views.values()))["result"]["text"] = "[" * 1200 + "0" + "]" * 1200
    assert core.reconcile_due() == 2
    assert _published(state.database, ids[-1]) == ("completed", 1, 1)
    counts = _counts(state)
    session = state.session()
    for _ in range(2):
        view = core.analysis(session, ids[0], request_id="invalid-output-get")
        assert view["execution"] == "failed" and view["error_code"] == "invalid_output"
        assert not view["result_projected"]
        assert view["latest_submission"]["error_code"] == "invalid_output"
        assert "RecursionError" not in json.dumps(view)
        assert core.reconcile_due() == 0
    with state.database.connect() as conn:
        incident_id = conn.execute("SELECT incident_id FROM investigations WHERE id=?", (ids[0],)).fetchone()[0]
    snapshot = incidents.workbench(incident_id, team_ids=None, actor_capabilities=["view_incident"])
    assert snapshot["judgment"] is None
    assert len(snapshot["evidence_steps"]) == 1
    assert snapshot["evidence_steps"][0]["state"] == "succeeded"
    assert snapshot["evidence_steps"][0]["observed_at"] == state.now[0]
    assert snapshot["recommended_actions"] == []
    assert _counts(state) == counts
    assert query_count(state) == len(runtime.inputs) == 2
