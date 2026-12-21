"""Resource-type migration gates through real SQLite and public resource owners."""

from __future__ import annotations

import hashlib
import itertools
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace

import pytest

from aiops.contracts.dsh import canonical_json
from aiops.domain.identity import SQLiteIdentityStore
from apps.aiops_k8s_gateway import gateway_db
from apps.aiops_k8s_gateway.chat_sessions import ChatSessions
from apps.aiops_k8s_gateway.connector_commands import ConnectorCommands
from apps.aiops_k8s_gateway.connector_enrollments import ConnectorEnrollments
from apps.aiops_k8s_gateway.connector_identity import ConnectorIdentity
from apps.aiops_k8s_gateway.dsh_chat import DshChat, DshChatError
from apps.aiops_k8s_gateway.gateway_db import GatewayDatabase
from apps.aiops_k8s_gateway.gateway_sessions import GatewaySessions
from apps.aiops_k8s_gateway.incident import AlertSignal, IncidentService
from apps.aiops_k8s_gateway.investigation_routing import persist_alert_request_in
from apps.aiops_k8s_gateway.resource_authorization import ResourceAuthorization, ResourceReadError
from apps.aiops_k8s_gateway.resource_catalog import DiscoveryObservation, ResourceCatalog
from apps.aiops_k8s_gateway.resource_reads import ResourceReads
from apps.aiops_k8s_gateway.resource_types_schema import SCHEMA_VERSION
from test_gateway_dsh_chat import Runtime


FIXTURE = Path(__file__).parent / "fixtures/k8s_catalog_v69"


def _snapshot(conn):
    """Capture every original column, including exact stored JSON strings and FK declarations."""
    result = {}
    for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"):
        table = row[0]
        columns = [item[1] for item in conn.execute(f'PRAGMA table_info("{table}")')]
        result[table] = {"columns": columns,
                         "rows": [list(item) for item in conn.execute(f'SELECT * FROM "{table}" ORDER BY rowid')],
                         "foreign_keys": [list(item) for item in conn.execute(f'PRAGMA foreign_key_list("{table}")')]}
    return result


def _load_v69_catalog(tmp_path):
    """Load unchanged historical SQL and capture its actual pre-upgrade rows."""
    path = tmp_path / "gateway.db"
    with sqlite3.connect(path) as conn:
        conn.executescript((FIXTURE / "catalog.sql").read_text(encoding="utf-8"))
        assert conn.execute("SELECT max(version) FROM schema_migrations").fetchone()[0] == 69
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        before = _snapshot(conn)
    return GatewayDatabase(path), json.loads((FIXTURE / "expected.json").read_text(encoding="utf-8")), before


@pytest.fixture
def v69_catalog(tmp_path, monkeypatch):
    # Keep the historical migration70 gate independent of later migrations.
    for version in tuple(gateway_db._MIGRATIONS):
        if version > SCHEMA_VERSION:
            monkeypatch.delitem(gateway_db._MIGRATIONS, version)
    return _load_v69_catalog(tmp_path)


