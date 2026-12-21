"""Action conditions; pure DTO cases do not establish production acceptance."""
import copy
import itertools
import json
import sqlite3
from datetime import datetime

import pytest

from aiops.contracts.dsh import canonical_json, validate
from aiops.contracts.governed_action import AUTOMATION_EXECUTION_AVAILABLE
from apps.aiops_k8s_gateway.investigation_action_evidence import evaluate_action_requirements
from test_gateway_investigation_action_evidence import (
    acquisition, accepted, collect, live_deployment, reads_for,
)
from test_gateway_dsh_investigation_tools import wiring, _start_wiring


def register_restart(state):
    from apps.aiops_k8s_gateway.governed_action_adapters import GOVERNED_ACTION_ADAPTERS
    from apps.aiops_k8s_gateway.tool_registry import ToolRegistry
    registry = ToolRegistry(state.database, adapters=GOVERNED_ACTION_ADAPTERS, mcp=None, clock=lambda: state.now[0])
    admin = state.session("admin")
    base = dict(version=1, provider_kind="builtin", resource_types=["k8s.deployment@1"],
        input_schema={"type": "object", "properties": {}, "additionalProperties": False}, input_limits=None,
        output_schema={"type": "object", "properties": {"done": {"type": "boolean"}},
                       "required": ["done"], "additionalProperties": False},
        description="Owned read-only eligibility fixture", display={"title": "Outcome", "sections": []},
        action_display=None, max_result_bytes=1000, timeout_seconds=10)
    def transition(revision, status, seq):
        state.now[0] += .01
        state.sessions.mark_fresh(admin.token)
        return registry.transition(revision, state=status, expected_seq=seq, session=admin,
                                   reason="fixture", request_id="action-registration")
    for name, adapter, risk in (("k8s_restart_outcome", "k8s.restart_outcome", "read"),
                                ("k8s_deployment_restart", "k8s.deployment_restart", "mutate")):
        spec = {**base, "tool_id": name, "risk": risk, "provider_ref": {"adapter": adapter, "adapter_version": 1}}
        if risk == "mutate":
            spec.update(action_display={"label": "Restart", "description": "Restart deployment",
                "argument_fields": [], "impact_template": "Restart selected deployment"},
                governed_action={"idempotency": "execution_id", "outcome_query": "k8s_restart_outcome@1",
                    "preflight": "server_dry_run", "post_check": "annotation_and_rollout", "rollback": "none",
                    "reversible": False, "execution_timeout_seconds": 300})
        row = registry.register(specification=spec, session=admin, reason="fixture", request_id="register")
        transition(row["tool_revision"], "approved", 1)
        if risk == "mutate":
            transition(row["tool_revision"], "enabled", 2)
    return registry, {"action_revision": "k8s_deployment_restart@1", "arguments": {}}


