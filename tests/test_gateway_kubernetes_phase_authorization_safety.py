"""PHA-1/PHA-2: real Gateway transactions, controlled clock, synthetic Connector."""
from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path

import jsonschema
from types import SimpleNamespace

import pytest

from aiops.contracts.connector_journal import terminal_journal_evidence
from change_planning_fixtures import seed_change
from apps.aiops_k8s_gateway.change_plan_phases import ChangePlanPhases
from apps.aiops_k8s_gateway.change_requests import ChangeRequests
from apps.aiops_k8s_gateway.connector_commands import ConnectorCommands
from apps.aiops_k8s_gateway.connector_enrollments import ConnectorEnrollments
from apps.aiops_k8s_gateway.gateway_db import GatewayDatabase
from apps.aiops_k8s_gateway.identity_administration import IdentityAdministration
from apps.aiops_k8s_gateway.kubernetes_change_authorities import KubernetesChangeAuthorities
from apps.aiops_k8s_gateway.kubernetes_change_executions import (
    KubernetesChangeExecutionError, KubernetesChangeExecutions,
)
from apps.aiops_k8s_gateway.kubernetes_change_execution_http import KubernetesChangeExecutionHTTPAdapter
from apps.aiops_k8s_gateway.kubernetes_change_validation import KubernetesChangeValidation
from apps.aiops_k8s_gateway.kubernetes_phase_approvals import KubernetesPhaseApprovals
from apps.aiops_k8s_gateway.resource_catalog import ResourceCatalog
from apps.cluster_connector.command_worker import execute_kubernetes_change
from test_gateway_kubernetes_phase_approvals import _draft, _validation_result


@pytest.fixture
def scene(tmp_path):
    now = [1000.0]
    clock = lambda: now[0]
    database = GatewayDatabase(tmp_path / "gateway.db")
    enrollments = ConnectorEnrollments(database, clock=clock, credential_factory=lambda: "synthetic")
    _, user = IdentityAdministration(database).mutate(
        collection="users", target_id=None,
        payload={"username": "approver", "display_name": "Approver", "password": "synthetic-password"},
        actor_id="setup", reason="isolated test", action="users_create", request_id="user",
    )
    actor = str(user["id"])
    enrollments.create(connector_id="connector-prod", cluster_id="cluster-prod",
                       actor_id="setup", reason="isolated test", request_id="enroll")
    commands = ConnectorCommands(database, clock=clock,
        available_connector_in=enrollments.require_available_connector_in,
        lease_identity_matches_in=enrollments.lease_identity_matches_in)
    enrollments.register("synthetic", "connector-prod", "cluster-prod", namespace_scope=["*"],
                         capabilities=["validate", "execute"], commands=commands, request_id="register")
    enrollments.heartbeat("synthetic", "connector-prod", "cluster-prod", status="online",
                          failure_summary="", request_id="heartbeat")
    verification = commands.poll("connector-prod", "cluster-prod", 0)
    commands.start(verification["id"], "connector-prod", "cluster-prod", verification["lease_id"])
    commands.submit_result(verification["id"], "connector-prod", "cluster-prod", verification["lease_id"],
        {"status": "succeeded", "stdout": '{"apiVersion":"v1","kind":"PodList","items":[]}',
         "stderr": "", "exit_code": 0, "truncated": False, "error_code": None, "error_message": None},
        request_id="verify", result_handler=enrollments.record_verification_result_in)
    with database.connect() as conn:
        conn.execute("INSERT INTO incidents(id,title,severity,status,created_at,updated_at) "
                     "VALUES('incident-1','isolated','critical','active',1000,1000)")
    validation = KubernetesChangeValidation(commands=commands, enrollments=enrollments)
    changes = ChangeRequests(database, validation=validation, clock=clock)
    _, item = seed_change(changes, database, actor_id=actor,
        change_request_id="change-1", phase_id="phase-1",
        result={"status": "validating", "plan": {"summary": "scale", "changes": [_draft()]}})
    command = commands.poll("connector-prod", "cluster-prod", 0)
    commands.start(command["id"], "connector-prod", "cluster-prod", command["lease_id"])
    commands.submit_result(command["id"], "connector-prod", "cluster-prod", command["lease_id"],
        {"status": "succeeded", "stdout": json.dumps(_validation_result()), "stderr": "",
         "exit_code": 0, "truncated": False, "error_code": None, "error_message": None},
        request_id="validate", result_handler=changes.record_validation_result_in)
    authorities = KubernetesChangeAuthorities(database,
        user_active_in=IdentityAdministration.user_active_in, enrollments=enrollments,
        catalog=ResourceCatalog(database), clock=clock)
    authority = authorities.create(user_id=actor, environment="prod", scope_type="namespace",
        scope={"cluster_id": "cluster-prod", "namespace": "payments"}, actor_id="setup",
        reason="isolated authority", request_id="authority")
    approvals = KubernetesPhaseApprovals(database, enrollments=enrollments, authorities=authorities,
        phases=ChangePlanPhases(), validation=validation, clock=clock)
    scene = SimpleNamespace(database=database, enrollments=enrollments, commands=commands,
        changes=changes, approvals=approvals, authorities=authorities, authority=authority,
        actor=actor, now=now, clock=clock, item=item)
    scene.executions = KubernetesChangeExecutions(database, approvals=approvals,
        enrollments=enrollments, commands=commands, clock=clock)
    return scene