@pytest.fixture
def current_catalog(tmp_path, monkeypatch, sample_name):
    """Current owners after the real 86/88 upgrade; never replay incompatible archived 69 SQL."""
    from dsh_gateway_fixtures import gateway_state
    from test_gateway_dsh_chat import module, start

    with monkeypatch.context() as before_sources:
        for version in (86, 88):
            before_sources.delitem(gateway_db._MIGRATIONS, version)
        state = gateway_state(tmp_path)
    database = state.database
    with database.connect() as conn:
        applied = {row[0] for row in conn.execute("SELECT version FROM schema_migrations")}
        assert {86, 88} <= applied and set(gateway_db._MIGRATIONS) <= applied
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    session = state.session()
    chat_core, chats, _ = module(state)
    chat = chats.create(session.actor.actor_id, idempotency_key="current-target", engine="dsh")
    chat_core.submit_input(session, chat["id"], start(state.target_id), request_id="current-target")
    incidents = IncidentService(database, state.catalog, ConnectorIdentity(database), clock=lambda: state.now[0],
                                persist_alert_request_in=persist_alert_request_in)
    incident_id = incidents.ingest(AlertSignal("current", "CurrentTarget", "firing", "medium", "cluster-test", "shop",
                                             workload_kind="Deployment", workload_name="checkout"))["incident"]["id"]
    investigation_id = incidents.workbench(incident_id, team_ids=None, actor_capabilities=[])["investigation"]["id"]
    frozen = dict(deployment_target_id=state.target_id, cluster_id="cluster-test", namespace="shop",
                  workload_kind="Deployment", workload_name="checkout", service_id=state.service_id,
                  team_id=state.team_id, binding_id=state.binding_id, binding_revision=1)
    current = dict(frozen)
    if sample_name == "stale-rebind":
        def create(collection, payload):
            return state.identities.mutate(collection=collection, target_id=None, payload=payload, actor_id="setup",
                reason="current binding fixture", action=f"{collection}_create", request_id="current-binding")[1]
        team = create("teams", {"name": "Current replacement", "description": ""})
        create("team-memberships", {"user_id": session.actor.actor_id, "team_id": team["id"]})
        create("role-bindings", {"user_id": session.actor.actor_id, "role": "sre", "scope_type": "team", "scope_id": team["id"]})
        service = state.catalog.create_service(team_id=team["id"], name="Replacement", description="", actor_id="setup",
                                               reason="current binding fixture", request_id="current-service")
        binding = state.catalog.correct_binding(binding_id=state.binding_id, service_id=service["id"], actor_id="setup",
                                                reason="current binding fixture", request_id="current-binding")
        current.update(service_id=service["id"], team_id=team["id"], binding_revision=binding["revision"])

    def projection(value):
        return {"value": value, "types": {key: type(item).__name__ for key, item in value.items()},
                "canonical_utf8": canonical_json(value).decode(), "sha256": hashlib.sha256(canonical_json(value)).hexdigest()}

    expected = {"now": state.now[0], "username": session.actor.username, "samples": {sample_name: {
        "target_id": state.target_id, "investigation_id": investigation_id, "chat_id": chat["id"],
        "frozen": projection(frozen), "current": projection(current),
        "chat_outcome": "authorized" if sample_name == "live" else "scope_changed"}}}
    return database, expected, None


def _assert_projection(actual, expected):
    assert isinstance(actual, dict)
    assert actual.keys() == expected["value"].keys()
    assert {key: type(value).__name__ for key, value in actual.items()} == expected["types"]
    assert actual == expected["value"]
    encoded = canonical_json(actual)
    assert encoded == expected["canonical_utf8"].encode("utf-8")
    assert hashlib.sha256(encoded).hexdigest() == expected["sha256"]


def _owners(database, expected):
    now = lambda: expected["now"]
    catalog = ResourceCatalog(database, clock=now)
    enrollments = ConnectorEnrollments(database, clock=now)
    authorization = ResourceAuthorization(database, catalog, enrollments, clock=now)
    store = SQLiteIdentityStore(database.db_path)
    try:
        actor = store.get_actor(expected["username"])
    finally:
        store.close()
    session = GatewaySessions(database, clock=now, token_factory=lambda: "g1-fixture-local-session",
                              active_actor_lookup=lambda _: actor).issue(actor)
    reads = ResourceReads(database, authorization, ConnectorCommands(database), clock=now)
    runtime = Runtime()
    chats = DshChat(database, ChatSessions(database, clock=now), reads, runtime, lambda: runtime.digest,
                    authorization=authorization, process_epoch="g1-fixture", clock=now)
    return catalog, authorization, session, chats


