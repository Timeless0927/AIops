"""Evidence owner public Interface with real SQLite and controlled read facts."""

import hashlib
import json
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from aiops.contracts.dsh import canonical_json
from apps.aiops_k8s_gateway.evidence_decisions import (
    EvidenceDecisionError, canonical_evidence_step, project, record_diagnosis_facts,
)
from apps.aiops_k8s_gateway.investigation_evidence import (
    GatewayAcquisition, InvestigationEvidenceSink, evidence_for_action_in, gateway_evidence_steps_in, record_gateway_evidence_step_in,
)
from apps.aiops_k8s_gateway.dsh_investigations import DshInvestigations
from apps.aiops_k8s_gateway.resource_reads import ResourceReads
from apps.aiops_k8s_gateway.resource_authorization import ResourceReadError
from apps.aiops_k8s_gateway.tool_access import ToolAccessError, ToolLimits, ToolPrincipal
from apps.aiops_k8s_gateway.chat_sessions import ChatSessions
from apps.aiops_k8s_gateway.mcp_registry import MCPRegistry
from tool_access_fixtures import tool_state
from apps.aiops_k8s_gateway.investigation_events import InvestigationEvents
from apps.aiops_k8s_gateway.investigation_routing import principal_in
from apps.aiops_k8s_gateway.gateway_db import token_hash
from apps.aiops_k8s_gateway.tool_access import ToolAccess  # noqa: F401 - load real shared DB schema dependencies
from dsh_investigation_fixtures import ingest, setup


@pytest.fixture
def evidence(tmp_path, monkeypatch):
    state, incidents, core, runtime = setup(tmp_path)
    incident, investigation = ingest(incidents, monkeypatch)
    scope = dict(cluster_id="cluster-test", namespace="shop", workload_kind="Deployment", workload_name="checkout")
    with state.database.connect() as conn:
        principal = principal_in(conn, investigation)
        # A reserved input is the upstream trusted context, not a simulated Evidence store.
        conn.execute("""INSERT INTO dsh_investigation_inputs
            (input_id,investigation_id,idempotency_key,request_hash,actor_id,action,admission,process_epoch,created_at,capacity_class,
             expected_result_schema,evidence_generation,producer_digest)
            VALUES ('evidence-input',?,'evidence-key',?,'system:alert_automation','start','reserved','epoch',?,'alert',
                    'investigation.v2','gateway_attempt_v1',
                    (SELECT producer_digest FROM dsh_input_cutovers WHERE cutover_id='x_investigation_v2'))""",
            (investigation, "a"*64, state.now[0]))
    acquisition = GatewayAcquisition("attempt-1", "evidence-input", principal["principal_id"], "k8s.deployment_status@1",
        "读取已授权的 Deployment", "k8s", scope, hashlib.sha256(canonical_json(scope)).hexdigest(), state.now[0])
    return state, incidents, incident, investigation, acquisition


def record(env, acquisition=None, **kwargs):
    state, _, _, investigation, original = env
    with state.database.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        return record_gateway_evidence_step_in(conn, investigation, acquisition or original, now=state.now[0], **kwargs)


def read(env):
    state, _, _, investigation, _ = env
    with state.database.connect() as conn:
        return project(conn, investigation, now=state.now[0])


def observed(env):
    return {"fact_id": "fact-real", "source": "k8s", "observed_at": datetime.fromtimestamp(env[0].now[0], UTC).isoformat(),
            "data": {"available_replicas": 1}}


def events(env):
    return InvestigationEvents(env[0].database).list(env[3])["events"]


@pytest.mark.parametrize("outcome,reason", [("failed", "读取被拒绝"), ("skipped", "能力未启用")])
def test_running_is_durable_before_external_read_and_failure_has_no_observation(evidence, outcome, reason):
    record(evidence)
    step = read(evidence)["evidence_steps"][0]
    assert step["state"] == "running" and step["attempt_started_at"] == evidence[0].now[0]
    for field in ("observed_at", "expires_at", "result", "attempt_finished_at"):
        assert step[field] is None
    assert step["evidence_references"] == []
    assert next(item for item in events(evidence) if item["type"] == "evidence_step.changed")["payload"] == step
    wb = evidence[1].workbench(evidence[2], team_ids=None, actor_capabilities=[])
    assert wb["evidence_steps"][0] == step
    evidence[0].now[0] += 2
    record(evidence, state=outcome, reason=reason)
    step = read(evidence)["evidence_steps"][0]
    assert (step["state"], step["missing_guidance"]) == (outcome, reason)
    assert step["observed_at"] is None and step["expires_at"] is None and step["result"] is None
    assert step["attempt_finished_at"] == evidence[0].now[0]
    before = events(evidence)
    record(evidence, state=outcome, reason=reason)
    assert events(evidence) == before
    assert len(read(evidence)["evidence_steps"]) == 1
    with pytest.raises(EvidenceDecisionError, match="different outcome"):
        record(evidence, state="succeeded", fact=observed(evidence))


