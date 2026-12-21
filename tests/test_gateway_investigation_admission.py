"""Durable alert admission through public Gateway/Client interfaces, without I/O."""

import copy
import io
import json
import sqlite3
from urllib.error import HTTPError

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from aiops.contracts.dsh import DshContractError, canonical_json
from apps.aiops_k8s_gateway.dsh_investigations import DshInvestigations, DshInvestigationError
from apps.aiops_k8s_gateway.dsh_runtime_client import DshRuntimeClient
from apps.aiops_k8s_gateway.gateway_db import GatewayDatabase
from dsh_investigation_fixtures import Runtime, ingest, query_count, setup


class AdmissionRuntime(Runtime):
    """Only the external HTTP response and model execution are controlled seams."""

    def __init__(self, proof="exact"):
        super().__init__()
        self.proof = proof
        self.attempts = []
        self.client = DshRuntimeClient(
            "https://runtime.invalid", "synthetic-key",
            Ed25519PrivateKey.from_private_bytes(b"x" * 32), opener=self,
            clock=lambda: 1000, nonce=lambda: "synthetic-nonce",
        )

    def open(self, request, *, timeout):
        payload = json.loads(request.data)
        self.attempts.append(copy.deepcopy(payload))
        native_id = request.full_url.split("/sessions/", 1)[1].removesuffix("/inputs")
        proof = {key: payload[key] for key in (
            "operation_id", "runtime_epoch", "capacity_class", "model_revision", "profile_digest")}
        proof.update(native_id=native_id, dispatch_state="not_dispatched")
        response = {"error": {"code": "runtime_busy", "message": "synthetic capacity rejection"}}
        if self.proof != "missing":
            if self.proof != "exact":
                proof[self.proof] = {"capacity_class": "interactive", "profile_digest": "b" * 64}.get(self.proof, "wrong-association")
            response["admission"] = proof
        raise HTTPError(request.full_url, 429, "busy", {}, io.BytesIO(canonical_json(response)))

    def submit(self, native_id, payload):
        if self.proof is not None:
            return self.client.submit(native_id, payload)
        self.attempts.append(copy.deepcopy(payload))
        return super().submit(native_id, payload)


def restart(state, core, runtime, *, automatic=True):
    return DshInvestigations(
        GatewayDatabase(state.database.db_path), state.reads, runtime, lambda: runtime.digest,
        authorization=state.authorization, process_epoch="restarted-gateway", model_status=core.model_status,
        clock=lambda: state.now[0], automatic_investigation_enabled=automatic,
    )


def snapshot(state, investigation):
    with state.database.connect() as conn:
        link = dict(conn.execute("SELECT * FROM dsh_investigations WHERE investigation_id=?", (investigation,)).fetchone())
        inputs = [dict(row) for row in conn.execute(
            "SELECT * FROM dsh_investigation_inputs WHERE investigation_id=? ORDER BY rowid", (investigation,))]
        events = [dict(row) for row in conn.execute(
            "SELECT * FROM investigation_events WHERE investigation_id=? ORDER BY event_id", (investigation,))]
        counts = tuple(conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in (
            "investigations", "diagnosis_requests", "dsh_investigations", "dsh_investigation_inputs",
            "connector_commands", "admin_audit", "notification_requests"))
    return link, inputs, events, counts


def explicit(key, cursor=None):
    return {"action": "confirm_query", "content": "显式授权重新查询", "idempotency_key": key, "expected_cursor": cursor}