def test_migration_fixture_preserves_every_original_row_and_reference(v69_catalog):
    database, expected, before = v69_catalog
    assert expected["source_commit"] == "c82aabb"
    with database.connect() as conn:
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        for table, original in before.items():
            columns = ",".join(f'"{column}"' for column in original["columns"])
            after = [list(row) for row in conn.execute(f'SELECT {columns} FROM "{table}" ORDER BY rowid')]
            if table == "schema_migrations":
                after = [row for row in after if row[0] <= 69]
            # Compare bytes as well as strict per-cell types; 1 and 1.0 must differ.
            assert canonical_json(after) == canonical_json(original["rows"]), table
            assert [[type(v) for v in row] for row in after] == [[type(v) for v in row] for row in original["rows"]], table
            old_fks = original["foreign_keys"]
            new_fks = [list(row) for row in conn.execute(f'PRAGMA foreign_key_list("{table}")')]
            # Parent adds resource_type; all original referencing columns must keep their destinations.
            assert {tuple(row[2:]) for row in old_fks} <= {tuple(row[2:]) for row in new_fks}, table


@pytest.mark.parametrize("sample_name", ["live", "stale-rebind"])
def test_migration_fixture_current_projection_and_frozen_authorization(current_catalog, sample_name):
    database, expected, _ = current_catalog
    sample = expected["samples"][sample_name]
    catalog, authorization, session, chats = _owners(database, expected)
    with database.connect() as conn:
        _assert_projection(catalog.read_target_in(conn, sample["target_id"]), sample["current"])
        historical = conn.execute("SELECT * FROM dsh_investigations WHERE investigation_id=?", (sample["investigation_id"],)).fetchone()
        _assert_projection(json.loads(historical["target_snapshot_json"]), sample["frozen"])
        assert historical["binding_fingerprint"] == sample["frozen"]["sha256"]
        link = conn.execute("SELECT * FROM dsh_chat_links WHERE chat_id=?", (sample["chat_id"],)).fetchone()
        assert link["binding_fingerprint"] == sample["frozen"]["sha256"]
        # The same User still has SRE in both Teams: stale must fail on the frozen scope.
        current = authorization.authorize_resource_read_in(conn, session, sample["target_id"])
        assert current.binding_fingerprint == sample["current"]["sha256"]
        # Pre-source history remains readable, but the legacy bit grants no new reads.
        with pytest.raises(ResourceReadError) as caught:
            authorization.authorize_alert_read_in(conn, sample["investigation_id"])
        assert caught.value.code == "untrusted_ingress"
    if sample["chat_outcome"] == "authorized":
        result = chats.analysis(session, sample["chat_id"], request_id="fixture-live")
        assert "target" not in result
        assert result["resource_target"]["target_id"] == sample["target_id"]
    else:
        with pytest.raises(DshChatError) as caught:
            chats.analysis(session, sample["chat_id"], request_id="fixture-stale")
        assert caught.value.code == "scope_changed"


@pytest.mark.parametrize("sample_name", ["live", "stale-rebind"])
def test_migration_fixture_new_alert_routing_freezes_exact_current_projection(current_catalog, sample_name):
    database, expected, _ = current_catalog
    sample = expected["samples"][sample_name]
    catalog, authorization, _, _ = _owners(database, expected)
    incidents = IncidentService(database, catalog, ConnectorIdentity(database), clock=lambda: expected["now"],
                                id_factory=lambda prefix: f"g1-{sample_name}-{prefix}",
                                persist_alert_request_in=persist_alert_request_in)
    incidents.ingest(AlertSignal(fingerprint=f"g1-{sample_name}", alertname="G1RoutingFixture", status="firing",
        severity="medium", cluster_id="cluster-test", namespace="shop", workload_kind="Deployment",
        workload_name=sample["current"]["value"]["workload_name"]), trusted_ingress=object())
    investigation_id = f"g1-{sample_name}-investigation"
    with database.connect() as conn:
        row = conn.execute("SELECT * FROM dsh_investigations WHERE investigation_id=?", (investigation_id,)).fetchone()
        _assert_projection(json.loads(row["target_snapshot_json"]), sample["current"])
        assert row["binding_fingerprint"] == sample["current"]["sha256"]
        with pytest.raises(ResourceReadError) as denied:
            authorization.authorize_alert_read_in(conn, investigation_id)
        assert denied.value.code == "untrusted_ingress"
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.fixture
def migration_connections(monkeypatch):
    opened = []
    connect = sqlite3.connect

    class ObservedConnection(sqlite3.Connection):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.statements = []
            self.foreign_keys_at_close = None
            self.set_trace_callback(self.statements.append)

        def close(self):
            self.foreign_keys_at_close = self.execute("PRAGMA foreign_keys").fetchone()[0]
            super().close()

    def observed(*args, **kwargs):
        conn = connect(*args, **kwargs, factory=ObservedConnection)
        opened.append(conn)
        return conn

    monkeypatch.setattr(sqlite3, "connect", observed)
    return opened


