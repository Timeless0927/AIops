"""Public ToolAccess observation wiring, with real owners and bounded send fixtures."""
from tool_access_fixtures import issuing_input
import copy
import itertools
import json

import pytest

from aiops.contracts.dsh import canonical_json
from aiops.contracts.dsh_tool_proxy import METRICS
from apps.aiops_k8s_gateway.chat_sessions import ChatSessions
from apps.aiops_k8s_gateway.gateway_audit import GatewayAudit
from apps.aiops_k8s_gateway.mcp_registry import MCPRegistry
from apps.aiops_k8s_gateway.observability_reads import ObservabilityReads
from apps.aiops_k8s_gateway.tool_access import ToolAccess, ToolAccessError, ToolContext, ToolLimits
from apps.aiops_k8s_gateway.tool_registry import ToolRegistry
from dsh_gateway_fixtures import gateway_state
from tests.observability_read_fixtures import (
    ANCHOR, END_SECONDS, ControlledRegistry, owner_envelope, metric_envelope, logs_envelope, log_line,
)
from test_gateway_tool_access_anchors import with_creation
from test_gateway_tool_registry import approve, context
from tool_access_fixtures import tool_state, rows, change


def observation_state(tmp_path, *, anchored=True, limits=None, tools=("query_metrics@1", "query_logs@1")):
    """Prepare the real requested registrations; default-closed callers select a builtin tool."""
    state = gateway_state(tmp_path)
    state.now[0] = 1793578501
    state.enrollments.heartbeat("connector-test-secret", "connector-test", "cluster-test",
        status="online", failure_summary="", request_id="fixture-heartbeat")
    f = tool_state(tmp_path, state=state)
    if anchored:
        with_creation(f, ANCHOR)
        f.generic = f.invoke()["fact"]
    ids = itertools.count(1)
    from tests.observability_read_fixtures import signed_source
    from dataclasses import replace
    evidence = signed_source(tmp_path, database=state.database, scope=f.scope,
        anchor={'metadata':{'uid':'uid-checkout'}})
    evidence.now = state.now
    f.evidence, f.mcp = evidence, evidence.registry
    f.capabilities, f.scopes = evidence.policy, [{'cluster_id':'cluster-test','namespace':'shop'}]
    f.integration = f.mcp.get('prom-test')
    def add_integration():
        item=f.mcp.create(name='Ambiguous',endpoint='https://fixture.invalid',credential=None,
            capabilities=f.capabilities,scopes=[{"resource_type": "k8s.deployment@1", "match": {**entry, "workload_kind": None, "workload_name": None}} for entry in f.scopes],enabled=True,actor_id='admin',reason='fixture',request_id='ambiguous')
        f.mcp.verify(item['id'],actor_id='admin',reason='fixture',request_id='ambiguous-verify',
            probe=lambda *_:dict(status='ok',capabilities=[dict(c,path='/'+c['name']) for c in f.capabilities]))
        return item
    f.add_integration=add_integration
    from tests.observability_read_fixtures import register_observations
    f.tools,f.displays=register_observations(state,f.mcp)
    state.now[0] = 1793578501  # controlled samples and rendered end share an exact instant
    f.chats = ChatSessions(state.database, clock=lambda: state.now[0])
    f.sent, f.before_read, f.after_send, f.after_read = [], None, None, None
    f.coverage, f.send_error, f.log_response = True, None, None
    audit = GatewayAudit(state.database, clock=lambda: state.now[0])
    def transport_hook(_e, req):
        with state.database.connect() as conn: conn.execute('BEGIN IMMEDIATE')
        f.sent.append((req['mcp_path'],dict(query=req['query_text']),min(6,12-evidence.ticks[0])))
        if f.send_error: raise f.send_error
        envelope = owner_envelope() if req['phase']=='ownership' else (
            (f.log_response or logs_envelope()) if req['capability']=='query_logs' else metric_envelope())
        envelope=json.loads(json.dumps(envelope).replace('api','checkout'))
        evidence.responses[req['phase']]=envelope
        if f.after_send: f.after_send(len(f.sent))
    evidence.send_hook = transport_hook
    def read_hook(_e,expected):
        if not f.coverage: raise ValueError('coverage unavailable')
    evidence.read_hook = read_hook
    f.reader = ObservabilityReads(f.mcp,audit=audit,clock=lambda:state.now[0],monotonic=lambda:evidence.ticks[0],
        fact_id=lambda:f'obs-fact-{next(ids)}')
    class ReadBoundary:
        prepare = staticmethod(f.reader.prepare)
        accept_in = staticmethod(f.reader.accept_in)
        def read(self,*args,**kwargs):
            if f.before_read: f.before_read()
            prepared=f.reader.read(*args,**kwargs)
            if f.after_read:
                fact=prepared.fact
                f.after_read(fact)
                prepared=replace(prepared,fact_bytes=canonical_json(fact))
            return prepared
    def runtime_health(**_):
        with state.database.connect() as conn: conn.execute('BEGIN IMMEDIATE')
        return f.health
    f.build_core = lambda mcp=f.mcp: ToolAccess(state.database,state.reads,f.registry,f.read_manifest,runtime_health,
        {'chat':lambda conn,ctx:check_context(f,ctx)},authorization=state.authorization,chats=f.chats,mcp=mcp,
        observability_reads=ReadBoundary(),clock=lambda:state.now[0],monotonic=lambda:evidence.ticks[0],
        handle_factory=lambda:f'obs-cap-{next(ids):035d}',id_factory=lambda:f'obs-call-{next(ids)}',limits=limits or ToolLimits())
    f.core = f.build_core()
    def issue(selected=tools, *, snapshot=None, session_limit=None):
        from dataclasses import replace
        input_id=f'input-{next(ids)}'
        ctx=ToolContext('chat','chat-1','native-1',f.scope.actor_id,f.scope.deployment_target_id,f.scope.binding_fingerprint)
        preparation=f.core.prepare_grant(principal=f.principal,scope=f.scope,context=ctx,issuing_input_id=input_id,request_id=input_id)
        if snapshot is not None: preparation=replace(preparation,providers=snapshot)
        with state.database.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            return f.core.issue_grant_in(conn,preparation.phase_check,principal=f.principal,scope=f.scope,
                context_kind='chat',context_id='chat-1',native_id='native-1',issuing_input_id=input_id,
                tools=selected,preparation=preparation,request_id=input_id,session_limit=session_limit)
    f.issue = issue
    f.grant = issue()
    assert f.grant, json.dumps(rows(f, "admin_audit")[-1])
    original_call = f.call
    f.call = lambda tool="query_metrics", **kw: original_call(tool=tool,
        arguments={'end':'2026-11-01T12:00:00Z', 'window':'1h', **kw.pop("arguments", {"metric":"pod_ready"} if tool=="query_metrics" else {})}, **kw)
    f.context = ToolContext("chat", "chat-1", "native-1", f.scope.actor_id,
        f.scope.deployment_target_id, f.scope.binding_fingerprint)
    def facts(ids):
        with state.database.connect() as conn:
            return f.core.accepted_facts_in(conn, context=f.context, fact_ids=ids, principal=f.principal, input_operation_id=issuing_input(f, f.grant))
    f.facts = facts
    f.stage_number = 0
    return f


