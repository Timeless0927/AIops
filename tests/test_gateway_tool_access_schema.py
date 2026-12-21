"""Migration 69 invariants against real isolated Gateway databases."""
from dataclasses import replace
import json
import sqlite3

import pytest

from apps.aiops_k8s_gateway.chat_sessions import ChatSessions
from apps.aiops_k8s_gateway import chat_branch_schema  # noqa: F401 - register schema before opening DB
from apps.aiops_k8s_gateway.tool_access import ToolAccessError
from dsh_investigation_fixtures import setup, ingest
from tool_access_fixtures import query_count, rows, tool_state


def _rejected(conn, sql, parameters=()):
    conn.execute("SAVEPOINT invalid_write")
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(sql, parameters)
    finally:
        conn.execute("ROLLBACK TO invalid_write")
        conn.execute("RELEASE invalid_write")


def _copy_registration(conn, **changes):
    row = dict(conn.execute("SELECT * FROM tool_registrations LIMIT 1").fetchone())
    row.update(tool_revision="other_tool@1", tool_id="other_tool", **changes)
    return row


def _insert(conn, table, row):
    conn.execute("INSERT INTO " + table + " (" + ",".join(row) + ") VALUES (" +
                 ",".join("?" for _ in row) + ")", tuple(row.values()))


def _event(conn, state, *, revision="k8s_deployment_status@1"):
    seq = conn.execute("SELECT COALESCE(MAX(seq),0)+1 FROM tool_registration_events "
                       "WHERE tool_revision=?", (revision,)).fetchone()[0]
    conn.execute("INSERT INTO tool_registration_events VALUES (?,?,?,'reviewer','fresh:test','test',1)",
                 (revision, seq, state))


def test_migration_generic_seed_and_s1_wire_remain_bounded(tmp_path):
    fixture = tool_state(tmp_path)
    registration = rows(fixture, "tool_registrations")[0]
    assert len(rows(fixture, "tool_registrations")) == 4
    assert {"adapter", "read_only", "tool_name", "provider_package", "enabled"}.isdisjoint(registration)
    assert (registration["tool_revision"], registration["tool_id"], registration["version"]) == (
        "k8s_deployment_status@1", "k8s_deployment_status", 1)
    assert registration["provider_kind"] == "builtin" and registration["risk"] == "read"
    assert json.loads(registration["provider_ref_json"]) == {"adapter": "k8s.deployment_status", "adapter_version": 1}
    assert json.loads(registration["input_schema_json"]) == {
        "type": "object", "additionalProperties": False, "properties": {}}
    assert json.loads(registration["resource_types_json"]) == ["k8s.deployment@1"]
    assert registration["max_result_bytes"] == 32768 and 0 < registration["timeout_seconds"] <= 12
    assert registration["action_display_json"] is None and registration["input_limits_json"] is None
    assert json.loads(registration["display_json"])["sections"][0]["type"] == "kv"
    output = json.loads(registration["output_schema_json"])
    assert output["type"] == "object" and output["additionalProperties"] is False
    assert {"uid", "ready_replicas", "conditions"} <= output["properties"].keys()
    assert rows(fixture, "tool_registration_events")[0]["state"] == "enabled"
    session, grant = rows(fixture, "tool_sessions")[0], rows(fixture, "tool_grants")[0]
    assert (session["resource_type_revision"], session["environment"]) == (
        fixture.scope.resource_type_revision, fixture.scope.environment)
    assert json.loads(grant["provider_bindings_json"]) == {} and json.loads(grant["skill_set_json"]) == []
    assert grant["max_session_result_bytes"] is None
    assert [(item["name"], item["version"]) for item in fixture.grant["tools"]] == [("k8s_deployment_status", 1)]
    assert fixture.grant["skills"] == []
    assert fixture.invoke()["status"] == "fetched"
    assert len(rows(fixture, "tool_session_anchors")) == len(rows(fixture, "tool_fact_payloads")) == 1
    with fixture.state.database.connect() as conn:
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_migration_registration_row_and_new_grant_session_columns_are_frozen(tmp_path):
    fixture = tool_state(tmp_path)
    with fixture.state.database.connect() as conn:
        for column in rows(fixture, "tool_registrations")[0]:
            _rejected(conn, f"UPDATE tool_registrations SET {column}={column}")
        for table, columns in {
            "tool_sessions": ("resource_type_revision", "environment"),
            "tool_grants": ("provider_bindings_json", "skill_set_json", "max_session_result_bytes"),
        }.items():
            for column in columns:
                _rejected(conn, f"UPDATE {table} SET {column}={column}")
        _rejected(conn, "DELETE FROM tool_registrations")


