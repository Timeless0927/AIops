"""Logs registration revision contract through real Gateway owners, without sockets."""
import base64
import copy
import hashlib
import io
import itertools
import json
from dataclasses import replace
from email.message import Message
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from dsh_gateway_fixtures import deployment
from dsh_investigation_fixtures import configure_source, ingest, setup
from test_gateway_investigation_evidence import (
    acquisition_reads,
    observed,
    read,
    record,
)
from test_gateway_tool_access_observability import denial, observation_calls
from test_gateway_tool_access_observability import (
    observation_state as base_observation_state,
)
from test_gateway_tool_registry import context
from tool_access_fixtures import change, rows

from aiops.contracts.dsh import canonical_json, signature_payload, validate
from aiops.security.request_signature import RequestVerifier
from apps.aiops_k8s_gateway.dsh_investigations import DshInvestigations
from apps.aiops_k8s_gateway.evidence_decisions import EvidenceDecisionError
from apps.aiops_k8s_gateway.investigation_evidence import (
    GatewayAcquisition,
    InvestigationEvidenceSink,
)
from apps.aiops_k8s_gateway.resource_authorization import ResourceReadError
from apps.aiops_k8s_gateway.tool_access import (
    ToolAccess,
    ToolContext,
    ToolLimits,
    ToolPrincipal,
)
from apps.aiops_k8s_gateway.tool_callback_http import ToolCallbackHandler
from apps.aiops_k8s_gateway.tool_provider_policy import (
    ToolAccessError,
    ToolProviderPolicy,
)
from apps.aiops_k8s_gateway.tool_registry import ToolRegistryError, validate_arguments
from tests.observability_read_fixtures import (
    ANCHOR,
    END_SECONDS,
    log_line,
    logs_envelope,
)

SPEC_PATH = Path(__file__).resolve().parents[1] / 'deploy/dsh/query-logs-v2.registration.json'
BAD_INPUTS = [{'window': '6h'}, {'limit': 100}, {'contains': ['a', 'b', 'c', 'd']},
              {'container': 'bad name'}, {'end': 'now'}]


def spec():
    return json.loads(SPEC_PATH.read_text())



def observation_state(tmp_path, **kw):
    # Fixture transport remains synthetic; Registry version checks are real.
    from tests import observability_read_fixtures as fixtures
    original = fixtures.signed_source
    def source(*args, **options):
        f = original(*args, **options)
        for capability in f.policy + f.health['capabilities']:
            if capability['name'] == 'query_logs':
                capability['version'] = 'loki-query-v1'
        current = f.registry.get('prom-test')
        f.registry.update(current['id'], name=current['name'], endpoint=current['endpoint'], credential=None,
            capabilities=f.policy, scopes=current['scopes'], enabled=True, expected_revision=current['revision'],
            actor_id='admin', reason='formal logs capability', request_id='logs-capability')
        f.verify()
        return f
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(fixtures, 'signed_source', source)
        return base_observation_state(tmp_path, **kw)


def reserve_input(state, investigation, input_id):
    # Use the active owner descriptor rather than bypassing admission triggers.
    with state.database.connect() as conn:
        conn.execute("""INSERT INTO dsh_investigation_inputs
            (input_id,investigation_id,idempotency_key,request_hash,actor_id,action,admission,process_epoch,
             created_at,capacity_class,expected_result_schema,evidence_generation,producer_digest,publication)
            SELECT ?,?,?,?,'system:alert_automation','start','reserved','epoch',?,'alert',
                   json_extract(descriptor_json,'$.expected_result_schema'),
                   json_extract(descriptor_json,'$.evidence_generation'),digest,'pending'
            FROM dsh_producer_versions WHERE state='active'""",
            (input_id, investigation, input_id, 'b' * 64, state.now[0]))