def test_success_uses_original_observation_and_preserves_one_attempt(evidence):
    record(evidence)
    fact = observed(evidence)
    evidence[0].now[0] += 3
    record(evidence, state="succeeded", fact=fact, command_or_call_ref="command-1")
    step = read(evidence)["evidence_steps"][0]
    assert step["observed_at"] == evidence[4].started_at
    assert step["expires_at"] == evidence[4].started_at + 300
    assert step["attempt_finished_at"] == evidence[4].started_at + 3
    assert step["evidence_references"] == ["fact-real"]
    with evidence[0].database.connect() as conn:
        assert gateway_evidence_steps_in(conn, evidence[3], input_id="evidence-input", step_ids=[step["id"]], now=evidence[0].now[0]) == [step]
        with pytest.raises(EvidenceDecisionError, match="another input"):
            gateway_evidence_steps_in(conn, evidence[3], input_id="other-input", step_ids=[step["id"]], now=evidence[0].now[0])
    before = events(evidence)
    evidence[0].now[0] += 1
    record(evidence, state="succeeded", fact=fact, command_or_call_ref="command-1")
    assert events(evidence) == before
    with pytest.raises(EvidenceDecisionError):
        record(evidence, state="succeeded", fact={**fact, "data": {"changed": True}}, command_or_call_ref="command-1")


@pytest.mark.parametrize("failure", ["step", "event", "audit"])
def test_terminal_storage_failure_rolls_back_fact_step_and_events(evidence, failure):
    record(evidence)
    previous = read(evidence), events(evidence)
    tables = {"step": "evidence_steps", "event": "investigation_events", "audit": "admin_audit"}
    operation = "UPDATE" if failure == "step" else "INSERT"
    with evidence[0].database.connect() as conn:
        conn.execute(f"CREATE TRIGGER reject_delivery BEFORE {operation} ON {tables[failure]} BEGIN SELECT RAISE(ABORT,'injected failure'); END")
    with pytest.raises(sqlite3.IntegrityError, match="injected failure"):
        record(evidence, state="succeeded", fact=observed(evidence))
    assert (read(evidence), events(evidence)) == previous
    with evidence[0].database.connect() as conn:
        assert conn.execute("SELECT fact_digest FROM investigation_evidence_attempts").fetchone()[0] is None


def test_same_attempt_conflict_wrong_context_and_scope_never_leave_half_step(evidence):
    record(evidence)
    previous = read(evidence), events(evidence)
    with pytest.raises(EvidenceDecisionError):
        record(evidence, replace(evidence[4], purpose="another purpose"))
    with pytest.raises(sqlite3.IntegrityError):
        record(evidence, replace(evidence[4], attempt_id="other", principal_ref="not-the-principal"))
    scope = {**evidence[4].scope, "namespace": "another"}
    with pytest.raises(EvidenceDecisionError):
        record(evidence, replace(evidence[4], attempt_id="other", scope=scope,
                                target_digest=hashlib.sha256(canonical_json(scope)).hexdigest()))
    assert (read(evidence), events(evidence)) == previous


@pytest.mark.parametrize("mutation", [
    {"state": "succeeded", "result": "fake", "evidence_references": ["fake"]},
    {"observed_at": 0}, {"expires_at": 0}, {"attempt_finished_at": 0},
    {"attempt_started_at": float("nan")}, {"attempt_started_at": True},
    {"attempt_started_at": float("inf")},
])
def test_unobserved_or_invalid_time_cannot_become_fresh_evidence(evidence, mutation):
    record(evidence)
    step = read(evidence)["evidence_steps"][0]
    with pytest.raises(EvidenceDecisionError):
        canonical_evidence_step({**step, **mutation}, 1, now=evidence[0].now[0], require_attempt=True)


def test_gate_rejects_unobserved_reference_even_if_stored_gate_claimed_complete(evidence):
    state, _, _, investigation, _ = evidence
    record(evidence)
    # Persist an action through the existing public result Interface, then point its
    # reference at the real running attempt to exercise the read-time Gate.
    observed_at = state.now[0]
    step = {**read(evidence)["evidence_steps"][0], "id": "legacy-observation", "state": "succeeded",
        "result": "known fact", "observed_at": observed_at, "expires_at": observed_at+300,
        "evidence_references": ["fact-legacy"], "attempt_started_at": None, "attempt_finished_at": None}
    with state.database.connect() as conn:
        record_diagnosis_facts(conn, request_id="legacy-result", investigation_id=investigation,
            payload={"evidence_steps": [step], "diagnosis": {"summary": "judgment", "recommended_actions": [
                {"id": "action", "summary": "check", "evidence_step_ids": ["legacy-observation"], "safeguards": ["review"]}]}},
            created_at=state.now[0], supersede=True)
        conn.execute("UPDATE recommended_actions SET evidence_step_ids_json=?,gate_status='complete'", (json.dumps([evidence[4].attempt_id]),))
    with state.database.connect() as conn:
        gate = evidence_for_action_in(conn, "action", now=state.now[0])
        assert gate["gate"]["status"] == "incomplete" and gate["expires_at"] is None
    assert read(evidence)["judgment"]["evidence_gate_status"] == "incomplete"


