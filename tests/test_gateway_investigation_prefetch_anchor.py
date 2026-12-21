"""Investigation prefetch must bootstrap its own new tool session, without I/O."""
import itertools
import json

import pytest
from dsh_gateway_fixtures import deployment
from dsh_investigation_fixtures import ingest
from observability_read_fixtures import (
    ANCHOR,
    logs_envelope,
    metric_envelope,
    owner_envelope,
    register_observations,
    signed_source,
)
from test_gateway_dsh_investigation_tools import wiring  # noqa: F401
from tool_access_fixtures import rows

from apps.aiops_k8s_gateway.chat_sessions import ChatSessions
from apps.aiops_k8s_gateway.dsh_investigations import DshInvestigations
from apps.aiops_k8s_gateway.gateway_audit import GatewayAudit
from apps.aiops_k8s_gateway.investigation_evidence import InvestigationEvidenceSink
from apps.aiops_k8s_gateway.observability_reads import ObservabilityReads
from apps.aiops_k8s_gateway.tool_access import ToolAccess, ToolAccessError, ToolLimits


@pytest.fixture
def prefetch_scene(wiring, tmp_path):  # noqa: F811 - imported pytest fixture
    f, state = wiring, wiring.state
    state.now[0] = 1793578501
    state.enrollments.heartbeat('connector-test-secret', 'connector-test', 'cluster-test',
        status='online', failure_summary='', request_id='fixture-heartbeat')
    f.read_data = deployment()
    f.read_data['metadata']['creationTimestamp'] = ANCHOR
    scope = state.authorization.authorize_resource_read(state.session(), state.target_id,
                                                       request_id='source-fixture')
    source = signed_source(tmp_path, database=state.database, scope=scope,
                           anchor={'metadata': {'uid': 'uid-checkout'}})
    source.now = state.now
    register_observations(state, source.registry)
    f.observation_sends = []

    def transport(_source, request):
        f.observation_sends.append(request)
        envelope = owner_envelope() if request['phase'] == 'ownership' else (
            logs_envelope() if request['capability'] == 'query_logs' else metric_envelope())
        source.responses[request['phase']] = json.loads(json.dumps(envelope).replace('api', 'checkout'))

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
    return f


def start_input(f, monkeypatch, principal='user', *, cursor=None, key='first'):
    if not hasattr(f, 'investigation'):
        f.incident, f.investigation = ingest(f.incidents, monkeypatch)
    if principal == 'alert':
        assert f.core.reconcile_due() == 1
    else:
        if not hasattr(f, 'user_session'):
            f.user_session = f.state.session()
        f.core.submit_input(f.user_session, f.investigation, {'action': 'confirm_query',
            'idempotency_key': key, 'content': '核对本目标指标与日志', 'expected_cursor': cursor}, request_id=key)
    assert f.runtime.inputs
    return f.runtime.inputs[-1]


@pytest.mark.parametrize('tool', ['query_metrics', 'query_logs'])
@pytest.mark.parametrize('principal', ['alert', 'user'])
def test_same_input_prefetch_allows_observation_without_model_deployment_call(prefetch_scene, monkeypatch, tool, principal):
    f = prefetch_scene
    outcomes = []
    callback_errors = []

    def observe(native, payload, grant):
        # The real input owner has already committed a complete successful prefetch.
        steps = rows(f, 'evidence_steps')
        prefetch = next(step for step in steps if step['id'] == 'prefetch:' + payload['operation_id'])
        assert prefetch['state'] == 'succeeded'
        fact = payload['facts'][0]
        assert fact['data']['uid'] == 'uid-checkout' and fact['data']['created_at'] == ANCHOR
        assert fact['data']['resource_version']
        assert fact['deployment_target_id'] == f.state.target_id
        assert json.loads(prefetch['evidence_references_json']) == [fact['fact_id']]
        assert len([s for s in rows(f, 'tool_sessions') if s['context_kind'] == 'investigation']) == 1
        assert not rows(f, 'tool_calls')
        try:
            result = f.tools.invoke({'capability': grant['capability'], 'native_id': native,
                'input_operation_id': payload['operation_id'], 'request_id': 'a' * 32, 'tool_call_id': tool,
                'tool': tool, 'tool_version': 1, 'arguments': {'end': '2026-11-01T12:00:00Z', 'window': '1h',
                    **({'metric': 'pod_ready'} if tool == 'query_metrics' else {})}},
                transport_key_id='fixture-callback', transport_epoch=f.runtime.epoch, http_request_id=tool)
            outcomes.append(result['status'])
        except ToolAccessError as exc:
            outcomes.append((exc.code, exc.gap))

    def callback(*args):
        try:
            observe(*args)
        except Exception as exc:  # noqa: BLE001 - expose callback assertions outside dispatch
            callback_errors.append(repr(exc))

    f.runtime.on_submit = callback
    payload = start_input(f, monkeypatch, principal)
    assert not callback_errors, callback_errors
    assert outcomes == ['fetched'], f'complete same-input prefetch did not bootstrap the new session: {outcomes}'
    assert [r['tool_revision'] for r in rows(f, 'tool_calls')] == [tool + '@1']
    anchor = next(r for r in rows(f, 'tool_session_anchors') if r['source_input_id'] == payload['operation_id'])
    assert anchor['source_tool_call_id'] is None
    assert anchor['source_fact_id'] == payload['facts'][0]['fact_id']
    assert anchor['source_command_ref'] == payload['facts'][0]['command_ref']
    assert anchor['deployment_created_at'] == ANCHOR


