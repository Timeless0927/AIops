"""ToolAccess creation-time freeze and forward upgrade through real SQLite owners."""
from concurrent.futures import ThreadPoolExecutor
from tool_access_fixtures import issuing_input
import itertools
import json
import sqlite3
import threading

import pytest

from apps.aiops_k8s_gateway import gateway_db
from apps.aiops_k8s_gateway.chat_sessions import ChatSessions
from apps.aiops_k8s_gateway.resource_reads import ResourceReads
from apps.aiops_k8s_gateway.tool_access import ToolAccess, ToolAccessError, ToolContext, ToolLimits
from apps.aiops_k8s_gateway.tool_access_schema import ANCHOR_CREATED_SCHEMA_VERSION
from dsh_gateway_fixtures import deployment
from tool_access_fixtures import rows, tool_state


CREATED = "2026-10-25T01:00:00.123456789012345678901234567890+01:00"


def with_creation(fixture, created=CREATED, *, uid="uid-checkout", after_wait=None):
    def wait(command_id):
        raw = deployment()
        raw["metadata"]["uid"] = uid
        if created is not None:
            raw["metadata"]["creationTimestamp"] = created
        result = fixture.state.finish_read(command_id, data=raw)
        if after_wait:
            after_wait()
        return result
    fixture.core = fixture.build(reads=ResourceReads(
        fixture.state.database, fixture.state.authorization, fixture.state.commands,
        clock=lambda: fixture.state.now[0], wait_for_result=wait))


def historical(fixture, fact_id):
    context = ToolContext("chat", "chat-1", "native-1", fixture.scope.actor_id,
                          fixture.scope.deployment_target_id, fixture.scope.binding_fingerprint)
    with fixture.state.database.connect() as conn:
        return fixture.core.accepted_facts_in(conn, context=context, fact_ids=[fact_id], principal=fixture.principal, input_operation_id=issuing_input(fixture, fixture.grant))


def test_anchor_creation_preserves_source_precision_and_history_after_reopen(tmp_path):
    f = tool_state(tmp_path)
    with_creation(f)
    result = f.invoke()
    fact = result["fact"]
    assert fact["deployment_created_at"] == CREATED
    anchor = rows(f, "tool_session_anchors")[0]
    assert anchor["deployment_created_at"] == CREATED
    assert json.loads(anchor["anchor_json"]) == {"metadata": {"uid": "uid-checkout"}}
    call = rows(f, "tool_calls")[0]
    assert (call["state"], call["id"], call["fact_id"]) == (
        "fetched", anchor["source_tool_call_id"], fact["fact_id"])
    assert json.loads(rows(f, "tool_fact_payloads")[0]["payload_json"]) == fact
    f.core = f.build()
    assert historical(f, fact["fact_id"])[0]["fact"] == fact
    with f.state.database.connect() as conn:
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("created", [None, CREATED])
def test_anchor_creation_first_acceptance_is_immutable_and_retained(tmp_path, created):
    f = tool_state(tmp_path)
    with_creation(f, created)
    f.invoke()
    original = rows(f, "tool_session_anchors")[0]
    with_creation(f, "2026-10-25T00:00:00.999999999Z")
    assert f.invoke()["status"] == "fetched"
    assert rows(f, "tool_session_anchors") == [original]
    with f.state.database.connect() as conn:
        for sql in (
            "UPDATE tool_session_anchors SET deployment_created_at='2026-10-25T00:00:00Z'",
            "UPDATE tool_session_anchors SET deployment_created_at=NULL",
            "UPDATE tool_session_anchors SET anchor_json='{}'",
            "DELETE FROM tool_session_anchors",
        ):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(sql)
    assert rows(f, "tool_session_anchors") == [original]


def test_anchor_creation_uid_rebuild_cannot_replace_first_acceptance(tmp_path):
    f = tool_state(tmp_path)
    with_creation(f)
    f.invoke()
    original = rows(f, "tool_session_anchors")
    with_creation(f, "2026-10-26T00:00:00Z", uid="replacement-uid")
    with pytest.raises(ToolAccessError) as denied:
        f.invoke()
    assert denied.value.code == "result_withheld"
    assert rows(f, "tool_session_anchors") == original
    assert len(rows(f, "tool_fact_payloads")) == 1
    assert rows(f, "tool_calls")[-1]["state"] == "withheld"
    assert rows(f, "tool_sessions")[0]["revoke_reason"] == "scope_changed"


@pytest.mark.parametrize("tool", ["k8s_pods", "k8s_events", "k8s_service"])
def test_anchor_creation_original_bundle_pins_same_deployment_time(tmp_path, tool):
    from test_gateway_k8s_tool_access import k8s_state
    f = k8s_state(tmp_path)
    f.raw["deployment"]["metadata"]["creationTimestamp"] = CREATED
    fact = f.invoke_tool(tool)["fact"]
    anchor = rows(f, "tool_session_anchors")[0]
    assert fact["deployment_created_at"] == anchor["deployment_created_at"] == CREATED
    assert json.loads(anchor["anchor_json"]) == {"metadata": {"uid": "uid-checkout"}}
    assert historical(f, fact["fact_id"])[0]["fact"] == fact