def test_initial_audit_failure_cannot_leave_a_running_step_or_event(evidence):
    previous = events(evidence)
    with evidence[0].database.connect() as conn:
        conn.execute("CREATE TRIGGER reject_start BEFORE INSERT ON admin_audit BEGIN SELECT RAISE(ABORT,'start audit failed'); END")
    with pytest.raises(sqlite3.IntegrityError, match="start audit failed"):
        record(evidence)
    assert read(evidence)["evidence_steps"] == [] and events(evidence) == previous


@pytest.mark.parametrize("invalid", ["2026-10-26T00:00:00", "not-a-time"])
def test_unaccepted_observation_time_retains_running_attempt(evidence, invalid):
    record(evidence)
    with pytest.raises(EvidenceDecisionError):
        record(evidence, state="succeeded", fact={**observed(evidence), "observed_at": invalid})
    assert read(evidence)["evidence_steps"][0]["state"] == "running"


def test_optional_gap_does_not_invalidate_independent_complete_references(evidence):
    state, _, _, investigation, acquisition = evidence
    record(evidence, replace(acquisition, source="topology"))
    record(evidence, replace(acquisition, source="topology"), state="skipped", reason="能力未登记")
    base = read(evidence)["evidence_steps"][0]
    required = [{**base, "id": source, "source": source, "state": "succeeded", "result": "accepted fact",
                 "evidence_references": [source+"-fact"], "observed_at": state.now[0], "expires_at": state.now[0]+300,
                 "missing_guidance": None, "attempt_started_at": None, "attempt_finished_at": None}
                for source in ("k8s", "prometheus", "loki")]
    with state.database.connect() as conn:
        record_diagnosis_facts(conn, request_id="independent-result", investigation_id=investigation,
            payload={"evidence_steps": required, "diagnosis": {"summary": "complete independent evidence",
                "recommended_actions": [{"id": "independent-action", "summary": "review", "evidence_step_ids": ["k8s","prometheus","loki"],
                                         "safeguards": ["review first"]}]}}, created_at=state.now[0], supersede=True)
        assert evidence_for_action_in(conn, "independent-action", now=state.now[0])["gate"]["status"] == "complete"
    assert read(evidence)["judgment"]["evidence_gate_status"] == "complete"


def acquisition_reads(env, wait):
    state = env[0]
    return ResourceReads(state.database, state.authorization, state.commands, clock=lambda: state.now[0],
        wait_for_result=wait, acquisition_sink=InvestigationEvidenceSink(DshInvestigations.evidence_context_in))


def prefetch(env, reads, **kwargs):
    scope = env[0].authorization.authorize_alert_read(env[3], request_id="evidence-authorize")
    return reads.read_deployment_status(scope, "prefetch-test", evidence_context={
        "investigation_id": env[3], "input_id": "evidence-input"}, **kwargs)


def test_resource_sink_running_precedes_read_and_receipt_commits_with_step(evidence):
    state = evidence[0]
    def wait(command):
        step = read(evidence)["evidence_steps"][0]
        assert step["state"] == "running" and step["observed_at"] is None
        state.now[0] += 2
        return state.finish_read(command)
    def receipt(conn, fact):
        conn.execute("UPDATE dsh_investigation_inputs SET fact_json=? WHERE input_id='evidence-input'", (json.dumps(fact),))
    fact = prefetch(evidence, acquisition_reads(evidence, wait), record_fact_in=receipt)
    step = read(evidence)["evidence_steps"][0]
    assert step["state"] == "succeeded" and step["evidence_references"] == [fact["fact_id"]]
    assert step["observed_at"] == state.now[0] and step["attempt_started_at"] == state.now[0]-2
    with state.database.connect() as conn:
        assert json.loads(conn.execute("SELECT fact_json FROM dsh_investigation_inputs WHERE input_id='evidence-input'").fetchone()[0]) == fact


@pytest.mark.parametrize("failure", ["evidence", "delivery_audit"])
def test_resource_delivery_storage_failure_rolls_back_receipt_and_terminal(evidence, failure):
    state = evidence[0]
    def wait(command):
        result = state.finish_read(command)
        with state.database.connect() as conn:
            sql = ("CREATE TRIGGER fail_delivery BEFORE UPDATE ON evidence_steps BEGIN SELECT RAISE(ABORT,'delivery failure'); END"
                if failure == "evidence" else "CREATE TRIGGER fail_delivery BEFORE INSERT ON admin_audit WHEN NEW.action='resource_read_deliver' BEGIN SELECT RAISE(ABORT,'delivery failure'); END")
            conn.execute(sql)
        return result
    def receipt(conn, fact):
        conn.execute("UPDATE dsh_investigation_inputs SET fact_json=? WHERE input_id='evidence-input'", (json.dumps(fact),))
    with pytest.raises(sqlite3.IntegrityError, match="delivery failure"):
        prefetch(evidence, acquisition_reads(evidence, wait), record_fact_in=receipt)
    assert read(evidence)["evidence_steps"][0]["state"] == "running"
    with state.database.connect() as conn:
        assert conn.execute("SELECT fact_json FROM dsh_investigation_inputs WHERE input_id='evidence-input'").fetchone()[0] is None
        assert conn.execute("SELECT fact_digest FROM investigation_evidence_attempts").fetchone()[0] is None