def switch(scene, enabled):
    return scene.enrollments.update_cluster("cluster-prod", payload={"mutation_enabled": enabled},
        actor_id="setup", reason="isolated switch", request_id="switch")


def approve(scene):
    review = scene.approvals.review("change-1", actor_id=scene.actor)
    return scene.approvals.approve("change-1", actor_id=scene.actor,
        revision_id=review["revision_id"],
        dry_run_hashes=[change["dry_run_hash"] for change in review["changes"]],
        target_confirmations=[change["target_confirmation"] for change in review["changes"]],
        rollback_policy="stop_only", reason="explicit approval", idempotency_key="approve", request_id="approve")


def start(scene):
    return scene.executions.start("change-1", phase_id="phase-1", actor_id=scene.actor,
        reason="explicit start", idempotency_key="start", request_id="start")


def poll(scene):
    return scene.commands.poll("connector-prod", "cluster-prod", 0,
        dispatcher=lambda connector, cluster: scene.executions.dispatch_next(connector, cluster, request_id="poll"))


def assert_no_command(scene):
    with scene.database.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM connector_commands WHERE action='execute_kubernetes_change'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM kubernetes_execution_grants WHERE consumed_at IS NOT NULL").fetchone()[0] == 0


def revoke(scene):
    scene.authorities.update(scene.authority["id"], active=False, actor_id="setup",
                             reason="isolated revoke", request_id="revoke")


def test_enabled_control_executes_through_poll_start_worker_and_result(scene):
    switch(scene, True)
    approve(scene)
    queued = start(scene)
    assert start(scene)["idempotent"] is True
    command = poll(scene)
    assert command is not None
    scene.commands.start(command["id"], "connector-prod", "cluster-prod", command["lease_id"],
                         start_handler=scene.executions.record_started_in)
    calls = []
    def executor(_command, **_kwargs):
        calls.append(_command["id"])
        return {"status": "succeeded", "stdout": "", "stderr": "", "exit_code": 0,
            "truncated": False, "error_code": None, "error_message": None,
            "execution": {"operation": "patch", "target": {"exists": True, "uid": "uid-1", "resource_version": "42"},
                          "post_checks": [{"type": "json_pointer", "status": "succeeded"}]}}
    result = execute_kubernetes_change(command, cluster_id="cluster-prod", allowed_namespaces={"*"},
                                      now=scene.clock(), clock=scene.clock, executor=executor)
    scene.commands.submit_result(command["id"], "connector-prod", "cluster-prod", command["lease_id"], result,
        journal_evidence=terminal_journal_evidence(command["id"], result, recorded_at=scene.clock()),
        request_id="result", result_handler=scene.executions.record_result_in)
    assert calls == [command["id"]]
    projected = scene.executions.for_phase("phase-1")
    assert projected["status"] == "succeeded" and projected["id"] == queued["id"]
    assert projected["grant"]["consumed_at"] == scene.clock()


def test_queued_before_disable_is_rejected_without_command_on_poll(scene):
    switch(scene, True)
    approve(scene)
    start(scene)
    switch(scene, False)
    assert poll(scene) is None
    assert_no_command(scene)
    projected = scene.executions.for_phase("phase-1")
    assert projected["status"] == "failed"
    assert projected["grant"]["revoked_at"] is not None
    assert projected["result"]["error_code"] == "mutation_disabled"
    assert scene.approvals.audit_history("change-1")[-1]["result"] == "mutation_disabled"


def test_disabled_allows_human_approval_but_denies_new_start(scene):
    switch(scene, False)
    assert approve(scene)["status"] == "approved"
    with pytest.raises(KubernetesChangeExecutionError) as denied:
        start(scene)
    assert denied.value.code == "mutation_disabled"
    assert scene.executions.for_phase("phase-1") is None
    assert_no_command(scene)
    assert scene.approvals.audit_history("change-1")[-1]["result"] == "mutation_disabled"