@pytest.fixture
def evidence(tmp_path, monkeypatch):
    from apps.aiops_k8s_gateway.investigation_routing import principal_in
    state, incidents, _, _ = setup(tmp_path)
    incident, investigation = ingest(incidents, monkeypatch)
    reserve_input(state, investigation, 'evidence-input')
    with state.database.connect() as conn:
        principal = principal_in(conn, investigation)
    scope = {'cluster_id': 'cluster-test', 'namespace': 'shop', 'workload_kind': 'Deployment', 'workload_name': 'checkout'}
    acquisition = GatewayAcquisition('attempt-1', 'evidence-input', principal['principal_id'],
        'query_logs@2', '读取日志', 'loki', scope, hashlib.sha256(canonical_json(scope)).hexdigest(), state.now[0])
    return state, incidents, incident, investigation, acquisition


def rollout(f):
    """Use the actual immutable lifecycle; old revision is disabled before enable."""
    body = spec()
    reason = body.pop('reason')
    item = f.tools.register(specification=body, **{**context(f.tools, 'logs2-draft'), 'reason': reason})
    with pytest.raises(ToolRegistryError) as error:
        f.tools.transition('query_logs@2', state='approved', expected_seq=1,
                           **context(f.tools, 'logs2-draft'))
    assert error.value.code == 'fresh_auth_required'
    item = f.tools.transition('query_logs@2', state='approved', expected_seq=1,
                              **context(f.tools, 'logs2-approve'))
    old = f.tools.get('query_logs@1')
    f.tools.transition('query_logs@1', state='disabled', expected_seq=old['seq'],
                       **context(f.tools, 'logs1-disable'))
    item = f.tools.transition('query_logs@2', state='enabled', expected_seq=item['seq'],
                              **context(f.tools, 'logs2-enable'))
    assert item['events'][0]['fresh_auth_ref'] != item['events'][1]['fresh_auth_ref']
    f.state.now[0] = 1793578501
    return item


@pytest.mark.parametrize('arguments', BAD_INPUTS)
def test_formal_registration_rejects_five_dto_counterexamples(tmp_path, monkeypatch, arguments):
    with pytest.raises(ValueError):
        validate('DshQueryLogsInput', arguments)
    with pytest.raises(ValueError):
        validate_arguments(spec(), arguments)
    f = investigation_state(tmp_path, monkeypatch)
    before = len(rows(f, 'tool_fact_payloads'))
    status, value = callback(f, f.logs_call(arguments=arguments))
    assert status != 202 and value['error']['code'] == 'invalid_request'
    assert not f.sent and rows(f, 'tool_grants')[-1]['calls_used'] == 0
    assert len(rows(f, 'tool_fact_payloads')) == before


@pytest.mark.parametrize('arguments', [
    {}, {'window': '5m', 'limit': 1}, {'window': '1h', 'limit': 30},
    {'container': 'a' * 63, 'pod_name': 'a' * 63 + '.' + 'b' * 63 + '.' + 'c' * 63 + '.' + 'd' * 61,
     'contains': ['x' * 128, 'error', '失败'], 'exclude': ['a', 'b', 'c'], 'errors_only': True,
     'end': '2026-11-01T12:00:00.123+08:00'},
])
def test_formal_registration_keeps_legal_boundaries(arguments):
    validate_arguments(spec(), arguments)
    validate('DshQueryLogsInput', arguments)


@pytest.mark.parametrize('arguments', [
    {'limit': 0}, {'limit': True}, {'exclude': ['a'] * 4}, {'contains': ['']},
    {'contains': ['x' * 129]}, {'exclude': ['line\n']}, {'container': 'a' * 64},
    {'pod_name': 'a' * 254}, {'end': '2026-11-01T12:00:00'}, {'target_id': 'forged'},
])
def test_formal_registration_limits_remain_strict(arguments):
    with pytest.raises(ValueError):
        validate_arguments(spec(), arguments)