def test_resource_pre_queue_failure_is_unobserved_and_untrusted_input_has_no_step(evidence):
    reads = acquisition_reads(evidence, lambda _: pytest.fail("must not read"))
    with pytest.raises(ResourceReadError):
        prefetch(evidence, reads, pre_queue_in=lambda _: "context_inactive")
    step = read(evidence)["evidence_steps"][0]
    assert step["state"] == "failed" and step["observed_at"] is None
    scope = evidence[0].authorization.authorize_alert_read(evidence[3], request_id="evidence-authorize")
    with pytest.raises(ResourceReadError):
        reads.read_deployment_status(scope, "forged", evidence_context={"investigation_id": evidence[3], "input_id": "forged"})
    assert len(read(evidence)["evidence_steps"]) == 1


def evidence_tool(env, tmp_path, *, wait=None, session=None):
    state, _, _, investigation, _ = env
    fixture = tool_state(tmp_path, state=state)
    with state.database.connect() as conn:
        native = conn.execute("SELECT native_id FROM dsh_investigations WHERE investigation_id=?", (investigation,)).fetchone()[0]
    fixture.contexts[investigation] = native
    def check(conn, context):
        if fixture.contexts.get(context.context_id) != context.native_id:
            raise ToolAccessError("context_inactive")
    serial = iter(range(1000))
    core = ToolAccess(state.database, acquisition_reads(env, wait or state.finish_read), fixture.registry,
        fixture.read_manifest, lambda **_: dict(fixture.health), {"investigation": check},
        authorization=state.authorization, chats=ChatSessions(state.database), mcp=MCPRegistry(state.database),
        clock=lambda: state.now[0], handle_factory=lambda: "e"*43,
        id_factory=lambda: "evidence-tool-"+str(next(serial)), limits=ToolLimits(),
        acquisition_sink=InvestigationEvidenceSink(DshInvestigations.evidence_context_in))
    scope = (state.authorization.authorize_resource_read(session, state.target_id, request_id="evidence-authorize")
             if session else state.authorization.authorize_alert_read(investigation, request_id="evidence-authorize"))
    principal = (ToolPrincipal("user", session.actor.actor_id, token_hash(session.token)) if session else
                 ToolPrincipal("alert", scope.actor_id, alert_investigation_id=investigation))
    stage = core.prepare_phase("grant_issue", None, __import__("time").monotonic()+12)
    with state.database.connect() as conn:
        grant = core.issue_grant_in(conn, stage, principal=principal,
            scope=scope, context_kind="investigation", context_id=investigation, native_id=native,
            issuing_input_id="evidence-input", tools=("k8s_deployment_status@1",))
    assert grant is not None
    call = fixture.call(capability=grant["capability"], native_id=native, input_operation_id="evidence-input")
    return core, call, fixture


def invoke_tool(core, call):
    return core.invoke(call, transport_key_id="fake-key", transport_epoch="runtime-1", http_request_id="evidence-http")


def test_tool_sink_commits_real_fact_bytes_and_step_after_durable_running(evidence, tmp_path):
    def wait(command):
        step = read(evidence)["evidence_steps"][0]
        assert step["state"] == "running" and step["observed_at"] is None
        return evidence[0].finish_read(command)
    core, call, _ = evidence_tool(evidence, tmp_path, wait=wait)
    result = invoke_tool(core, call)
    step = read(evidence)["evidence_steps"][0]
    assert step["state"] in {"succeeded", "partial"} and step["evidence_references"] == [result["fact"]["fact_id"]]
    with evidence[0].database.connect() as conn:
        row = conn.execute("SELECT * FROM tool_calls WHERE request_id=?", (call["request_id"],)).fetchone()
        assert row["state"] == "fetched" and row["result_bytes"] == len(canonical_json(result["fact"]))
        assert conn.execute("SELECT fact_digest FROM investigation_evidence_attempts").fetchone()[0] == hashlib.sha256(canonical_json(result["fact"])).hexdigest()


@pytest.mark.parametrize("failure", ["evidence", "delivery_audit"])
def test_tool_delivery_storage_failure_keeps_running_and_no_fact_or_charge(evidence, tmp_path, failure):
    def wait(command):
        result = evidence[0].finish_read(command)
        with evidence[0].database.connect() as conn:
            conn.execute("CREATE TRIGGER fail_delivery BEFORE UPDATE ON evidence_steps BEGIN SELECT RAISE(ABORT,'delivery failure'); END"
                if failure == "evidence" else "CREATE TRIGGER fail_delivery BEFORE INSERT ON admin_audit WHEN NEW.action='tool_call_fetched' BEGIN SELECT RAISE(ABORT,'delivery failure'); END")
        return result
    core, call, _ = evidence_tool(evidence, tmp_path, wait=wait)
    with pytest.raises(ToolAccessError) as error:
        invoke_tool(core, call)
    assert error.value.code == "audit_unavailable"
    assert read(evidence)["evidence_steps"][0]["state"] == "running"
    with evidence[0].database.connect() as conn:
        row = conn.execute("SELECT * FROM tool_calls WHERE request_id=?", (call["request_id"],)).fetchone()
        assert row["state"] == "admitted" and row["fact_id"] is None and row["result_bytes"] == 0
        assert conn.execute("SELECT result_bytes_used FROM tool_grants WHERE id=?", (row["tool_grant_id"],)).fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM tool_fact_payloads").fetchone()[0] == 0


