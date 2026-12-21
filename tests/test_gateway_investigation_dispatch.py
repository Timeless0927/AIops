"""Investigation dispatch creation, durable constraints and metric contract."""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import pytest

# Assemble the existing schema owners without importing the legacy delivery engine.
from apps.aiops_k8s_gateway import connector_commands, connector_enrollments, incident  # noqa: F401
from apps.aiops_k8s_gateway import gateway_db
from apps.aiops_k8s_gateway.gateway_db import GatewayDatabase
from apps.aiops_k8s_gateway.investigation_dispatch import InvestigationDispatch, persist_diagnosis_request


@pytest.fixture
def database(tmp_path: Path) -> GatewayDatabase:
    return GatewayDatabase(tmp_path / "gateway.db")


def _investigation_in(conn: sqlite3.Connection, investigation_id: str) -> None:
    conn.execute(
        "INSERT INTO incidents (id,title,severity,status,created_at,updated_at) "
        "VALUES (?, 'Dispatch test', 'high', 'active', 100, 100)",
        (f"incident-{investigation_id}",),
    )
    conn.execute(
        "INSERT INTO investigations (id,incident_id,sequence,status,created_at,updated_at) "
        "VALUES (?, ?, 1, 'queued', 100, 100)",
        (investigation_id, f"incident-{investigation_id}"),
    )


def test_migration_7_sql_is_immutable() -> None:
    normalized_sql = " ".join(gateway_db._MIGRATIONS[7].split())  # noqa: SLF001
    assert hashlib.sha256(normalized_sql.encode("utf-8")).hexdigest() == (
        "4329cae0babe3bbc124e038df0f73aaf184242a2f8833bfe9dfdfc3e7aa181e5"
    ), "Migration 7 SQL is immutable; register schema changes as a new migration."


@pytest.mark.parametrize("route", [None, "dsh_alert_v1"])
def test_request_is_created_in_the_investigation_transaction(database, route) -> None:
    with database.connect() as conn:
        _investigation_in(conn, "investigation-1")
        persist_diagnosis_request(
            conn, request_id="request-1", investigation_id="investigation-1", now=100, ttl_seconds=30,
            **({"routing_version": route} if route else {}),
        )
    with GatewayDatabase(database.db_path).connect() as conn:
        row = dict(conn.execute("SELECT * FROM diagnosis_requests WHERE id='request-1'").fetchone())
        assert row == {
            "id": "request-1", "investigation_id": "investigation-1", "status": "pending",
            "attempt_count": 0, "next_attempt_at": 100.0, "deadline_at": 130.0, "last_error": None,
            "result_hash": None, "result_json": None, "outcome": None, "created_at": 100.0,
            "updated_at": 100.0, "accepted_at": None, "routing_version": route or "legacy_v1",
        }
        assert conn.execute("SELECT COUNT(*) FROM schema_migrations WHERE version=7").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_request_rolls_back_with_its_investigation(database) -> None:
    with pytest.raises(RuntimeError, match="abort creation"), database.connect() as conn:
        _investigation_in(conn, "investigation-1")
        persist_diagnosis_request(
            conn, request_id="request-1", investigation_id="investigation-1", now=100, ttl_seconds=30,
        )
        raise RuntimeError("abort creation")
    with database.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM diagnosis_requests").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM investigations").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM incidents").fetchone()[0] == 0


def test_request_requires_an_investigation_and_is_unique_per_investigation(database) -> None:
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"), database.connect() as conn:
        persist_diagnosis_request(
            conn, request_id="orphan", investigation_id="missing", now=100, ttl_seconds=30,
        )
    with database.connect() as conn:
        _investigation_in(conn, "investigation-1")
        persist_diagnosis_request(
            conn, request_id="request-1", investigation_id="investigation-1", now=100, ttl_seconds=30,
        )
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"), database.connect() as conn:
        persist_diagnosis_request(
            conn, request_id="request-2", investigation_id="investigation-1", now=101, ttl_seconds=30,
        )