def test_registry_rollout_is_immutable_and_old_history_retains_exact_revision(tmp_path):
    f = observation_state(tmp_path, tools=('query_logs@1',))
    old = f.tools.get('query_logs@1')
    old_call = f.call('query_logs')
    old_fact = f.invoke(old_call)['fact']
    item = rollout(f)
    with pytest.raises(ToolRegistryError) as error:
        f.tools.register(specification={**{k: v for k, v in spec().items() if k != 'reason'}, 'description': 'same key changed'},
                         **context(f.tools, 'conflict'))
    assert error.value.code == 'tool_conflict'
    assert f.tools.get('query_logs@1')['input_schema'] == old['input_schema']
    f.grant = f.issue(None)
    assert [t['version'] for t in f.grant['tools'] if t['name'] == 'query_logs'] == [2]
    assert f.grant['max_result_bytes'] == 160 * 1024
    binding = json.loads(rows(f, 'tool_grants')[-1]['provider_bindings_json'])['query_logs@2']
    assert binding['capability_version'] == 'loki-query-v1'
    assert binding['ownership_source']['capability'] == 'query_metrics'
    new_call = f.call('query_logs', tool_version=2)
    result = f.invoke(new_call)
    assert result['fact']['query_type'] == 'loki.logs.v1'
    with f.state.database.connect() as conn:
        accepted = f.core.historical_facts_in(conn, context=f.context,
            fact_ids=[old_fact['fact_id'], result['fact']['fact_id']], principal=f.principal,
            reference_input_id=new_call['input_operation_id'])['facts']
    assert [a['tool_revision'] for a in accepted] == ['query_logs@1', 'query_logs@2']
    assert accepted[0]['fact'] == old_fact and accepted[1]['display'] == item['display']
    assert all('tool_revision' not in a['fact'] for a in accepted)
    assert observation_calls(f)[0]['tool_revision'] == 'query_logs@1'
    # Issuing the replacement grant supersedes the old grant; it never upgrades it.
    denial(f, 'capability_denied', f.call('query_logs', capability=old_call['capability']))


@pytest.mark.parametrize('tool,version', [('query_logs', 3), ('query_metrics', 2), ('query_logs', 99)])
def test_unknown_revisions_fail_at_real_grant_and_callback_gate(tmp_path, tool, version):
    f = observation_state(tmp_path, tools=('query_logs@1',))
    rollout(f)
    assert f.issue((f'{tool}@{version}',)) is None
    f.grant = f.issue(('query_logs@2',))
    denial(f, 'tool_not_allowed', f.call(tool, tool_version=version))
    assert not f.sent and rows(f, 'tool_grants')[-1]['calls_used'] == 0
    for name in (f'{tool}@{version}',):
        with pytest.raises(ToolAccessError):
            ToolProviderPolicy.normalize(name)


