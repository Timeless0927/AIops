"""Exact resource authorization, real Command lifecycle and fact projection."""

import json

import pytest

from aiops.contracts.dsh import validate
from apps.aiops_k8s_gateway import incident, tool_access_schema  # noqa: F401 - real predecessor schema
from apps.aiops_k8s_gateway.gateway_audit import GatewayAudit
from apps.aiops_k8s_gateway.gateway_db import token_hash
from apps.aiops_k8s_gateway.resource_authorization import ResourceReadError
from apps.aiops_k8s_gateway.resource_reads import ResourceReads, deployment_status_fact
from dsh_gateway_fixtures import deployment, gateway_state


@pytest.mark.parametrize("query", [None, "deployment_status"])
def test_authorized_read_is_exact_and_audits_real_actor_without_credentials(tmp_path, query):
    state = gateway_state(tmp_path)
    session = state.session()
    scope = state.authorization.authorize_resource_read(session, state.target_id, request_id="input-1")
    fact = (state.reads.read_deployment_status(scope, "input-1") if query is None
            else state.reads.read_k8s(scope, "input-1", query=query))
    validate("DshReadFact", fact)
    command = state.commands.get(fact["command_ref"])
    assert command["parameters"] == {"resource_kind": "deployments", "name": "checkout", "output": "json"}
    assert (command["cluster_id"], command["namespace"], command["action"]) == ("cluster-test", "shop", "get_resource")
    assert fact["data"]["ready_replicas"] == 1
    audit = [item for item in GatewayAudit(state.database).recent() if item["request_id"] == "input-1"]
    assert {item["actor_id"] for item in audit} == {state.users["alice"]}
    assert {item["action"] for item in audit} >= {"resource_read_authorize", "resource_read_queue", "resource_read_deliver"}
    encoded = json.dumps([fact, audit])
    for secret in (session.token, "connector-test-secret", "env-secret", "annotation-secret"):
        assert secret not in encoded
    assert session.token not in repr(scope)


@pytest.mark.parametrize("username", ["bob", "admin"])
def test_ids_and_platform_admin_never_grant_resource_read(tmp_path, username):
    state = gateway_state(tmp_path)
    with pytest.raises(ResourceReadError, match="Resource not found") as error:
        state.authorization.authorize_resource_read(state.session(username), state.target_id, request_id="forbidden")
    assert error.value.code == "not_found"
    with state.database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM connector_commands WHERE json_extract(parameters_json,'$.resource_kind')='deployments'").fetchone()[0] == 0


@pytest.mark.parametrize("generic", [False, True])
def test_resource_authorization_rotation_and_audit_follow_actual_target_type(tmp_path, monkeypatch, generic):
    from dsh_resource_target_fixtures import register_target, expired_candidate, business_rows, trace_business_writes

    state = gateway_state(tmp_path)
    target_id = register_target(state)["target_id"] if generic else state.target_id
    session, denied_session = state.session(), state.session("bob")
    expired_candidate(state)
    before = business_rows(state)
    writes = trace_business_writes(state, monkeypatch)
    state.authorization.authorize_resource_read(session, target_id, request_id="rotation-audit")
    if generic:
        assert writes == [] and business_rows(state) == before
    else:
        assert any(sql.lstrip().startswith("UPDATE connector_enrollments") for sql in writes)
        with state.database.connect() as conn:
            assert tuple(conn.execute("SELECT rotation_state,candidate_credential_hash,candidate_expires_at "
                                      "FROM connector_enrollments").fetchone()) == ("current", None, None)
    writes.clear()
    with pytest.raises(ResourceReadError) as error:
        state.authorization.authorize_resource_read(denied_session, target_id, request_id="rotation-denied")
    assert error.value.code == "not_found" and writes == []
    audits = [row for row in GatewayAudit(state.database).recent()
              if row["request_id"] in {"rotation-audit", "rotation-denied"}]
    assert {row["action"] for row in audits} == {"resource_read_authorize", "resource_read_denied"}
    assert all(row["reason"] == ("resource_read" if generic else "k8s.deployment_status.v1") for row in audits)
    assert all(row["after"]["query_type"] == (None if generic else "k8s.deployment_status.v1") for row in audits)