def check_context(f, ctx):
    if f.contexts.get(ctx.context_id) != ctx.native_id:
        raise ToolAccessError("context_inactive")


def denial(f, code, call=None):
    with pytest.raises(ToolAccessError) as exc:
        f.invoke(call or f.call())
    assert exc.value.code == code, (exc.value.code, exc.value.gap)
    return exc.value


def observation_calls(f):
    return [row for row in rows(f, "tool_calls") if row["tool_revision"].startswith("query_")]


def test_mixed_metrics_logs_original_history_revision_display_budget_and_anchor(tmp_path):
    f = observation_state(tmp_path)
    anchor = rows(f, "tool_session_anchors")
    assert f.grant["max_result_bytes"] == 160 * 1024
    facts = [f.generic, f.invoke()["fact"], f.invoke(f.call("query_logs"))["fact"]]
    assert [fact.get("query_type") for fact in facts] == [None, "prometheus.metric.v1", "loki.logs.v1"]
    assert rows(f, "tool_session_anchors") == anchor
    accepted = f.facts([item["fact_id"] for item in facts])
    assert [item["fact"] for item in accepted] == facts
    assert [item["tool_revision"] for item in accepted] == [
        f.generic["tool_revision"], "query_metrics@1", "query_logs@1"]
    assert [item["display"] for item in accepted[1:]] == [f.displays[name] for name in ("query_metrics", "query_logs")]
    calls = observation_calls(f)
    payloads = rows(f, "tool_fact_payloads")[1:]
    assert [row["tool_revision"] for row in payloads] == ["query_metrics@1", "query_logs@1"]
    assert [row["payload_json"].encode() for row in payloads] == [canonical_json(fact) for fact in facts[1:]]
    grant = rows(f, "tool_grants")[-1]
    assert grant["result_bytes_used"] == sum(row["result_bytes"] for row in calls)
    assert grant["result_bytes_used"] == sum(len(canonical_json(item)) for item in facts[1:])
    audits = [row for row in rows(f, "admin_audit") if row["action"] == "tool_call_fetched"]
    assert [json.loads(row["after_json"])["tool_revision"] for row in audits[-2:]] == ["query_metrics@1", "query_logs@1"]
    assert all("tool_revision" not in fact for fact in facts[1:])
    assert len(f.sent) == 4 and all(timeout == 6 for _, _, timeout in f.sent)
    assert f.stage_number == 8  # TxA / each send / TxB, separately for both calls
    change(f, "DELETE FROM sessions")
    assert f.facts([fact["fact_id"] for fact in facts]) == []