def test_migration_registration_field_constraints_and_mutate_metadata(tmp_path):
    fixture = tool_state(tmp_path)
    invalid = [
        {"provider_kind": "external"}, {"risk": "write"}, {"version": 0},
        {"max_result_bytes": 0}, {"max_result_bytes": 65537},
        {"timeout_seconds": 0}, {"timeout_seconds": 12.001}, {"description": "x" * 513},
        {"resource_types_json": "[]"}, {"resource_types_json": "{}"},
        {"provider_ref_json": "invalid"}, {"input_schema_json": "invalid"},
        {"input_limits_json": "invalid"}, {"output_schema_json": "invalid"},
        {"display_json": "invalid"}, {"action_display_json": "{}"}, {"risk": "mutate"},
    ]
    with fixture.state.database.connect() as conn:
        for changes in invalid:
            row = _copy_registration(conn, **changes)
            _rejected(conn, "INSERT INTO tool_registrations (" + ",".join(row) + ") VALUES (" +
                      ",".join("?" for _ in row) + ")", tuple(row.values()))
        row = _copy_registration(conn, risk="mutate", action_display_json="{}", provider_kind="mcp",
                                 provider_ref_json='{"capability":"other_tool","capability_version":1}',
                                 max_result_bytes=65536, timeout_seconds=12, description="x" * 512)
        _insert(conn, "tool_registrations", row)
        assert conn.execute("SELECT risk FROM tool_registrations WHERE tool_id='other_tool'").fetchone()[0] == "mutate"


def test_migration_events_are_append_only_and_revocation_is_final(tmp_path):
    fixture = tool_state(tmp_path)
    with fixture.state.database.connect() as conn:
        _event(conn, "disabled")
        _event(conn, "enabled")
        _event(conn, "revoked")
        _rejected(conn, "UPDATE tool_registration_events SET reason='rewritten'")
        _rejected(conn, "DELETE FROM tool_registration_events")
        _rejected(conn, "INSERT INTO tool_registration_events VALUES "
                  "('k8s_deployment_status@1',5,'enabled','reviewer','fresh','revive',1)")
    assert fixture.issue() is None
    with pytest.raises(ToolAccessError) as denied:
        fixture.invoke()
    assert denied.value.code == "tool_not_allowed" and query_count(fixture) == 0
    assert rows(fixture, "tool_grants")[0]["state"] == "revoked"


def test_migration_anchor_is_single_assignment_with_durable_call_reference(tmp_path):
    fixture = tool_state(tmp_path)
    fixture.invoke()
    session, call = rows(fixture, "tool_sessions")[0], rows(fixture, "tool_calls")[0]
    with fixture.state.database.connect() as conn:
        assert conn.execute("SELECT source_tool_call_id FROM tool_session_anchors").fetchone()[0] == call["id"]
        _rejected(conn, "UPDATE tool_session_anchors SET anchor_json='{}'")
        _rejected(conn, "DELETE FROM tool_session_anchors")
        _rejected(conn, "INSERT INTO tool_session_anchors SELECT * FROM tool_session_anchors")
    assert rows(fixture, "tool_session_anchors")[0]["source_tool_call_id"] == call["id"]