def test_migration70_success_uses_fk_off_transaction_and_is_repeatable(v69_catalog, migration_connections):
    database, _, _ = v69_catalog
    conn = database.connect()
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert conn.execute("SELECT max(version) FROM schema_migrations").fetchone()[0] == SCHEMA_VERSION == 70
    statements = [sql.strip() for sql in conn.statements]
    off = statements.index("PRAGMA foreign_keys=OFF")
    begin = statements.index("BEGIN IMMEDIATE;", off)
    create = next(i for i, sql in enumerate(statements) if sql.startswith("CREATE TABLE resource_types"))
    check = statements.index("PRAGMA foreign_key_check", create)
    version = next(i for i, sql in enumerate(statements) if sql.startswith("INSERT INTO schema_migrations") and "70" in sql)
    commit = statements.index("COMMIT", version)
    on = statements.index("PRAGMA foreign_keys=ON", commit)
    assert off < begin < create < check < version < commit < on
    assert statements[begin:on].count("COMMIT") == 1
    assert not conn.in_transaction
    targets = [dict(row) for row in conn.execute("SELECT * FROM deployment_targets ORDER BY id")]
    assert all(row["resource_type"] == "k8s.deployment@1" and row["identity_json"] is None for row in targets)
    conn.close()
    assert conn.foreign_keys_at_close == 1
    with database.connect() as repeated:
        assert [dict(row) for row in repeated.execute("SELECT * FROM deployment_targets ORDER BY id")] == targets
        assert repeated.execute("SELECT count(*) FROM resource_type_events").fetchone()[0] == 3


@pytest.mark.parametrize("failure", ["sql", "foreign_key"])
def test_migration70_failure_rolls_back_whole_rebuild_and_restores_fk(v69_catalog, migration_connections, monkeypatch, failure):
    database, _, before = v69_catalog
    with sqlite3.connect(database.db_path) as conn:
        schema = conn.execute("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name").fetchall()
    sql = gateway_db._MIGRATIONS[SCHEMA_VERSION]
    if failure == "sql":
        # Fail after dropping the original parent, while the replacement still has its temporary name.
        sql = sql.replace("ALTER TABLE deployment_targets_new RENAME", "THIS IS NOT SQL;\nALTER TABLE deployment_targets_new RENAME")
    else:
        sql += """
        INSERT INTO resource_bindings
        SELECT 'g1-orphan','missing-target',service_id,team_id,revision,confirmed_by,confirmed_at,updated_at
        FROM resource_bindings LIMIT 1;
        """
    monkeypatch.setitem(gateway_db._MIGRATIONS, SCHEMA_VERSION, sql)
    with pytest.raises(sqlite3.Error, match="syntax|foreign-key"):
        database.connect()
    failed = migration_connections[-1]
    assert failed.foreign_keys_at_close == 1
    assert "ROLLBACK" in failed.statements
    rollback = failed.statements.index("ROLLBACK")
    assert rollback < failed.statements.index("PRAGMA foreign_keys=ON", rollback)
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        failed.execute("SELECT 1")
    with sqlite3.connect(database.db_path) as conn:
        assert _snapshot(conn) == before
        assert conn.execute("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name").fetchall() == schema
        assert conn.execute("SELECT version FROM schema_migrations WHERE version=70").fetchone() is None
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def _insert_type(conn, **changes):
    values = dict(conn.execute("SELECT * FROM resource_types WHERE type_revision='k8s.deployment@1'").fetchone())
    values.update(type_revision="synthetic.device@1", type_id="synthetic.device", location="provider",
                  discovery="manual", environment_source="binding", fingerprint_projection="baseline_v1")
    values.update(changes)
    columns = ",".join(values)
    placeholders = ",".join("?" for _ in values)
    conn.execute(f"INSERT INTO resource_types ({columns}) VALUES ({placeholders})", tuple(values.values()))