def test_alert_busy_is_durable_and_passive_reads_never_retry(tmp_path, monkeypatch):
    state, incidents, core, runtime = setup(tmp_path, runtime=AdmissionRuntime())
    incident, investigation = ingest(incidents, monkeypatch)
    assert core.reconcile_due() == 1
    link, inputs, events, counts = before = snapshot(state, investigation)
    original = inputs[0]
    assert (original["admission"], original["error_code"], original["capacity_class"]) == ("rejected", "runtime_busy", "alert")
    assert original["idempotency_key"] == "automatic:first"
    assert original["actor_id"] == "system:alert_automation"
    assert (link["execution"], link["error_code"]) == ("failed", "runtime_busy")
    failures = [event for event in events if event["event_type"] == "diagnosis.execution"]
    assert len(failures) == 1
    assert json.loads(failures[0]["payload_json"]) == {"engine": "dsh", "error_code": "runtime_busy"}
    assert len(runtime.attempts) == 1 and runtime.inputs == []  # HTTP attempt != model prompt.
    assert runtime.attempts[0]["operation_id"] == original["input_id"]
    # The already-authorized prefetch really happened, retaining its original owner/audit.
    assert query_count(state) == 1 and original["command_ref"] is not None
    with state.database.connect() as conn:
        command = conn.execute("SELECT * FROM connector_commands WHERE id=?", (original["command_ref"],)).fetchone()
        assert command["status"] == "succeeded"
        audit = conn.execute("SELECT * FROM admin_audit WHERE action='dsh_input_dispatch' AND target_id=?", (investigation,)).fetchone()
        assert audit["actor_id"] == original["actor_id"] and audit["result"] == "authorized"
        assert json.loads(audit["after_json"])["input_id"] == original["input_id"]
        read_audits = conn.execute("SELECT actor_id,action FROM admin_audit WHERE request_id=? AND action IN ('resource_read_queue','resource_read_deliver')",
                                   (original["input_id"],)).fetchall()
        principal = conn.execute("SELECT principal_id FROM investigation_principals WHERE investigation_id=?",
                                 (investigation,)).fetchone()[0]
        assert principal == f"alert:{investigation}" and principal != original["actor_id"]
        assert {tuple(row) for row in read_audits} == {
            (principal, "resource_read_queue"), (principal, "resource_read_deliver")}
        assert len(read_audits) == 2
    runtime.proof = None  # Capacity becomes available, still no passive retry.
    runtime.epoch = "new-runtime-epoch"
    for index, enabled in enumerate((True, False, True), start=1):
        rebuilt = restart(state, core, runtime, automatic=enabled)
        for _ in range(3):
            assert rebuilt.reconcile_due() == 0
            output = rebuilt.analysis(state.session(), investigation, request_id="passive-get")
            assert output["latest_submission"]["admission"] == "rejected"
            assert output["error_code"] == "runtime_busy"
        after = snapshot(state, investigation)
        assert after[:3] == before[:3]
        assert after[3][:5] == counts[:5] and after[3][6:] == counts[6:]
        # GET revalidates current authorization and retains its ordinary read audit.
        assert after[3][5] == counts[5] + index * 3
        with state.database.connect() as conn:
            passive_audits = conn.execute("SELECT action,result FROM admin_audit WHERE request_id='passive-get'").fetchall()
            assert len(passive_audits) == index * 3
            assert {tuple(row) for row in passive_audits} == {("resource_read_authorize", "authorized")}
    workbench = incidents.workbench(incident, team_ids=None, actor_capabilities=["view_incident"])
    assert workbench["investigation"]["id"] == investigation
    assert len(runtime.attempts) == 1 and runtime.inputs == [] and query_count(state) == 1
    assert counts[:4] == (1, 1, 1, 1)  # No replacement Investigation, request or input queue.


def test_new_explicit_attempt_needs_authorization_new_key_and_current_cursor(tmp_path, monkeypatch):
    state, incidents, core, runtime = setup(tmp_path, runtime=AdmissionRuntime())
    _, investigation = ingest(incidents, monkeypatch)
    core.reconcile_due()
    rejected = snapshot(state, investigation)[1][0]
    session = state.session()
    # The original automatic operation cannot be relabelled as a User operation.
    with pytest.raises(DshInvestigationError, match="different content") as conflict:
        core.submit_input(session, investigation, explicit("automatic:first"), request_id="reuse-alert-key")
    assert conflict.value.code == "idempotency_conflict"
    runtime.proof = None
    receipt, created = core.submit_input(session, investigation, explicit("user-new"), request_id="explicit-new")
    assert created and receipt["input_id"] != rejected["input_id"]
    assert runtime.inputs[0]["capacity_class"] == "interactive"
    assert core.submit_input(session, investigation, explicit("user-new"), request_id="same-key") == (receipt, False)
    output = core.analysis(session, investigation, request_id="completed")
    assert output["execution"] == "completed"
    with pytest.raises(DshInvestigationError) as stale:
        core.submit_input(session, investigation, explicit("stale-new"), request_id="stale")
    assert stale.value.code == "stale_cursor"
    assert len(runtime.inputs) == 1
    # A stale attempt stays rejected even if replayed later with capacity available.
    prior = stale.value.submission
    assert core.submit_input(session, investigation, explicit("stale-new"), request_id="repeat-stale") == (prior, False)
    payload = explicit("current-new", output["cursor"])
    with state.database.connect() as conn:
        conn.execute("UPDATE team_memberships SET active=0 WHERE user_id=?", (session.actor.actor_id,))
    with pytest.raises(DshInvestigationError):
        core.submit_input(session, investigation, payload, request_id="revoked")
    assert len(runtime.inputs) == 1
    with state.database.connect() as conn:
        conn.execute("UPDATE team_memberships SET active=1 WHERE user_id=?", (session.actor.actor_id,))
    next_receipt, created = core.submit_input(session, investigation, payload, request_id="authorized-current")
    assert created and next_receipt["input_id"] != receipt["input_id"]
    assert len(runtime.inputs) == 2 and runtime.inputs[-1]["action"] == "continue"
    assert snapshot(state, investigation)[1][0] == rejected