def test_migration_payload_owner_expiry_size_freeze_and_chat_cascade(tmp_path):
    fixture = tool_state(tmp_path)
    chats = ChatSessions(fixture.state.database, clock=lambda: fixture.state.now[0])
    chat = chats.create(fixture.principal.actor_id, engine="dsh", idempotency_key="payload")
    result = fixture.invoke()
    call = rows(fixture, "tool_calls")[0]
    with fixture.state.database.connect() as conn:
        conn.execute("DELETE FROM tool_fact_payloads WHERE tool_call_id=?", (call["id"],))
        expires = conn.execute("SELECT expires_at FROM chat_sessions WHERE id=?", (chat["id"],)).fetchone()[0]
        payload = {"fact_id": result["fact"]["fact_id"], "tool_call_id": call["id"],
                   "chat_id": chat["id"], "chat_expires_at": expires, "investigation_id": None,
                   "tool_revision": "k8s_deployment_status@1", "payload_json": json.dumps("x" * 65534), "created_at": 1}
        for changes in (
            {"chat_id": None, "chat_expires_at": None}, {"chat_expires_at": None},
            {"investigation_id": "other"}, {"chat_id": "missing"},
            {"tool_call_id": "missing"}, {"tool_revision": "missing@1"},
            {"payload_json": "invalid"}, {"payload_json": json.dumps("x" * 65535)},
            {"payload_json": json.dumps("界" * 21845, ensure_ascii=False)},
        ):
            row = {**payload, **changes}
            _rejected(conn, "INSERT INTO tool_fact_payloads (" + ",".join(row) + ") VALUES (" +
                      ",".join("?" for _ in row) + ")", tuple(row.values()))
        _insert(conn, "tool_fact_payloads", payload)
        _rejected(conn, "UPDATE tool_fact_payloads SET payload_json='{}'")
        _rejected(conn, "INSERT INTO tool_fact_payloads SELECT fact_id||'-other',tool_call_id,chat_id,"
                  "chat_expires_at,investigation_id,tool_revision,payload_json,created_at FROM tool_fact_payloads")
        conn.execute("DELETE FROM chat_sessions WHERE id=?", (chat["id"],))
        assert conn.execute("SELECT count(*) FROM tool_fact_payloads").fetchone()[0] == 0
        assert conn.execute("SELECT state FROM tool_calls WHERE id=?", (call["id"],)).fetchone()[0] == "fetched"
        assert conn.execute("SELECT count(*) FROM tool_registrations").fetchone()[0] == 4
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_migration_investigation_payload_cascade_retains_call_and_registration(tmp_path, monkeypatch):
    state, incidents, _, _ = setup(tmp_path)
    incident_id, _ = ingest(incidents, monkeypatch)
    investigation_id = "payload-retention-owner"
    fixture = tool_state(tmp_path, state=state)
    result = fixture.invoke()
    call = rows(fixture, "tool_calls")[0]
    with state.database.connect() as conn:
        conn.execute("DELETE FROM tool_fact_payloads WHERE tool_call_id=?", (call["id"],))
        # Investigation has no hard-delete API today. Exercise only the new FK
        # using an isolated parent without unrelated retained diagnosis records.
        conn.execute("INSERT INTO investigations (id,incident_id,sequence,status,created_at,updated_at) "
                     "VALUES (?,?,2,'completed',1,1)", (investigation_id, incident_id))
        conn.execute("INSERT INTO tool_fact_payloads VALUES (?,?,NULL,NULL,?,?,?,?)",
                     (result["fact"]["fact_id"], call["id"], investigation_id,
                      "k8s_deployment_status@1", "{}", 1))
        _rejected(conn, "UPDATE tool_fact_payloads SET chat_expires_at=1")
        conn.execute("DELETE FROM investigations WHERE id=?", (investigation_id,))
        assert conn.execute("SELECT count(*) FROM tool_fact_payloads").fetchone()[0] == 0
        assert conn.execute("SELECT state FROM tool_calls WHERE id=?", (call["id"],)).fetchone()[0] == "fetched"
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("stage", [1, 2, 3])
def test_frozen_environment_change_rejects_at_each_existing_stage(tmp_path, stage):
    fixture = tool_state(tmp_path)
    def change_environment(number):
        if number == stage:
            with fixture.state.database.connect() as conn:
                conn.execute("UPDATE clusters SET environment=?",
                             ("dev" if fixture.scope.environment != "dev" else "prod",))
    fixture.before_stage = change_environment
    with pytest.raises(ToolAccessError) as denied:
        fixture.invoke()
    assert denied.value.code == ("result_withheld" if stage == 3 else "scope_changed")
    assert query_count(fixture) == (1 if stage == 3 else 0)
    assert rows(fixture, "tool_sessions")[0]["revoke_reason"] == "scope_changed"