@pytest.mark.parametrize("sql,code", [
    ("UPDATE role_bindings SET active=0 WHERE role='sre'", "not_found"),
    ("UPDATE team_memberships SET active=0", "not_found"),
    ("UPDATE teams SET active=0", "not_found"),
    ("UPDATE services SET active=0", "not_found"),
    ("UPDATE discovery_candidates SET deleted_at=1", "not_found"),
    ("UPDATE resource_bindings SET revision=revision+1", "scope_changed"),
    ("UPDATE clusters SET last_heartbeat=0", "cluster_not_ready"),
    ("UPDATE connector_read_verifications SET status='failed'", "cluster_not_ready"),
    ("DELETE FROM sessions", "unauthorized"),
])
def test_current_permission_or_binding_is_rechecked_before_queue(tmp_path, sql, code):
    state = gateway_state(tmp_path)
    scope = state.authorization.authorize_resource_read(state.session(), state.target_id, request_id="authorize")
    with state.database.connect() as conn:
        conn.execute(sql)
    with pytest.raises(ResourceReadError) as error:
        state.reads.read_deployment_status(scope, "after-revocation")
    assert error.value.code == code
    with state.database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM connector_commands WHERE json_extract(parameters_json,'$.resource_kind')='deployments'").fetchone()[0] == 0


def test_permission_is_rechecked_after_result_before_fact_delivery(tmp_path):
    state = gateway_state(tmp_path)
    scope = state.authorization.authorize_resource_read(state.session(), state.target_id, request_id="authorize")

    def result_after_revocation(command_id):
        command = state.finish_read(command_id)
        with state.database.connect() as conn:
            conn.execute("UPDATE team_memberships SET active=0")
        return command

    reads = ResourceReads(state.database, state.authorization, state.commands,
                          clock=lambda: state.now[0], wait_for_result=result_after_revocation)
    with pytest.raises(ResourceReadError) as error:
        reads.read_deployment_status(scope, "late-revocation")
    assert error.value.code == "not_found"
    assert not any(row["action"] == "resource_read_deliver" for row in GatewayAudit(state.database).recent())


def test_command_and_caller_record_roll_back_together(tmp_path):
    state = gateway_state(tmp_path)
    scope = state.authorization.authorize_resource_read(state.session(), state.target_id, request_id="authorize")

    def record_fails(_conn, _command_id):
        raise RuntimeError("caller record failed")

    with pytest.raises(RuntimeError):
        state.reads.read_deployment_status(scope, "rollback", record_command_in=record_fails)
    with state.database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM connector_commands WHERE json_extract(parameters_json,'$.resource_kind')='deployments'").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM admin_audit WHERE request_id='rollback'").fetchone()[0] == 0


def test_pre_queue_rejection_commits_audit_without_command(tmp_path):
    state = gateway_state(tmp_path)
    scope = state.authorization.authorize_resource_read(state.session(), state.target_id, request_id="authorize")
    def deny(conn):
        assert conn.in_transaction
        conn.execute("INSERT INTO admin_audit (target_type,action,reason,result,request_id,created_at) "
                     "VALUES ('tool_call','tool_call_denied','test','capability_denied','hook-denied',0)")
        return "capability_denied"
    with pytest.raises(ResourceReadError) as error:
        state.reads.read_deployment_status(scope, "hook-denied", pre_queue_in=deny)
    assert error.value.code == "capability_denied"
    with state.database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM connector_commands WHERE json_extract(parameters_json,'$.resource_kind')='deployments'").fetchone()[0] == 0
        assert {r[0] for r in conn.execute("SELECT action FROM admin_audit WHERE request_id='hook-denied'")} == {
            "tool_call_denied", "resource_read_denied"}


def test_pre_queue_allow_and_command_record_share_caller_owned_transaction(tmp_path):
    state = gateway_state(tmp_path)
    scope = state.authorization.authorize_resource_read(state.session(), state.target_id, request_id="authorize")
    def allow(conn):
        assert conn.in_transaction
        conn.execute("INSERT INTO admin_audit (target_type,action,reason,result,request_id,created_at) "
                     "VALUES ('tool_call','admitted','test','ok','hook-rollback',0)")
        return None
    def fail(conn, command_id):
        assert conn.in_transaction
        assert conn.execute("SELECT id FROM connector_commands WHERE id=?", (command_id,)).fetchone()
        raise RuntimeError("record failed")
    with pytest.raises(RuntimeError):
        state.reads.read_deployment_status(scope, "hook-rollback", pre_queue_in=allow, record_command_in=fail)
    with state.database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM connector_commands WHERE json_extract(parameters_json,'$.resource_kind')='deployments'").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM admin_audit WHERE request_id='hook-rollback'").fetchone()[0] == 0