@pytest.mark.parametrize("different_uid", [False, True])
def test_anchor_creation_does_not_change_snapshot_failure_uid_comparison(tmp_path, different_uid):
    from test_gateway_k8s_tool_access import k8s_state
    from test_gateway_k8s_tool_reads import bind_service
    f = k8s_state(tmp_path)
    f.raw["deployment"]["metadata"]["creationTimestamp"] = CREATED
    f.invoke_tool()
    original = rows(f, "tool_session_anchors")
    if different_uid:
        f.raw["deployment"]["metadata"]["uid"] = "replacement"
    f.after_wait = lambda: bind_service(f.state, "renamed")
    with pytest.raises(ToolAccessError) as denied:
        f.invoke_tool("k8s_service")
    assert denied.value.code == "result_withheld"
    assert rows(f, "tool_sessions")[0]["state"] == ("revoked" if different_uid else "active")
    assert rows(f, "tool_session_anchors") == original
    assert len(rows(f, "tool_fact_payloads")) == 1


@pytest.mark.parametrize("different_uid", [False, True])
def test_anchor_creation_concurrent_first_acceptance_keeps_uid_and_time_together(tmp_path, different_uid):
    f = tool_state(tmp_path)
    calls = [f.call(), f.call()]
    times = {call["request_id"]: CREATED if index == 0 else "2026-10-25T00:00:00.9Z"
             for index, call in enumerate(calls)}
    barrier = threading.Barrier(2)
    class ControlledAdapter:
        risk, provider_package = "read", "platform"
        def dispatch(self, target, arguments, *, request_id, pre_dispatch_in, record_in):
            with f.state.database.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                assert pre_dispatch_in(conn) is None
            barrier.wait(timeout=5)
            uid = "replacement" if different_uid and request_id == calls[1]["request_id"] else "uid-checkout"
            return {"target_id": target.deployment_target_id, "observed_at": "2026-10-26T00:00:00Z",
                "anchor": {"metadata": {"uid": uid, "creationTimestamp": times[request_id]}},
                "data": {"uid": uid, "resource_version": "41", "generation": 3,
                    "observed_generation": 3, "replicas": 2, "updated_replicas": 2,
                    "ready_replicas": 1, "available_replicas": 1, "unavailable_replicas": 1, "conditions": []},
                "gaps": []}
    ids = itertools.count()
    f.core = ToolAccess(f.state.database, f.state.reads, f.registry, f.read_manifest,
        lambda: dict(f.health), {"chat": lambda conn, context: None},
        authorization=f.state.authorization, chats=ChatSessions(f.state.database, clock=lambda: f.state.now[0]),
        mcp=None, clock=lambda: f.state.now[0], handle_factory=lambda: "unused",
        id_factory=lambda: f"race-{next(ids)}", limits=ToolLimits(),
        adapters={("k8s.deployment_status", 1): ControlledAdapter()})
    def invoke(call):
        try:
            return f.invoke(call)
        except ToolAccessError as exc:
            return exc.code
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(invoke, call) for call in calls]
        results = [future.result(timeout=15) for future in futures]
    accepted = [result for result in results if isinstance(result, dict)]
    assert len(accepted) == (1 if different_uid else 2)
    if different_uid:
        assert "result_withheld" in results
    anchor = rows(f, "tool_session_anchors")[0]
    source = next(call for call in rows(f, "tool_calls") if call["id"] == anchor["source_tool_call_id"])
    fact = json.loads(next(payload for payload in rows(f, "tool_fact_payloads")
                           if payload["fact_id"] == source["fact_id"])["payload_json"])
    assert fact["deployment_created_at"] == anchor["deployment_created_at"] == times[source["request_id"]]
    assert json.loads(anchor["anchor_json"])["metadata"]["uid"] == fact["data"]["uid"]


@pytest.mark.parametrize("created", ["2026-10-25T00:00:00+00:60",
    "2026-10-25T00:00:00-01:60", "yesterday", 1792886400.123, True])
def test_anchor_creation_invalid_timestamp_never_pins_or_persists(tmp_path, created):
    f = tool_state(tmp_path)
    with_creation(f, created)
    with pytest.raises(ToolAccessError):
        f.invoke()
    assert rows(f, "tool_session_anchors") == rows(f, "tool_fact_payloads") == []
    assert rows(f, "tool_calls")[0]["state"] == "failed"


def test_anchor_creation_withheld_authorization_never_pins(tmp_path):
    f = tool_state(tmp_path)
    def revoke():
        with f.state.database.connect() as conn:
            conn.execute("UPDATE role_bindings SET active=0 WHERE id=?", (f.state.role_id,))
    with_creation(f, after_wait=revoke)
    with pytest.raises(ToolAccessError):
        f.invoke()
    assert rows(f, "tool_session_anchors") == rows(f, "tool_fact_payloads") == []
    assert rows(f, "tool_calls")[0]["state"] != "fetched"