@pytest.fixture
def gate_workflow(wiring, tmp_path, monkeypatch):
    """Official producers/acceptance, durable Steps, result publication and Gate."""
    from apps.aiops_k8s_gateway.chat_sessions import ChatSessions
    from apps.aiops_k8s_gateway.dsh_investigations import DshInvestigations
    from apps.aiops_k8s_gateway.gateway_audit import GatewayAudit
    from apps.aiops_k8s_gateway.investigation_evidence import InvestigationEvidenceSink
    from apps.aiops_k8s_gateway.observability_reads import ObservabilityReads
    from apps.aiops_k8s_gateway.tool_access import ToolAccess, ToolLimits
    from observability_read_fixtures import (
        ANCHOR, signed_source, register_observations, owner_envelope, metric_envelope, logs_envelope,
    )
    f, state = wiring, wiring.state
    state.now[0] = 1793578501
    state.enrollments.heartbeat("connector-test-secret", "connector-test", "cluster-test",
        status="online", failure_summary="", request_id="gate-heartbeat")
    f.registry, f.action_reference = register_restart(state)
    f.read_data = live_deployment()
    f.read_data["metadata"]["creationTimestamp"] = ANCHOR
    f.read_data["status"].update(readyReplicas=2, availableReplicas=2, unavailableReplicas=0)
    scope = state.authorization.authorize_resource_read(state.session(), state.target_id, request_id="source-fixture")
    source = signed_source(tmp_path, database=state.database, scope=scope, anchor={"metadata": {"uid": "uid-checkout"}})
    source.now = state.now
    register_observations(state, source.registry)
    f.source, f.gap, f.skip_logs = source, False, False
    def transport(_source, req):
        envelope = owner_envelope() if req["phase"] == "ownership" else (
            logs_envelope(truncated=f.gap) if req["capability"] == "query_logs" else metric_envelope())
        source.responses[req["phase"]] = json.loads(json.dumps(envelope).replace("api", "checkout"))
    source.send_hook = transport
    serial = itertools.count(9000)
    reader = ObservabilityReads(source.registry, audit=GatewayAudit(state.database, clock=lambda: state.now[0]),
        clock=lambda: state.now[0], monotonic=lambda: source.ticks[0], fact_id=lambda: f"gate-fact-{next(serial)}")
    f.tools = ToolAccess(state.database, f.core.reads, f.tool_fixture.registry, f.tool_fixture.read_manifest,
        lambda **_: {**f.runtime.health(), "tool_proxy": "alive"},
        {"investigation": DshInvestigations.check_tool_context_in}, authorization=state.authorization,
        chats=ChatSessions(state.database), mcp=source.registry, observability_reads=reader,
        clock=lambda: state.now[0], monotonic=lambda: source.ticks[0],
        handle_factory=lambda: f"gate-{next(serial):038d}", id_factory=lambda: f"gate-call-{next(serial)}",
        limits=ToolLimits(), acquisition_sink=InvestigationEvidenceSink(DshInvestigations.evidence_context_in))
    f.core.tools = f.tools
    def collect_tools(native, payload, grant):
        f.invoke(native, payload, grant)
        for tool in ("query_metrics", "query_logs"):
            if tool == "query_logs" and f.skip_logs:
                continue
            fact = f.tools.invoke(dict(capability=grant["capability"], native_id=native,
                input_operation_id=payload["operation_id"], request_id=f"{next(serial):032x}", tool_call_id=tool,
                tool=tool, tool_version=1, arguments={"end": "2026-11-01T12:00:00Z", "window": "1h",
                    **({"metric": "pod_ready"} if tool == "query_metrics" else {})}),
                transport_key_id="fake", transport_epoch=f.runtime.epoch, http_request_id=tool)["fact"]
            f.tool_facts.append(fact)
    f.runtime.on_submit = collect_tools
    def start(*, user=False):
        if user:
            from dsh_investigation_fixtures import ingest
            f.incident, f.investigation = ingest(f.incidents, monkeypatch)
            f.original_session = state.session()
            f.core.submit_input(f.original_session, f.investigation,
                dict(action="confirm_query", content="读取当前事实", idempotency_key="gate-user", expected_cursor=None),
                request_id="gate-user")
        else:
            _start_wiring(f, monkeypatch)
        f.reference([fact["fact_id"] for fact in f.tool_facts], native_refs=[])
        native = next(reversed(f.runtime.views.values()))
        answer = json.loads(native["result"]["text"])
        answer["recommendations"][0]["action_reference"] = copy.deepcopy(f.action_reference)
        native["result"]["text"] = json.dumps(answer)
        return f
    f.start = start
    return f


def published_gate(f):
    assert f.core.analysis(f.state.session(), f.investigation, request_id="gate-publish")["result_projected"]
    return f.incidents.workbench(f.incident, team_ids=None, actor_capabilities=[])


def test_official_three_source_publication_has_real_complete_gate_and_candidate(gate_workflow):
    from test_gateway_investigation_candidate_feed import candidate, page
    f = gate_workflow.start()
    assert len(f.tool_facts) == 3 and all(not fact["gaps"] for fact in f.tool_facts)
    wb = published_gate(f)
    action = wb["recommended_actions"][0]
    assert wb["judgment"]["evidence_gate_status"] == "complete", wb["judgment"]
    assert action["gate"] == {"status": "complete", "reasons": []}, action
    selected = candidate(f.state, f.core, f.investigation, action)
    assert selected is not None and selected["action_reference"] == f.action_reference
    assert selected["anchor"] == {"metadata": {"uid": "uid-checkout"}}
    assert page(f.state, f.core)["items"][0]["candidate"] == selected
    assert AUTOMATION_EXECUTION_AVAILABLE is False


