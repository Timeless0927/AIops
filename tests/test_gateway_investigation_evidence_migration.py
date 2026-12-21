"""Forward migration preserves historical facts and rejects false observation shapes."""

import json
import sqlite3

import pytest

from apps.aiops_k8s_gateway import gateway_db
from apps.aiops_k8s_gateway.evidence_decisions import project, record_diagnosis_facts
from apps.aiops_k8s_gateway.investigation_events import append_event
from apps.aiops_k8s_gateway.tool_access import ToolAccess  # noqa: F401 - actual shared schema owner
from dsh_investigation_fixtures import ingest, setup


@pytest.fixture
def old_evidence(tmp_path, monkeypatch):
    sql = gateway_db._MIGRATIONS[89]
    with monkeypatch.context() as prior:
        prior.delitem(gateway_db._MIGRATIONS, 89)
        prior.delitem(gateway_db._MIGRATIONS, 92)
        prior.delitem(gateway_db._MIGRATIONS, 93)
        state, incidents, _, _ = setup(tmp_path)
        incident, investigation = ingest(incidents, monkeypatch)
        step = dict(id="old-step", purpose="历史观测", source="k8s",
            scope=dict(cluster_id="cluster-test", namespace="shop", workload_kind="Deployment", workload_name="checkout"),
            state="succeeded", result="original result", impact="original impact", evidence_references=["old-fact"],
            missing_guidance=None, observed_at=state.now[0]-10, expires_at=state.now[0]+290)
        with state.database.connect() as conn:
            record_diagnosis_facts(conn, request_id="old-request", investigation_id=investigation,
                payload={"evidence_steps": [step], "diagnosis": {"summary": "old judgment"}}, created_at=state.now[0])
            append_event(conn, investigation_id=investigation, event_type="evidence_step.changed",
                         idempotency_key="history", payload=step, created_at=state.now[0])
            original = tuple(conn.execute("SELECT * FROM evidence_steps").fetchone())
            event = tuple(tuple(row) for row in conn.execute("SELECT * FROM investigation_events ORDER BY event_id"))
    return state, investigation, original, event, sql


def test_forward89_preserves_every_old_column_event_and_constraint(old_evidence):
    state, investigation, original, event, _ = old_evidence
    with state.database.connect() as conn:
        row = tuple(conn.execute("SELECT * FROM evidence_steps").fetchone())
        assert row[:-2] == original and row[-2:] == (None, None)
        assert tuple(tuple(row) for row in conn.execute("SELECT * FROM investigation_events ORDER BY event_id")) == event
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("SELECT count(*) FROM schema_migrations WHERE version=89").fetchone()[0] == 1
        indexes = {item[1] for item in conn.execute("PRAGMA index_list(evidence_steps)")}
        assert "evidence_steps_by_investigation" in indexes
        step = project(conn, investigation, now=state.now[0])["evidence_steps"][0]
        assert step["observed_at"] == state.now[0]-10 and step["attempt_started_at"] is None
    with state.database.connect() as conn:
        assert tuple(conn.execute("SELECT * FROM evidence_steps").fetchone()) == row
        assert tuple(tuple(row) for row in conn.execute("SELECT * FROM investigation_events ORDER BY event_id")) == event


@pytest.mark.parametrize("mutation", [
    {"state": "succeeded"}, {"observed_at": 0}, {"expires_at": 0},
    {"attempt_finished_at": 99}, {"attempt_finished_at": 100},
    {"attempt_started_at": None}, {"missing_guidance": None},
    {"result": "not observed"}, {"evidence_references_json": '["fake"]'},
    {"attempt_started_at": float("inf")},
])
def test_database_rejects_unobserved_success_and_invalid_attempt_time(old_evidence, mutation):
    state, investigation, _, _, _ = old_evidence
    with state.database.connect() as conn:
        row = dict(conn.execute("SELECT * FROM evidence_steps").fetchone())
        row.update(id="new-attempt", sequence=2, state="running", result=None, observed_at=None, expires_at=None,
                   attempt_started_at=100, attempt_finished_at=None, evidence_references_json="[]", missing_guidance="in progress")
        row.update(mutation)
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(f"INSERT INTO evidence_steps ({','.join(row)}) VALUES ({','.join('?' for _ in row)})", tuple(row.values()))


def test_failed_forward89_rolls_back_schema_rows_and_version_then_can_retry(old_evidence, monkeypatch):
    state, _, original, event, sql = old_evidence
    monkeypatch.setitem(gateway_db._MIGRATIONS, 89, sql + "\nINSERT INTO deliberately_missing VALUES (1);\n")
    with pytest.raises(sqlite3.OperationalError, match="deliberately_missing"):
        state.database.connect()
    # Inspect the failed migration without invoking the auto-upgrader again.
    with sqlite3.connect(state.database.db_path) as conn:
        assert tuple(conn.execute("SELECT * FROM evidence_steps").fetchone()) == original
        assert tuple(tuple(row) for row in conn.execute("SELECT * FROM investigation_events ORDER BY event_id")) == event
        assert conn.execute("SELECT count(*) FROM schema_migrations WHERE version=89").fetchone()[0] == 0
        assert not any(row[0].endswith("e89") for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'"))
    monkeypatch.setitem(gateway_db._MIGRATIONS, 89, sql)
    with state.database.connect() as conn:
        assert tuple(conn.execute("SELECT * FROM evidence_steps").fetchone())[:-2] == original
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
