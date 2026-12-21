"""离线检查旧执行入口退出，Gateway 的现用路由继续由各自 Adapter 拥有。"""

from __future__ import annotations

import ast
import importlib.util
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from apps.aiops_k8s_gateway import connector_command_http, main, mcp_registry_http

OLD_PATHS = (
    "/diagnosis/writeback",
    "/api/v1/internal/diagnosis/k8s-read",
    "/api/v1/internal/mcp-tools/query_metrics",
)


def forbidden(*args, **kwargs):
    pytest.fail("Retired route touched an application dependency")


def test_retired_execution_is_not_importable_or_assembled():
    for name in (
        "diagnosis_delivery", "diagnosis_delivery_http", "diagnosis_delivery_runtime", "connector_diagnosis_reads",
    ):
        assert importlib.util.find_spec(f"apps.aiops_k8s_gateway.{name}") is None
    tree = ast.parse(Path(main.__file__).read_text())
    imports = [node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)]
    assert not any(module and module.startswith("diagnosis_delivery") for module in imports)
    calls = [node.func.id for node in ast.walk(tree) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)]
    assert "start_diagnosis_delivery" not in calls


@pytest.mark.parametrize("path", OLD_PATHS)
def test_old_adapters_decline_without_auth_or_io(path):
    assert not connector_command_http.dispatch(
        None, path, None, None, forbidden, forbidden, forbidden, forbidden,
    )
    adapter = mcp_registry_http.MCPRegistryHTTPAdapter(
        None, forbidden, forbidden, forbidden, forbidden, forbidden,
    )
    assert not adapter.dispatch(None, path)


@pytest.mark.parametrize("path", OLD_PATHS)
def test_gateway_post_has_no_retired_route(path, monkeypatch):
    # Invoke only this HTTP dispatch method; no socket, worker or full application.
    monkeypatch.setattr(main, "_identity_http", lambda: SimpleNamespace(
        authorize_admin=forbidden, request_session=forbidden, csrf_valid=forbidden,
    ))
    monkeypatch.setattr(main, "_gateway_sessions", lambda: SimpleNamespace(actor_view=forbidden))
    monkeypatch.setattr(main, "_incident_service", lambda: None)
    monkeypatch.setattr(main, "_kubernetes_change_executions", lambda: None)
    result = []
    handler = object.__new__(main.GatewayHandler)
    handler.path = path
    handler._dispatch = lambda _: False
    handler.write_not_found = lambda: result.append(404)
    main.GatewayHandler.do_POST(handler)
    assert result == [404]


@contextmanager
def before_retirement(monkeypatch):
    """Create a real current predecessor DB, withholding only this cleanup."""
    from apps.aiops_k8s_gateway import (
        automation_execution,  # noqa: F401 - real migration97 owner
        connector_command_governed_schema,  # noqa: F401 - real migration96 owner
        gateway_db,
        investigation_automation_evidence_schema,  # noqa: F401 - real migration98 owner
    )

    assert {96, 97, 98} <= gateway_db._MIGRATIONS.keys()
    with monkeypatch.context() as predecessor:
        predecessor.delitem(gateway_db._MIGRATIONS, 99, raising=False)
        yield


def retirement_snapshot(conn):
    """All persisted data, including retained cross-owner governance tables."""
    tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    return {table: sorted((tuple(row) for row in conn.execute(f'SELECT * FROM "{table}"')), key=repr)
            for table in tables}


def retirement_predecessors(conn):
    versions = {row[0] for row in conn.execute("SELECT version FROM schema_migrations")}
    assert {96, 97, 98} <= versions and 99 not in versions
    assert conn.execute("SELECT count(*) FROM automation_candidate_cursor").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM investigation_automation_acquisitions").fetchone()[0] == 0
    command_sql = conn.execute("SELECT sql FROM sqlite_master WHERE name='connector_commands'").fetchone()[0]
    assert "execute_governed_action" in command_sql
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def retirement_seed(conn, name, *, parent="terminated", route="legacy_v1", status="pending", attempts=0,
                    outcome=None, incident_id=None, sequence=1):
    from apps.aiops_k8s_gateway.investigation_dispatch import persist_diagnosis_request
    from apps.aiops_k8s_gateway.investigation_events import append_event

    incident_id = incident_id or f"incident-{name}"
    conn.execute("INSERT OR IGNORE INTO incidents (id,title,severity,status,created_at,updated_at) "
                 "VALUES (?,?,'low','active',100,100)", (incident_id, name))
    conn.execute("INSERT INTO investigations (id,incident_id,sequence,status,created_at,updated_at) "
                 "VALUES (?,?,?,?,100,100)", (f"inv-{name}", incident_id, sequence, parent))
    persist_diagnosis_request(conn, request_id=f"request-{name}", investigation_id=f"inv-{name}",
                             now=100, ttl_seconds=30, routing_version=route)
    conn.execute("UPDATE diagnosis_requests SET status=?,attempt_count=?,outcome=?,result_json=? WHERE id=?",
                 (status, attempts, outcome, '{"provider_revision":"retired-marker"}', f"request-{name}"))
    append_event(conn, investigation_id=f"inv-{name}", event_type="human_input.assertion",
                 idempotency_key="retained-context", payload={"content": "context grants no authority"}, created_at=100)
    return incident_id


