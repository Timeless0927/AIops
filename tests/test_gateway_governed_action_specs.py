"""Registry schema adapters and atomic public registration/approval behavior."""
import copy
import sqlite3
from contextlib import closing

import pytest

from apps.aiops_k8s_gateway import gateway_db
from apps.aiops_k8s_gateway.gateway_audit import GatewayAudit
from apps.aiops_k8s_gateway.gateway_db import GatewayDatabase
from apps.aiops_k8s_gateway.governed_action_adapters import GovernedAdapterDescription
from apps.aiops_k8s_gateway.governed_action_spec_schema import SCHEMA_VERSION
from apps.aiops_k8s_gateway.tool_registry import ToolRegistry, ToolRegistryError
from test_gateway_tool_registry import setup_registry, governed_registry, context, draft


def scene(tmp_path):
    state, registry, _, _ = setup_registry(tmp_path)
    owner, action = governed_registry(registry)
    return state, owner, action


@pytest.mark.parametrize("stage", ["register", "approve"])
def test_governed_outcome_current_approval_rechecked_in_each_transaction(tmp_path, stage):
    _, owner, action = scene(tmp_path)
    if stage == "approve":
        draft(owner, action)
    owner.transition("governed_outcome@1", state="revoked", expected_seq=2, **context(owner))
    with pytest.raises(ToolRegistryError) as error:
        if stage == "register":
            draft(owner, action)
        else:
            owner.transition("netdev_change@1", state="approved", expected_seq=1, **context(owner))
    assert error.value.code == "invalid_tool"
    if stage == "register":
        assert all(item["tool_revision"] != "netdev_change@1" for item in owner.list())
    else:
        assert owner.get("netdev_change@1")["seq"] == 1


@pytest.mark.parametrize("boundary", ["version", "risk", "types"])
def test_governed_outcome_exact_adapter_binding(tmp_path, boundary):
    state, owner, action = scene(tmp_path)
    key = ("synthetic.mutate", 1)
    description = GovernedAdapterDescription("read", ("synthetic.netdevice@1",),
        outcome_for=("synthetic.mutate", 2) if boundary == "version" else key)
    if boundary == "risk":
        description = GovernedAdapterDescription("mutate", ("synthetic.netdevice@1",), outcome_for=key)
    adapters = {key: GovernedAdapterDescription("mutate", ("synthetic.netdevice@1",),
        preflight="server_dry_run", post_check="annotation_and_rollout"),
        ("synthetic.outcome", 1): description}
    checked = ToolRegistry(state.database, adapters=adapters, mcp=None, clock=lambda: state.now[0])
    checked.test_state = state
    if boundary == "types":
        action["resource_types"] = ["k8s.deployment@1"]
        adapters[key] = GovernedAdapterDescription("mutate", ("k8s.deployment@1",),
            preflight="server_dry_run", post_check="annotation_and_rollout")
        checked = ToolRegistry(state.database, adapters=adapters, mcp=None, clock=lambda: state.now[0])
        checked.test_state = state
    with pytest.raises(ToolRegistryError):
        draft(checked, action)
    assert all(item["tool_revision"] != "netdev_change@1" for item in owner.list())


@pytest.mark.parametrize("point", ["spec", "event", "audit"])
def test_governed_atomic_registration_failure_has_no_half_revision(tmp_path, point):
    state, owner, action = scene(tmp_path)
    table = {"spec": "governed_action_specs", "event": "tool_registration_events", "audit": "admin_audit"}[point]
    with closing(state.database.connect()) as conn:
        before = {table: conn.execute("SELECT count(*) FROM " + table).fetchone()[0] for table in
                  ("tool_registrations", "governed_action_specs", "tool_registration_events", "admin_audit")}
        conn.execute("CREATE TRIGGER fail_governed BEFORE INSERT ON " + table +
                     " BEGIN SELECT RAISE(ABORT, 'controlled failure'); END")
        conn.commit()
    with pytest.raises(sqlite3.DatabaseError):
        draft(owner, action)
    assert all(item["tool_revision"] != "netdev_change@1" for item in owner.list())
    with closing(state.database.connect()) as conn:
        after = {table: conn.execute("SELECT count(*) FROM " + table).fetchone()[0] for table in before}
        assert after == before
        conn.execute("DROP TRIGGER fail_governed")
        conn.commit()
    assert draft(owner, action)["seq"] == 1


def test_governed_atomic_approval_audit_failure_does_not_commit_event(tmp_path):
    state, owner, action = scene(tmp_path)
    current = draft(owner, action)
    with closing(state.database.connect()) as conn:
        conn.execute("CREATE TRIGGER fail_approval BEFORE INSERT ON admin_audit "
                     "BEGIN SELECT RAISE(ABORT, 'controlled audit failure'); END")
        conn.commit()
    with pytest.raises(sqlite3.DatabaseError):
        owner.transition(current["tool_revision"], state="approved", expected_seq=1, **context(owner))
    assert owner.get(current["tool_revision"])["state"] == "draft"
    assert owner.get(current["tool_revision"])["governed_action"] == action["governed_action"]