def test_migration70_seed_identity_display_and_append_only_lifecycle(v69_catalog):
    database, _, _ = v69_catalog
    with database.connect() as conn:
        seed = dict(conn.execute("SELECT * FROM resource_types").fetchone())
        assert (seed["type_revision"], seed["type_id"], seed["version"]) == ("k8s.deployment@1", "k8s.deployment", 1)
        assert (seed["location"], seed["discovery"], seed["environment_source"]) == ("cluster", "connector", "cluster")
        assert seed["fingerprint_projection"] == "legacy_k8s_v1" and seed["fingerprint_fields_json"] == "[]"
        assert seed["instance_anchor"] == "metadata.uid" and seed["created_by"] == "system:migration"
        keys = ["cluster_id", "namespace", "workload_kind", "workload_name"]
        assert json.loads(seed["identity_key_json"]) == keys
        identity = json.loads(seed["identity_schema_json"])
        assert identity["type"] == "object" and identity["additionalProperties"] is False
        assert identity["required"] == keys and list(identity["properties"]) == keys
        assert all(item["type"] == "string" and item["minLength"] == 1 for item in identity["properties"].values())
        assert identity["properties"]["workload_kind"]["const"] == "Deployment"
        display = json.loads(seed["display_json"])
        assert display["label"] == "Deployment" and display["icon"] == "server" and display["category"] == "Kubernetes"
        assert display["title"].format(cluster_name="cluster-test", identity=SimpleNamespace(
            namespace="shop", workload_kind="Deployment", workload_name="checkout")) == "cluster-test / shop / Deployment / checkout"
        assert display["subtitle"] == "{team_name} / {service_name} / {environment}"
        assert all(set(item) == {"field", "label", "format"} for key in ("list_fields", "detail_fields") for item in display[key])
        events = [dict(row) for row in conn.execute("SELECT * FROM resource_type_events ORDER BY seq")]
        assert [(row["seq"], row["state"]) for row in events] == [(1, "draft"), (2, "approved"), (3, "enabled")]
        assert all(row["actor_id"] == "system:migration" and row["fresh_auth_ref"] == "migration:70"
                   and row["reason"] and row["created_at"] == seed["created_at"] for row in events)
        for sql in ("UPDATE resource_types SET version=2", "DELETE FROM resource_types",
                    "UPDATE resource_type_events SET state='revoked'", "DELETE FROM resource_type_events"):
            with pytest.raises(sqlite3.IntegrityError, match="immutable|retained"):
                conn.execute(sql)
        conn.execute("INSERT INTO resource_type_events VALUES ('k8s.deployment@1',4,'revoked','g1','g1-auth','test',1)")
        with pytest.raises(sqlite3.IntegrityError, match="revoked"):
            conn.execute("INSERT INTO resource_type_events VALUES ('k8s.deployment@1',5,'enabled','g1','g1-auth','test',2)")


