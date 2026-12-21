"""Investigation input authorizers through ToolAccess's public owner interfaces."""
import itertools
import json
import sqlite3
import time
from types import SimpleNamespace

import pytest

from apps.aiops_k8s_gateway.chat_sessions import ChatSessions
from apps.aiops_k8s_gateway.dsh_investigations import DshInvestigations
from apps.aiops_k8s_gateway.gateway_db import token_hash
from apps.aiops_k8s_gateway.investigation_evidence import InvestigationEvidenceSink
from apps.aiops_k8s_gateway.investigation_routing import principal_in
from apps.aiops_k8s_gateway.mcp_registry import MCPRegistry
from apps.aiops_k8s_gateway.resource_authorization import ResourceReadError
from apps.aiops_k8s_gateway.tool_access import (
    ToolAccess, ToolAccessError, ToolContext, ToolContextBinding, ToolLimits, ToolPrincipal,
)
from test_gateway_investigation_evidence import acquisition_reads, evidence, invoke_tool, read
from tool_access_fixtures import rows, tool_state


@pytest.fixture
def investigation_tools(evidence, tmp_path):
    env = evidence
    state, _, _, investigation, _ = env
    fixture = tool_state(tmp_path, state=state)
    serial = itertools.count(1000)
    with state.database.connect() as conn:
        native = conn.execute("SELECT native_id FROM dsh_investigations WHERE investigation_id=?", (investigation,)).fetchone()[0]
        fixed = principal_in(conn, investigation)
    f = SimpleNamespace(state=state, env=env, investigation=investigation, native=native,
                        fixed=fixed, sent=[], after_send=None, checker_mode="input", chat=fixture)

    def check(conn, context):
        # Compose already accepted public owner interfaces, never caller booleans.
        principal = context.principal
        try:
            if principal is None or principal.kind == "alert" and principal.alert_investigation_id != context.context_id:
                raise ToolAccessError("capability_denied")
            DshInvestigations.evidence_context_in(conn, context.context_id, context.input_operation_id,
                native_id=context.native_id, grant_context=dict(actor_id=principal.actor_id,
                    deployment_target_id=context.deployment_target_id,
                    binding_fingerprint=context.binding_fingerprint, session_hash=principal.session_hash))
        except ResourceReadError:
            raise ToolAccessError("capability_denied") from None
        if f.checker_mode == "none":
            return None
        if f.checker_mode == "bool":
            return True
        owner = principal_in(conn, context.context_id)
        return ToolContextBinding("user" if owner["user_id"] else "alert",
            owner["user_id"] or owner["principal_id"], None if owner["user_id"] else context.context_id)

    def wait(command):
        f.sent.append(command)
        result = state.finish_read(command)
        if f.after_send:
            f.after_send()
        return result

    def build():
        return ToolAccess(state.database, acquisition_reads(env, wait), fixture.registry,
            fixture.read_manifest, lambda **_: dict(fixture.health), {"investigation": check, "chat": lambda *_: None},
            authorization=state.authorization, chats=ChatSessions(state.database), mcp=MCPRegistry(state.database),
            clock=lambda: state.now[0], handle_factory=lambda: f"i{next(serial):042d}",
            id_factory=lambda: f"investigation-tool-{next(serial)}", limits=ToolLimits(),
            acquisition_sink=InvestigationEvidenceSink(DshInvestigations.evidence_context_in))
    f.build, f.core = build, build()

    def identity(session=None):
        scope = (state.authorization.authorize_resource_read(session, state.target_id, request_id="i-authorize") if session else
                 state.authorization.authorize_alert_read(investigation, request_id="i-authorize"))
        principal = (ToolPrincipal("user", session.actor.actor_id, token_hash(session.token)) if session else
                     ToolPrincipal("alert", scope.actor_id, alert_investigation_id=investigation))
        return principal, scope
    f.identity = identity

    def reserve(input_id, session=None, *, conn=None):
        def insert(connection):
            connection.execute("""INSERT INTO dsh_investigation_inputs
                (input_id,investigation_id,idempotency_key,request_hash,actor_id,session_hash,
                 action,admission,process_epoch,created_at,capacity_class,
                 expected_result_schema,evidence_generation,producer_digest)
                VALUES (?,?,?,? ,?,?,'continue','submitted','epoch',?,?,
                        'investigation.v2','gateway_attempt_v1',
                        (SELECT producer_digest FROM dsh_input_cutovers WHERE cutover_id='x_investigation_v2'))""",
                (input_id, investigation, input_id, "a"*64,
                 session.actor.actor_id if session else "system:alert_automation",
                 token_hash(session.token) if session else None, state.now[0], "interactive" if session else "alert"))
        if conn is not None:
            return insert(conn)
        with state.database.connect() as connection:
            insert(connection)
    f.reserve = reserve

    def issue(input_id="evidence-input", session=None, *, conn=None, session_limit=None, principal=None,
              native_id=None, preparation=None, prepared_identity=None, phase=None):
        actual, scope = prepared_identity or identity(session)
        stage = phase or (preparation.phase_check if preparation else
                          f.core.prepare_phase("grant_issue", None, time.monotonic()+12))
        def issue_in(connection):
            return f.core.issue_grant_in(connection, stage, principal=principal or actual, scope=scope,
                context_kind="investigation", context_id=investigation, native_id=native_id or native,
                issuing_input_id=input_id, tools=("k8s_deployment_status@1",), session_limit=session_limit,
                preparation=preparation, request_id=preparation.request_id if preparation else None)
        if conn is not None:
            return issue_in(conn)
        with state.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            return issue_in(connection)
    f.issue = issue

    def call(grant, input_id="evidence-input", **changes):
        return fixture.call(capability=grant["capability"], native_id=native, input_operation_id=input_id, **changes)
    f.call = call
    f.invoke = lambda grant, input_id="evidence-input", **changes: invoke_tool(f.core, call(grant, input_id, **changes))

    def facts(fact_ids, input_id, session=None, *, context=None):
        principal = (ToolPrincipal("user", session.actor.actor_id, token_hash(session.token)) if session else
                     ToolPrincipal("alert", fixed["principal_id"], alert_investigation_id=investigation))
        scope = fixture.scope
        context = context or ToolContext("investigation", investigation, native, principal.actor_id,
                                        scope.deployment_target_id, scope.binding_fingerprint)
        with state.database.connect() as conn:
            conn.execute("BEGIN")
            args = dict(context=context, principal=principal)
            return (f.core.accepted_facts_in(conn, fact_ids=fact_ids, input_operation_id=input_id, **args),
                    f.core.verified_fact_refs_in(conn, candidates=fact_ids, input_operation_id=input_id, **args),
                    f.core.historical_facts_in(conn, fact_ids=fact_ids, reference_input_id=input_id, **args))
    f.facts = facts
    return f