def test_session_hash_authorization_revalidates_without_raw_token(tmp_path):
    state = gateway_state(tmp_path)
    session = state.session()
    with state.database.connect() as conn:
        scope = state.authorization.authorize_session_hash_in(conn, session.actor.actor_id, token_hash(session.token), state.target_id)
        assert scope == state.authorization.authorize_resource_read_in(conn, session, state.target_id)
    assert session.token not in repr(scope)
    assert state.reads.read_deployment_status(scope, "hash-read")["deployment_target_id"] == state.target_id


@pytest.mark.parametrize("sql", ["DELETE FROM sessions", "UPDATE sessions SET expires_at=created_at+1",
                                  "UPDATE users SET disabled=1", "UPDATE team_memberships SET active=0",
                                  "UPDATE role_bindings SET active=0"])
def test_session_hash_authorization_rejects_revoked_identity_or_authority(tmp_path, sql):
    state = gateway_state(tmp_path)
    session = state.session()
    with state.database.connect() as conn:
        scope = state.authorization.authorize_session_hash_in(conn, session.actor.actor_id, token_hash(session.token), state.target_id)
        conn.execute(sql)
        if "expires_at" in sql:
            state.now[0] += 2
        with pytest.raises(ResourceReadError):
            state.authorization.revalidate_in(conn, scope)
        with pytest.raises(ResourceReadError):
            state.authorization.authorize_session_hash_in(conn, state.users["bob"], token_hash(session.token), state.target_id)


@pytest.mark.parametrize("change", [
    {"status": "failed", "exit_code": 1}, {"truncated": True}, {"stdout": "not json"},
    {"stdout": '{"apiVersion":"v1","kind":"Secret"}'},
    {"exit_code": False}, {"stdout": " " * (1024 * 1024 + 1)}, {"status": "failed"},
    {"stdout": None},
])
def test_failed_or_truncated_reads_never_produce_a_fact(tmp_path, change):
    state = gateway_state(tmp_path)
    scope = state.authorization.authorize_resource_read(state.session(), state.target_id, request_id="authorize")
    def result_from_connector(command_id):
        command = state.finish_read(command_id)
        command["result"].update(change)
        return command

    reads = ResourceReads(state.database, state.authorization, state.commands,
                          clock=lambda: state.now[0], wait_for_result=result_from_connector)
    with pytest.raises(ResourceReadError) as error:
        reads.read_k8s(scope, "failed-read", query="deployment_status")
    assert error.value.code == "resource_read_failed"
    assert error.value.command_ref is not None and not error.value.pending
    assert not any(row["action"] == "resource_read_deliver" for row in GatewayAudit(state.database).recent())


def test_projection_bounds_and_redacts_condition_text_and_rejects_other_objects():
    raw = deployment()
    raw["status"]["conditions"] *= 10
    raw["status"]["conditions"][0]["message"] = "Bearer abc-user-token"
    raw["status"]["conditions"][0]["reason"] = "x" * 256
    data = deployment_status_fact(raw, namespace="shop", name="checkout")
    assert len(data["conditions"]) == 10
    assert data["conditions"][0]["message"] == "[REDACTED]"
    assert len(data["conditions"][0]["reason"]) == 256
    assert "spec" not in data and "annotations" not in data
    raw["status"]["conditions"][0]["reason"] += "x"
    with pytest.raises(ValueError):
        deployment_status_fact(raw, namespace="shop", name="checkout")
    raw["status"]["conditions"][0]["reason"] = "Available"
    raw["status"]["conditions"].append(raw["status"]["conditions"][0])
    with pytest.raises(ValueError):
        deployment_status_fact(raw, namespace="shop", name="checkout")
    for kind, name, count in (("DeploymentList", "checkout", 1), ("Deployment", "other", 1), ("Deployment", "checkout", True)):
        raw = deployment()
        raw["kind"], raw["metadata"]["name"], raw["status"]["replicas"] = kind, name, count
        with pytest.raises(ValueError):
            deployment_status_fact(raw, namespace="shop", name="checkout")


@pytest.mark.parametrize("created_at", ["2026-10-30T12:00:00Z", "2026-10-30T12:00:00.123456789Z",
                                      "2026-10-30T12:00:00.123456789+08:00",
                                      "2026-11-01T12:00:00.123456789012345678-05:30"])