def retirement_database(tmp_path, monkeypatch):
    from apps.aiops_k8s_gateway.gateway_db import GatewayDatabase

    database = GatewayDatabase(tmp_path / "retirement.db")
    with before_retirement(monkeypatch), database.connect() as conn:
        retirement_predecessors(conn)
        retirement_seed(conn, "safe")
    return database


def test_investigation_retirement_fresh_install(tmp_path, monkeypatch):
    from apps.aiops_k8s_gateway.gateway_db import GatewayDatabase

    with before_retirement(monkeypatch):
        pass  # Register real predecessors without opening a pre-upgrade database.
    with GatewayDatabase(tmp_path / "fresh.db").connect() as conn:
        assert {96, 97, 98, 99} <= {row[0] for row in conn.execute("SELECT version FROM schema_migrations")}
        assert conn.execute("SELECT count(*) FROM schema_migrations WHERE version=99").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM diagnosis_requests").fetchone()[0] == 0
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_investigation_retirement_upgrade_mixed_rows(tmp_path, monkeypatch):
    from apps.aiops_k8s_gateway.gateway_db import GatewayDatabase
    from apps.aiops_k8s_gateway.investigation_dispatch import (
        has_unknown_legacy_request_in,
        latest_investigation_in,
        latest_request_states_in,
    )

    database = GatewayDatabase(tmp_path / "mixed.db")
    eligible = {"request-unsent", "request-first-rejected", "request-later-safe"}
    with before_retirement(monkeypatch), database.connect() as conn:
        retirement_predecessors(conn)
        retirement_seed(conn, "unsent")
        retirement_seed(conn, "first-rejected", status="rejected", attempts=1, parent="failed")
        for outcome in ("diagnosed", "partial", "needs_human", "completed", "failed"):
            retirement_seed(conn, outcome, parent="completed", status="accepted", attempts=1, outcome=outcome)
            eligible.add(f"request-{outcome}")
        for status in ("pending", "cancelled", "expired", "accepted", "rejected"):
            retirement_seed(conn, f"unknown-{status}", status=status, attempts=2)
        retirement_seed(conn, "accepted-zero", status="accepted")
        for parent in ("queued", "running", "paused", "human_led"):
            retirement_seed(conn, parent, parent=parent)
        for name, route, null_request in (("dsh-pending", "dsh_alert_v1", False),
                                          ("dsh-result", "dsh_alert_v1", False),
                                          ("legacy-dsh", "legacy_v1", False),
                                          ("explicit-dsh", "legacy_v1", True)):
            retirement_seed(conn, name, route=route, parent="completed", outcome="completed")
            conn.execute("INSERT INTO dsh_investigations (investigation_id,request_id,native_id,ingress_verified,created_at, "
                         "start_policy,target_snapshot_json,binding_fingerprint) VALUES (?,?,?,0,100,?,?,?)",
                         (f"inv-{name}", None if null_request else f"request-{name}", name,
                          "explicit" if null_request else "automatic_alert", "{}", "synthetic-binding"))
        retirement_seed(conn, "cross-request")
        retirement_seed(conn, "cross-parent", parent="queued")
        conn.execute("INSERT INTO dsh_investigations (investigation_id,request_id,native_id,ingress_verified,created_at) "
                     "VALUES ('inv-cross-parent','request-cross-request','cross-native',0,100)")
        retirement_seed(conn, "earlier-unknown", status="accepted", incident_id="mixed-rounds")
        retirement_seed(conn, "later-safe", incident_id="mixed-rounds", sequence=2)
        before = retirement_snapshot(conn)
        schema = list(conn.execute("SELECT type,name,sql FROM sqlite_master ORDER BY type,name"))
        assert latest_investigation_in(conn, "incident-completed")["model_revision"] == "retired-marker"
        assert latest_request_states_in(conn, ["incident-completed"])[0]["diagnosis_outcome"] == "completed"
    with database.connect() as conn:
        after = retirement_snapshot(conn)
        assert {row[0] for row in before["diagnosis_requests"]} - {row[0] for row in after["diagnosis_requests"]} == eligible
        expected = dict(before)
        expected["diagnosis_requests"] = [row for row in before["diagnosis_requests"] if row[0] not in eligible]
        expected["schema_migrations"] = after["schema_migrations"]
        assert after == expected
        assert {row[0] for row in after["schema_migrations"]} == {row[0] for row in before["schema_migrations"]} | {99}
        assert list(conn.execute("SELECT type,name,sql FROM sqlite_master ORDER BY type,name")) == schema
        assert latest_investigation_in(conn, "incident-completed")["model_revision"] is None
        assert latest_request_states_in(conn, ["incident-completed"])[0]["diagnosis_outcome"] is None
        assert has_unknown_legacy_request_in(conn, "mixed-rounds")
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_investigation_retirement_reopen_is_once_only(tmp_path, monkeypatch):
    from apps.aiops_k8s_gateway.gateway_db import GatewayDatabase

    database = retirement_database(tmp_path, monkeypatch)
    with database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM diagnosis_requests").fetchone()[0] == 0
        # A subsequent eligible historical fixture must not be periodically swept.
        retirement_seed(conn, "after-once")
        snapshot = retirement_snapshot(conn)
    for _ in range(2):
        with GatewayDatabase(database.db_path).connect() as conn:
            assert retirement_snapshot(conn) == snapshot
            assert conn.execute("SELECT count(*) FROM schema_migrations WHERE version=99").fetchone()[0] == 1
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def retirement_failed_upgrade(tmp_path, monkeypatch, *, version_insert):
    database = retirement_database(tmp_path, monkeypatch)
    # Raw SQLite intentionally bypasses the upgrade runner to inject/inspect failure.
    with sqlite3.connect(database.db_path) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        table = "schema_migrations" if version_insert else "diagnosis_requests"
        operation = "INSERT" if version_insert else "DELETE"
        condition = "WHEN NEW.version=99" if version_insert else ""
        conn.execute(f"CREATE TRIGGER retirement_abort BEFORE {operation} ON {table} {condition} "
                     "BEGIN SELECT RAISE(ABORT,'retirement injected failure'); END")
        before = retirement_snapshot(conn)
    observed = []
    if version_insert:
        # An external observer records that the safe leaf was already deleted inside
        # the transaction when ledger INSERT failed; rollback must restore it.
        def after_delete():
            observed.append(True)
            return 0
        real_connect = sqlite3.connect
        def observed_connect(*args, **kwargs):
            conn = real_connect(*args, **kwargs)
            conn.create_function("retirement_after_delete", 0, after_delete)
            return conn
        with sqlite3.connect(database.db_path) as conn:
            conn.execute("CREATE TRIGGER retirement_observe BEFORE INSERT ON schema_migrations "
                         "WHEN NEW.version=99 AND NOT EXISTS(SELECT 1 FROM diagnosis_requests WHERE id='request-safe') "
                         "BEGIN SELECT retirement_after_delete(); END")
        monkeypatch.setattr(sqlite3, "connect", observed_connect)
    with pytest.raises(sqlite3.IntegrityError, match="retirement injected failure"):
        database.connect()
    with sqlite3.connect(database.db_path) as conn:
        assert retirement_snapshot(conn) == before
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        conn.execute("DROP TRIGGER retirement_abort")
        if version_insert:
            assert observed == [True]
            conn.execute("DROP TRIGGER retirement_observe")
    with database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM diagnosis_requests").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM schema_migrations WHERE version=99").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_investigation_retirement_delete_failure_rolls_back(tmp_path, monkeypatch):
    retirement_failed_upgrade(tmp_path, monkeypatch, version_insert=False)