def test_same_user_operation_keeps_busy_rejection_after_restart(tmp_path, monkeypatch):
    state, incidents, core, runtime = setup(tmp_path, runtime=AdmissionRuntime(None))
    _, investigation = ingest(incidents, monkeypatch)
    core.reconcile_due()
    session = state.session()
    completed = core.analysis(session, investigation, request_id="first-result")
    runtime.proof = "exact"
    payload = explicit("busy-user-op", completed["cursor"])
    with pytest.raises(DshInvestigationError) as busy:
        core.submit_input(session, investigation, payload, request_id="busy-user")
    assert busy.value.code == "runtime_busy" and busy.value.submission["admission"] == "rejected"
    before = snapshot(state, investigation)
    runtime.proof = None
    rebuilt = restart(state, core, runtime)
    for _ in range(3):
        assert rebuilt.submit_input(session, investigation, payload, request_id="repeat-user") == (busy.value.submission, False)
        assert rebuilt.reconcile_due() == 0
    assert snapshot(state, investigation)[:3] == before[:3]
    assert len(runtime.attempts) == query_count(state) == 2 and len(runtime.inputs) == 1


@pytest.mark.parametrize("proof", ["missing", "operation_id", "native_id", "runtime_epoch", "capacity_class", "model_revision", "profile_digest", "dispatch_state"])
def test_busy_without_exact_proof_stays_unknown_and_blocks_new_key(tmp_path, monkeypatch, proof):
    state, incidents, core, runtime = setup(tmp_path, runtime=AdmissionRuntime(proof))
    _, investigation = ingest(incidents, monkeypatch)
    core.reconcile_due()
    link, inputs, _, _ = snapshot(state, investigation)
    assert link["execution"] == "unknown" and inputs[0]["admission"] == "uncertain"
    runtime.proof = None
    for _ in range(3):
        rebuilt = restart(state, core, runtime)
        rebuilt.reconcile_due()
        output = rebuilt.analysis(state.session(), investigation, request_id="unknown-get")
        assert output["execution"] == "unknown" and output["allowed_actions"] == []
        with pytest.raises(DshInvestigationError) as error:
            rebuilt.submit_input(state.session(), investigation, explicit("new-key"), request_id="no-replay")
        assert error.value.code == "input_in_progress"
    assert snapshot(state, investigation)[1] == inputs
    assert len(runtime.attempts) == 1 and runtime.inputs == [] and query_count(state) == 1


@pytest.mark.parametrize("failure", ["audit", "rejection_event"])
def test_failure_transactions_do_not_leave_partial_rejection_or_replay(tmp_path, monkeypatch, failure):
    state, incidents, core, runtime = setup(tmp_path, runtime=AdmissionRuntime())
    _, investigation = ingest(incidents, monkeypatch)
    with state.database.connect() as conn:
        if failure == "audit":
            conn.execute("""CREATE TRIGGER synthetic_failure BEFORE INSERT ON admin_audit
                WHEN NEW.action='dsh_input_dispatch' BEGIN SELECT RAISE(ABORT,'synthetic audit failure'); END""")
        else:
            conn.execute("""CREATE TRIGGER synthetic_failure BEFORE INSERT ON investigation_events
                WHEN NEW.event_type='diagnosis.execution' BEGIN SELECT RAISE(ABORT,'synthetic event failure'); END""")
    if failure == "audit":
        assert core.reconcile_due() == 1
        link, inputs, _, _ = snapshot(state, investigation)
        assert link["execution"] == "failed" and inputs[0]["admission"] == "rejected"
        assert runtime.attempts == []
    else:
        with pytest.raises(sqlite3.IntegrityError, match="synthetic event failure"):
            core.reconcile_due()
        link, inputs, events, _ = snapshot(state, investigation)
        assert link["execution"] == "running" and link["error_code"] is None
        assert inputs[0]["admission"] == "reserved" and inputs[0]["error_code"] is None
        assert not any(event["event_type"] == "diagnosis.execution" for event in events)
        assert len(runtime.attempts) == 1
    with state.database.connect() as conn:
        conn.execute("DROP TRIGGER synthetic_failure")
        assert conn.execute("SELECT count(*) FROM admin_audit WHERE action='dsh_input_dispatch'").fetchone()[0] == (failure != "audit")
    rebuilt = restart(state, core, runtime)
    for _ in range(2):
        rebuilt.reconcile_due()
        output = rebuilt.analysis(state.session(), investigation, request_id="after-failure")
        assert output["execution"] == ("failed" if failure == "audit" else "unknown")
    assert len(runtime.attempts) == (failure != "audit")
    assert runtime.inputs == [] and query_count(state) == 1


def test_public_class_override_and_default_automation_never_submit(tmp_path, monkeypatch):
    state, incidents, core, runtime = setup(tmp_path, runtime=AdmissionRuntime())
    _, investigation = ingest(incidents, monkeypatch)
    default = DshInvestigations(state.database, state.reads, runtime, lambda: runtime.digest,
        authorization=state.authorization, process_epoch="default-process", model_status=core.model_status,
        clock=lambda: state.now[0])
    for _ in range(2):
        assert default.reconcile_due() == 0
        assert default.analysis(state.session(), investigation, request_id="default-get")["execution"] == "not_started"
    with pytest.raises(DshContractError):
        default.submit_input(state.session(), investigation, {**explicit("forged"), "capacity_class": "alert"}, request_id="forged")
    assert snapshot(state, investigation)[1] == []
    assert runtime.attempts == runtime.inputs == [] and query_count(state) == 0