@pytest.mark.parametrize('identity', ['missing_created', 'invalid_created', 'empty_uid', 'empty_rv'])
def test_incomplete_identity_cannot_bootstrap(prefetch_scene, monkeypatch, identity):
    f = prefetch_scene
    if identity == 'missing_created':
        del f.read_data['metadata']['creationTimestamp']
    elif identity == 'invalid_created':
        f.read_data['metadata']['creationTimestamp'] = 'not-an-instant'
    elif identity == 'empty_uid':
        f.read_data['metadata']['uid'] = ''
    else:
        f.read_data['metadata']['resourceVersion'] = ''
    f.incident, f.investigation = ingest(f.incidents, monkeypatch)
    # A malformed fact may be rejected by ResourceReads before dispatch; a
    # valid status without creation time remains useful but cannot pin identity.
    from apps.aiops_k8s_gateway.dsh_investigations import DshInvestigationError
    try:
        start_input(f, monkeypatch)
    except DshInvestigationError:
        pass
    assert not rows(f, 'tool_session_anchors') and not f.observation_sends


@pytest.mark.parametrize('failure', ['expired', 'revoked'])
def test_prefetch_delivery_rechecks_freshness_and_live_user(prefetch_scene, monkeypatch, failure):
    f = prefetch_scene
    finish = f.state.finish_read
    changed = []

    def external_read(command, **kwargs):
        result = finish(command, **kwargs)
        if not changed and any(s['state'] == 'succeeded' and s['id'].startswith('prefetch:')
                               for s in rows(f, 'evidence_steps')):
            changed.append(failure)
            if failure == 'expired':
                f.state.now[0] += 301
                f.state.enrollments.heartbeat('connector-test-secret', 'connector-test', 'cluster-test',
                    status='online', failure_summary='', request_id='fixture-fresh-heartbeat')
            else:
                f.state.identities.mutate(collection='team-memberships', target_id=f.state.membership_id,
                    payload={'active': False}, actor_id='setup', reason='fixture revocation',
                    action='deactivate', request_id='revoke-input-reader')
        return result

    monkeypatch.setattr(f.state, 'finish_read', external_read)
    from apps.aiops_k8s_gateway.dsh_investigations import DshInvestigationError
    try:
        start_input(f, monkeypatch)
    except DshInvestigationError:
        pass
    assert changed == [failure]
    assert not rows(f, 'tool_session_anchors') and not f.observation_sends


def test_new_input_cannot_backfill_an_old_unanchored_session(prefetch_scene, monkeypatch):
    f = prefetch_scene
    del f.read_data['metadata']['creationTimestamp']
    first = start_input(f, monkeypatch)
    view = f.core.analysis(f.user_session, f.investigation, request_id='publish-first')
    assert view['result_projected'] and not rows(f, 'tool_session_anchors')
    f.read_data['metadata']['creationTimestamp'] = ANCHOR
    second = start_input(f, monkeypatch, cursor=view['cursor'], key='second')
    assert second['operation_id'] != first['operation_id']
    assert second['facts'][0]['data']['created_at'] == ANCHOR
    assert not rows(f, 'tool_session_anchors')
    assert len([s for s in rows(f, 'tool_sessions') if s['context_kind'] == 'investigation']) == 1


def test_new_prefetch_uid_conflict_commits_revocation_without_runtime_submit(prefetch_scene, monkeypatch):
    from apps.aiops_k8s_gateway.dsh_investigations import DshInvestigationError
    f = prefetch_scene
    start_input(f, monkeypatch)
    original = rows(f, 'tool_session_anchors')
    assert len(original) == 1
    view = f.core.analysis(f.user_session, f.investigation, request_id='publish-first')
    f.read_data['metadata']['uid'] = 'replacement-deployment-uid'
    f.read_data['metadata']['creationTimestamp'] = '2026-11-01T10:00:00Z'
    with pytest.raises(DshInvestigationError) as denied:
        start_input(f, monkeypatch, cursor=view['cursor'], key='replacement')
    assert denied.value.code == 'scope_changed'
    assert len(f.runtime.inputs) == 1  # The new input was rejected before submit.
    session = next(s for s in rows(f, 'tool_sessions') if s['context_kind'] == 'investigation')
    assert session['state'] == 'revoked' and session['revoke_reason'] == 'scope_changed'
    assert all(g['state'] == 'revoked' for g in rows(f, 'tool_grants') if g['tool_session_id'] == session['id'])
    assert rows(f, 'tool_session_anchors') == original