def test_logs_only_freezes_metrics_dependency_and_keeps_generic_budget(tmp_path):
    f = observation_state(tmp_path, tools=("query_logs@1",))
    frozen = json.loads(rows(f, "tool_grants")[-1]["provider_bindings_json"])
    assert set(frozen) == {"query_logs@1"} and frozen["query_logs@1"]["ownership_source"]["capability"]=="query_metrics"
    assert [item["name"] for item in f.grant["tools"]] == ["query_logs"]
    assert f.invoke(f.call("query_logs"))["status"] == "fetched"
    generic = f.issue(("k8s_deployment_status@1",))
    assert generic["max_result_bytes"] == 96 * 1024


def test_missing_anchor_cannot_deliver_or_create_anchor(tmp_path):
    f=observation_state(tmp_path,anchored=False)
    anchors=rows(f,'tool_session_anchors')
    exc=denial(f,'scope_unverifiable')
    assert exc.gap=='deployment_identity_unverified' and not f.sent
    assert rows(f,'tool_session_anchors')==anchors


def test_missing_read_assembly_stays_closed(tmp_path):
    f=observation_state(tmp_path)
    f.mcp._read_authority=None
    f.mcp._read_transport=None
    # Ordinary verified Integration can authorize grants; source execution still needs assembly.
    f.grant=f.issue()
    assert f.grant is not None
    denial(f,'integration_unavailable')
    assert not f.sent


def test_timeout_no_pending_retry_or_owner_switch_and_new_request_can_succeed(tmp_path):
    f = observation_state(tmp_path)
    f.send_error = TimeoutError("controlled")
    call = f.call()
    denial(f, "integration_unavailable", call)
    denial(f, "request_replayed", call)
    assert len(f.sent) == 1 and observation_calls(f)[0]["state"] == "failed"
    assert observation_calls(f)[0]["command_ref"] is None
    f.send_error = None
    assert f.invoke()["status"] == "fetched" and len(f.sent) == 3
    assert rows(f, "tool_grants")[-1]["state"] == "active"


@pytest.mark.parametrize("field", ["integration_id", "integration_revision", "capability_version"])
def test_returned_source_cannot_impersonate_frozen_provider(tmp_path, field):
    f = observation_state(tmp_path)
    f.after_read = lambda fact: fact["source"].update({field: "other"})
    denial(f, "integration_changed")
    assert observation_calls(f)[0]["state"] == "failed"
    assert len(rows(f, "tool_fact_payloads")) == 1
    assert rows(f, "tool_grants")[-1]["result_bytes_used"] == 0


def test_grant_and_session_bytes_charge_only_fetched_and_preserve_s2_sum(tmp_path):
    f = observation_state(tmp_path)
    result = f.invoke()
    generic_bytes = len(canonical_json(f.generic))
    size = len(canonical_json(result["fact"]))
    f.grant = f.issue(session_limit=generic_bytes + size)
    denial(f, "session_budget_exhausted")
    assert rows(f, "tool_grants")[-1]["result_bytes_used"] == 0
    assert observation_calls(f)[-1]["state"] == "failed"
    assert f.issue() is None


def test_custom_result_limit_is_preserved_and_failed_delivery_not_charged(tmp_path):
    f = observation_state(tmp_path, limits=ToolLimits(max_result_bytes=10))
    assert f.grant["max_result_bytes"] == 10
    denial(f, "budget_exhausted")
    assert rows(f, "tool_grants")[-1]["result_bytes_used"] == 0
    assert len(rows(f, "tool_fact_payloads")) == 1