def investigation_state(tmp_path, monkeypatch, *, limit=160 * 1024):
    """Assemble the real Investigation sink on the controlled observation transport."""
    from apps.aiops_k8s_gateway.connector_identity import ConnectorIdentity
    from apps.aiops_k8s_gateway.incident import IncidentService
    from apps.aiops_k8s_gateway.investigation_routing import persist_alert_request_in
    f = observation_state(tmp_path, tools=('query_logs@1',))
    rollout(f)
    state = f.state
    sources = configure_source(state, tmp_path)
    incidents = IncidentService(state.database, state.catalog, ConnectorIdentity(state.database),
        clock=lambda: state.now[0], persist_alert_request_in=persist_alert_request_in, alert_sources=sources)
    incidents.test_sources = sources
    incident, investigation = ingest(incidents, monkeypatch)
    with state.database.connect() as conn:
        native = conn.execute('SELECT native_id FROM dsh_investigations WHERE investigation_id=?',
                              (investigation,)).fetchone()[0]
    reserve_input(state, investigation, 'logs-input')
    env = (state, incidents, incident, investigation, None)
    scope = state.authorization.authorize_alert_read(investigation, request_id='logs-authorize')
    principal = ToolPrincipal('alert', scope.actor_id, alert_investigation_id=investigation)
    ctx = ToolContext('investigation', investigation, native, scope.actor_id,
                      scope.deployment_target_id, scope.binding_fingerprint)
    def wait(command):
        raw = deployment()
        raw['metadata'].update(creationTimestamp=ANCHOR, uid='uid-checkout')
        return state.finish_read(command, data=raw)
    reader = SimpleNamespace(prepare=f.reader.prepare, read=f.reader.read, accept_in=f.reader.accept_in)
    serial = itertools.count()
    core = ToolAccess(state.database, acquisition_reads(env, wait), f.registry, f.read_manifest,
        lambda **_: dict(f.health), {'investigation': DshInvestigations.check_tool_context_in},
        authorization=state.authorization, chats=f.chats, mcp=f.mcp, observability_reads=reader,
        clock=lambda: state.now[0], monotonic=lambda: f.evidence.ticks[0],
        handle_factory=lambda: f's{next(serial):042d}', id_factory=lambda: f'logs-call-{next(serial)}',
        limits=ToolLimits(max_result_bytes=limit),
        acquisition_sink=InvestigationEvidenceSink(DshInvestigations.evidence_context_in))
    def issue(selected, preparation=None):
        phase = preparation.phase_check if preparation else core.prepare_phase('grant_issue', None, 12)
        with state.database.connect() as conn:
            return core.issue_grant_in(conn, phase, principal=principal, scope=scope,
                context_kind='investigation', context_id=investigation, native_id=native,
                issuing_input_id='logs-input', tools=selected, preparation=preparation, request_id='logs-input')
    builtin = issue(('k8s_deployment_status@1',))
    core.invoke({**f.call('k8s_deployment_status', capability=builtin['capability'], native_id=native,
                         input_operation_id='logs-input'), 'arguments': {}},
                transport_key_id='callback-key', transport_epoch='runtime-1', http_request_id='anchor')
    prepared = core.prepare_grant(principal=principal, scope=scope, context=ctx,
                                  issuing_input_id='logs-input', request_id='logs-input')
    f.grant = issue(('query_logs@2',), prepared)
    assert f.grant is not None
    f.core, f.reader_boundary, f.env = core, reader, env
    f.logs_call = lambda **kw: f.call('query_logs', tool_version=2, native_id=native,
        input_operation_id='logs-input', **kw)
    return f


def callback(f, call=None, *, corrupt_signature=False):
    """Exercise the real HTTP handler/signature codec using in-memory byte streams."""
    if not hasattr(f, 'verifier'):
        f.key = Ed25519PrivateKey.generate()
        f.verifier = RequestVerifier({'callback-key': f.key.public_key()},
            roles={'callback-key': 'dsh_tool_callback'}, permitted_roles={'dsh_tool_callback'}, clock=lambda: 1000)
    body = canonical_json(call or f.logs_call())
    path, timestamp = '/internal/v1/dsh-tools/calls', '1000'
    nonce = base64.urlsafe_b64encode(bytes.fromhex(json.loads(body)['request_id'])).rstrip(b'=').decode()
    sig = f.key.sign(signature_payload('POST', path, timestamp, nonce, 'runtime-1', body))
    headers = Message()
    for name, value in {'Content-Length': str(len(body)), 'Content-Type': 'application/json',
        'X-AIOps-Key-Id': 'callback-key', 'X-AIOps-Timestamp': timestamp, 'X-AIOps-Nonce': nonce,
        'X-AIOps-Runtime-Epoch': 'runtime-1',
        'X-AIOps-Signature': base64.urlsafe_b64encode(sig).rstrip(b'=').decode()}.items():
        headers[name] = value
    if corrupt_signature:
        body = body.replace(b'query_logs', b'query_logx')
    handler = ToolCallbackHandler.__new__(ToolCallbackHandler)
    handler.path, handler.headers = path, headers
    handler.rfile, handler.wfile, handler._deadline = io.BytesIO(body), io.BytesIO(), 12
    handler.server = SimpleNamespace(verifier=f.verifier,
        invoke=lambda call, deadline, **metadata: f.core.invoke(call, **metadata))
    status = []
    handler.send_response = lambda code: status.append(code)
    handler.send_header = lambda *_: None
    handler.end_headers = lambda: None
    handler.do_POST()
    return status[0], json.loads(handler.wfile.getvalue())