def test_tool_preparation_failure_only_records_step_for_trusted_context(evidence, tmp_path):
    core, call, fixture = evidence_tool(evidence, tmp_path, wait=lambda _: pytest.fail("must not read"))
    fixture.health["ready"] = False
    with pytest.raises(ToolAccessError):
        invoke_tool(core, call)
    step = read(evidence)["evidence_steps"][0]
    assert step["state"] == "failed" and step["observed_at"] is None
    with pytest.raises(ToolAccessError):
        invoke_tool(core, {**call, "input_operation_id": "forged", "request_id": "f"*32})
    assert len(read(evidence)["evidence_steps"]) == 1


@pytest.mark.parametrize("tool,failure", [("query_metrics", None), ("query_logs", None),
    ("query_metrics", "prepare"), ("query_metrics", "audit")])
def test_observation_sink_uses_accepted_s3_shape_and_atomic_delivery(tmp_path, monkeypatch, tool, failure):
    from types import SimpleNamespace
    from test_gateway_tool_access_observability import observation_state
    from tests.observability_read_fixtures import ANCHOR
    from dsh_investigation_fixtures import configure_source
    from dsh_gateway_fixtures import deployment
    from apps.aiops_k8s_gateway.connector_identity import ConnectorIdentity
    from apps.aiops_k8s_gateway.incident import IncidentService
    from apps.aiops_k8s_gateway.investigation_routing import persist_alert_request_in
    from apps.aiops_k8s_gateway.tool_access import ToolContext

    f = observation_state(tmp_path)
    state = f.state
    sources = configure_source(state, tmp_path)
    incidents = IncidentService(state.database, state.catalog, ConnectorIdentity(state.database),
        clock=lambda: state.now[0], persist_alert_request_in=persist_alert_request_in, alert_sources=sources)
    incidents.test_sources = sources
    incident, investigation = ingest(incidents, monkeypatch)
    with state.database.connect() as conn:
        native = conn.execute("SELECT native_id FROM dsh_investigations WHERE investigation_id=?", (investigation,)).fetchone()[0]
        conn.execute("""INSERT INTO dsh_investigation_inputs
            (input_id,investigation_id,idempotency_key,request_hash,actor_id,action,admission,process_epoch,created_at,capacity_class)
            VALUES ('obs-input',?,'obs-key',?,'system:alert_automation','start','reserved','epoch',?,'alert')""",
            (investigation, "b"*64, state.now[0]))
    env = (state, incidents, incident, investigation, None)
    scope = state.authorization.authorize_alert_read(investigation, request_id="obs-authorize")
    principal = ToolPrincipal("alert", scope.actor_id, alert_investigation_id=investigation)
    ctx = ToolContext("investigation", investigation, native, scope.actor_id, scope.deployment_target_id, scope.binding_fingerprint)
    def wait(command):
        raw = deployment()
        raw["metadata"]["creationTimestamp"] = ANCHOR
        raw["metadata"]["uid"] = "uid-checkout"
        return state.finish_read(command, data=raw)
    reader = SimpleNamespace(prepare=f.reader.prepare, read=f.reader.read, accept_in=f.reader.accept_in)
    ids = iter(range(1000))
    core = ToolAccess(state.database, acquisition_reads(env, wait), f.registry, f.read_manifest,
        lambda **_: dict(f.health), {"investigation": lambda conn, context: DshInvestigations.evidence_context_in(
            conn, context.context_id, "obs-input", native_id=context.native_id)},
        authorization=state.authorization, chats=f.chats, mcp=f.mcp, observability_reads=reader,
        clock=lambda: state.now[0], monotonic=lambda: f.evidence.ticks[0], handle_factory=lambda: f"s{next(ids):042d}",
        id_factory=lambda: f"sink-obs-{next(ids)}", limits=ToolLimits(),
        acquisition_sink=InvestigationEvidenceSink(DshInvestigations.evidence_context_in))
    def issue(selected, preparation=None):
        phase = preparation.phase_check if preparation else core.prepare_phase("grant_issue", None, f.evidence.ticks[0]+12)
        with state.database.connect() as conn:
            return core.issue_grant_in(conn, phase, principal=principal, scope=scope, context_kind="investigation",
                context_id=investigation, native_id=native, issuing_input_id="obs-input", tools=selected,
                preparation=preparation, request_id="obs-input")
    builtin = issue(("k8s_deployment_status@1",))
    invoke_tool(core, {**f.call("k8s_deployment_status", capability=builtin["capability"],
        native_id=native, input_operation_id="obs-input"), "arguments": {}})
    preparation = core.prepare_grant(principal=principal, scope=scope, context=ctx,
        issuing_input_id="obs-input", request_id="obs-input")
    grant = issue((tool+"@1",), preparation)
    assert grant is not None
    call = f.call(tool, capability=grant["capability"], native_id=native, input_operation_id="obs-input")
    previous_send = f.evidence.send_hook
    def send(e, request):
        step = read(env)["evidence_steps"][-1]
        assert step["state"] == "running" and step["observed_at"] is None
        previous_send(e, request)
    f.evidence.send_hook = send
    if failure == "prepare":
        def unavailable(*args, **kwargs):
            raise ToolAccessError("integration_unavailable")
        reader.prepare = unavailable
    if failure == "audit":
        with state.database.connect() as conn:
            conn.execute("CREATE TRIGGER fail_obs_delivery BEFORE INSERT ON admin_audit WHEN NEW.action='tool_call_fetched' BEGIN SELECT RAISE(ABORT,'obs delivery failure'); END")
    if failure:
        sent = len(f.sent)
        with pytest.raises(ToolAccessError) as error:
            invoke_tool(core, call)
        assert error.value.code == ("integration_unavailable" if failure == "prepare" else "audit_unavailable")
        step = read(env)["evidence_steps"][-1]
        assert step["state"] == ("failed" if failure == "prepare" else "running") and step["observed_at"] is None
        if failure == "prepare":
            assert len(f.sent) == sent
        with state.database.connect() as conn:
            row = conn.execute("SELECT state,result_bytes,fact_id FROM tool_calls WHERE request_id=?", (call["request_id"],)).fetchone()
            assert row["state"] != "fetched" and row["result_bytes"] == 0 and row["fact_id"] is None
    else:
        result = invoke_tool(core, call)
        step = read(env)["evidence_steps"][-1]
        assert step["state"] in {"succeeded", "partial"} and step["evidence_references"] == [result["fact"]["fact_id"]]
        assert "integration_id" in result["fact"]["source"] and "provider_kind" not in result["fact"]["source"]
        with state.database.connect() as conn:
            stored = conn.execute("SELECT fact_digest FROM investigation_evidence_attempts WHERE attempt_id=?", ("tool:"+call["request_id"],)).fetchone()[0]
            assert stored == hashlib.sha256(canonical_json(result["fact"])).hexdigest()