def test_actual_s3_grant_accepts_past_96k_then_rejects_past_160k_atomically(tmp_path):
    f = observation_state(tmp_path, tools=("query_logs@1",))
    f.log_response = logs_envelope([log_line("x" * 800, ts=str((END_SECONDS - i) * 1_000_000_000))
                                    for i in range(20)])
    accepted = []
    for _ in range(12):
        try:
            accepted.append(f.invoke(f.call("query_logs"))["fact"])
        except ToolAccessError as exc:
            assert exc.code == "budget_exhausted"
            break
    else:
        pytest.fail("160 KiB grant budget did not close")
    used = sum(len(canonical_json(item)) for item in accepted)
    assert 96 * 1024 < used <= 160 * 1024
    grant = rows(f, "tool_grants")[-1]
    assert grant["result_bytes_used"] == used
    assert grant["calls_used"] == len(accepted) + 1
    assert observation_calls(f)[-1]["state"] == "failed"
    assert len(rows(f, "tool_fact_payloads")) == len(accepted) + 1


def test_dynamic_logs_selection_freezes_dependency_without_exposing_it(tmp_path):
    f = observation_state(tmp_path)
    f.tools.transition("query_metrics@1", state="disabled", expected_seq=3, **context(f.tools, "disable"))
    f.state.now[0] = 1793578501
    snapshot = f.core.grant_snapshot(f.scope, actor_id=f.scope.actor_id, request_id="snapshot",context_digest='a'*64,deadline=12)
    assert "query_logs" in snapshot and "query_metrics" in snapshot  # hidden ownership dependency
    f.grant = f.issue(None)
    assert [item["name"] for item in f.grant["tools"] if item["name"].startswith("query_")] == ["query_logs"]
    frozen = json.loads(rows(f, "tool_grants")[-1]["provider_bindings_json"])
    assert "query_metrics@1" not in frozen and "query_logs@1" in frozen
    assert frozen["query_logs@1"]["ownership_source"]["integration_revision"] == snapshot["query_metrics"]["integration_revision"]
    assert f.invoke(f.call("query_logs"))["status"] == "fetched"


def test_interrupted_send_keeps_admitted_unknown_without_replay_and_new_call_can_run(tmp_path):
    class Interrupted(BaseException):
        pass
    f = observation_state(tmp_path)
    f.send_error = Interrupted()
    call = f.call()
    with pytest.raises(Interrupted):
        f.invoke(call)
    assert len(f.sent) == 1 and observation_calls(f)[0]["state"] == "admitted"
    f.core = f.build_core()
    f.send_error = None
    denial(f, "request_replayed", call)
    assert f.invoke()["status"] == "fetched" and len(f.sent) == 3
    assert observation_calls(f)[0]["state"] == "admitted"


def test_configured_high_limit_cannot_raise_s3_ceiling(tmp_path):
    f = observation_state(tmp_path, limits=ToolLimits(max_result_bytes=200 * 1024))
    assert f.grant["max_result_bytes"] == rows(f, "tool_grants")[-1]["max_result_bytes"] == 160 * 1024


@pytest.mark.parametrize('arguments,stage', [
    ({'Credential-private-key': 'private-schema-value'}, 'registration_schema'),
    ({'contains': ['private-dto-value\n']}, 'input_dto'),
    ({'end': '2026-11-02T12:00:00Z', 'contains': ['private-render-value']}, 'query_render'),
])
def test_local_first_rejection_diagnostic_is_safe_and_does_not_admit(tmp_path, arguments, stage):
    f = observation_state(tmp_path)
    before = rows(f, 'tool_fact_payloads')
    denial(f, 'invalid_request', f.call('query_logs', arguments=arguments))
    audit = GatewayAudit(f.state.database).recent()
    rejected = next(row for row in audit if row['action'] == 'tool_call_denied')
    assert rejected['after']['diagnostic'] == {'stage': stage, 'predicate': 'end_out_of_range' if stage == 'query_render' else 'arguments_rejected', 'field': 'end' if stage == 'query_render' else None}
    assert 'private-' not in json.dumps(rejected['after'])
    assert not f.sent and rows(f, 'tool_fact_payloads') == before
    assert observation_calls(f)[0]['state'] == 'failed'
    assert rows(f, 'tool_grants')[-1]['calls_used'] == 0
    assert not any(row['action'] == 'tool_call_admit' and row['after'].get('tool_revision') == 'query_logs@1'
                   for row in audit)


def test_parameter_diagnostic_cannot_replace_prior_authorization_refusal(tmp_path):
    f = observation_state(tmp_path)
    change(f, 'DELETE FROM sessions')
    denial(f, 'principal_revoked', f.call('query_logs', arguments={'Credential-private-key': 'private-value'}))
    rejected = next(row for row in GatewayAudit(f.state.database).recent() if row['action'] == 'tool_call_denied')
    assert 'diagnostic' not in rejected['after']
    assert not f.sent and rows(f, 'tool_grants')[-1]['calls_used'] == 0
