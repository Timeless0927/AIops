"""Authorization, migration and budget counterexamples through ToolAccess."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from tool_access_fixtures import issuing_input
from apps.aiops_k8s_gateway.tool_access import ToolContext
import json
import sqlite3
import threading

import pytest

from aiops.contracts.dsh import canonical_json, validate
from apps.aiops_k8s_gateway import gateway_db
from apps.aiops_k8s_gateway.resource_authorization import ResourceReadError
from apps.aiops_k8s_gateway.tool_access import ToolAccessError, ToolLimits, ToolPrincipal
from apps.aiops_k8s_gateway.tool_access_schema import SCHEMA_VERSION
from apps.aiops_k8s_gateway.gateway_db import token_hash
from dsh_gateway_fixtures import gateway_state, deployment
from tool_access_fixtures import tool_state, rows, query_count, change, revoke_plugin, switch_profile, reads_with_wait


def test_migration_upgrades_existing_gateway_once_without_changing_owner_data(tmp_path):
    sql = gateway_db._MIGRATIONS.pop(SCHEMA_VERSION)
    following = {version: gateway_db._MIGRATIONS.pop(version) for version in (73, 75)}
    try:
        state = gateway_state(tmp_path)
        with state.database.connect() as conn:
            before = conn.execute("SELECT id,status FROM connector_commands").fetchall()
            assert conn.execute("SELECT 1 FROM schema_migrations WHERE version=69").fetchone() is None
            assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='tool_registrations'").fetchone() is None
    finally:
        gateway_db.register_migrations(((SCHEMA_VERSION, sql),))
        gateway_db.register_migrations(following.items())
    for _ in range(2):
        with state.database.connect() as conn:
            assert conn.execute("SELECT id,status FROM connector_commands").fetchall() == before
            assert conn.execute("SELECT count(*) FROM schema_migrations WHERE version=69").fetchone()[0] == 1
            assert conn.execute("SELECT tool_revision FROM tool_registrations").fetchone()[0] == "k8s_deployment_status@1"
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("sql", [
    "UPDATE tool_sessions SET actor_id='forged'", "UPDATE tool_sessions SET native_id='other'",
    "UPDATE tool_sessions SET binding_fingerprint=printf('%064d',1)",
    "UPDATE tool_grants SET issuing_input_id='other'", "UPDATE tool_grants SET max_calls=99",
    "UPDATE tool_registrations SET risk='mutate'", "DELETE FROM tool_registrations",
    "DELETE FROM tool_sessions", "DELETE FROM tool_grants", "DELETE FROM tool_calls",
])
def test_migration_preserves_immutable_binding_and_audit_rows(tmp_path, sql):
    fixture = tool_state(tmp_path)
    fixture.invoke()
    with fixture.state.database.connect() as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(sql)
    assert len(rows(fixture, "tool_calls")) == 1


def test_migration_revoked_session_and_grant_cannot_revive_or_create_parallel_active_grant(tmp_path):
    fixture = tool_state(tmp_path)
    with fixture.state.database.connect() as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("""INSERT INTO tool_grants SELECT 'duplicate',tool_session_id,printf('%064d',123),
                issuing_input_id,session_hash,authorizing_binding_ids_json,runtime_epoch,profile_digest,
                tool_revisions_json,provider_bindings_json,skill_set_json,max_session_result_bytes,
                max_calls,max_result_bytes,calls_used,result_bytes_used,issued_at,expires_at,
                state,revoked_at,revoke_reason FROM tool_grants WHERE state='active'""")
    fixture.issue()
    assert [row["state"] for row in rows(fixture, "tool_grants")] == ["revoked", "active"]
    with fixture.state.database.connect() as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE tool_grants SET state='active',revoked_at=NULL,revoke_reason=NULL WHERE state='revoked'")
        fixture.core.revoke_session_in(conn, context_kind="chat", context_id="chat-1", reason="context_ended")
    assert fixture.issue() is None
    with fixture.state.database.connect() as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE tool_sessions SET state='active',revoked_at=NULL,revoke_reason=NULL")


def test_invocation_records_session_scoped_fetch_without_credentials_or_raw_arguments(tmp_path):
    fixture = tool_state(tmp_path)
    result = fixture.invoke()
    validate("DshToolCallResult", result)
    assert result["status"] == "fetched" and result["fact"]["data"]["ready_replicas"] == 1
    assert result["fact"]["target_id"] == fixture.scope.deployment_target_id
    assert result["fact"]["resource_type"] == "k8s.deployment@1" and fixture.grant["skills"] == []
    assert fixture.grant["tools"][0]["description"] and fixture.grant["tools"][0]["input_schema"]["type"] == "object"
    calls = rows(fixture, "tool_calls")
    assert len(calls) == 1 and calls[0]["state"] == "fetched"
    assert calls[0]["command_ref"] and result["fact"]["source"] == {
        "provider_kind": "builtin", "ref": "k8s.deployment_status@1"}
    assert calls[0]["fact_id"] == result["fact"]["fact_id"]
    assert fixture.stage_number == 3 and query_count(fixture) == 1
    stored = json.dumps([rows(fixture, name) for name in ("tool_sessions", "tool_grants", "tool_calls", "admin_audit")])
    assert fixture.grant["capability"] not in stored and fixture.session.token not in stored
    assert "env-secret" not in stored and "annotation-secret" not in stored
    with fixture.state.database.connect() as conn:
        assert fixture.core.verified_fact_refs_in(conn, candidates=[result['fact']['fact_id'], 'forged'], context=ToolContext("chat", 'chat-1', "native-1", fixture.scope.actor_id, fixture.scope.deployment_target_id, fixture.scope.binding_fingerprint), principal=fixture.principal, input_operation_id=issuing_input(fixture, fixture.grant)) == {result["fact"]["fact_id"]}
        assert fixture.core.verified_fact_refs_in(conn, candidates=[result['fact']['fact_id']], context=ToolContext("chat", 'other', "native-1", fixture.scope.actor_id, fixture.scope.deployment_target_id, fixture.scope.binding_fingerprint), principal=fixture.principal, input_operation_id=issuing_input(fixture, fixture.grant)) == set()


def test_new_login_rotates_grant_hash_without_changing_session_principal(tmp_path):
    fixture = tool_state(tmp_path)
    original = fixture.grant["capability"]
    session = fixture.state.session()
    fixture.grant = fixture.issue(principal=ToolPrincipal("user", session.actor.actor_id, token_hash(session.token)))
    assert fixture.grant and fixture.grant["capability"] != original
    assert len(rows(fixture, "tool_sessions")) == 1
    assert rows(fixture, "tool_grants")[-1]["session_hash"] == token_hash(session.token)
    with pytest.raises(ToolAccessError) as denied:
        fixture.invoke(fixture.call(capability=original))
    assert denied.value.code == "capability_denied"
    assert fixture.invoke()["status"] == "fetched"


@pytest.mark.parametrize("change_binding", ["principal", "scope", "native"])
def test_issue_deterministic_binding_change_revokes_session_permanently(tmp_path, change_binding):
    fixture = tool_state(tmp_path)
    kwargs = {}
    if change_binding == "principal":
        session = fixture.state.session("bob")
        kwargs["principal"] = ToolPrincipal("user", session.actor.actor_id, token_hash(session.token))
    elif change_binding == "scope":
        kwargs["scope"] = replace(fixture.scope, binding_fingerprint="b" * 64)
    else:
        kwargs["native_id"] = "other"
    assert fixture.issue(**kwargs) is None
    assert rows(fixture, "tool_sessions")[0]["state"] == "revoked"
    assert fixture.issue() is None


@pytest.mark.parametrize("where", ["health", "manifest", "not_ready"])
def test_stage_unknown_rejects_without_revoking_or_opening_another_transaction(tmp_path, where):
    fixture = tool_state(tmp_path)
    if where == "manifest":
        fixture.manifest.unlink()
    else:
        fixture.health = {} if where == "health" else {**fixture.health, "ready": False}
    with pytest.raises(ToolAccessError) as denied:
        fixture.invoke()
    assert denied.value.code == "runtime_state_unknown" and query_count(fixture) == 0
    assert rows(fixture, "tool_grants")[0]["state"] == "active"
    assert fixture.issue() is None


def test_unobserved_runtime_epoch_change_rejects_first_arrival(tmp_path):
    fixture = tool_state(tmp_path)
    fixture.health["runtime_epoch"] = "runtime-2"
    with pytest.raises(ToolAccessError) as denied:
        fixture.invoke()
    assert denied.value.code == "stale_epoch"
    assert query_count(fixture) == 0
    assert rows(fixture, "tool_grants")[0]["revoke_reason"] == "runtime_epoch_changed"


@pytest.mark.parametrize("event", ["context", "revoked", "superseded", "plugin", "scope", "principal", "offline", "context_error",
                                  "tool", "profile", "epoch", "health"])
def test_revoke_after_tx_a_before_queue_rejects_without_command(tmp_path, event):
    fixture = tool_state(tmp_path)
    def before_stage(number):
        if number != 2:
            return
        if event == "context":
            fixture.contexts.clear()
        elif event == "revoked":
            with fixture.state.database.connect() as conn:
                fixture.core.revoke_session_in(conn, context_kind="chat", context_id="chat-1", reason="context_ended")
        elif event == "superseded":
            fixture.before_stage = None
            fixture.issue()
        elif event == "plugin":
            revoke_plugin(fixture)
        elif event == "scope":
            change(fixture, "UPDATE resource_bindings SET revision=revision+1")
        elif event == "principal":
            change(fixture, "DELETE FROM sessions")
        elif event == "offline":
            change(fixture, "UPDATE clusters SET last_heartbeat=0")
        elif event == "tool":
            change(fixture, "INSERT INTO tool_registration_events SELECT tool_revision,2,'disabled',"
                   "'reviewer','fresh:disable','disable',created_at FROM tool_registrations")
        elif event == "profile":
            switch_profile(fixture)
        elif event == "epoch":
            fixture.health["runtime_epoch"] = "runtime-2"
        elif event == "health":
            fixture.health["ready"] = False
        else:
            fixture.contexts = None
    fixture.before_stage = before_stage
    with pytest.raises(ToolAccessError) as denied:
        fixture.invoke()
    expected = {"context": "context_inactive", "revoked": "capability_denied", "superseded": "capability_denied",
                "plugin": "admission_revoked", "scope": "scope_changed", "principal": "principal_revoked",
                "offline": "cluster_not_ready", "context_error": "runtime_state_unknown", "tool": "tool_not_allowed",
                "profile": "admission_revoked", "epoch": "stale_epoch", "health": "runtime_state_unknown"}
    assert denied.value.code == expected[event]
    assert query_count(fixture) == 0
    assert rows(fixture, "tool_calls")[0]["state"] == "failed"
    assert any(row["action"] == "tool_call_denied" for row in rows(fixture, "admin_audit"))
    assert rows(fixture, "tool_grants")[0]["state"] == (
        "active" if event in {"offline", "context_error", "health"} else "revoked")


@pytest.mark.parametrize("event", ["tool", "plugin", "epoch", "context", "profile", "principal", "scope"])
def test_delivery_revalidation_withholds_after_tool_or_admission_revocation(tmp_path, event):
    fixture = tool_state(tmp_path)
    def result(command_id):
        command = fixture.state.finish_read(command_id)
        if event == "tool":
            change(fixture, "INSERT INTO tool_registration_events SELECT tool_revision,2,'disabled',"
                   "'reviewer','fresh:disable','disable',created_at FROM tool_registrations")
        elif event == "plugin":
            revoke_plugin(fixture)
        elif event == "epoch":
            fixture.health["runtime_epoch"] = "runtime-2"
        elif event == "context":
            fixture.contexts.clear()
        elif event == "principal":
            change(fixture, "DELETE FROM sessions")
        elif event == "scope":
            change(fixture, "UPDATE resource_bindings SET revision=revision+1")
        else:
            switch_profile(fixture)
        return command
    fixture.core = fixture.build(reads_with_wait(fixture, result))
    with pytest.raises(ToolAccessError) as denied:
        fixture.invoke()
    assert denied.value.code == "result_withheld" and query_count(fixture) == 1
    assert rows(fixture, "tool_calls")[0]["state"] == "withheld"
    assert rows(fixture, "tool_grants")[0]["state"] == "revoked"
    assert rows(fixture, "tool_grants")[0]["result_bytes_used"] == 0
    with fixture.state.database.connect() as conn:
        assert fixture.core.verified_fact_refs_in(conn, candidates=['forged'], context=ToolContext("chat", 'chat-1', "native-1", fixture.scope.actor_id, fixture.scope.deployment_target_id, fixture.scope.binding_fingerprint), principal=fixture.principal, input_operation_id=issuing_input(fixture, fixture.grant)) == set()


def test_stage_snapshot_refresh_detects_profile_switch_before_delivery(tmp_path):
    fixture = tool_state(tmp_path)
    fixture.before_stage = lambda number: switch_profile(fixture) if number == 3 else None
    with pytest.raises(ToolAccessError) as denied:
        fixture.invoke()
    assert denied.value.code == "result_withheld"
    assert fixture.stage_number == 3 and rows(fixture, "tool_calls")[0]["state"] == "withheld"


@pytest.mark.parametrize("changes,code", [
    ({"capability": "unknown" + "g" * 36}, "capability_denied"),
    ({"tool_version": 2}, "tool_not_allowed"), ({"arguments": {"target": "other"}}, "invalid_request"),
    ({"actor_id": "forged"}, "invalid_request"), ({"native_id": "other"}, "capability_denied"),
])
def test_unrepresentable_denials_use_admin_audit_without_adapter(tmp_path, changes, code):
    fixture = tool_state(tmp_path)
    with pytest.raises(ToolAccessError) as denied:
        fixture.invoke(fixture.call(**changes))
    assert denied.value.code == code and query_count(fixture) == 0
    assert any(row["result"] == code for row in rows(fixture, "admin_audit") if row["action"] == "tool_call_denied")
    if changes.keys() != {"native_id"}:
        assert rows(fixture, "tool_calls") == []


def test_request_id_replay_does_not_reuse_result_but_call_id_may_repeat(tmp_path):
    fixture = tool_state(tmp_path)
    first = fixture.call()
    fixture.invoke(first)
    with pytest.raises(ToolAccessError) as denied:
        fixture.invoke(first)
    assert denied.value.code == "request_replayed"
    assert fixture.invoke()["status"] == "fetched"
    assert query_count(fixture) == 2 and rows(fixture, "tool_grants")[0]["calls_used"] == 2


def test_budget_final_reserved_call_succeeds_and_next_is_rejected(tmp_path):
    fixture = tool_state(tmp_path)
    for _ in range(fixture.grant["max_calls"]):
        result = fixture.invoke()
        assert result["status"] == "fetched"
    assert result["budget"]["calls_remaining"] == 0
    with pytest.raises(ToolAccessError) as denied:
        fixture.invoke()
    assert denied.value.code == "budget_exhausted" and query_count(fixture) == fixture.grant["max_calls"]


def test_budget_result_bytes_are_atomic_and_only_excess_call_is_rejected(tmp_path):
    fixture = tool_state(tmp_path, limits=ToolLimits(max_result_bytes=1400))
    first = fixture.invoke()
    size = len(canonical_json(first["fact"]))
    assert size <= 1400 < size * 2
    with pytest.raises(ToolAccessError) as denied:
        fixture.invoke()
    assert denied.value.code == "budget_exhausted"
    assert [row["state"] for row in rows(fixture, "tool_calls")] == ["fetched", "failed"]
    assert rows(fixture, "tool_grants")[0]["result_bytes_used"] == size


def test_budget_two_legal_concurrent_calls_deliver_and_third_is_busy(tmp_path):
    fixture = tool_state(tmp_path)
    admitted = threading.Barrier(3)
    release = threading.Event()
    def ordered_wait(command_id):
        admitted.wait(timeout=10)
        assert release.wait(timeout=10)
        return fixture.state.commands.get(command_id)
    fixture.core = fixture.build(reads_with_wait(fixture, ordered_wait))
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(fixture.invoke, fixture.call())
        second = executor.submit(fixture.invoke, fixture.call())
        try:
            admitted.wait(timeout=10)
            with pytest.raises(ToolAccessError) as busy:
                fixture.invoke()
            assert busy.value.code == "tool_busy" and query_count(fixture) == 2
            # Complete the real journal in its own polling order, independently
            # of worker scheduling; each worker later reads only its own result.
            for _ in range(2):
                command = fixture.state.commands.poll("connector-test", "cluster-test", 0)
                assert command is not None
                fixture.state.commands.start(command["id"], "connector-test", "cluster-test", command["lease_id"])
                fixture.state.commands.submit_result(command["id"], "connector-test", "cluster-test", command["lease_id"],
                    {"status": "succeeded", "stdout": json.dumps(deployment()), "stderr": "", "exit_code": 0,
                     "truncated": False, "error_code": None, "error_message": None}, request_id="concurrent-result")
        finally:
            release.set()
        assert first.result(timeout=10)["status"] == second.result(timeout=10)["status"] == "fetched"


@pytest.mark.parametrize("action", ["tool_call_admit", "tool_call_fetched"])
def test_audit_failure_blocks_adapter_and_result(tmp_path, action):
    fixture = tool_state(tmp_path)
    change(fixture, "CREATE TRIGGER reject_audit BEFORE INSERT ON admin_audit WHEN NEW.action='" + action +
           "' BEGIN SELECT RAISE(ABORT,'audit unavailable'); END")
    with pytest.raises(ToolAccessError) as denied:
        fixture.invoke()
    assert denied.value.code == "audit_unavailable"
    assert query_count(fixture) == (0 if action == "tool_call_admit" else 1)
    assert not any(row["state"] == "fetched" for row in rows(fixture, "tool_calls"))
    assert rows(fixture, "tool_grants")[0]["result_bytes_used"] == 0


@pytest.mark.parametrize("pending", [True, False])
def test_timeout_returns_pending_only_for_nonterminal_command_without_fact(tmp_path, pending):
    fixture = tool_state(tmp_path)
    def fail(command_id):
        if not pending:
            fixture.state.finish_read(command_id, result={"status": "failed", "stdout": "", "stderr": "",
                "exit_code": 1, "truncated": False, "error_code": "failed", "error_message": "failed"})
        raise ResourceReadError("resource_read_failed", "Read timed out")
    fixture.core = fixture.build(reads_with_wait(fixture, fail))
    if pending:
        result = fixture.invoke()
        assert result["status"] == "pending" and "fact" not in result
    else:
        with pytest.raises(ToolAccessError) as denied:
            fixture.invoke()
        assert denied.value.code == "connector_read_failed"
    assert rows(fixture, "tool_calls")[0]["state"] == ("pending" if pending else "failed")


def test_alert_principal_cannot_cross_frozen_target(tmp_path, monkeypatch):
    from dsh_investigation_fixtures import setup, ingest
    state, incidents, _, _ = setup(tmp_path)
    _, investigation_id = ingest(incidents, monkeypatch)
    fixture = tool_state(tmp_path, state=state)
    fixture.contexts[investigation_id] = "native-alert"
    scope = state.authorization.authorize_alert_read(investigation_id, request_id="alert-authorize")
    principal = ToolPrincipal("alert", scope.actor_id, alert_investigation_id=investigation_id)
    fixture.grant = fixture.issue(principal=principal, scope=scope, context_id=investigation_id,
        native_id="native-alert", context_kind="investigation")
    assert fixture.grant is not None
    assert fixture.invoke(fixture.call(native_id="native-alert"))["status"] == "fetched"
    change(fixture, "UPDATE resource_bindings SET revision=revision+1")
    with pytest.raises(ToolAccessError) as denied:
        fixture.invoke(fixture.call(native_id="native-alert"))
    assert denied.value.code == "scope_changed" and query_count(fixture) == 1


@pytest.mark.parametrize("expired", [False, True])
def test_epoch_header_mismatch_and_absolute_expiry_do_not_queue(tmp_path, expired):
    fixture = tool_state(tmp_path)
    if expired:
        fixture.state.now[0] += 900
    with pytest.raises(ToolAccessError) as denied:
        fixture.core.invoke(fixture.call(), transport_key_id="callback-key",
            transport_epoch="runtime-1" if expired else "runtime-other", http_request_id="late-request")
    assert denied.value.code == ("grant_expired" if expired else "stale_epoch")
    assert query_count(fixture) == 0
    assert rows(fixture, "tool_grants")[0]["state"] == ("active" if expired else "revoked")


def test_budget_global_capacity_applies_across_different_grants(tmp_path):
    fixture = tool_state(tmp_path, limits=ToolLimits(global_in_flight=1))
    fixture.contexts["chat-2"] = "native-2"
    other = fixture.issue(context_id="chat-2", native_id="native-2")
    waiting, release = threading.Event(), threading.Event()
    def wait(command_id):
        waiting.set()
        assert release.wait(timeout=10)
        return fixture.state.finish_read(command_id)
    fixture.core = fixture.build(reads_with_wait(fixture, wait))
    with ThreadPoolExecutor(max_workers=1) as executor:
        first = executor.submit(fixture.invoke, fixture.call())
        try:
            assert waiting.wait(timeout=10)
            with pytest.raises(ToolAccessError) as denied:
                fixture.invoke(fixture.call(capability=other["capability"], native_id="native-2"))
            assert denied.value.code == "tool_busy" and query_count(fixture) == 1
        finally:
            release.set()
        assert first.result(timeout=10)["status"] == "fetched"


def test_crash_left_admitted_row_does_not_hold_new_process_capacity(tmp_path):
    fixture = tool_state(tmp_path, limits=ToolLimits(global_in_flight=1, grant_in_flight=1))
    class Interrupted(BaseException):
        pass
    def interrupted(_command_id):
        raise Interrupted()
    fixture.core = fixture.build(reads_with_wait(fixture, interrupted))
    with pytest.raises(Interrupted):
        fixture.invoke()
    row = rows(fixture, "tool_calls")[0]
    assert row["state"] == "admitted"
    fixture.state.finish_read(row["command_ref"])
    fixture.core = fixture.build()
    assert fixture.invoke()["status"] == "fetched"
    assert rows(fixture, "tool_calls")[0]["state"] == "admitted"


def test_rejection_audit_failure_rolls_back_hook_and_never_queues(tmp_path):
    fixture = tool_state(tmp_path)
    def before_stage(number):
        if number == 2:
            fixture.contexts.clear()
            change(fixture, "CREATE TRIGGER reject_denial BEFORE INSERT ON admin_audit "
                   "WHEN NEW.action='tool_call_denied' BEGIN SELECT RAISE(ABORT,'audit unavailable'); END")
    fixture.before_stage = before_stage
    with pytest.raises(ToolAccessError) as denied:
        fixture.invoke()
    assert denied.value.code == "audit_unavailable" and query_count(fixture) == 0
    assert rows(fixture, "tool_calls")[0]["state"] == "admitted"
    assert rows(fixture, "tool_sessions")[0]["state"] == "active"


def test_alert_without_authenticated_ingress_cannot_issue_grant(tmp_path, monkeypatch):
    from dsh_investigation_fixtures import setup, ingest
    state, incidents, _, _ = setup(tmp_path)
    _, investigation_id = ingest(incidents, monkeypatch, authenticated=False)
    fixture = tool_state(tmp_path, state=state)
    fixture.contexts[investigation_id] = "native-alert"
    principal = ToolPrincipal("alert", "system:alert_automation", alert_investigation_id=investigation_id)
    assert fixture.issue(principal=principal, scope=replace(fixture.scope, actor_id=principal.actor_id,
        _session=None, _alert_investigation_id=investigation_id), context_kind="investigation",
        context_id=investigation_id, native_id="native-alert") is None
    assert len(rows(fixture, "tool_sessions")) == 1 and query_count(fixture) == 0


@pytest.mark.parametrize("where", ["issue", "invoke"])
def test_context_query_failure_recovers_without_permanent_revocation(tmp_path, where):
    fixture = tool_state(tmp_path)
    fixture.contexts = None
    if where == "issue":
        assert fixture.issue() is None
    else:
        with pytest.raises(ToolAccessError) as denied:
            fixture.invoke()
        assert denied.value.code == "runtime_state_unknown"
    assert rows(fixture, "tool_sessions")[0]["state"] == "active"
    assert rows(fixture, "tool_grants")[0]["state"] == "active"
    fixture.contexts = {"chat-1": "native-1"}
    fixture.grant = fixture.issue()
    assert fixture.grant is not None and fixture.invoke()["status"] == "fetched"


@pytest.mark.parametrize("stage", [1, 2, 3])
def test_stage_profile_disagreement_only_rejects_without_revocation(tmp_path, stage):
    fixture = tool_state(tmp_path)
    fixture.before_stage = lambda number: fixture.health.update(profile_digest="b" * 64) if number == stage else None
    with pytest.raises(ToolAccessError) as denied:
        fixture.invoke()
    assert denied.value.code == ("result_withheld" if stage == 3 else "runtime_state_unknown")
    assert query_count(fixture) == (1 if stage == 3 else 0)
    assert rows(fixture, "tool_grants")[0]["state"] == "active"
    assert rows(fixture, "tool_sessions")[0]["state"] == "active"


@pytest.mark.parametrize("sql", [
    "UPDATE tool_calls SET request_id='forged'", "UPDATE tool_calls SET transport_key_id='forged'",
    "UPDATE tool_calls SET state='admitted',fact_id=NULL", "UPDATE tool_calls SET result_bytes=0",
    "UPDATE tool_grants SET revoked_at=1", "UPDATE tool_grants SET revoke_reason='superseded'",
    "UPDATE tool_sessions SET revoked_at=1", "UPDATE tool_sessions SET revoke_reason='scope_changed'",
])
def test_migration_freezes_terminal_audit_and_revocation_evidence(tmp_path, sql):
    fixture = tool_state(tmp_path)
    result = fixture.invoke()
    operation = issuing_input(fixture, fixture.grant)
    with fixture.state.database.connect() as conn:
        fixture.core.revoke_session_in(conn, context_kind="chat", context_id="chat-1", reason="context_ended")
    with fixture.state.database.connect() as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(sql)
        assert fixture.core.verified_fact_refs_in(conn, candidates=[result['fact']['fact_id']], context=ToolContext("chat", 'chat-1', "native-1", fixture.scope.actor_id, fixture.scope.deployment_target_id, fixture.scope.binding_fingerprint), principal=fixture.principal, input_operation_id=operation) == {result["fact"]["fact_id"]}