@pytest.mark.parametrize("owner", ["resource", "tool"])
@pytest.mark.parametrize("failure", ["read", "start_audit"])
def test_acquisition_failure_is_durable_and_missing_start_audit_blocks_read(evidence, tmp_path, owner, failure):
    sent = []
    def wait(command):
        sent.append(command)
        assert read(evidence)["evidence_steps"][0]["state"] == "running"
        return evidence[0].finish_read(command, result={"status": "failed", "exit_code": 1,
            "stdout": "", "stderr": "Controlled read failure", "truncated": False,
            "error_code": "read_failed", "error_message": "Controlled read failure"})
    if owner == "resource":
        reads = acquisition_reads(evidence, wait)
        invoke = lambda: prefetch(evidence, reads)
    else:
        core, call, _ = evidence_tool(evidence, tmp_path, wait=wait)
        invoke = lambda: invoke_tool(core, call)
    if failure == "start_audit":
        with evidence[0].database.connect() as conn:
            conn.execute("CREATE TRIGGER fail_start BEFORE INSERT ON admin_audit WHEN NEW.action='evidence_attempt' BEGIN SELECT RAISE(ABORT,'start failure'); END")
    with pytest.raises((ResourceReadError, ToolAccessError, sqlite3.IntegrityError)):
        invoke()
    steps = read(evidence)["evidence_steps"]
    if failure == "start_audit":
        assert sent == [] and steps == []
    else:
        assert len(sent) == 1 and steps[0]["state"] == "failed" and steps[0]["observed_at"] is None


def test_sink_cannot_replay_a_durable_attempt_without_a_tool_call_receipt(evidence):
    sink = InvestigationEvidenceSink(DshInvestigations.evidence_context_in)
    values = dict(context_kind="investigation", context_id=evidence[3], input_id="evidence-input",
        attempt_id="replay-attempt", tool_revision="k8s.deployment_status@1", source="k8s", now=evidence[0].now[0])
    with evidence[0].database.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        sink.start_in(conn, **values)
    previous = events(evidence)
    with evidence[0].database.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        with pytest.raises(ResourceReadError) as error:
            sink.start_in(conn, **values)
        assert error.value.code == "request_replayed"
    assert events(evidence) == previous and read(evidence)["evidence_steps"][0]["state"] == "running"


def test_tool_pending_read_keeps_unobserved_running_without_fact_or_replay(evidence, tmp_path):
    def wait(command):
        raise ResourceReadError("resource_read_failed", "Controlled timeout while command is still queued")
    core, call, _ = evidence_tool(evidence, tmp_path, wait=wait)
    assert invoke_tool(core, call)["status"] == "pending"
    previous = events(evidence)
    assert read(evidence)["evidence_steps"][0]["state"] == "running"
    with pytest.raises(ToolAccessError) as error:
        invoke_tool(core, call)
    assert error.value.code == "request_replayed"
    assert events(evidence) == previous


@pytest.mark.parametrize("tool,version,source", [("k8s_deployment_status", 2, "k8s"),
    ("get_service_topology", 1, "topology")])