@pytest.mark.parametrize("cause", ["preflight", "logs", "gaps", "uid", "rollout", "null", "unsupported"])
def test_real_missing_or_unhealthy_material_publishes_guidance_without_eligibility(gate_workflow, cause):
    from test_gateway_investigation_candidate_feed import candidate
    f = gate_workflow
    if cause == "preflight":
        del f.read_data["spec"]["paused"]
    elif cause == "logs":
        f.skip_logs = True
    elif cause == "gaps":
        f.gap = True
    elif cause == "uid":
        collect_tools = f.runtime.on_submit
        def changed_uid(*args):
            f.read_data["metadata"]["uid"] = "uid-replacement"
            collect_tools(*args)
        f.runtime.on_submit = changed_uid
    elif cause == "rollout":
        f.read_data["status"]["availableReplicas"] = 1
    elif cause == "null":
        f.action_reference = None
    else:
        from test_gateway_investigation_candidates import register_action
        _, f.action_reference = register_action(f.state)
    wb = published_gate(f.start())
    action = wb["recommended_actions"][0]
    assert wb["judgment"]["summary"] and wb["judgment"]["evidence_gate_status"] == "incomplete"
    assert action["gate"]["status"] == "incomplete" and action["gate"]["reasons"]
    assert candidate(f.state, f.core, f.investigation, action) is None


@pytest.mark.parametrize("change", ["expiry", "alert_revoke", "integration", "verification", "binding", "environment", "registration"])
def test_published_gate_rejudges_current_authority_and_sources_before_candidate_feed(gate_workflow, change):
    from test_gateway_investigation_candidate_feed import candidate, page
    f = gate_workflow.start()
    action = published_gate(f)["recommended_actions"][0]
    assert candidate(f.state, f.core, f.investigation, action) is not None
    cursor = page(f.state, f.core)["next_after_event_id"]
    reads = len(f.sent), len(f.source.sent), len(f.runtime.inputs)
    if change == "expiry":
        f.state.now[0] += 301
    elif change == "alert_revoke":
        f.incidents.test_sources.revoke("test-source", expected_revision=1, session=f.state.session("admin"),
            reason="withdraw source", request_id="withdraw")
    elif change == "verification":
        f.source.health["capabilities"].append(dict(name="extra_read", version="1", path="/extra-read", read_only=True, mutation=False))
        f.source.verify()
    elif change == "integration":
        current = f.source.registry.get("prom-test")
        f.source.registry.update("prom-test", name=current["name"], endpoint=current["endpoint"],
            credential=None, capabilities=f.source.policy, scopes=[{"resource_type": "k8s.deployment@1", "match": {**entry, "workload_kind": None, "workload_name": None}} for entry in [dict(cluster_id="cluster-test", namespace="shop")]],
            enabled=False, expected_revision=current["revision"], actor_id="admin-test", reason="withdraw", request_id="withdraw")
    elif change == "registration":
        admin = f.state.session("admin")
        f.state.now[0] += .1
        f.state.sessions.mark_fresh(admin.token)
        f.registry.transition("k8s_deployment_restart@1", state="disabled", expected_seq=3,
            session=admin, reason="disable", request_id="disable")
    else:
        with f.state.database.connect() as conn:
            if change == "binding":
                conn.execute("UPDATE resource_bindings SET revision=revision+1 WHERE id=?", (f.state.binding_id,))
            else:
                conn.execute("UPDATE clusters SET environment=CASE environment WHEN 'prod' THEN 'test' ELSE 'prod' END")
    # Consumption sees the change before any feed materialization.
    assert candidate(f.state, f.core, f.investigation, action) is None
    wb = f.incidents.workbench(f.incident, team_ids=None, actor_capabilities=[])
    assert wb["judgment"]["evidence_gate_status"] == "incomplete"
    assert wb["recommended_actions"][0]["gate"]["status"] == "incomplete"
    changed = page(f.state, f.core, cursor)
    assert [item["state"] for item in changed["items"]] == ["invalidated"]
    assert page(f.state, f.core, changed["next_after_event_id"])["items"] == []
    assert (len(f.sent), len(f.source.sent), len(f.runtime.inputs)) == reads


@pytest.mark.parametrize("change", ["session", "membership"])
def test_published_user_input_requires_its_original_current_rights(gate_workflow, change):
    f = gate_workflow.start(user=True)
    wb = published_gate(f)
    assert wb["judgment"]["evidence_gate_status"] == "complete"
    reads = len(f.sent), len(f.source.sent)
    if change == "session":
        f.state.sessions.revoke(f.original_session.token)
        f.state.session()  # A new login cannot renew the original input.
    else:
        with f.state.database.connect() as conn:
            conn.execute("UPDATE team_memberships SET active=0 WHERE id=?", (f.state.membership_id,))
    wb = f.incidents.workbench(f.incident, team_ids=None, actor_capabilities=[])
    assert wb["judgment"]["evidence_gate_status"] == "incomplete"
    assert wb["recommended_actions"][0]["gate"]["status"] == "incomplete"
    assert (len(f.sent), len(f.source.sent)) == reads