def test_alert_then_user_inputs_keep_fixed_owner_and_exact_authorizer(investigation_tools):
    f = investigation_tools
    alert = f.issue()
    original_fact = f.invoke(alert)["fact"]
    session = f.state.session()
    f.reserve("user-input", session)
    principal, scope = f.identity(session)
    context = ToolContext("investigation", f.investigation, f.native, principal.actor_id,
                          scope.deployment_target_id, scope.binding_fingerprint, "user-input", principal)
    preparation = f.core.prepare_grant(principal=principal, scope=scope, context=context,
                                      issuing_input_id="user-input", request_id="user-tool-grant")
    user = f.issue("user-input", session, preparation=preparation)
    assert user is not None
    fact = f.invoke(user, "user-input")["fact"]
    session_row = next(row for row in rows(f, "tool_sessions") if row["context_id"] == f.investigation)
    assert session_row["actor_id"] == f.fixed["principal_id"] and session_row["principal_kind"] == "alert"
    authorizers = [row for row in rows(f, "tool_grant_authorizations") if row["input_bound"]]
    assert [(row["principal_kind"], row["actor_id"]) for row in authorizers] == [
        ("alert", f.fixed["principal_id"]), ("user", session.actor.actor_id)]
    accepted, verified, history = f.facts([original_fact["fact_id"], fact["fact_id"]], "user-input", session)
    assert [item["fact"] for item in accepted] == [fact] and verified == {fact["fact_id"]}
    assert [ref["relation"] for ref in history["fact_context"]["references"]] == ["historical", "same_input"]
    assert history["fact_context"]["references"][0] == dict(fact_id=original_fact["fact_id"],
        origin_input_id="evidence-input", observed_at=original_fact["observed_at"], relation="historical")
    assert f.facts([fact["fact_id"]], "evidence-input")[0:2] == ([], set())
    # A new login is valid for its own new input, never the old input.
    replacement = f.state.session()
    f.reserve("next-input", replacement)
    f.core = f.build()  # restart reads the same durable fixed owner and grants
    next_grant = f.issue("next-input", replacement)
    assert next_grant and f.invoke(next_grant, "next-input")["status"] == "fetched"
    assert len([r for r in rows(f, "tool_sessions") if r["context_id"] == f.investigation]) == 1
    assert len(read(f.env)["evidence_steps"]) == 3
    with f.state.database.connect() as conn:
        assert principal_in(conn, f.investigation) == f.fixed


@pytest.mark.parametrize("case", ["new_login", "revoked_new_login", "wrong_input", "wrong_native", "alert_for_user"])
def test_wrong_input_identity_cannot_issue_or_consume_and_never_creates_step(investigation_tools, case):
    f = investigation_tools
    original = f.state.session()
    f.reserve("user-input", original)
    original_grant = f.issue("user-input", original)
    assert original_grant
    current = f.state.session()
    input_id, native, principal = "user-input", None, None
    if case == "revoked_new_login":
        f.state.sessions.revoke(original.token)
    if case == "wrong_input":
        input_id, current = "missing-input", original
    elif case == "wrong_native":
        native, current = "another-native", original
    elif case == "alert_for_user":
        current = None
    assert f.issue(input_id, current, native_id=native, principal=principal) is None
    assert f.sent == [] and read(f.env)["evidence_steps"] == []
    assert next(row for row in rows(f, "tool_sessions") if row["context_id"] == f.investigation)["state"] == "active"
    if case in {"new_login", "revoked_new_login"}:
        # A current live login cannot replace the old input even for historical/verified selection.
        assert f.facts(["unknown"], "user-input", current) == (
            [], set(), {"facts": [], "fact_context": {"input_operation_id": "user-input", "references": []}})
    assert len([r for r in rows(f, "tool_grant_authorizations") if r["input_bound"]]) == 1