def test_logs2_signed_callback_commits_fact_budget_and_real_evidence(tmp_path, monkeypatch):
    f = investigation_state(tmp_path, monkeypatch)
    previous = f.evidence.send_hook
    def send(source, request):
        assert read(f.env)['evidence_steps'][-1]['state'] == 'running'
        previous(source, request)
    f.evidence.send_hook = send
    status, value = callback(f, f.logs_call(arguments={'window': '1h', 'limit': 30}))
    assert status == 200 and value['status'] == 'fetched'
    fact = value['fact']
    validate('DshObservabilityToolFact', fact)
    step = read(f.env)['evidence_steps'][-1]
    assert step['state'] in {'succeeded', 'partial'} and step['evidence_references'] == [fact['fact_id']]
    attempt = rows(f, 'investigation_evidence_attempts')[-1]
    assert json.loads(attempt['metadata_json'])['tool_revision'] == 'query_logs@2'
    assert attempt['fact_digest'] == hashlib.sha256(canonical_json(fact)).hexdigest()
    assert rows(f, 'tool_grants')[-1]['result_bytes_used'] == len(canonical_json(fact))
    assert len(f.sent) == 2 and rows(f, 'tool_calls')[-1]['state'] == 'fetched'


@pytest.mark.parametrize('failure', ['signature', 'verification_pending', 'source', 'txb',
                                     'revoked_before_main', 'revoked_at_txb', 'disabled'])
def test_logs2_callback_failures_never_deliver_pending_fact_or_bytes(tmp_path, monkeypatch, failure):
    f = investigation_state(tmp_path, monkeypatch)
    before = len(rows(f, 'tool_fact_payloads'))
    if failure == 'verification_pending':
        def unavailable(*args, **kw):
            exc = ResourceReadError('verification_changed', 'controlled')
            exc.pending = True
            raise exc
        f.reader_boundary.read = unavailable
    if failure == 'source':
        original = f.reader_boundary.read
        def forged(*a, **kw):
            prepared = original(*a, **kw)
            fact = copy.deepcopy(prepared.fact)
            fact['source']['capability_version'] = 'other'
            return replace(prepared, fact_bytes=canonical_json(fact))
        f.reader_boundary.read = forged
    if failure == 'txb':
        change(f, "CREATE TRIGGER fail_logs BEFORE INSERT ON admin_audit WHEN NEW.action='tool_call_fetched' BEGIN SELECT RAISE(ABORT,'controlled'); END")
    if failure.startswith('revoked_'):
        previous = f.evidence.send_hook
        def revoke(source, request):
            previous(source, request)
            if request['phase'] == ('ownership' if failure == 'revoked_before_main' else 'main'):
                change(f, 'UPDATE services SET active=0')
        f.evidence.send_hook = revoke
    if failure == 'disabled':
        f.tools.transition('query_logs@2', state='disabled', expected_seq=3, **context(f.tools, 'disable2'))
    status, value = callback(f, corrupt_signature=failure == 'signature')
    expected = {'signature': 'unauthorized', 'verification_pending': 'integration_unavailable',
        'source': 'integration_changed', 'txb': 'audit_unavailable',
        'disabled': 'tool_not_allowed'}
    assert status != 202 and 'error' in value
    if failure in expected:
        assert value['error']['code'] == expected[failure]
    assert len(rows(f, 'tool_fact_payloads')) == before
    assert rows(f, 'tool_grants')[-1]['result_bytes_used'] == 0
    calls = [c for c in observation_calls(f) if c['tool_revision'] == 'query_logs@2']
    assert all(c['state'] not in {'pending', 'fetched'} and c['result_bytes'] == 0 for c in calls)
    step = read(f.env)['evidence_steps'][-1]
    if failure != 'signature':
        assert step['observed_at'] is None and step['evidence_references'] == []
    if failure == 'verification_pending':
        assert calls[-1]['state'] == 'failed' and not f.sent
        assert rows(f, 'tool_grants')[-1]['state'] == 'active'
    if failure == 'revoked_before_main':
        assert len(f.sent) == 1
    if failure == 'revoked_at_txb':
        assert len(f.sent) == 2