@pytest.mark.parametrize("change", ["authority", "switch", "environment", "cancel"])
def test_revocation_after_successful_authorize_before_consume_is_rechecked(scene, monkeypatch, change):
    switch(scene, True)
    approve(scene)
    start(scene)
    original = scene.approvals.authorize_start
    interleaved = []
    def authorize_then_revoke(*args, **kwargs):
        approval = original(*args, **kwargs)
        if kwargs["stage"] == "dispatch":
            interleaved.append(approval["id"])
            # Each public owner commits a separate real SQLite transaction.
            if change == "authority":
                revoke(scene)
            elif change == "switch":
                switch(scene, False)
            elif change == "environment":
                scene.enrollments.update_cluster("cluster-prod", payload={"environment": "test"},
                    actor_id="setup", reason="changed environment", request_id="environment")
            else:
                scene.executions.cancel("change-1", phase_id="phase-1", actor_id=scene.actor,
                    reason="cancel", idempotency_key="cancel", request_id="cancel")
        return approval
    monkeypatch.setattr(scene.approvals, "authorize_start", authorize_then_revoke)
    assert poll(scene) is None
    assert interleaved
    assert_no_command(scene)
    expected = {"authority": "authority_revoked", "switch": "mutation_disabled",
                "environment": "authority_revoked", "cancel": "phase_expired"}[change]
    if change == "cancel":
        assert scene.executions.for_phase("phase-1")["status"] == "cancelled"
    else:
        assert scene.executions.for_phase("phase-1")["result"]["error_code"] == expected
    assert scene.approvals.audit_history("change-1")[-1]["result"] == expected


def test_dispatch_audit_failure_rolls_back_consumption_and_lease(scene):
    switch(scene, True)
    approve(scene)
    start(scene)
    # Fail the durable approval audit inside the final dispatch transaction.
    with scene.database.connect() as conn:
        conn.execute("CREATE TRIGGER fail_dispatch_audit BEFORE INSERT ON kubernetes_phase_approval_audit "
                     "WHEN NEW.reason='dispatch_consumption_authorization' "
                     "BEGIN SELECT RAISE(ABORT,'isolated audit failure'); END")
    with pytest.raises(sqlite3.IntegrityError, match="isolated audit failure"):
        poll(scene)
    assert_no_command(scene)
    assert scene.executions.for_phase("phase-1")["status"] == "queued"
    with scene.database.connect() as conn:
        conn.execute("DROP TRIGGER fail_dispatch_audit")
    assert poll(scene) is not None


def test_disable_after_consumption_preserves_unknown_and_accepts_late_result_boundary(scene):
    switch(scene, True)
    approve(scene)
    start(scene)
    command = poll(scene)
    switch(scene, False)
    scene.commands.start(command["id"], "connector-prod", "cluster-prod", command["lease_id"],
                         start_handler=scene.executions.record_started_in)
    scene.now[0] += 301
    scene.enrollments.heartbeat("synthetic", "connector-prod", "cluster-prod", status="online",
                               failure_summary="", request_id="heartbeat-after-timeout")
    assert poll(scene) is None
    projected = scene.executions.for_phase("phase-1")
    assert projected["status"] == "unknown_outcome"
    assert projected["grant"]["consumed_at"] is not None
    assert projected["grant"]["revoked_at"] is None
    result = {"status": "succeeded", "stdout": "", "stderr": "", "exit_code": 0,
        "truncated": False, "error_code": None, "error_message": None,
        "execution": {"operation": "patch", "target": {"exists": True, "uid": "uid-1", "resource_version": "42"},
                      "post_checks": [{"type": "json_pointer", "status": "succeeded"}]}}
    scene.commands.submit_result(command["id"], "connector-prod", "cluster-prod", command["lease_id"], result,
        journal_evidence=terminal_journal_evidence(command["id"], result, recorded_at=scene.clock()),
        request_id="late-result", result_handler=scene.executions.record_result_in)
    assert scene.executions.for_phase("phase-1")["status"] == "succeeded"
    assert scene.executions.for_phase("phase-1")["grant"]["revoked_at"] is None


def test_final_authorization_and_consumption_serialize_against_real_revocation(scene, monkeypatch):
    switch(scene, True)
    approve(scene)
    start(scene)
    attempting, completed = threading.Event(), threading.Event()
    errors, threads = [], []
    original = scene.approvals.authorize_start_in
    def authorize_while_revoker_waits(conn, *args, **kwargs):
        approval = original(conn, *args, **kwargs)
        def revoker():
            attempting.set()
            try:
                revoke(scene)
            except Exception as exc:
                errors.append(exc)
            finally:
                completed.set()
        thread = threading.Thread(target=revoker)
        threads.append(thread)
        thread.start()
        assert attempting.wait(2)
        assert not completed.wait(0.1)  # the current Gateway write transaction owns the lock
        return approval
    monkeypatch.setattr(scene.approvals, "authorize_start_in", authorize_while_revoker_waits)
    try:
        command = poll(scene)
    finally:
        for thread in threads:
            thread.join(timeout=6)
    assert completed.is_set() and not errors
    assert command is not None
    assert scene.authorities.list()[0]["active"] is False
    assert scene.executions.for_phase("phase-1")["grant"]["consumed_at"] == scene.clock()