def test_migration_spec_constraints_frozen_no_delete_replace_and_read_parent(tmp_path):
    state, owner, action = scene(tmp_path)
    draft(owner, action)
    with closing(state.database.connect()) as conn:
        row = dict(conn.execute("SELECT * FROM governed_action_specs").fetchone())
        for column in row:
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(f"UPDATE governed_action_specs SET {column}={column}")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM governed_action_specs")
        for verb in ("INSERT", "INSERT OR REPLACE"):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(f"{verb} INTO governed_action_specs VALUES ({','.join('?' for _ in row)})", tuple(row.values()))
        read = dict(row, tool_revision="governed_outcome@1")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(f"INSERT INTO governed_action_specs VALUES ({','.join('?' for _ in read)})", tuple(read.values()))
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert owner.get("netdev_change@1")["governed_action"] == action["governed_action"]


def test_migration_legacy_mutate_without_spec_is_readable_but_never_approved(tmp_path):
    state, owner, action = scene(tmp_path)
    draft(owner, action)
    with closing(state.database.connect()) as conn:
        row = dict(conn.execute("SELECT * FROM tool_registrations WHERE tool_revision='netdev_change@1'").fetchone())
        row.update(tool_revision="legacy_change@1", tool_id="legacy_change")
        conn.execute(f"INSERT INTO tool_registrations ({','.join(row)}) VALUES ({','.join('?' for _ in row)})", tuple(row.values()))
        conn.execute("INSERT INTO tool_registration_events SELECT 'legacy_change@1',seq,state,actor_id,fresh_auth_ref,reason,created_at "
                     "FROM tool_registration_events WHERE tool_revision='netdev_change@1'")
        conn.commit()
    assert "governed_action" not in owner.get("legacy_change@1")
    with pytest.raises(ToolRegistryError) as error:
        owner.transition("legacy_change@1", state="approved", expected_seq=1, **context(owner))
    assert error.value.code == "invalid_tool"


@pytest.mark.parametrize("failure", [None, "sql", "version"])
def test_migration_82_upgrade_is_atomic_repeatable_and_preserves_existing_data(tmp_path, monkeypatch, failure):
    assert SCHEMA_VERSION == 82
    sql = gateway_db._MIGRATIONS[SCHEMA_VERSION]
    with monkeypatch.context() as old:
        old.setattr(gateway_db, "_MIGRATIONS", {n: value for n, value in gateway_db._MIGRATIONS.items() if n < SCHEMA_VERSION})
        state, registry, _, _ = setup_registry(tmp_path)
        with closing(state.database.connect()) as conn:
            before = {table: [tuple(row) for row in conn.execute("SELECT * FROM " + table)] for table in
                      ("tool_registrations", "tool_registration_events", "admin_audit")}
            assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='governed_action_specs'").fetchone() is None
    if failure == "version":
        with closing(sqlite3.connect(str(state.database.db_path))) as conn:
            conn.execute("CREATE TRIGGER fail_version BEFORE INSERT ON schema_migrations WHEN NEW.version=82 "
                         "BEGIN SELECT RAISE(ABORT, 'version failure'); END")
            conn.commit()
        with pytest.raises(sqlite3.DatabaseError):
            state.database.connect()
        with closing(sqlite3.connect(str(state.database.db_path))) as conn:
            assert conn.execute("SELECT 1 FROM sqlite_master WHERE name LIKE 'governed_action_specs%'").fetchone() is None
            assert conn.execute("SELECT 1 FROM schema_migrations WHERE version=82").fetchone() is None
            conn.execute("DROP TRIGGER fail_version")
            conn.commit()
    if failure == "sql":
        with monkeypatch.context() as broken:
            broken.setitem(gateway_db._MIGRATIONS, SCHEMA_VERSION, sql + "\nSELECT missing_governed_column;")
            with pytest.raises(sqlite3.DatabaseError):
                state.database.connect()
        with closing(sqlite3.connect(str(state.database.db_path))) as conn:
            assert conn.execute("SELECT 1 FROM sqlite_master WHERE name LIKE 'governed_action_specs%'").fetchone() is None
            assert conn.execute("SELECT 1 FROM schema_migrations WHERE version=82").fetchone() is None
    for _ in range(2):
        with closing(state.database.connect()) as conn:
            assert conn.execute("SELECT count(*) FROM schema_migrations WHERE version=82").fetchone()[0] == 1
            assert conn.execute("SELECT count(*) FROM governed_action_specs").fetchone()[0] == 0
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
            assert {table: [tuple(row) for row in conn.execute("SELECT * FROM " + table)] for table in before} == before


@pytest.mark.parametrize("change", [
    {"idempotency": "request_id"}, {"outcome_query": "absent@1"}, {"preflight": "expression"},
    {"post_check": "expression"}, {"rollback": "annotation"}, {"reversible": 1},
    {"execution_timeout_seconds": 299}, {"execution_timeout_seconds": 1801},
    {"execution_timeout_seconds": 300.5},
])
def test_migration_spec_sql_field_and_reference_constraints(tmp_path, change):
    state, owner, action = scene(tmp_path)
    draft(owner, action)
    with closing(state.database.connect()) as conn:
        parent = dict(conn.execute("SELECT * FROM tool_registrations WHERE tool_revision='netdev_change@1'").fetchone())
        parent.update(tool_revision="bad_spec@1", tool_id="bad_spec")
        conn.execute(f"INSERT INTO tool_registrations ({','.join(parent)}) VALUES ({','.join('?' for _ in parent)})", tuple(parent.values()))
        values = dict(conn.execute("SELECT * FROM governed_action_specs").fetchone())
        values.update(tool_revision="bad_spec@1", **change)
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(f"INSERT INTO governed_action_specs VALUES ({','.join('?' for _ in values)})", tuple(values.values()))
        assert conn.execute("SELECT count(*) FROM governed_action_specs").fetchone()[0] == 1