def test_new_login_cannot_reclassify_real_old_fact_but_new_input_can_read_history(investigation_tools):
    f = investigation_tools
    original = f.state.session()
    f.reserve("user-input", original)
    grant = f.issue("user-input", original)
    fact = f.invoke(grant, "user-input")["fact"]
    replacement = f.state.session()
    f.state.sessions.revoke(original.token)
    assert f.facts([fact["fact_id"]], "user-input", replacement) == (
        [], set(), {"facts": [], "fact_context": {"input_operation_id": "user-input", "references": []}})
    f.reserve("next-input", replacement)
    accepted, verified, history = f.facts([fact["fact_id"]], "next-input", replacement)
    assert accepted == [] and verified == set()
    assert history["facts"][0]["fact"] == fact and history["fact_context"]["references"][0]["relation"] == "historical"
    assert f.issue("user-input", replacement) is None
    with pytest.raises(ToolAccessError):
        f.invoke(grant, "user-input")
    assert len(f.sent) == 1 and len(read(f.env)["evidence_steps"]) == 2
    assert [step["state"] for step in read(f.env)["evidence_steps"]] == ["succeeded", "failed"]


@pytest.mark.parametrize("after_read", [False, True])
def test_matching_input_revocation_retains_real_failed_attempt_without_delivery(investigation_tools, after_read):
    f = investigation_tools
    session = f.state.session()
    f.reserve("user-input", session)
    grant = f.issue("user-input", session)
    if after_read:
        f.after_send = lambda: f.state.sessions.revoke(session.token)
    else:
        f.state.sessions.revoke(session.token)
    with pytest.raises(ToolAccessError):
        f.invoke(grant, "user-input")
    steps = read(f.env)["evidence_steps"]
    assert len(steps) == 1 and steps[0]["state"] == "failed" and steps[0]["observed_at"] is None
    assert len(f.sent) == int(after_read) and rows(f, "tool_fact_payloads") == []
    assert all(row["result_bytes_used"] == 0 for row in rows(f, "tool_grants"))


@pytest.mark.parametrize("mode", ["none", "bool"])
def test_bound_session_cannot_downgrade_to_unverified_checker(investigation_tools, mode):
    f = investigation_tools
    grant = f.issue()
    fact = f.invoke(grant)["fact"]
    f.checker_mode = mode
    f.reserve("next-alert")
    assert f.issue("next-alert") is None
    assert f.facts([fact["fact_id"]], "evidence-input")[0:2] == ([], set())
    with pytest.raises(ToolAccessError):
        f.invoke(grant)
    assert len(f.sent) == 1 and len(read(f.env)["evidence_steps"]) == 1


def test_input_rotation_keeps_session_total_budget_and_revocation_final(investigation_tools):
    f = investigation_tools
    alert = f.issue(session_limit=2000)
    fact = f.invoke(alert)["fact"]
    # One successful payload fits; two do not. Same session spans both principals.
    from aiops.contracts.dsh import canonical_json
    size = len(canonical_json(fact))
    assert size < 2000 and size * 2 > size + 100
    session = f.state.session()
    f.reserve("user-input", session)
    user = f.issue("user-input", session, session_limit=size+100)
    with pytest.raises(ToolAccessError) as denied:
        f.invoke(user, "user-input")
    assert denied.value.code == "session_budget_exhausted" and len(rows(f, "tool_fact_payloads")) == 1
    assert f.issue("user-input", session, session_limit=100000) is None
    with f.state.database.connect() as conn:
        f.core.revoke_session_in(conn, context_kind="investigation", context_id=f.investigation, reason="context_ended")
    f.core = f.build()
    assert f.issue() is None
    assert next(row for row in rows(f, "tool_sessions") if row["context_id"] == f.investigation)["state"] == "revoked"