def test_grant_audit_failure_rolls_back_real_approval_and_execution_state(scene):
    switch(scene, True)
    approve(scene)
    before = scene.approvals.audit_history("change-1")
    with scene.database.connect() as conn:
        conn.execute("CREATE TRIGGER fail_grant_audit BEFORE INSERT ON admin_audit "
                     "WHEN NEW.action='kubernetes_change_execution_grant' "
                     "BEGIN SELECT RAISE(ABORT,'isolated grant audit failure'); END")
    with pytest.raises(sqlite3.IntegrityError, match="isolated grant audit failure"):
        start(scene)
    assert scene.executions.for_phase("phase-1") is None
    assert scene.approvals.audit_history("change-1") == before
    assert scene.approvals.review("change-1", actor_id=scene.actor)["status"] == "approved"
    assert_no_command(scene)
    with scene.database.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM kubernetes_execution_grants").fetchone()[0] == 0
        conn.execute("DROP TRIGGER fail_grant_audit")
    assert start(scene)["status"] == "queued"


def test_lease_failure_rolls_back_consumption_and_final_authorization_audit(scene, monkeypatch):
    switch(scene, True)
    approve(scene)
    start(scene)
    original = scene.commands.lease_mutation_in
    def lease_then_fail(conn, **kwargs):
        original(conn, **kwargs)  # real Command and lease writes, after real grant consumption
        raise sqlite3.IntegrityError("isolated lease failure")
    monkeypatch.setattr(scene.commands, "lease_mutation_in", lease_then_fail)
    with pytest.raises(sqlite3.IntegrityError, match="isolated lease failure"):
        poll(scene)
    assert_no_command(scene)
    assert scene.executions.for_phase("phase-1")["status"] == "queued"
    with scene.database.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM command_leases WHERE command_id NOT IN "
                            "(SELECT id FROM connector_commands WHERE action!='execute_kubernetes_change')").fetchone()[0] == 0
    assert not any(row["reason"] == "dispatch_consumption_authorization"
                   for row in scene.approvals.audit_history("change-1"))


def test_http_adapter_preserves_auth_csrf_freshness_idempotency_and_schema_without_network(scene):
    switch(scene, True)
    approve(scene)
    session = SimpleNamespace(actor=SimpleNamespace(actor_id=scene.actor), token="synthetic")
    flags = {"authenticated": True, "fresh": True, "csrf": True}
    payload = {"phase_id": "phase-1", "reason": "execute approved phase", "idempotency_key": "http-start",
               "execution_timeout_seconds": 300}
    handler = SimpleNamespace(command="POST", read_json_body=lambda: payload)
    response = []
    handler.write_json = lambda status, body: response.append((int(status), body))
    adapter = KubernetesChangeExecutionHTTPAdapter(is_fresh=lambda _token: flags["fresh"],
        changes=scene.changes, phase_approvals=scene.approvals, executions=scene.executions,
        reconciliations=None, request_session=lambda _handler: (session if flags["authenticated"] else None, "cookie"),
        csrf_valid=lambda _handler, _token: flags["csrf"], request_id_for=lambda _handler: "http-request",
        error_payload=lambda code, message, request_id: {"error": {"code": code, "message": message}, "request_id": request_id})
    def call():
        assert adapter.dispatch(handler, "/api/v1/change-requests/change-1/phase-execution/start")
        return response[-1]
    for flag, expected in [("authenticated", 401), ("csrf", 403), ("fresh", 403)]:
        flags[flag] = False
        assert call()[0] == expected
        flags[flag] = True
        assert scene.executions.for_phase("phase-1") is None
    switch(scene, False)
    status, denied = call()
    assert status == 400 and denied["error"]["code"] == "mutation_disabled"
    assert_no_command(scene)
    switch(scene, True)
    status, created = call()
    assert status == 201
    spec = json.loads((Path(__file__).resolve().parents[1] / "api/openapi/gateway-v1.json").read_text())
    jsonschema.Draft202012Validator(spec["components"]["schemas"]["KubernetesPhaseExecutionResponse"],
        resolver=jsonschema.RefResolver.from_schema(spec)).validate(created)
    switch(scene, False)
    status, replay = call()
    assert status == 200 and replay["phase_execution"]["idempotent"] is True
    assert replay["phase_execution"]["id"] == created["phase_execution"]["id"]