def test_tool_not_allowed_is_skipped_with_no_observation_or_external_read(evidence, tmp_path, tool, version, source):
    core, call, _ = evidence_tool(evidence, tmp_path, wait=lambda _: pytest.fail("must not read"))
    with pytest.raises(ToolAccessError) as error:
        invoke_tool(core, {**call, "tool": tool, "tool_version": version})
    assert error.value.code == "tool_not_allowed"
    step = read(evidence)["evidence_steps"][0]
    assert step["state"] == "skipped" and step["observed_at"] is None and step["source"] == source


def test_tool_live_authorization_failure_keeps_trusted_attempt_and_forged_grant_context_does_not(evidence, tmp_path):
    core, call, _ = evidence_tool(evidence, tmp_path, wait=lambda _: pytest.fail("must not read"))
    with evidence[0].database.connect() as conn:
        conn.execute("UPDATE services SET active=0")
    with pytest.raises(ToolAccessError):
        invoke_tool(core, call)
    step = read(evidence)["evidence_steps"][0]
    assert step["state"] == "failed" and step["observed_at"] is None
    sink = InvestigationEvidenceSink(DshInvestigations.evidence_context_in)
    with evidence[0].database.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        with pytest.raises(ResourceReadError):
            sink.start_in(conn, context_kind="investigation", context_id=evidence[3], input_id="evidence-input",
                attempt_id="forged-grant", tool_revision="k8s_deployment_status@1", source="k8s", now=evidence[0].now[0],
                grant_context={"actor_id": "forged", "deployment_target_id": evidence[0].target_id,
                               "binding_fingerprint": "a"*64})
    assert len(read(evidence)["evidence_steps"]) == 1


def test_user_input_on_alert_round_keeps_original_principal_and_exact_read_actor(evidence):
    from apps.aiops_k8s_gateway.gateway_db import token_hash
    state = evidence[0]
    session = state.session()
    with state.database.connect() as conn:
        conn.execute("UPDATE dsh_investigation_inputs SET actor_id=?,session_hash=? WHERE input_id='evidence-input'",
            (session.actor.actor_id, token_hash(session.token)))
    scope = state.authorization.authorize_resource_read(session, state.target_id, request_id="user-prefetch")
    sink = InvestigationEvidenceSink(DshInvestigations.evidence_context_in)
    with state.database.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        handle = sink.start_in(conn, context_kind="investigation", context_id=evidence[3], input_id="evidence-input",
            attempt_id="user-read", tool_revision="k8s.deployment_status@1", source="k8s", now=state.now[0], scope=scope)
        assert handle[1].principal_ref == evidence[4].principal_ref
        with pytest.raises(ResourceReadError):
            sink.start_in(conn, context_kind="investigation", context_id=evidence[3], input_id="evidence-input",
                attempt_id="other-actor", tool_revision="k8s.deployment_status@1", source="k8s", now=state.now[0],
                scope=replace(scope, actor_id="another-user"))
    assert len(read(evidence)["evidence_steps"]) == 1


def test_tool_last_live_check_rolls_back_success_step_fact_and_bytes_together(evidence, tmp_path):
    core, call, _ = evidence_tool(evidence, tmp_path)
    with evidence[0].database.connect() as conn:
        conn.execute("CREATE TRIGGER revoke_at_delivery AFTER INSERT ON admin_audit WHEN NEW.action='tool_call_fetched' BEGIN UPDATE services SET active=0; END")
    with pytest.raises(ToolAccessError) as error:
        invoke_tool(core, call)
    assert error.value.code == "result_withheld"
    step = read(evidence)["evidence_steps"][0]
    assert step["state"] == "failed" and step["observed_at"] is None and step["evidence_references"] == []
    with evidence[0].database.connect() as conn:
        row = conn.execute("SELECT * FROM tool_calls WHERE request_id=?", (call["request_id"],)).fetchone()
        assert row["state"] == "withheld" and row["fact_id"] is None and row["result_bytes"] == 0
        assert conn.execute("SELECT count(*) FROM tool_fact_payloads").fetchone()[0] == 0
        assert conn.execute("SELECT result_bytes_used FROM tool_grants WHERE id=?", (row["tool_grant_id"],)).fetchone()[0] == 0