@pytest.mark.parametrize("changes", [
    {"location": "unknown"}, {"discovery": "unknown"}, {"environment_source": "unknown"},
    {"location": "cluster"}, {"environment_source": "cluster"}, {"fingerprint_projection": "unknown"},
    {"fingerprint_fields_json": '["extra"]'}, {"fingerprint_fields_json": '[ ]'}, {"identity_schema_json": '{'},
    {"identity_key_json": '['}, {"display_json": '{'}, {"version": 0}, {"type_id": "k8s.deployment"},
])
def test_migration70_type_constraints(v69_catalog, changes):
    database, _, _ = v69_catalog
    with database.connect() as conn, pytest.raises(sqlite3.IntegrityError):
        _insert_type(conn, **changes)


def test_migration70_events_require_existing_revision_unique_sequence_and_known_state(v69_catalog):
    database, _, _ = v69_catalog
    with database.connect() as conn:
        for revision, seq, state in (("unknown@1", 1, "draft"), ("k8s.deployment@1", 3, "enabled"),
                                     ("k8s.deployment@1", 4, "unknown"), ("k8s.deployment@1", 0, "draft")):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO resource_type_events VALUES (?,?,?,'g1','g1-auth','test',1)", (revision, seq, state))


def _insert_target(conn, **changes):
    values = dict(id="g1-generic", resource_type="synthetic.device@1", identity_json='{"hostname":"router"}',
                  identity_key="a" * 64, environment="prod", created_at=1.0)
    values.update(changes)
    conn.execute(f"INSERT INTO deployment_targets ({','.join(values)}) VALUES ({','.join('?' for _ in values)})", tuple(values.values()))


@pytest.mark.parametrize("changes", [
    {"candidate_id": "candidate-00000000000000000000000000000005"},
    {"cluster_id": "cluster-test"}, {"namespace": "shop"}, {"workload_kind": "Deployment"},
    {"workload_name": "checkout"}, {"service_identity": "service"},
    {"identity_json": None}, {"identity_json": '{'}, {"identity_key": None}, {"identity_key": "short"},
    {"environment": None}, {"environment": "unknown"}, {"resource_type": "k8s.deployment@1"},
    {"resource_type": "unknown@1"},
])
def test_migration70_target_form_rejects_mixed_incomplete_and_wrong_type(v69_catalog, changes):
    database, _, _ = v69_catalog
    with database.connect() as conn:
        _insert_type(conn)
        with pytest.raises(sqlite3.IntegrityError):
            _insert_target(conn, **changes)


def test_migration70_target_form_cluster_mismatch_and_generic_identity_uniqueness(v69_catalog):
    database, _, _ = v69_catalog
    with database.connect() as conn:
        _insert_type(conn)
        # INSERT SELECT keeps all required K8s columns while changing only the type.
        with pytest.raises(sqlite3.IntegrityError, match="form mismatch"):
            conn.execute("INSERT INTO deployment_targets (id,resource_type,candidate_id,cluster_id,namespace,workload_kind,workload_name,created_at) "
                         "SELECT 'g1-wrong','synthetic.device@1',candidate_id,cluster_id,namespace,workload_kind,workload_name,created_at FROM deployment_targets LIMIT 1")
        _insert_target(conn)
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            _insert_target(conn, id="g1-duplicate")
        _insert_type(conn, type_revision="synthetic.other@1", type_id="synthetic.other")
        _insert_target(conn, id="g1-other", resource_type="synthetic.other@1")
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("form", ["cluster", "provider"])
def test_migration70_target_form_all_columns_frozen_and_retirement_is_one_way(v69_catalog, form):
    database, _, _ = v69_catalog
    with database.connect() as conn:
        if form == "provider":
            _insert_type(conn)
            _insert_target(conn)
            target_id = "g1-generic"
        else:
            target_id = conn.execute("SELECT id FROM deployment_targets LIMIT 1").fetchone()[0]
        original = dict(conn.execute("SELECT * FROM deployment_targets WHERE id=?", (target_id,)).fetchone())
        for column, value in original.items():
            if column == "retired_at":
                continue
            replacement = 2.0 if column == "created_at" else "changed"
            with pytest.raises(sqlite3.IntegrityError, match="immutable resource target"):
                conn.execute(f"UPDATE deployment_targets SET {column}=?,retired_at=2 WHERE id=?", (replacement, target_id))
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute("UPDATE deployment_targets SET retired_at=NULL WHERE id=?", (target_id,))
        conn.execute("UPDATE deployment_targets SET retired_at=2 WHERE id=?", (target_id,))
        retired = dict(conn.execute("SELECT * FROM deployment_targets WHERE id=?", (target_id,)).fetchone())
        assert retired == {**original, "retired_at": 2.0}
        for value in (None, 2, 3):
            with pytest.raises(sqlite3.IntegrityError, match="immutable"):
                conn.execute("UPDATE deployment_targets SET retired_at=? WHERE id=?", (value, target_id))