@pytest.mark.parametrize('revision,source,query_type,accepted', [
    ('query_logs@1', 'loki', 'loki.logs.v1', True),
    ('query_logs@2', 'loki', 'loki.logs.v1', True),
    ('query_logs@3', 'loki', 'loki.logs.v1', False),
    ('query_metrics@2', 'prometheus', 'prometheus.metric.v1', False),
    ('query_metrics@1', 'prometheus', 'prometheus.metric.v1', True),
    ('query_logs@2', 'prometheus', 'prometheus.metric.v1', False),
])
def test_evidence_source_uses_exact_supported_revision(evidence, revision, source, query_type, accepted):
    acquisition = replace(evidence[4], tool_revision=revision, source=source)
    record(evidence, acquisition)
    fact = {**observed(evidence), 'query_type': query_type,
            'source': {'integration_id': 'controlled', 'integration_revision': 'r1', 'capability_version': 'v1'}}
    if accepted:
        record(evidence, acquisition, state='succeeded', fact=fact)
        assert read(evidence)['evidence_steps'][-1]['state'] == 'succeeded'
    else:
        with pytest.raises(EvidenceDecisionError, match='source mismatch'):
            record(evidence, acquisition, state='succeeded', fact=fact)
        assert read(evidence)['evidence_steps'][-1]['state'] == 'running'


def test_logs2_actual_160k_budget_is_atomic(tmp_path):
    f = observation_state(tmp_path, tools=('query_logs@1',))
    rollout(f)
    f.grant = f.issue(('query_logs@2',))
    f.logs_call = lambda: f.call('query_logs', tool_version=2)
    before = len(rows(f, 'tool_fact_payloads'))
    f.log_response = logs_envelope([log_line('x' * 800, ts=str((END_SECONDS - i) * 1_000_000_000))
                                    for i in range(20)])
    accepted = []
    for _ in range(12):
        status, value = callback(f)
        if status == 200:
            accepted.append(value['fact'])
        else:
            assert value['error']['code'] == 'budget_exhausted'
            break
    else:
        pytest.fail('160 KiB ceiling did not close')
    size = sum(len(canonical_json(fact)) for fact in accepted)
    assert 96 * 1024 < size <= 160 * 1024
    assert rows(f, 'tool_grants')[-1]['result_bytes_used'] == size
    assert observation_calls(f)[-1]['state'] == 'failed'
    assert len(rows(f, 'tool_fact_payloads')) == before + len(accepted)


@pytest.mark.parametrize('capability,revisions,accepted', [
    ('query_logs', ['query_logs@1'], True), ('query_logs', ['query_logs@2'], True),
    ('query_metrics', ['query_metrics@1'], True),
    ('query_logs', ['query_logs@1', 'query_logs@2'], False),
    ('query_logs', ['query_logs@2', 'query_logs@3'], False),
    ('query_logs', ['query_logs@3'], False), ('query_logs', ['query_logs@02'], False),
    ('query_metrics', ['query_metrics@2'], False),
    ('query_logs', ['query_logs@2', 'query_metrics@2'], False),
])
def test_registry_material_resolves_only_one_exact_supported_revision(tmp_path, capability, revisions, accepted):
    from apps.aiops_k8s_gateway.mcp_registry import MCPRegistryError
    f = observation_state(tmp_path)
    original = json.loads(rows(f, 'tool_grants')[-1]['provider_bindings_json'])
    frozen = {revision: original[revision.partition('@')[0] + '@1'] for revision in revisions}
    with f.state.database.connect() as conn:
        options = {'capability': capability, 'target': {'resource_type': f.scope.resource_type_revision,
                   'identity': dict(f.scope.identity)}, 'now': '2026-11-02T00:15:01Z'}
        if not accepted:
            with pytest.raises(MCPRegistryError) as error:
                f.mcp.observation_material_in(conn, frozen, **options)
            assert error.value.code == 'integration_unavailable'
        else:
            bindings, material = f.mcp.observation_material_in(conn, frozen, **options)
            assert material is None and bindings[capability] == original[capability + '@1']
            assert set(bindings) == ({'query_logs', 'query_metrics'} if capability == 'query_logs' else {'query_metrics'})