def test_anchor_creation_budget_denial_never_pins(tmp_path):
    f = tool_state(tmp_path)
    with_creation(f)
    stage = f.core.stage_snapshot()
    with f.state.database.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        f.grant = f.core.issue_grant_in(conn, stage, principal=f.principal, scope=f.scope,
            context_kind="chat", context_id="chat-1", native_id="native-1",
            issuing_input_id="small-budget", tools=("k8s_deployment_status@1",), session_limit=1)
    with pytest.raises(ToolAccessError) as denied:
        f.invoke()
    assert denied.value.code == "session_budget_exhausted"
    assert rows(f, "tool_session_anchors") == rows(f, "tool_fact_payloads") == []


def test_anchor_creation_delivery_audit_failure_rolls_back_whole_acceptance(tmp_path):
    f = tool_state(tmp_path)
    with_creation(f)
    with f.state.database.connect() as conn:
        conn.execute("""CREATE TRIGGER reject_fetched BEFORE INSERT ON admin_audit
            WHEN NEW.action='tool_call_fetched'
            BEGIN SELECT RAISE(ABORT, 'fixture delivery audit unavailable'); END""")
    with pytest.raises(ToolAccessError) as denied:
        f.invoke()
    assert denied.value.code == "audit_unavailable"
    assert rows(f, "tool_session_anchors") == rows(f, "tool_fact_payloads") == []
    assert rows(f, "tool_calls")[0]["state"] == "admitted"
    assert rows(f, "tool_grants")[0]["result_bytes_used"] == 0


def test_anchor_creation_migration_74_to_75_retains_null_and_owner_data(tmp_path):
    sql = gateway_db._MIGRATIONS.pop(ANCHOR_CREATED_SCHEMA_VERSION)
    try:
        f = tool_state(tmp_path)
        with f.state.database.connect() as conn:
            assert max(row[0] for row in conn.execute("SELECT version FROM schema_migrations")) == 74
            assert "deployment_created_at" not in {row[1] for row in conn.execute("PRAGMA table_info(tool_session_anchors)")}
            grant = conn.execute("SELECT id,tool_session_id FROM tool_grants").fetchone()
            conn.execute("""INSERT INTO tool_calls (id,tool_grant_id,request_id,tool_call_id,
                tool_revision,arguments_sha256,transport_key_id,state,created_at,updated_at)
                VALUES ('legacy-call',?,'legacy-request','legacy-tool','k8s_deployment_status@1',
                ?,'callback-key','admitted',1,1)""", (grant["id"], "a" * 64))
            conn.execute("INSERT INTO tool_session_anchors VALUES (?,?,?,?)",
                (grant["tool_session_id"], '{"metadata":{"uid":"uid-checkout"}}', 'legacy-call', 1))
            tables = ("tool_sessions", "tool_grants", "tool_calls", "tool_fact_payloads")
            before = {table: [tuple(row) for row in conn.execute("SELECT * FROM " + table)] for table in tables}
    finally:
        gateway_db.register_migrations(((ANCHOR_CREATED_SCHEMA_VERSION, sql),))
    for _ in range(2):
        with f.state.database.connect() as conn:
            assert conn.execute("SELECT count(*) FROM schema_migrations WHERE version=75").fetchone()[0] == 1
            assert conn.execute("SELECT deployment_created_at FROM tool_session_anchors").fetchone()[0] is None
            assert {table: [tuple(row) for row in conn.execute("SELECT * FROM " + table)] for table in tables} == before
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    original = rows(f, "tool_session_anchors")
    with_creation(f)
    assert f.invoke()["status"] == "fetched"
    assert rows(f, "tool_session_anchors") == original


def test_anchor_creation_migration_failure_rolls_back_column_and_version(tmp_path):
    sql = gateway_db._MIGRATIONS.pop(ANCHOR_CREATED_SCHEMA_VERSION)
    try:
        f = tool_state(tmp_path)
        gateway_db.register_migrations(((ANCHOR_CREATED_SCHEMA_VERSION, sql +
            "INSERT INTO nonexistent_anchor_fixture VALUES (1);"),))
        with pytest.raises(sqlite3.OperationalError):
            f.state.database.connect()
        with sqlite3.connect(str(f.state.database.db_path)) as conn:
            assert "deployment_created_at" not in {row[1] for row in conn.execute("PRAGMA table_info(tool_session_anchors)")}
            assert conn.execute("SELECT 1 FROM schema_migrations WHERE version=75").fetchone() is None
            assert conn.execute("SELECT count(*) FROM tool_grants").fetchone()[0] == 1
    finally:
        gateway_db._MIGRATIONS.pop(ANCHOR_CREATED_SCHEMA_VERSION, None)
        gateway_db.register_migrations(((ANCHOR_CREATED_SCHEMA_VERSION, sql),))
    with f.state.database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM schema_migrations WHERE version=75").fetchone()[0] == 1