def test_migration70_keeps_scope_json_and_integration_revision_untouched(v69_catalog):
    database, _, _ = v69_catalog
    scope = '[ {"cluster_id": "cluster-test", "namespace": null} ]'
    with sqlite3.connect(database.db_path) as conn:
        conn.execute("""INSERT INTO mcp_integrations
            (id,name,endpoint,capabilities_json,allowed_scope_json,enabled,revision,verification_state,
             health_status,created_at,updated_at) VALUES ('g1-mcp','fixture','https://fixture.invalid','[]',?,0,
             'g1-original-revision','unverified','unknown',1,1)""", (scope,))
        conn.execute("INSERT INTO skills (id,name,created_at,updated_at) VALUES ('g1-skill','fixture',1,1)")
        conn.execute("""INSERT INTO skill_versions (skill_id,version,instruction,workflow_json,applicable_scope_json,
            required_mcp_json,created_by,reason,created_at) VALUES ('g1-skill',1,'fixture','[]',?,'[]','g1','fixture',1)""", (scope,))
    with database.connect() as conn:
        mcp = conn.execute("SELECT allowed_scope_json,revision FROM mcp_integrations WHERE id='g1-mcp'").fetchone()
        assert tuple(mcp) == (scope, "g1-original-revision")
        assert conn.execute("SELECT applicable_scope_json FROM skill_versions WHERE skill_id='g1-skill'").fetchone()[0] == scope
        assert conn.execute("SELECT 1 FROM schema_migrations WHERE version=71").fetchone() is None


def test_migration70_new_k8s_bindings_keep_legacy_list_interface(v69_catalog):
    database, expected, before = v69_catalog
    serial = itertools.count(1)
    catalog = ResourceCatalog(database, clock=lambda: expected["now"], id_factory=lambda prefix: f"g1-{prefix}-{next(serial)}")
    with database.connect() as conn:
        _insert_type(conn)
        _insert_target(conn)
    observations = [DiscoveryObservation(namespace="shop", workload_kind=kind, workload_name=name)
                    for kind, name in (("Deployment", "checkout"), ("Deployment", "checkout-stale"),
                                       ("Deployment", "worker"), ("Service", "checkout-service"))]
    candidates = catalog.refresh_discovery("cluster-test", observations)
    for candidate in candidates[2:]:
        binding = catalog.confirm_binding(candidate_id=candidate["id"], service_id=expected["samples"]["live"]["current"]["value"]["service_id"],
            actor_id="g1", reason="existing K8s contract", request_id="g1-new-binding")
        with database.connect() as conn:
            target = conn.execute("SELECT * FROM deployment_targets WHERE id=?", (binding["deployment_target_id"],)).fetchone()
            assert target["resource_type"] == "k8s.deployment@1" and target["identity_json"] is None
            assert target["environment"] is None and target["retired_at"] is None
    legacy = catalog.list_state()["deployment_targets"]
    assert len(legacy) == 4 and all(row["id"] != "g1-generic" for row in legacy)
    assert all(set(row) == set(before["deployment_targets"]["columns"]) for row in legacy)