def test_reissue_cannot_replace_frozen_type_or_environment(tmp_path):
    fixture = tool_state(tmp_path)
    assert fixture.issue(scope=replace(fixture.scope, resource_type_revision="synthetic.netdevice@1")) is None
    assert rows(fixture, "tool_sessions")[0]["revoke_reason"] == "scope_changed"


@pytest.mark.parametrize("changes", [
    {"provider_ref_json": '{"adapter":"unknown","adapter_version":1}'},
    {"provider_ref_json": '{"adapter":"k8s.deployment_status","adapter_version":2}'},
    {"provider_ref_json": '{"adapter":"k8s.deployment_status","adapter_version":true}'},
    {"provider_ref_json": '[]'},
    {"provider_kind": "mcp", "provider_ref_json": '{"capability":"other_tool","capability_version":1}'},
    {"risk": "mutate", "action_display_json": '{}'},
])
def test_only_known_read_builtin_adapter_can_issue_or_invoke(tmp_path, changes):
    fixture = tool_state(tmp_path)
    with fixture.state.database.connect() as conn:
        _insert(conn, "tool_registrations", _copy_registration(conn, **changes))
        _event(conn, "enabled", revision="other_tool@1")
        stage = fixture.core.stage_snapshot()
        assert fixture.core.issue_grant_in(conn, stage, principal=fixture.principal,
            scope=fixture.scope, context_kind="chat", context_id="chat-1", native_id="native-1",
            issuing_input_id="unsupported-adapter", tools=("other_tool@1",)) is None
    with pytest.raises(ToolAccessError) as denied:
        fixture.invoke(fixture.call(tool="other_tool"))
    assert denied.value.code == "tool_not_allowed" and query_count(fixture) == 0
    assert len(rows(fixture, "tool_grants")) == 1
    assert rows(fixture, "tool_session_anchors") == rows(fixture, "tool_fact_payloads") == []


def _tool_history(conn):
    return {name: [tuple(row) for row in conn.execute('SELECT * FROM '+name+' ORDER BY rowid')]
            for name in ('tool_sessions', 'tool_grants', 'tool_calls', 'tool_fact_payloads',
                         'tool_session_anchors', 'schema_migrations')}


def _pre91(fixture):
    # Reconstruct the exact predecessor: remove only 91-owned objects/version.
    # Existing migrations, retained owner rows and their triggers remain intact.
    with fixture.state.database.connect() as conn:
        conn.execute('DROP TABLE tool_grant_authorizations')
        conn.execute('DELETE FROM schema_migrations WHERE version=91')
        return _tool_history(conn)