def test_investigation_retirement_version_insert_failure_rolls_back(tmp_path, monkeypatch):
    retirement_failed_upgrade(tmp_path, monkeypatch, version_insert=True)


def test_investigation_retirement_registration_conflict_is_atomic(tmp_path, monkeypatch):
    from apps.aiops_k8s_gateway import gateway_db

    database = retirement_database(tmp_path, monkeypatch)
    registry = dict(gateway_db._MIGRATIONS)
    fk_registry = dict(gateway_db._MIGRATION_FK_OFF)
    with sqlite3.connect(database.db_path) as conn:
        before = retirement_snapshot(conn)
    with pytest.raises(RuntimeError, match="version 99 is already registered"):
        gateway_db.register_migrations(((99, "DELETE FROM diagnosis_requests;"),))
    assert gateway_db._MIGRATIONS == registry and gateway_db._MIGRATION_FK_OFF == fk_registry
    with sqlite3.connect(database.db_path) as conn:
        assert retirement_snapshot(conn) == before


def test_investigation_retirement_preserves_dsh_request_result_metrics(tmp_path, monkeypatch):
    from apps.aiops_k8s_gateway.gateway_db import GatewayDatabase
    from apps.aiops_k8s_gateway.investigation_dispatch import (
        InvestigationDispatch,
        has_dsh_request_in,
        latest_investigation_in,
        latest_request_states_in,
        store_dsh_result_in,
    )

    database = GatewayDatabase(tmp_path / "dsh-metrics.db")
    dispatch = InvestigationDispatch(database, clock=lambda: 200)
    with before_retirement(monkeypatch):
        with database.connect() as conn:
            retirement_predecessors(conn)
            retirement_seed(conn, "dsh-pending", parent="queued", route="dsh_alert_v1")
            retirement_seed(conn, "dsh-result", parent="completed", route="dsh_alert_v1")
            store_dsh_result_in(conn, request_id="request-dsh-result", outcome="partial",
                                result_json='{"provider_revision":"dsh-model"}', result_hash="a" * 64, now=101)
        before_metrics = dispatch.metrics()
        with database.connect() as conn:
            before = retirement_snapshot(conn)
            projection = dict(latest_investigation_in(conn, "incident-dsh-result"))
            request_state = [dict(row) for row in latest_request_states_in(conn, ["incident-dsh-result"])]
    assert dispatch.metrics() == before_metrics
    with database.connect() as conn:
        after = retirement_snapshot(conn)
        before["schema_migrations"] = after["schema_migrations"]
        assert after == before
        assert dict(latest_investigation_in(conn, "incident-dsh-result")) == projection
        assert [dict(row) for row in latest_request_states_in(conn, ["incident-dsh-result"])] == request_state
        assert has_dsh_request_in(conn, investigation_id="inv-dsh-result")
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_investigation_retirement_preserves_unknown_guards(tmp_path, monkeypatch):
    from apps.aiops_k8s_gateway.dsh_investigations import DshInvestigations
    from apps.aiops_k8s_gateway.gateway_db import GatewayDatabase
    from apps.aiops_k8s_gateway.investigation_dispatch import (
        has_unknown_legacy_request_in,
    )

    database = GatewayDatabase(tmp_path / "unknown.db")
    with before_retirement(monkeypatch), database.connect() as conn:
        retirement_predecessors(conn)
        retirement_seed(conn, "early", status="accepted", incident_id="legacy-incident")
        retirement_seed(conn, "late", incident_id="legacy-incident", sequence=2)
        retirement_seed(conn, "dsh-unknown", route="dsh_alert_v1")
        conn.execute("INSERT INTO dsh_investigations (investigation_id,request_id,native_id,ingress_verified,created_at,execution) "
                     "VALUES ('inv-dsh-unknown','request-dsh-unknown','unknown-native',0,100,'unknown')")
        assert has_unknown_legacy_request_in(conn, "legacy-incident")
        assert DshInvestigations.has_unresolved_in(conn, "incident-dsh-unknown")
        before = retirement_snapshot(conn)
    with database.connect() as conn:
        assert has_unknown_legacy_request_in(conn, "legacy-incident")
        assert DshInvestigations.has_unresolved_in(conn, "incident-dsh-unknown")
        after = retirement_snapshot(conn)
        before["schema_migrations"] = after["schema_migrations"]
        before["diagnosis_requests"] = [row for row in before["diagnosis_requests"] if row[0] != "request-late"]
        assert before == after
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