def test_dsh_request_keeps_its_foreign_key_and_immutable_route(database) -> None:
    with database.connect() as conn:
        _investigation_in(conn, "investigation-1")
        persist_diagnosis_request(
            conn, request_id="request-1", investigation_id="investigation-1", now=100, ttl_seconds=30,
            routing_version="dsh_alert_v1",
        )
        conn.execute(
            "INSERT INTO dsh_investigations (investigation_id,request_id,native_id,ingress_verified,created_at) "
            "VALUES ('investigation-1','request-1','native-1',1,100)",
        )
    with pytest.raises(sqlite3.IntegrityError, match="immutable Investigation route"), database.connect() as conn:
        conn.execute("UPDATE diagnosis_requests SET routing_version='legacy_v1' WHERE id='request-1'")
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"), database.connect() as conn:
        conn.execute("DELETE FROM diagnosis_requests WHERE id='request-1'")
    with database.connect() as conn:
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_metrics_count_pending_requests_on_both_routes_and_preserve_exposition(database) -> None:
    dispatch = InvestigationDispatch(database, clock=lambda: 150.25)
    with database.connect() as conn:
        for investigation_id, created_at, route in (
            ("legacy", 100, "legacy_v1"), ("dsh", 110, "dsh_alert_v1"),
            ("accepted", 80, "legacy_v1"), ("rejected", 70, "legacy_v1"),
            ("expired", 60, "legacy_v1"), ("cancelled", 50, "dsh_alert_v1"),
        ):
            _investigation_in(conn, investigation_id)
            persist_diagnosis_request(
                conn, request_id=f"request-{investigation_id}", investigation_id=investigation_id,
                now=created_at, ttl_seconds=30, routing_version=route,
            )
            if investigation_id not in {"legacy", "dsh"}:
                conn.execute("UPDATE diagnosis_requests SET status=? WHERE investigation_id=?",
                             (investigation_id, investigation_id))
    assert dispatch.metrics() == (
        "# HELP aiops_gateway_diagnosis_requests Current pending Diagnosis Requests\n"
        "# TYPE aiops_gateway_diagnosis_requests gauge\n"
        "aiops_gateway_diagnosis_requests 2\n"
        "# HELP aiops_gateway_diagnosis_request_oldest_age_seconds Age of the oldest pending Diagnosis Request\n"
        "# TYPE aiops_gateway_diagnosis_request_oldest_age_seconds gauge\n"
        "aiops_gateway_diagnosis_request_oldest_age_seconds 50.2\n"
    )
    with database.connect() as conn:
        conn.execute("UPDATE diagnosis_requests SET status='accepted' WHERE investigation_id='legacy'")
    assert "aiops_gateway_diagnosis_requests 1\n" in dispatch.metrics()
    assert "aiops_gateway_diagnosis_request_oldest_age_seconds 40.2\n" in dispatch.metrics()


@pytest.mark.parametrize("created_at", [None, 200])
def test_metrics_keep_zero_age_for_empty_or_future_pending_requests(database, created_at) -> None:
    if created_at is not None:
        with database.connect() as conn:
            _investigation_in(conn, "investigation-1")
            persist_diagnosis_request(
                conn, request_id="request-1", investigation_id="investigation-1", now=created_at, ttl_seconds=30,
            )
    metrics = InvestigationDispatch(str(database.db_path), clock=lambda: 100).metrics()
    assert f"aiops_gateway_diagnosis_requests {int(created_at is not None)}\n" in metrics
    assert "aiops_gateway_diagnosis_request_oldest_age_seconds 0.0\n" in metrics


def test_request_writeback_rolls_back_with_real_admin_audit(database) -> None:
    from apps.aiops_k8s_gateway.gateway_audit import insert_admin_audit
    from apps.aiops_k8s_gateway.investigation_dispatch import store_dsh_result_in

    with database.connect() as conn:
        _investigation_in(conn, "audit")
        persist_diagnosis_request(conn, request_id="request-audit", investigation_id="audit", now=100, ttl_seconds=30)
        conn.execute("CREATE TRIGGER fail_audit BEFORE INSERT ON admin_audit "
                     "BEGIN SELECT RAISE(ABORT,'audit unavailable'); END")
    with pytest.raises(sqlite3.IntegrityError, match="audit unavailable"), database.connect() as conn:
        store_dsh_result_in(conn, request_id="request-audit", outcome="completed",
                            result_json='{}', result_hash="hash", now=120)
        insert_admin_audit(conn, actor_id="actor", target_type="investigation", target_id="audit",
            action="test_transaction", reason="test", before=None, after=None, result="authorized",
            request_id="audit-check", clock=lambda: 120)
    with database.connect() as conn:
        row = conn.execute("SELECT status,result_json,accepted_at FROM diagnosis_requests WHERE id='request-audit'").fetchone()
        assert tuple(row) == ("pending", None, None)