def test_published_get_and_reopened_owners_read_only_durable_evidence(gate_workflow):
    from apps.aiops_k8s_gateway.dsh_investigations import DshInvestigations
    from apps.aiops_k8s_gateway.gateway_db import GatewayDatabase
    from test_gateway_investigation_candidate_feed import candidate, page
    f = gate_workflow.start()
    action = published_gate(f)["recommended_actions"][0]
    selected = candidate(f.state, f.core, f.investigation, action)
    cursor = page(f.state, f.core)["next_after_event_id"]
    reads = len(f.sent), len(f.source.sent), len(f.runtime.inputs)
    with f.state.database.connect() as conn:
        before = {table: [tuple(row) for row in conn.execute("SELECT * FROM "+table)] for table in (
            "evidence_steps", "investigation_action_preflights", "connector_commands", "tool_calls")}
    for _ in range(2):
        assert f.core.analysis(f.state.session(), f.investigation, request_id="get")["result_projected"]
    reopened = DshInvestigations(GatewayDatabase(f.state.database.db_path), f.core.reads, f.runtime, f.core.admit_profile,
        authorization=f.state.authorization, process_epoch="reopened", model_status=f.core.model_status,
        clock=lambda: f.state.now[0])
    with f.state.database.connect() as conn:
        audit_count = conn.execute("SELECT count(*) FROM admin_audit").fetchone()[0]
    assert candidate(f.state, reopened, f.investigation, action) == selected
    assert page(f.state, reopened, cursor)["items"] == []
    with f.state.database.connect() as conn:
        assert all([tuple(row) for row in conn.execute("SELECT * FROM "+table)] == rows for table, rows in before.items())
        assert conn.execute("SELECT count(*) FROM admin_audit").fetchone()[0] == audit_count
    assert (len(f.sent), len(f.source.sent), len(f.runtime.inputs)) == reads