def test_logs2_sealed_failure_channel_keeps_fixed_code_without_delivery(tmp_path, monkeypatch):
    from test_gateway_observability_failure_envelopes import SENTINEL, reply
    from test_observability_source_record_chain import chain_state
    f = chain_state(tmp_path, monkeypatch)
    rollout(f)
    ctx = ToolContext('chat', 'chat-1', 'native-1', f.scope.actor_id,
                      f.scope.deployment_target_id, f.scope.binding_fingerprint)
    preparation = f.core.prepare_grant(principal=f.principal, scope=f.scope, context=ctx,
        issuing_input_id='logs2-wire', request_id='logs2-wire')
    with f.state.database.connect() as conn:
        f.grant = f.core.issue_grant_in(conn, preparation.phase_check, principal=f.principal, scope=f.scope,
            context_kind='chat', context_id='chat-1', native_id='native-1', issuing_input_id='logs2-wire',
            tools=('query_logs@2',), preparation=preparation, request_id='logs2-wire')
    assert f.grant is not None
    original = f.call
    f.call = lambda tool='query_logs': {**original(tool), 'tool_version': 2}
    reply(f, phase='main', codes=('query_cost_exceeded',))
    with pytest.raises(ToolAccessError) as error:
        f.record_invoke('query_logs')
    assert error.value.code == 'integration_unavailable' and error.value.gap == 'invalid_response'
    assert observation_calls(f)[-1]['tool_revision'] == 'query_logs@2'
    assert observation_calls(f)[-1]['state'] == 'failed'
    assert len(rows(f, 'tool_fact_payloads')) == 1 and rows(f, 'tool_grants')[-1]['result_bytes_used'] == 0
    assert len(f.mcp_calls) == len(rows(f, 'observability_read_phase_lookups')) == 2
    assert len(rows(f, 'observability_read_ownership')) == 1
    audits = rows(f, 'admin_audit')
    assert SENTINEL not in json.dumps(audits)
    assert not any(a['action'] == 'tool_call_pending' for a in audits)
    denied_audits = [json.loads(a['after_json']) for a in audits
                     if a['action'] in {'observability_read_denied', 'tool_call_denied'}]
    assert len(denied_audits) == 2
    assert all(a['diagnostic'] == {'stage': 'main_response_parse',
        'predicate': 'mcp_failure_query_cost_exceeded', 'field': 'errors'} for a in denied_audits)


def test_logs2_current_facts_consumer_keeps_accepted_revision(tmp_path):
    f = observation_state(tmp_path, tools=('query_logs@1',))
    rollout(f)
    f.grant = f.issue(('query_logs@2',))
    fact = f.invoke(f.call('query_logs', tool_version=2))['fact']
    accepted = f.facts([fact['fact_id']])
    assert [a['tool_revision'] for a in accepted] == ['query_logs@2']
    assert accepted[0]['fact'] == fact