def test_migration91_preserves_real_history_backfills_authorizers_and_is_idempotent(tmp_path):
    from apps.aiops_k8s_gateway import remediation_policy_schema  # noqa: F401 - real current predecessor 90
    fixture = tool_state(tmp_path)
    fixture.invoke()
    fixture.grant = fixture.issue()
    before = _pre91(fixture)
    for _ in range(2):
        with fixture.state.database.connect() as conn:
            after = _tool_history(conn)
            assert {key: value for key, value in after.items() if key != 'schema_migrations'} == {
                key: value for key, value in before.items() if key != 'schema_migrations'}
            assert [row for row in after['schema_migrations'] if row[0] != 91] == before['schema_migrations']
            assert len([row for row in after['schema_migrations'] if row[0] == 91]) == 1
            assert {89, 90, 91} <= {row[0] for row in after['schema_migrations']}
            expected = [tuple(row) for row in conn.execute('''SELECT g.id,s.principal_kind,s.actor_id,
                s.alert_investigation_id,0 FROM tool_grants g JOIN tool_sessions s ON s.id=g.tool_session_id ORDER BY g.rowid''')]
            assert [tuple(row) for row in conn.execute('SELECT * FROM tool_grant_authorizations ORDER BY rowid')] == expected
            assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
    assert fixture.invoke()['status'] == 'fetched'


def test_migration91_failure_rolls_back_schema_rows_and_version_then_retries(tmp_path, monkeypatch):
    from apps.aiops_k8s_gateway import gateway_db
    fixture = tool_state(tmp_path)
    fixture.invoke()
    before = _pre91(fixture)
    sql = gateway_db._MIGRATIONS[91]
    with monkeypatch.context() as patch:
        patch.setitem(gateway_db._MIGRATIONS, 91, sql + '\nSELECT missing_fixture_migration91();')
        with pytest.raises(sqlite3.OperationalError, match='missing_fixture_migration91'):
            fixture.state.database.connect()
        with sqlite3.connect(fixture.state.database.db_path) as conn:
            assert _tool_history(conn) == before
            assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='tool_grant_authorizations'").fetchone() is None
    with fixture.state.database.connect() as conn:
        assert conn.execute('SELECT count(*) FROM tool_grant_authorizations').fetchone()[0] == len(before['tool_grants'])
        assert conn.execute('SELECT count(*) FROM schema_migrations WHERE version=91').fetchone()[0] == 1


def test_migration91_authorization_identity_is_retained_and_chat_cannot_be_input_bound(tmp_path):
    fixture = tool_state(tmp_path)
    with fixture.state.database.connect() as conn:
        _rejected(conn, 'UPDATE tool_grant_authorizations SET actor_id=actor_id')
        _rejected(conn, 'DELETE FROM tool_grant_authorizations')
        _rejected(conn, "INSERT INTO tool_grant_authorizations VALUES ('missing','user','actor',NULL,1)")
        # A second retained Chat grant has a distinct id and no authorization row
        # until tested; grant lifecycle/immutability constraints are still active.
        fixture.core.reject_dispatch_in(conn, capability=fixture.grant['capability'])
        row = dict(conn.execute('SELECT * FROM tool_grants LIMIT 1').fetchone())
        row.update(id='unassociated-grant', handle_sha256='f'*64, state='active', revoked_at=None, revoke_reason=None)
        _insert(conn, 'tool_grants', row)
        _rejected(conn, "INSERT INTO tool_grant_authorizations VALUES ('unassociated-grant','user',?,NULL,1)",
                  (fixture.principal.actor_id,))
        _rejected(conn, "INSERT INTO tool_grant_authorizations VALUES ('unassociated-grant','user','foreign',NULL,0)")
        _rejected(conn, "INSERT INTO tool_grant_authorizations VALUES ('unassociated-grant','alert','alert:x','x',0)")
        _rejected(conn, "INSERT INTO tool_grant_authorizations VALUES ('unassociated-grant','user',?,NULL,2)",
                  (fixture.principal.actor_id,))
        conn.execute("INSERT INTO tool_grant_authorizations VALUES ('unassociated-grant','user',?,NULL,0)",
                     (fixture.principal.actor_id,))
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