@pytest.mark.parametrize("scope_source", ["token", "hash"])
@pytest.mark.parametrize("session_case", ["original", "replacement", "revoked_replacement"])
def test_resource_input_requires_original_session_for_both_authorization_sources(evidence, scope_source, session_case):
    state = evidence[0]
    original = state.session()
    with state.database.connect() as conn:
        conn.execute("UPDATE dsh_investigation_inputs SET actor_id=?,session_hash=? WHERE input_id='evidence-input'",
                     (original.actor.actor_id, token_hash(original.token)))
    if session_case == "revoked_replacement":
        state.sessions.revoke(original.token)
    session = original if session_case == "original" else state.session()
    if scope_source == "token":
        scope = state.authorization.authorize_resource_read(session, state.target_id, request_id="session-binding")
    else:
        with state.database.connect() as conn:
            scope = state.authorization.authorize_session_hash_in(
                conn, session.actor.actor_id, token_hash(session.token), state.target_id)
    assert scope.session_hash == token_hash(session.token)
    sent = []
    def wait(command):
        sent.append(command)
        return state.finish_read(command)
    reads = acquisition_reads(evidence, wait)
    args = (scope, "session-binding-read")
    kwargs = {"evidence_context": {"investigation_id": evidence[3], "input_id": "evidence-input"}}
    with state.database.connect() as conn:
        command_count = conn.execute("SELECT count(*) FROM connector_commands").fetchone()[0]
    if session_case == "original":
        fact = reads.read_deployment_status(*args, **kwargs)
        assert len(sent) == 1
        step = read(evidence)["evidence_steps"][0]
        assert step["state"] == "succeeded" and step["evidence_references"] == [fact["fact_id"]]
        with state.database.connect() as conn:
            assert conn.execute("SELECT principal_ref FROM investigation_evidence_attempts").fetchone()[0] == evidence[4].principal_ref
    else:
        with pytest.raises(ResourceReadError):
            reads.read_deployment_status(*args, **kwargs)
        assert sent == [] and read(evidence)["evidence_steps"] == []
        assert not [e for e in events(evidence) if e["type"] == "evidence_step.changed"]
        with state.database.connect() as conn:
            assert conn.execute("SELECT count(*) FROM connector_commands").fetchone()[0] == command_count


@pytest.mark.parametrize("session_case", ["original", "replacement", "revoked_replacement"])
def test_tool_input_requires_grant_original_session(evidence, tmp_path, session_case):
    state = evidence[0]
    original = state.session()
    with state.database.connect() as conn:
        conn.execute("UPDATE dsh_investigation_inputs SET actor_id=?,session_hash=? WHERE input_id='evidence-input'",
                     (original.actor.actor_id, token_hash(original.token)))
    if session_case == "revoked_replacement":
        state.sessions.revoke(original.token)
    session = original if session_case == "original" else state.session()
    sent = []
    def wait(command):
        sent.append(command)
        return state.finish_read(command)
    core, call, _ = evidence_tool(evidence, tmp_path, wait=wait, session=session)
    with state.database.connect() as conn:
        command_count = conn.execute("SELECT count(*) FROM connector_commands").fetchone()[0]
    if session_case == "original":
        result = invoke_tool(core, call)
        step = read(evidence)["evidence_steps"][0]
        assert len(sent) == 1 and step["state"] == "succeeded"
        assert step["evidence_references"] == [result["fact"]["fact_id"]]
    else:
        with pytest.raises(ToolAccessError):
            invoke_tool(core, call)
        assert sent == [] and read(evidence)["evidence_steps"] == []
        assert not [e for e in events(evidence) if e["type"] == "evidence_step.changed"]
        with state.database.connect() as conn:
            assert conn.execute("SELECT count(*) FROM connector_commands").fetchone()[0] == command_count
            assert conn.execute("SELECT count(*) FROM tool_fact_payloads").fetchone()[0] == 0
            assert conn.execute("SELECT result_bytes_used FROM tool_grants").fetchone()[0] == 0


@pytest.mark.parametrize("route", ["resource", "tool"])
@pytest.mark.parametrize("revoke_after_read", [False, True])
def test_matching_input_session_revocation_keeps_real_failed_attempt(evidence, tmp_path, route, revoke_after_read):
    state = evidence[0]
    session = state.session()
    with state.database.connect() as conn:
        conn.execute("UPDATE dsh_investigation_inputs SET actor_id=?,session_hash=? WHERE input_id='evidence-input'",
                     (session.actor.actor_id, token_hash(session.token)))
    sent = []
    def wait(command):
        sent.append(command)
        result = state.finish_read(command)
        state.sessions.revoke(session.token)
        return result
    if route == "resource":
        scope = state.authorization.authorize_resource_read(session, state.target_id, request_id="session-revoke")
        reads = acquisition_reads(evidence, wait)
        def invoke():
            return reads.read_deployment_status(scope, "session-revoke-read",
                evidence_context={"investigation_id": evidence[3], "input_id": "evidence-input"})
        error = ResourceReadError
    else:
        core, call, _ = evidence_tool(evidence, tmp_path, wait=wait, session=session)
        def invoke():
            return invoke_tool(core, call)
        error = ToolAccessError
    if not revoke_after_read:
        state.sessions.revoke(session.token)
    with pytest.raises(error):
        invoke()
    assert len(sent) == int(revoke_after_read)
    step = read(evidence)["evidence_steps"][0]
    assert step["state"] == "failed" and step["observed_at"] is None and step["evidence_references"] == []
    with state.database.connect() as conn:
        assert conn.execute("SELECT fact_digest FROM investigation_evidence_attempts").fetchone()[0] is None
        assert conn.execute("SELECT count(*) FROM admin_audit WHERE action IN ('resource_read_deliver','tool_call_fetched')").fetchone()[0] == 0
        if route == "tool":
            assert conn.execute("SELECT count(*) FROM tool_fact_payloads").fetchone()[0] == 0
            assert conn.execute("SELECT result_bytes_used FROM tool_grants").fetchone()[0] == 0