def test_input_reservation_grant_identity_rotation_and_audit_rollback_together(investigation_tools):
    f = investigation_tools
    original = f.issue()
    session = f.state.session()
    prepared_identity = f.identity(session)
    phase = f.core.prepare_phase("grant_issue", None, time.monotonic()+12)
    before = {table: rows(f, table) for table in ("tool_grants", "tool_grant_authorizations", "admin_audit")}
    with f.state.database.connect() as conn:
        conn.execute("""CREATE TRIGGER fail_input_grant_audit BEFORE INSERT ON admin_audit
            WHEN NEW.action='tool_grant_issue' BEGIN SELECT RAISE(ABORT,'fixture audit failure'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="fixture audit failure"):
        with f.state.database.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            f.reserve("user-input", session, conn=conn)
            f.issue("user-input", session, conn=conn, prepared_identity=prepared_identity, phase=phase)
    assert {table: rows(f, table) for table in before} == before
    with f.state.database.connect() as conn:
        assert conn.execute("SELECT 1 FROM dsh_investigation_inputs WHERE input_id='user-input'").fetchone() is None
    assert f.invoke(original)["status"] == "fetched"


def test_chat_facts_cannot_be_promoted_into_investigation_input(investigation_tools):
    f = investigation_tools
    chat_fact = f.chat.invoke()['fact']
    grant = f.issue()
    alert_fact = f.invoke(grant)['fact']
    assert f.facts([chat_fact['fact_id']], 'evidence-input') == (
        [], set(), {'facts': [], 'fact_context': {'input_operation_id': 'evidence-input', 'references': []}})
    with f.state.database.connect() as conn:
        chat_context = ToolContext('chat', 'chat-1', 'native-1', f.chat.principal.actor_id,
                                   f.chat.scope.deployment_target_id, f.chat.scope.binding_fingerprint)
        assert f.core.accepted_facts_in(conn, context=chat_context, fact_ids=[alert_fact['fact_id']],
            principal=f.chat.principal, input_operation_id='evidence-input') == []


def test_current_input_rights_required_for_all_fact_views(investigation_tools):
    f = investigation_tools
    session = f.state.session()
    f.reserve('user-input', session)
    grant = f.issue('user-input', session)
    fact = f.invoke(grant, 'user-input')['fact']
    assert f.facts([fact['fact_id']], 'user-input', session)[0][0]['fact'] == fact
    f.state.sessions.revoke(session.token)
    assert f.facts([fact['fact_id']], 'user-input', session) == (
        [], set(), {'facts': [], 'fact_context': {'input_operation_id': 'user-input', 'references': []}})


def test_retained_grant_pins_input_identity_even_if_input_record_changes(investigation_tools):
    f = investigation_tools
    original = f.state.session()
    f.reserve('user-input', original)
    grant = f.issue('user-input', original)
    replacement = f.state.session()
    with f.state.database.connect() as conn:
        # Corrupt the upstream association: the retained grant is not reinterpreted.
        conn.execute("UPDATE dsh_investigation_inputs SET session_hash=? WHERE input_id='user-input'",
                     (token_hash(replacement.token),))
    assert f.issue('user-input', replacement) is None
    with pytest.raises(ToolAccessError):
        f.invoke(grant, 'user-input')
    assert f.sent == [] and read(f.env)['evidence_steps'] == []
    assert len([row for row in rows(f, 'tool_grant_authorizations') if row['input_bound']]) == 1


@pytest.fixture
def wiring(tmp_path, monkeypatch):
    import copy
    import json
    from dsh_investigation_fixtures import Runtime
    from test_gateway_dsh_investigation_cutover import setup_evidence
    from apps.aiops_k8s_gateway.resource_reads import ResourceReads

    class OfficialRuntime(Runtime):
        def __init__(self):
            super().__init__()
            self.grants, self.on_submit = [], None
        def submit(self, native_id, payload, *, tool_grant=None):
            self.grants.append(copy.deepcopy(tool_grant))
            if self.on_submit:
                self.on_submit(native_id, payload, tool_grant)
            return super().submit(native_id, payload)
    runtime = OfficialRuntime()
    state, incidents, core, _ = setup_evidence(tmp_path, runtime=runtime)
    fixture = tool_state(tmp_path, state=state)
    serial = itertools.count(2000)
    f = SimpleNamespace(state=state, incidents=incidents, core=core, runtime=runtime, tool_fixture=fixture,
                        tool_facts=[], sent=[], fail_read=False, read_data=None)
    model_status = core.model_status
    core.model_status = lambda request: {**model_status(request), 'context_window_tokens': 32768}
    def wait(command):
        f.sent.append(command)
        if f.fail_read:
            raise ResourceReadError('connector_unavailable', 'fake read failed')
        return state.finish_read(command, data=f.read_data)
    reads = ResourceReads(state.database, state.authorization, state.commands, clock=lambda: state.now[0],
        wait_for_result=wait, acquisition_sink=InvestigationEvidenceSink(DshInvestigations.evidence_context_in))
    f.tools = ToolAccess(state.database, reads, fixture.registry, fixture.read_manifest,
        lambda **_: {**runtime.health(), 'tool_proxy': 'alive'},
        {'investigation': DshInvestigations.check_tool_context_in, 'chat': lambda *_: None},
        authorization=state.authorization, chats=ChatSessions(state.database), mcp=MCPRegistry(state.database),
        clock=lambda: state.now[0], handle_factory=lambda: f'w{next(serial):042d}',
        id_factory=lambda: f'wiring-tool-{next(serial)}', limits=ToolLimits(),
        acquisition_sink=InvestigationEvidenceSink(DshInvestigations.evidence_context_in))
    core.reads, core.tools = reads, f.tools
    def invoke(native, payload, grant):
        with state.database.connect() as conn:
            row = conn.execute('SELECT admission,session_hash FROM dsh_investigation_inputs WHERE input_id=?',
                               (payload['operation_id'],)).fetchone()
            assert row['admission'] == 'reserved'
            assert conn.execute("SELECT count(*) FROM admin_audit WHERE action='tool_grant_issue' AND request_id=?",
                                (payload['operation_id'],)).fetchone()[0] == 1
        fact = f.tools.invoke(dict(capability=grant['capability'], native_id=native,
            input_operation_id=payload['operation_id'], request_id=f'{next(serial):032x}', tool_call_id='call_1',
            tool='k8s_deployment_status', tool_version=1, arguments={}),
            transport_key_id='fake-callback', transport_epoch=runtime.epoch, http_request_id='wiring-tool')['fact']
        f.tool_facts.append(fact)
    f.invoke = invoke
    def reference(fact_ids, *, native_refs=None):
        native = next(reversed(runtime.views.values()))
        answer = json.loads(native['result']['text'])
        answer['fact_refs'] = list(fact_ids)
        for item in [*answer['findings'], *answer['recommendations']]:
            item['fact_refs'] = list(fact_ids)
        native['result'] = {'text': json.dumps(answer), 'fact_refs': native_refs if native_refs is not None else list(fact_ids)}
    f.reference = reference
    return f


def _start_wiring(f, monkeypatch):
    from dsh_investigation_fixtures import ingest
    f.incident, f.investigation = ingest(f.incidents, monkeypatch)
    assert f.core.reconcile_due() == 1
    assert f.runtime.inputs, [(row['admission'], row['error_code']) for row in rows(f, 'dsh_investigation_inputs')]
    return f.runtime.inputs[-1]


def _next_wiring(f, session, *, action='continue', key='next'):
    view = f.core.analysis(session, f.investigation, request_id='cursor')
    return f.core.submit_input(session, f.investigation, dict(action=action, content='继续核对',
        idempotency_key=key, expected_cursor=view['cursor']), request_id=key)


def test_wiring_grant_official_loop_publishes_existing_same_input_steps(wiring, monkeypatch):
    f = wiring
    f.runtime.on_submit = f.invoke
    wire = _start_wiring(f, monkeypatch)
    fact = f.tool_facts[0]
    f.reference([fact['fact_id']], native_refs=[])  # Native's feed is not the authorization ledger.
    before = rows(f, 'evidence_steps')
    session = f.state.session()
    view = f.core.analysis(session, f.investigation, request_id='published')
    assert view['result_projected'] and view['error_code'] is None
    assert rows(f, 'evidence_steps') == before and len(before) == 3
    preflight = next(step for step in before if step['id'] == 'preflight:'+wire['operation_id'])
    assert preflight['purpose'] == '读取 Deployment 动作前置事实' and preflight['source'] == 'k8s'
    # This fixture omits explicit spec.paused/replicas: the independent read
    # must remain unobserved, while the ordinary snapshot and tool fact succeed.
    assert (preflight['state'], preflight['observed_at'], preflight['result']) == ('failed', None, None)
    assert json.loads(preflight['evidence_references_json']) == []
    assert [step['state'] for step in before if step['id'] != preflight['id']] == ['succeeded', 'succeeded']
    wb = f.incidents.workbench(f.incident, team_ids=None, actor_capabilities=[])
    assert wb['judgment']['evidence_gate_status'] == 'incomplete'
    assert any(fact['fact_id'] in step['evidence_references'] for step in wb['evidence_steps'])
    assert wb['recommended_actions'][0]['gate']['status'] == 'incomplete'
    with f.state.database.connect() as conn:
        saved = json.loads(conn.execute('SELECT input_json FROM dsh_investigation_inputs WHERE input_id=?',
                                       (wire['operation_id'],)).fetchone()[0])
        assert saved['tool_fact_context'][0] == dict(fact_id=fact['fact_id'], origin_input_id=wire['operation_id'],
            observed_at=fact['observed_at'], relation='same_input')
    count = len(f.runtime.inputs), len(f.sent), len(rows(f, 'investigation_events'))
    f.core.analysis(session, f.investigation, request_id='again')
    f.core.reconcile_due()
    assert (len(f.runtime.inputs), len(f.sent), len(rows(f, 'investigation_events'))) == count


def test_wiring_user_input_history_preserves_origin_step_and_session(wiring, monkeypatch):
    f = wiring
    f.runtime.on_submit = f.invoke
    first = _start_wiring(f, monkeypatch)
    fact = f.tool_facts[0]
    f.reference([fact['fact_id']])
    session = f.state.session()
    f.core.analysis(session, f.investigation, request_id='first')
    before = rows(f, 'evidence_steps')
    f.runtime.on_submit = None
    _next_wiring(f, session)
    latest = f.runtime.inputs[-1]
    assert fact['fact_id'] in latest['content'] and 'historical' in latest['content']
    f.reference([fact['fact_id']], native_refs=['arbitrary-native-ref'])
    assert f.core.analysis(session, f.investigation, request_id='history')['result_projected']
    assert rows(f, 'evidence_steps') == before  # No cloned Step or refreshed observation.
    with f.state.database.connect() as conn:
        raw = conn.execute('SELECT * FROM dsh_investigation_inputs WHERE input_id=?', (latest['operation_id'],)).fetchone()
        ref = json.loads(raw['input_json'])['tool_fact_context'][0]
        assert ref == dict(fact_id=fact['fact_id'], origin_input_id=first['operation_id'],
                           observed_at=fact['observed_at'], relation='historical')
        assert raw['session_hash'] == token_hash(session.token)
    replacement = f.state.session()
    _next_wiring(f, replacement, key='new-login')
    assert f.runtime.grants[-1] is not None
    assert len([row for row in rows(f, 'tool_sessions') if row['context_id'] == f.investigation]) == 1
    investigation_session = next(row['id'] for row in rows(f, 'tool_sessions') if row['context_id'] == f.investigation)
    assert {row['max_session_result_bytes'] for row in rows(f, 'tool_grants')
            if row['tool_session_id'] == investigation_session} == {32768 * 7 // 4}


@pytest.mark.parametrize('failure', ['input', 'native', 'session', 'cycle', 'target', 'legacy'])
def test_wiring_real_context_rejects_drift_before_tool_attempt(wiring, monkeypatch, failure):
    f = wiring
    wire = _start_wiring(f, monkeypatch)
    session = None
    if failure == 'session':
        session = f.state.session()
        _next_wiring(f, session)
        wire = f.runtime.inputs[-1]
        replacement = token_hash(f.state.session().token)
    before = rows(f, 'evidence_steps'), len(f.sent)
    with f.state.database.connect() as conn:
        if failure == 'cycle':
            conn.execute('UPDATE incidents SET cycle_id=cycle_id+1 WHERE id=?', (f.incident,))
        elif failure == 'target':
            conn.execute("UPDATE clusters SET environment='test'")
        elif failure == 'legacy':
            conn.execute("UPDATE dsh_investigation_inputs SET publication='withheld_legacy_cutover' WHERE input_id=?",
                         (wire['operation_id'],))
        elif failure == 'session':
            conn.execute('UPDATE dsh_investigation_inputs SET session_hash=? WHERE input_id=?',
                         (replacement, wire['operation_id']))
    call = dict(capability=f.runtime.grants[-1]['capability'], native_id=next(iter(f.runtime.views)),
        input_operation_id=wire['operation_id'], request_id='a'*32, tool_call_id='call_1',
        tool='k8s_deployment_status', tool_version=1, arguments={})
    if failure == 'input':
        call['input_operation_id'] = 'different-input'
    elif failure == 'native':
        call['native_id'] = 'different-native'
    with pytest.raises(ToolAccessError):
        f.tools.invoke(call, transport_key_id='fake', transport_epoch=f.runtime.epoch, http_request_id='wrong-context')
    assert (rows(f, 'evidence_steps'), len(f.sent)) == before


@pytest.mark.parametrize('failure', ['missing_payload', 'chat', 'handoff', 'wrong_input', 'failed', 'forged'])
def test_wiring_rejects_unaccepted_model_references_without_erasing_real_steps(wiring, monkeypatch, failure):
    f = wiring
    if failure in {'chat', 'handoff'}:
        candidate = f.tool_fixture.invoke()['fact']['fact_id']
    elif failure == 'failed':
        def failed(native, payload, grant):
            f.fail_read = True
            with pytest.raises(ToolAccessError):
                f.invoke(native, payload, grant)
            f.fail_read = False
        f.runtime.on_submit = failed
        candidate = 'not-a-fetched-fact'
    else:
        f.runtime.on_submit = f.invoke
        candidate = 'forged-fact'
    _start_wiring(f, monkeypatch)
    if failure == 'wrong_input':
        candidate = f.tool_facts[0]['fact_id']
        session = f.state.session()
        f.core.analysis(session, f.investigation, request_id='unselected-tool-fact')
        f.runtime.on_submit = None
        _next_wiring(f, session)
    elif failure == 'handoff':
        from apps.aiops_k8s_gateway.investigation_events import InvestigationEvents
        InvestigationEvents(f.state.database).submit_human_input(f.investigation, kind='assertion',
            content='接手线索 fact='+candidate, actor_id=f.state.users['alice'], idempotency_key='handoff-ref')
        _next_wiring(f, f.state.session())
    if failure == 'missing_payload':
        candidate = f.tool_facts[0]['fact_id']
        with f.state.database.connect() as conn:
            conn.execute('DELETE FROM tool_fact_payloads WHERE fact_id=?', (candidate,))
    f.reference([candidate])
    before = rows(f, 'evidence_steps')
    view = f.core.analysis(f.state.session(), f.investigation, request_id='invalid-reference')
    assert not view['result_projected'] and view['error_code'] == 'invalid_output'
    assert rows(f, 'evidence_steps') == before
    assert not any(row['valid'] for row in rows(f, 'investigation_judgments'))
    assert not any(not row['stale'] for row in rows(f, 'recommended_actions'))


@pytest.mark.parametrize('failure', ['busy', 'read', 'uncertain'])
def test_wiring_dispatch_reclaims_only_proven_not_dispatched_and_never_replays(wiring, monkeypatch, failure):
    f = wiring
    f.runtime.busy = failure == 'busy'
    f.runtime.lose_receipt = failure == 'uncertain'
    f.fail_read = failure == 'read'
    from dsh_investigation_fixtures import ingest
    f.incident, f.investigation = ingest(f.incidents, monkeypatch)
    assert f.core.reconcile_due() == 1
    grants = [row for row in rows(f, 'tool_grants') if row['tool_session_id'] in {
        row['id'] for row in rows(f, 'tool_sessions') if row['context_id'] == f.investigation}]
    assert len(grants) == 1
    assert grants[0]['state'] == ('active' if failure == 'uncertain' else 'revoked')
    assert grants[0]['revoke_reason'] == (None if failure == 'uncertain' else 'dispatch_rejected')
    if failure == 'uncertain':
        native = next(iter(f.runtime.views.values()))
        original = dict(native)
        native['input_operation_id'] = 'different-input'
    count = len(f.runtime.inputs), len(f.runtime.grants), len(f.sent), len(rows(f, 'evidence_steps'))
    for _ in range(2):
        f.core.reconcile_due()
        f.core.analysis(f.state.session(), f.investigation, request_id='no-replay')
    assert (len(f.runtime.inputs), len(f.runtime.grants), len(f.sent), len(rows(f, 'evidence_steps'))) == count
    if failure == 'uncertain':
        assert rows(f, 'dsh_investigation_inputs')[-1]['admission'] == 'uncertain'
        native.update(original)
        assert f.core.analysis(f.state.session(), f.investigation, request_id='exact-terminal')['result_projected']
        assert (len(f.runtime.inputs), len(f.runtime.grants), len(f.sent), len(rows(f, 'evidence_steps'))) == count


def test_wiring_reservation_grant_audit_failure_rolls_back_before_dispatch(wiring, monkeypatch):
    f = wiring
    from dsh_investigation_fixtures import ingest
    f.incident, f.investigation = ingest(f.incidents, monkeypatch)
    before = {name: rows(f, name) for name in ('dsh_investigation_inputs', 'tool_sessions', 'tool_grants',
                                              'tool_grant_authorizations')}
    audit_before = rows(f, 'admin_audit')
    with f.state.database.connect() as conn:
        conn.execute("""CREATE TRIGGER reject_wiring_grant_audit BEFORE INSERT ON admin_audit
            WHEN NEW.action='tool_grant_issue' BEGIN SELECT RAISE(ABORT,'wiring audit failed'); END""")
    with pytest.raises(sqlite3.IntegrityError, match='wiring audit failed'):
        f.core.reconcile_due()
    assert {name: rows(f, name) for name in before} == before
    audits = rows(f, 'admin_audit')
    assert audits[:len(audit_before)] == audit_before
    assert all(row['action'] == 'resource_read_authorize' for row in audits[len(audit_before):])
    assert f.runtime.inputs == f.runtime.grants == f.sent == []
    assert rows(f, 'evidence_steps') == []


def test_wiring_publish_failure_keeps_acquisitions_and_retries_only_projection(wiring, monkeypatch):
    f = wiring
    f.runtime.on_submit = f.invoke
    _start_wiring(f, monkeypatch)
    f.reference([f.tool_facts[0]['fact_id']])
    with f.state.database.connect() as conn:
        conn.execute("""CREATE TRIGGER reject_wiring_output BEFORE INSERT ON investigation_events
            WHEN NEW.event_type='diagnosis.output' BEGIN SELECT RAISE(ABORT,'wiring output failed'); END""")
    before = rows(f, 'evidence_steps'), len(f.runtime.inputs), len(f.sent)
    with pytest.raises(sqlite3.IntegrityError, match='wiring output failed'):
        f.core.analysis(f.state.session(), f.investigation, request_id='fail-publication')
    assert (rows(f, 'evidence_steps'), len(f.runtime.inputs), len(f.sent)) == before
    assert rows(f, 'investigation_judgments') == rows(f, 'recommended_actions') == []
    with f.state.database.connect() as conn:
        conn.execute('DROP TRIGGER reject_wiring_output')
    assert f.core.analysis(f.state.session(), f.investigation, request_id='retry-publication')['result_projected']
    assert (rows(f, 'evidence_steps'), len(f.runtime.inputs), len(f.sent)) == before


def test_wiring_main_injects_public_checker_and_tools_without_enabling_automation(wiring, monkeypatch):
    from apps.aiops_k8s_gateway import main
    f = wiring
    captured = {}
    def tools(*args, **kwargs):
        captured['checks'] = args[5]
        return f.tools
    monkeypatch.setattr(main, '_DATABASE', f.state.database)
    monkeypatch.setattr(main, 'ToolAccess', tools)
    monkeypatch.setattr(main.DshRuntimeClient, 'from_config', lambda **_: f.runtime)
    monkeypatch.setattr(main, 'tool_proxy_enabled', lambda _: True)
    main._dsh_tool_access.cache_clear()
    try:
        core = main._dsh_investigations()
        assert core.tools is f.tools and not core.automatic_investigation_enabled
        assert captured['checks']['investigation'] is DshInvestigations.check_tool_context_in
        assert set(captured['checks']) == {'chat', 'investigation'}
    finally:
        main._dsh_tool_access.cache_clear()


def test_wiring_three_source_facts_use_existing_steps_but_do_not_complete_action_gate(wiring, tmp_path, monkeypatch):
    from apps.aiops_k8s_gateway.gateway_audit import GatewayAudit
    from apps.aiops_k8s_gateway.observability_reads import ObservabilityReads
    from dsh_gateway_fixtures import deployment
    from observability_read_fixtures import (
        ANCHOR, signed_source, register_observations, owner_envelope, metric_envelope, logs_envelope,
    )
    f, state = wiring, wiring.state
    state.now[0] = 1793578501
    state.enrollments.heartbeat('connector-test-secret', 'connector-test', 'cluster-test',
        status='online', failure_summary='', request_id='fixture-heartbeat')
    f.read_data = deployment()
    f.read_data['metadata']['creationTimestamp'] = ANCHOR
    scope = state.authorization.authorize_resource_read(state.session(), state.target_id, request_id='source-fixture')
    source = signed_source(tmp_path, database=state.database, scope=scope, anchor={'metadata': {'uid': 'uid-checkout'}})
    source.now = state.now
    register_observations(state, source.registry)
    def transport(_source, req):
        envelope = owner_envelope() if req['phase'] == 'ownership' else (
            logs_envelope() if req['capability'] == 'query_logs' else metric_envelope())
        source.responses[req['phase']] = json.loads(json.dumps(envelope).replace('api', 'checkout'))
    source.send_hook = transport
    serial = itertools.count(6000)
    reader = ObservabilityReads(source.registry, audit=GatewayAudit(state.database, clock=lambda: state.now[0]),
        clock=lambda: state.now[0], monotonic=lambda: source.ticks[0], fact_id=lambda: f'observed-{next(serial)}')
    f.tools = ToolAccess(state.database, f.core.reads, f.tool_fixture.registry, f.tool_fixture.read_manifest,
        lambda **_: {**f.runtime.health(), 'tool_proxy': 'alive'},
        {'investigation': DshInvestigations.check_tool_context_in}, authorization=state.authorization,
        chats=ChatSessions(state.database), mcp=source.registry, observability_reads=reader,
        clock=lambda: state.now[0], monotonic=lambda: source.ticks[0],
        handle_factory=lambda: f'obs-{next(serial):039d}', id_factory=lambda: f'obs-call-{next(serial)}',
        limits=ToolLimits(), acquisition_sink=InvestigationEvidenceSink(DshInvestigations.evidence_context_in))
    f.core.tools = f.tools
    def collect(native, payload, grant):
        f.invoke(native, payload, grant)  # Real K8s acquisition also fixes the existing UID anchor.
        for tool in ('query_metrics', 'query_logs'):
            fact = f.tools.invoke(dict(capability=grant['capability'], native_id=native,
                input_operation_id=payload['operation_id'], request_id=f'{next(serial):032x}', tool_call_id=tool,
                tool=tool, tool_version=1, arguments={'end': '2026-11-01T12:00:00Z', 'window': '1h',
                    **({'metric': 'pod_ready'} if tool == 'query_metrics' else {})}),
                transport_key_id='fake', transport_epoch=f.runtime.epoch, http_request_id=tool)['fact']
            assert 'tool_revision' not in fact
            f.tool_facts.append(fact)
    f.runtime.on_submit = collect
    _start_wiring(f, monkeypatch)
    assert len(f.tool_facts) == 3
    f.reference([fact['fact_id'] for fact in f.tool_facts], native_refs=[])
    before = rows(f, 'evidence_steps')
    assert f.core.analysis(state.session(), f.investigation, request_id='three-source')['result_projected']
    assert rows(f, 'evidence_steps') == before and len(before) == 5
    preflight = next(step for step in before if step['id'].startswith('preflight:'))
    assert preflight['purpose'] == '读取 Deployment 动作前置事实' and preflight['source'] == 'k8s'
    assert preflight['state'] == 'failed' and preflight['observed_at'] is None
    assert json.loads(preflight['evidence_references_json']) == []
    assert sorted(step['source'] for step in before if step['state'] in {'succeeded', 'partial'}) == ['k8s', 'k8s', 'loki', 'prometheus']
    for fact in f.tool_facts:
        step = next(step for step in before if json.loads(step['evidence_references_json']) == [fact['fact_id']])
        assert step['state'] == ('partial' if fact.get('gaps') else 'succeeded') and step['observed_at'] is not None
    wb = f.incidents.workbench(f.incident, team_ids=None, actor_capabilities=[])
    assert {step['source'] for step in wb['evidence_steps']} == {'k8s', 'prometheus', 'loki'}
    assert wb['judgment']['evidence_gate_status'] == 'incomplete'
    assert wb['recommended_actions'][0]['gate']['status'] == 'incomplete'
    assert '普通指导没有受支持的动作条件' in wb['judgment']['next_evidence_guidance']


def test_wiring_session_budget_exhaustion_cannot_be_reset_by_new_login(wiring, monkeypatch):
    from dsh_gateway_fixtures import deployment
    f = wiring
    status = f.core.model_status
    f.core.model_status = lambda request: {**status(request), 'context_window_tokens': 8192}
    f.read_data = deployment()
    f.read_data['status']['conditions'][0]['message'] = 'fixture observation ' * 10
    def exhaust(native, payload, grant):
        for number in range(24):
            try:
                value = f.tools.invoke(dict(capability=grant['capability'], native_id=native,
                    input_operation_id=payload['operation_id'], request_id=f'{number+8000:032x}',
                    tool_call_id=f'budget_{number}', tool='k8s_deployment_status', tool_version=1, arguments={}),
                    transport_key_id='fake', transport_epoch=f.runtime.epoch, http_request_id='budget')
                f.tool_facts.append(value['fact'])
            except ToolAccessError as exc:
                assert exc.code == 'session_budget_exhausted'
                return
        pytest.fail('expected durable session budget exhaustion')
    f.runtime.on_submit = exhaust
    _start_wiring(f, monkeypatch)
    assert f.tool_facts
    f.reference([f.tool_facts[-1]['fact_id']])
    session = f.state.session()
    assert f.core.analysis(session, f.investigation, request_id='budget-result')['result_projected']
    before = len(rows(f, 'tool_grants'))
    f.runtime.on_submit = None
    _next_wiring(f, f.state.session(), key='budget-new-login')
    assert len(rows(f, 'tool_grants')) == before and f.runtime.grants[-1] is None


def test_wiring_missing_model_window_refuses_grant_and_dispatch_without_reservation(wiring, monkeypatch):
    from dsh_investigation_fixtures import ingest
    f = wiring
    status = f.core.model_status
    f.core.model_status = lambda request: {**status(request), 'context_window_tokens': None}
    f.incident, f.investigation = ingest(f.incidents, monkeypatch)
    assert f.core.reconcile_due() == 1
    assert rows(f, 'dsh_investigation_inputs') == []
    assert not any(row['context_id'] == f.investigation for row in rows(f, 'tool_sessions'))
    assert f.runtime.inputs == f.runtime.grants == f.sent == []
    assert rows(f, 'evidence_steps') == []
    assert f.core.analysis(f.state.session(), f.investigation, request_id='not-ready')['error_code'] == 'provider_not_ready'