def test_real_complete_publication_failure_rolls_back_and_retry_keeps_original_facts(gate_workflow):
    from test_gateway_investigation_candidate_feed import candidate
    f = gate_workflow.start()
    reads = len(f.sent), len(f.source.sent), len(f.runtime.inputs)
    with f.state.database.connect() as conn:
        steps = [tuple(row) for row in conn.execute("SELECT * FROM evidence_steps")]
        conn.execute("""CREATE TRIGGER reject_gate_output BEFORE INSERT ON investigation_events
            WHEN NEW.event_type='diagnosis.output' BEGIN SELECT RAISE(ABORT,'gate output failure'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="gate output failure"):
        published_gate(f)
    with f.state.database.connect() as conn:
        for table in ("investigation_judgments", "recommended_actions", "investigation_action_candidates", "investigation_candidate_changes"):
            assert conn.execute("SELECT count(*) FROM "+table).fetchone()[0] == 0
        assert [tuple(row) for row in conn.execute("SELECT * FROM evidence_steps")] == steps
        assert conn.execute("SELECT publication,projected FROM dsh_investigation_inputs").fetchone()[:] == ("pending", 0)
        conn.execute("DROP TRIGGER reject_gate_output")
    action = published_gate(f)["recommended_actions"][0]
    assert action["gate"]["status"] == "complete" and candidate(f.state, f.core, f.investigation, action)
    assert (len(f.sent), len(f.source.sent), len(f.runtime.inputs)) == reads


@pytest.fixture
def rule_material(acquisition):
    """Real durable preflight; remaining DTOs only exercise the pure rule."""
    state, _, scope, _ = acquisition
    deployment = live_deployment()
    deployment["status"].update(readyReplicas=2, availableReplicas=2, unavailableReplicas=0)
    collect(acquisition, reads=reads_for(state, lambda cmd: state.finish_read(cmd, data=deployment)))
    preflight = accepted(acquisition)
    observed = preflight["fact"]["observed_at"]
    timestamp = datetime.fromisoformat(observed.replace("Z", "+00:00")).timestamp()
    facts = [{"fact_id": "rule-k8s", "tool_revision": "k8s_deployment_status@1",
        "resource_type": "k8s.deployment@1", "target_id": scope.deployment_target_id,
        "binding_fingerprint": scope.binding_fingerprint, "observed_at": observed,
        "source": {"provider_kind": "builtin", "ref": "rule-command"}, "gaps": [],
        "data": {"uid": deployment["metadata"]["uid"]}}]
    window = {"start": observed, "end": observed}
    for source, query_type, data in (
        ("prometheus", "prometheus.metric.v1", {"metric": "pod_ready", "unit": "0/1",
            "window": {**window, "step_seconds": 15}, "series": [], "series_count": 0, "omitted_series": 0}),
        ("loki", "loki.logs.v1", {"window": window, "lines": [], "effective_limit": 20,
            "returned_by_backend": 0, "limit_reached": False, "backend_truncated": False,
            "omitted_lines": 0, "truncated_lines": 0, "redacted_lines": 0}),
    ):
        facts.append({"fact_id": "rule-"+source, "query_type": query_type,
            "deployment_target_id": scope.deployment_target_id, "binding_fingerprint": scope.binding_fingerprint,
            "observed_at": observed, "source": {"integration_id": "rule-source",
                "integration_revision": "rule-revision", "capability_version": "1"},
            "scope": {"cluster_id": scope.cluster_id, "namespace": scope.namespace,
                "deployment": scope.workload_name},
            "query": {**window, "rendered_digest": "a"*64}, "gaps": [], "data": data})
    for fact in facts:
        validate("DshObservabilityToolFact" if "query_type" in fact else "DshToolFact", fact)
    steps = [{"id": preflight["step_id"] if fact is preflight["fact"] else "step:"+fact["fact_id"],
        "source": source, "scope": dict(scope.identity), "state": "succeeded",
        "observed_at": timestamp, "expires_at": timestamp+300,
        "evidence_references": [fact["fact_id"]], "result": canonical_json(fact["data"]).decode()}
        for fact, source in [(preflight["fact"], "k8s"), *zip(facts, ("k8s", "prometheus", "loki"))]]
    return dict(action_reference={"action_revision": "k8s_deployment_restart@1", "arguments": {}},
        scope=scope, preflight=preflight, facts=facts, steps=steps, now=state.now[0])


def test_pure_conditions_require_settled_restart_and_keep_original_observation(rule_material):
    material = rule_material
    before = copy.deepcopy({key: value for key, value in material.items() if key != "scope"})
    result = evaluate_action_requirements(**material)
    assert result["status"] == "complete" and result["reasons"] == []
    assert set(result["fact_refs"]) == {f["fact_id"] for f in material["facts"]} | {material["preflight"]["fact"]["fact_id"]}
    assert set(result["step_refs"]) == {step["id"] for step in material["steps"]}
    assert result["expires_at"] == material["now"]+300
    assert {key: value for key, value in material.items() if key != "scope"} == before
    assert AUTOMATION_EXECUTION_AVAILABLE is False


@pytest.mark.parametrize("case", ["missing", "gap", "uid", "paused", "zero", "rollout", "generation",
    "expired", "future", "scope", "environment", "step", "null", "unsupported", "arguments"])
def test_pure_conditions_keep_incomplete_when_required_material_changes(rule_material, case):
    material = rule_material
    preflight = material["preflight"]["fact"]
    if case == "missing":
        material["preflight"] = None
    elif case == "gap":
        material["facts"][1]["gaps"] = ["owner_unresolved"]
    elif case == "uid":
        preflight["data"]["uid"] = "replacement"
    elif case in {"paused", "zero", "rollout", "generation"}:
        key, value = {"paused": ("paused", True), "zero": ("desired_replicas", 0),
            "rollout": ("available_replicas", 1), "generation": ("observed_generation", 2)}[case]
        preflight["data"][key] = value
    elif case == "expired":
        material["now"] += 301
    elif case == "future":
        material["now"] -= 1
    elif case == "scope":
        material["facts"][2]["scope"]["namespace"] = "other"
    elif case == "environment":
        preflight["environment"] = "test" if material["scope"].environment != "test" else "prod"
    elif case == "step":
        material["steps"][2]["state"] = "partial"
    elif case == "null":
        material["action_reference"] = None
    elif case == "unsupported":
        material["action_reference"]["action_revision"] = "other_restart@1"
    else:
        material["action_reference"]["arguments"] = {"force": True}
    # Changed preflight values remain a coherent observation so health/UID
    # rejection cannot accidentally pass only because the Step data differs.
    material["steps"][0]["result"] = canonical_json(preflight["data"]).decode()
    result = evaluate_action_requirements(**material)
    assert result["status"] == "incomplete" and result["reasons"]