def test_created_at_preserves_source_string_through_real_command_and_read_fact(tmp_path, created_at):
    state = gateway_state(tmp_path)
    scope = state.authorization.authorize_resource_read(state.session(), state.target_id, request_id="created-at")
    raw = deployment()
    raw["metadata"]["creationTimestamp"] = created_at
    reads = ResourceReads(state.database, state.authorization, state.commands, clock=lambda: state.now[0],
        wait_for_result=lambda command_id: state.finish_read(command_id, data=raw))
    fact = reads.read_deployment_status(scope, "created-at")
    assert fact["data"]["created_at"] == created_at
    assert validate("DshReadFact", fact)["data"]["created_at"] == created_at
    assert state.commands.get(fact["command_ref"])["status"] == "succeeded"
    assert "annotations" not in fact["data"] and "spec" not in fact["data"]


def test_created_at_is_optional_and_never_inferred_from_observation_time():
    data = deployment_status_fact(deployment(), namespace="shop", name="checkout")
    assert "created_at" not in data


@pytest.mark.parametrize("created_at", [None, 1793352000, True, "", "2026-10-30T12:00:00",
                                      "2026-02-30T12:00:00Z", "Bearer secret-token"])
def test_created_at_rejects_malformed_source_instead_of_silently_dropping_it(created_at):
    raw = deployment()
    raw["metadata"]["creationTimestamp"] = created_at
    with pytest.raises(ValueError):
        deployment_status_fact(raw, namespace="shop", name="checkout")


def test_created_at_invalid_offset_is_not_delivered_or_audited_as_success(tmp_path):
    state = gateway_state(tmp_path)
    scope = state.authorization.authorize_resource_read(state.session(), state.target_id, request_id="bad-offset")
    raw = deployment()
    raw["metadata"]["creationTimestamp"] = "2026-11-01T12:00:00+01:60"
    reads = ResourceReads(state.database, state.authorization, state.commands, clock=lambda: state.now[0],
        wait_for_result=lambda command_id: state.finish_read(command_id, data=raw))
    with pytest.raises(ResourceReadError) as error:
        reads.read_deployment_status(scope, "bad-offset")
    assert error.value.code == "resource_read_failed"
    actions = {row["action"] for row in GatewayAudit(state.database).recent() if row["request_id"] == "bad-offset"}
    assert "resource_read_denied" in actions and "resource_read_deliver" not in actions


def test_existing_status_read_keeps_projection_without_spec_requirements_or_new_tool_query(tmp_path):
    state = gateway_state(tmp_path)
    scope = state.authorization.authorize_resource_read(state.session(), state.target_id, request_id="authorize")
    raw = deployment()
    reads = ResourceReads(state.database, state.authorization, state.commands, clock=lambda: state.now[0],
        wait_for_result=lambda command_id: state.finish_read(command_id, data=raw))
    original = reads.read_deployment_status(scope, "status-before")
    raw["spec"].update(paused=True, replicas=0)
    changed = reads.read_deployment_status(scope, "status-after")
    assert original["data"] == changed["data"] == deployment_status_fact(raw, namespace="shop", name="checkout")
    assert "paused" not in changed["data"] and "desired_replicas" not in changed["data"]
    with pytest.raises(ResourceReadError) as error:
        reads.read_k8s(scope, "not-a-tool", query="action_preflight")
    assert error.value.code == "invalid_request"


@pytest.mark.parametrize("code", ["resource_read_failed", "connector_read_failed"])
def test_legacy_typed_record_failure_preserves_error_and_denial_after_rollback(tmp_path, code):
    state = gateway_state(tmp_path)
    scope = state.authorization.authorize_resource_read(state.session(), state.target_id, request_id="authorize")
    failure = ResourceReadError(code, "controlled owner record failure")
    def record(conn, command_id):
        assert conn.execute("SELECT id FROM connector_commands WHERE id=?", (command_id,)).fetchone()
        conn.execute("UPDATE clusters SET display_name='should-roll-back'")
        raise failure
    with pytest.raises(ResourceReadError) as error:
        state.reads.read_deployment_status(scope, "typed-record", record_command_in=record)
    assert error.value is failure and error.value.code == code
    assert str(error.value) == "controlled owner record failure"
    assert error.value.command_ref is None and error.value.pending is False
    with state.database.connect() as conn:
        assert conn.execute("SELECT display_name FROM clusters").fetchone()[0] != "should-roll-back"
        assert conn.execute("SELECT count(*) FROM connector_commands WHERE "
                            "json_extract(parameters_json,'$.resource_kind')='deployments'").fetchone()[0] == 0
    rows = [row for row in GatewayAudit(state.database).recent() if row["request_id"] == "typed-record"]
    assert len(rows) == 1 and rows[0]["action"] == "resource_read_denied"
    assert rows[0]["result"] == code and rows[0]["after"]["command_ref"] is None