def test_logs2_manual_consumers_keep_exact_revision_without_new_acquisition(tmp_path, monkeypatch):
    from test_gateway_investigation_action_gate import register_restart

    from apps.aiops_k8s_gateway.evidence_decisions import (
        action_requirements_in,
        evidence_target_in,
    )
    from apps.aiops_k8s_gateway.investigation_facts import (
        InvestigationFacts,
        InvestigationFactsError,
    )
    from apps.aiops_k8s_gateway.tool_facts import ToolFacts
    f = investigation_state(tmp_path, monkeypatch)
    status, value = callback(f)
    assert status == 200
    fact = value['fact']
    before = len(f.sent), rows(f, 'tool_grants')[-1]['result_bytes_used']
    reader = InvestigationFacts(f.state.database, authorization=f.state.authorization, clock=lambda: f.state.now[0])
    options = {'input_operation_id': 'logs-input', 'fact_ids': [fact['fact_id']], 'request_id': 'logs2-view'}
    response = reader.read(f.state.session(), f.env[3], **options)
    assert [item['tool_revision'] for item in response['facts']] == ['query_logs@2']
    assert response['facts'][0]['fact'] == fact
    assert response['fact_context']['references'][0]['origin_input_id'] == 'logs-input'
    with pytest.raises(InvestigationFactsError) as denied:
        reader.read(f.state.session('bob'), f.env[3], **options)
    assert denied.value.code == 'not_found'
    _, action = register_restart(f.state)
    steps = [step for step in read(f.env)['evidence_steps'] if step['source'] == 'loki']
    with f.state.database.connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        accepted = ToolFacts.accepted_evidence_in(conn, investigation_id=f.env[3], input_id='logs-input',
            fact_ids=[fact['fact_id']], now=f.state.now[0])
        requirement = action_requirements_in(conn, investigation_id=f.env[3], input_id='logs-input',
            action_reference=action, target=evidence_target_in(conn, f.env[3]), steps=steps, now=f.state.now[0])
    assert accepted[0]['tool_revision'] == 'query_logs@2' and accepted[0]['fact'] == fact
    assert requirement['fact_refs'] == [fact['fact_id']] and requirement['step_refs'] == [steps[0]['id']]
    assert requirement['fact_digests'][fact['fact_id']] == hashlib.sha256(canonical_json(fact)).hexdigest()
    # This selector supplies only Loki; the other action conditions must remain incomplete.
    assert requirement['status'] == 'incomplete'
    assert (len(f.sent), rows(f, 'tool_grants')[-1]['result_bytes_used']) == before


@pytest.mark.parametrize('change', ['registration', 'provider', 'authority'])
def test_logs2_accepted_evidence_rechecks_current_registration_provider_and_authority(tmp_path, monkeypatch, change):
    from apps.aiops_k8s_gateway.investigation_facts import (
        InvestigationFacts,
        InvestigationFactsError,
    )
    from apps.aiops_k8s_gateway.tool_facts import ToolFacts
    f = investigation_state(tmp_path, monkeypatch)
    status, value = callback(f)
    assert status == 200
    fact = value['fact']
    before = len(f.sent), rows(f, 'tool_grants')[-1]['result_bytes_used']
    if change == 'registration':
        current = f.tools.get('query_logs@2')
        f.tools.transition('query_logs@2', state='disabled', expected_seq=current['seq'],
                           **context(f.tools, 'logs2-current-disable'))
    elif change == 'provider':
        current = f.mcp.get('prom-test')
        f.mcp.update(current['id'], name='changed provider', endpoint=current['endpoint'], credential=None,
            capabilities=f.capabilities, scopes=current['scopes'], enabled=True, expected_revision=current['revision'],
            actor_id='admin', reason='controlled current revision change', request_id='logs2-provider-change')
    else:
        f.env[1].test_sources.revoke('test-source', expected_revision=1, session=f.state.session('admin'),
                                    reason='withdraw', request_id='logs2-source-withdraw')
    with f.state.database.connect() as conn:
        if change == 'authority':
            with pytest.raises(ResourceReadError):
                ToolFacts.accepted_evidence_in(conn, investigation_id=f.env[3], input_id='logs-input',
                    fact_ids=[fact['fact_id']], now=f.state.now[0])
        else:
            assert ToolFacts.accepted_evidence_in(conn, investigation_id=f.env[3], input_id='logs-input',
                fact_ids=[fact['fact_id']], now=f.state.now[0]) == []
    reader = InvestigationFacts(f.state.database, authorization=f.state.authorization, clock=lambda: f.state.now[0])
    options = {'input_operation_id': 'logs-input', 'fact_ids': [fact['fact_id']], 'request_id': 'logs2-recheck'}
    if change == 'authority':
        with pytest.raises(InvestigationFactsError, match='not_found'):
            reader.read(f.state.session(), f.env[3], **options)
    else:
        assert reader.read(f.state.session(), f.env[3], **options)['facts'] == []
    assert (len(f.sent), rows(f, 'tool_grants')[-1]['result_bytes_used']) == before
