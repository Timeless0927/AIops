"""Local candidate Interface with real authorization, Evidence and SQLite.

The official-producer case uses the real Gate. Isolated pagination cases inject
the public projection's decision; they do not establish action acquisition.
"""
import copy
import hashlib
import json
import sqlite3

import pytest

from aiops.contracts.dsh import canonical_json
from apps.aiops_k8s_gateway import gateway_db, evidence_decisions
from apps.aiops_k8s_gateway.dsh_investigations import DshInvestigations
from apps.aiops_k8s_gateway.investigation_candidates import CandidateError, register_action_in
from apps.aiops_k8s_gateway.investigation_routing import principal_in
from apps.aiops_k8s_gateway.resource_targets import ResourceTargets
from dsh_investigation_fixtures import ingest, query_count
from test_gateway_dsh_investigation_cutover import setup_evidence, receipt, step_rows, business_rows
from test_gateway_investigation_candidates import register_action, propose
from test_gateway_investigation_action_gate import gate_workflow, wiring, published_gate


def complete_gate(core):
    original = core.candidates.evidence_in
    def projection(conn, inv, *, now):
        result = copy.deepcopy(original(conn, inv, now=now))
        if result['judgment']:
            result['judgment']['evidence_gate_status'] = 'complete'
        for action in result['recommended_actions']:
            action['gate'] = {'status': 'complete', 'reasons': []}
        return result
    core.candidates.evidence_in = projection


def published(tmp_path, monkeypatch, *, multiple=False, gate=True):
    state, incidents, core, runtime = setup_evidence(tmp_path)
    registry, reference = register_action(state)
    incident, inv = ingest(incidents, monkeypatch)
    core.reconcile_due()
    propose(runtime, reference, extra={'summary': 'Second proposal'} if multiple else None)
    assert core.analysis(state.session(), inv, request_id='publish')['result_projected']
    actions = incidents.workbench(incident, team_ids=None, actor_capabilities=[])['recommended_actions']
    if gate:
        complete_gate(core)
    return state, incidents, core, runtime, registry, reference, incident, inv, actions


def page(state, core, after=0, limit=100):
    with state.database.connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        return core.list_candidates_in(conn, after, limit, state.now[0])


def candidate(state, core, inv, action):
    with state.database.connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        return core.candidate_in(conn, inv, action['id'], action['version'], now=state.now[0])


def deliver(incidents, *, fingerprint='signal-2', alertname='OtherDeploymentAlert', status='firing',
            occurrence='2026-10-26T00:00:00Z'):
    body = {'alerts': [dict(status=status, fingerprint=fingerprint, startsAt=occurrence,
        labels=dict(alertname=alertname, severity='warning', cluster='cluster-test', namespace='shop', deployment='checkout'))]}
    if status == 'resolved':
        body['alerts'][0]['endsAt'] = '2026-10-26T00:01:00Z'
    verified = incidents.test_sources.authenticate('test-source', json.dumps(body).encode(),
        {'Authorization': 'Bearer fake-dsh-investigation-only-secret'}, 'feed-fixture-ingress')
    return incidents.ingest_source(verified.signals, verified_ingress=verified,
                                   request_id=verified.request_id)['receipts'][0]['incident_id']


def test_real_gate_then_later_qualified_candidate_has_original_authority_and_no_io(gate_workflow):
    f = gate_workflow.start()
    state, core, runtime, reference, incident, inv = (
        f.state, f.core, f.runtime, f.action_reference, f.incident, f.investigation)
    before = step_rows(state, inv)
    with state.database.connect() as conn:
        commands = [tuple(r) for r in conn.execute('SELECT * FROM connector_commands ORDER BY rowid')]
    assert page(state, core)['items'] == []  # No RA exists before publication.
    action = published_gate(f)['recommended_actions'][0]
    assert action['gate']['status'] == 'complete'
    actions = [action]
    qualified = page(state, core)
    selected = qualified['items'][0]['candidate']
    assert selected == candidate(state, core, inv, actions[0])
    with state.database.connect() as conn:
        principal = principal_in(conn, inv)
        target = ResourceTargets.read_in(conn, state.target_id)
    assert selected['investigation_id'] == inv and selected['incident_id'] == incident
    assert selected['origin'] == 'alert' and selected['cycle_id'] == 1
    assert selected['input_id'] == receipt(state, inv)['input_id']
    assert selected['action_reference'] == reference and selected['version'] == 1 and not selected['stale']
    assert selected['gate_status'] == 'complete' and selected['gate_revision'] == 1
    for key in ('principal_id', 'proof_ref', 'source_id', 'auth_revision'):
        assert selected[key] == principal[key]
    assert selected['trigger'] == dict(event_id=principal['trigger_event_id'], alertname='DeploymentUnavailable',
        fingerprint='signal-1', occurrence=principal['started_at'])
    assert selected['target_id'] == state.target_id and selected['resource_type_revision'] == 'k8s.deployment@1'
    assert selected['binding_id'] == state.binding_id and selected['binding_revision'] == target['binding_revision']
    assert selected['environment'] == target['environment'] and len(selected['binding_fingerprint']) == 64
    assert selected['anchor'] == {'metadata': {'uid': 'uid-checkout'}}
    assert selected['anchor_reference']['step_id'] in selected['evidence_step_ids']
    assert selected['anchor_reference']['fact_refs'] and len(selected['evidence_revision']) == 64
    assert selected['expires_at'] > state.now[0] and selected['registration_seq'] == 3
    assert page(state, core, qualified['next_after_event_id'])['items'] == []
    assert step_rows(state, inv) == before and query_count(state) == 3 and len(runtime.inputs) == 1
    with state.database.connect() as conn:
        assert conn.execute('SELECT count(*) FROM remediation_policy_approvals').fetchone()[0] == 0
        assert [tuple(r) for r in conn.execute('SELECT * FROM connector_commands ORDER BY rowid')] == commands


def test_same_time_multi_action_global_pagination_and_new_version_are_not_lost(tmp_path, monkeypatch):
    state, incidents, core, runtime, _, reference, _, inv, actions = published(tmp_path, monkeypatch, multiple=True)
    first = page(state, core, limit=1)
    second = page(state, core, first['next_after_event_id'], limit=1)
    assert first['has_more'] and not second['has_more']
    items = first['items'] + second['items']
    assert {i['id'] for i in items} == {a['id'] for a in actions}
    assert len({i['created_at'] for i in items}) == 1
    assert [i['event_id'] for i in items] == [1, 2]
    cursor = second['next_after_event_id']
    # An isolated retained RA version fixture exercises the versioned Interface;
    # the current model producer creates a fresh action ID at version 1.
    action = actions[0]
    input_id = receipt(state, inv)['input_id']
    with state.database.connect() as conn:
        conn.execute('UPDATE recommended_actions SET stale=1 WHERE id=? AND version=1', (action['id'],))
        columns = [r[1] for r in conn.execute('PRAGMA table_info(recommended_actions)')]
        values = dict(conn.execute('SELECT * FROM recommended_actions WHERE id=?', (action['id'],)).fetchone())
        values.update(version=2, stale=0)
        conn.execute(f"INSERT INTO recommended_actions ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})",
                     [values[c] for c in columns])
        register_action_in(conn, investigation_id=inv, input_id=input_id,
                           action={**action, 'version': 2}, created_at=items[0]['created_at'])
    changed = page(state, core, cursor)
    assert {(i['id'], i['version'], i['state']) for i in changed['items']} == {
        (action['id'], 1, 'invalidated'), (action['id'], 2, 'eligible')}
    cursor = changed['next_after_event_id']
    # A second Investigation has overlapping local event IDs; feed IDs stay global.
    other_incident = deliver(incidents)
    other = incidents.workbench(other_incident, team_ids=None, actor_capabilities=[])['investigation']['id']
    assert other != inv
    core.reconcile_due()
    view = next(v for v in runtime.views.values() if v['input_operation_id'] != receipt(state, inv)['input_id'])
    answer = json.loads(view['result']['text'])
    answer['recommendations'][0]['action_reference'] = reference
    view['result']['text'] = json.dumps(answer)
    core.analysis(state.session(), other, request_id='other-result')
    other_page = page(state, core, cursor, 1)
    assert other_page['items'][0]['investigation_id'] == other
    assert other_page['items'][0]['event_id'] > cursor
    assert page(state, core, other_page['next_after_event_id'])['items'] == []


@pytest.mark.parametrize('cause', ['expiry', 'source', 'binding', 'environment', 'retired', 'registration', 'round', 'cycle'])
@pytest.mark.parametrize('consume_first', [False, True])
def test_current_revalidation_and_cursor_past_item_emit_one_invalidation(tmp_path, monkeypatch, cause, consume_first):
    state, incidents, core, runtime, registry, reference, incident, inv, actions = published(tmp_path, monkeypatch)
    cursor = page(state, core)['next_after_event_id']
    before = step_rows(state, inv)
    if cause == 'expiry':
        state.now[0] += 301
    elif cause == 'source':
        incidents.test_sources.revoke('test-source', expected_revision=1, session=state.session('admin'),
                                     reason='withdraw source', request_id='revoke')
    elif cause == 'registration':
        session = state.session('admin')
        state.now[0] += 1
        state.sessions.mark_fresh(session.token)
        registry.transition(reference['action_revision'], state='disabled', expected_seq=3,
                            session=session, reason='disable', request_id='disable')
    elif cause == 'round':
        incidents.reinvestigate(incident, session=state.session(), idempotency_key='explicit-new-round')
    else:
        with state.database.connect() as conn:
            if cause == 'binding':
                conn.execute('UPDATE resource_bindings SET revision=revision+1 WHERE id=?', (state.binding_id,))
            elif cause == 'environment':
                conn.execute("UPDATE clusters SET environment=CASE environment WHEN 'prod' THEN 'test' ELSE 'prod' END WHERE cluster_id='cluster-test'")
            elif cause == 'cycle':
                conn.execute('UPDATE incidents SET cycle_id=cycle_id+1 WHERE id=?', (incident,))
            else:
                conn.execute('UPDATE deployment_targets SET retired_at=? WHERE id=?', (state.now[0], state.target_id))
    if consume_first:
        assert candidate(state, core, inv, actions[0]) is None
    invalidated = page(state, core, cursor)
    assert [i['state'] for i in invalidated['items']] == ['invalidated']
    assert invalidated['items'][0]['candidate'] is None
    assert candidate(state, core, inv, actions[0]) is None
    assert page(state, core, invalidated['next_after_event_id'])['items'] == []
    assert step_rows(state, inv) == before and query_count(state) == 2 and len(runtime.inputs) == 1


def test_user_input_and_user_round_on_alert_incident_do_not_inherit_alert_authority(tmp_path, monkeypatch):
    state, incidents, core, runtime, _, reference, incident, inv, actions = published(tmp_path, monkeypatch)
    cursor = page(state, core)['next_after_event_id']
    view = core.analysis(state.session(), inv, request_id='cursor')
    core.submit_input(state.session(), inv, dict(action='continue', content='Explain', idempotency_key='user',
        expected_cursor=view['cursor']), request_id='user-input')
    propose(runtime, reference)
    core.analysis(state.session(), inv, request_id='user-result')
    changes = page(state, core, cursor)['items']
    assert {i['state'] for i in changes} == {'invalidated', 'unavailable'}
    assert candidate(state, core, inv, actions[0]) is None
    new = incidents.reinvestigate(incident, session=state.session(), idempotency_key='user-round')
    core.submit_input(state.session(), new['id'], dict(action='confirm_query', content='Inspect',
        idempotency_key='confirm', expected_cursor=None), request_id='confirm')
    view = next(v for v in runtime.views.values() if v['native_id'] != next(iter(runtime.views)))
    answer = json.loads(view['result']['text'])
    answer['recommendations'][0]['action_reference'] = reference
    view['result']['text'] = json.dumps(answer)
    core.analysis(state.session(), new['id'], request_id='new-result')
    new_items = [i for i in page(state, core)['items'] if i['investigation_id'] == new['id']]
    assert new_items and all(i['state'] == 'unavailable' and i['reason'] == 'not_alert_principal' for i in new_items)


def test_authenticated_recovery_and_reopen_never_reuse_original_cycle_candidate(tmp_path, monkeypatch):
    state, incidents, core, runtime, _, _, incident, inv, actions = published(tmp_path, monkeypatch)
    cursor = page(state, core)['next_after_event_id']
    assert deliver(incidents, fingerprint='signal-1', alertname='DeploymentUnavailable', status='resolved') == incident
    state.now[0] += 300
    assert incidents.workbench(incident, team_ids=None, actor_capabilities=[])['incident']['status'] == 'resolved'
    assert deliver(incidents, fingerprint='signal-1', alertname='DeploymentUnavailable',
                   occurrence='2026-10-26T00:10:00Z') == incident
    with state.database.connect() as conn:
        assert conn.execute('SELECT cycle_id FROM incidents WHERE id=?', (incident,)).fetchone()[0] == 2
    assert candidate(state, core, inv, actions[0]) is None
    changes = page(state, core, cursor)
    assert [i['state'] for i in changes['items']] == ['invalidated']
    assert page(state, core, changes['next_after_event_id'])['items'] == []
    assert query_count(state) == 2 and len(runtime.inputs) == 1


@pytest.mark.parametrize('change', ['stale', 'gate', 'judgment', 'reference', 'hash', 'step', 'observation', 'refs'])
def test_consumer_revalidates_current_evidence_and_reference_without_waiting_for_feed(tmp_path, monkeypatch, change):
    state, _, core, _, _, _, _, inv, actions = published(tmp_path, monkeypatch)
    cursor = page(state, core)['next_after_event_id']
    original = core.candidates.evidence_in
    def changed(conn, investigation_id, *, now):
        result = original(conn, investigation_id, now=now)
        action, step = result['recommended_actions'][0], result['evidence_steps'][0]
        if change == 'stale':
            action['stale'] = True
        elif change == 'gate':
            action['gate']['status'] = 'incomplete'
        elif change == 'judgment':
            result['judgment']['valid'] = False
        elif change == 'reference':
            action['action_reference']['arguments'] = {'execute': True}
        elif change == 'hash':
            action['hash'] = '0' * 64
        elif change == 'step':
            step['state'] = 'partial'
        elif change == 'observation':
            step['observed_at'] = None
        else:
            step['evidence_references'] = []
        return result
    core.candidates.evidence_in = changed
    assert candidate(state, core, inv, actions[0]) is None
    changes = page(state, core, cursor)
    assert [i['state'] for i in changes['items']] == ['invalidated']
    assert page(state, core, changes['next_after_event_id'])['items'] == []


def test_feed_savepoint_rolls_back_even_when_caller_catches_failure_then_retry_is_exact(tmp_path, monkeypatch):
    state, _, core, runtime, _, _, _, inv, _ = published(tmp_path, monkeypatch, multiple=True)
    with state.database.connect() as conn:
        conn.execute("""CREATE TRIGGER reject_second_candidate BEFORE INSERT ON investigation_candidate_changes
            WHEN (SELECT count(*) FROM investigation_candidate_changes)>0
            BEGIN SELECT RAISE(ABORT,'candidate feed unavailable'); END""")
        conn.execute('BEGIN IMMEDIATE')
        with pytest.raises(sqlite3.IntegrityError, match='candidate feed unavailable'):
            core.list_candidates_in(conn, 0, 100, state.now[0])
        assert conn.execute('SELECT count(*) FROM investigation_candidate_changes').fetchone()[0] == 0
        assert conn.execute('SELECT max(gate_revision) FROM investigation_action_candidates').fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM investigation_events WHERE event_type='candidate.changed'").fetchone()[0] == 0
        conn.execute('DROP TRIGGER reject_second_candidate')
    assert len(page(state, core)['items']) == 2
    assert query_count(state) == 2 and len(runtime.inputs) == 1 and len(step_rows(state, inv)) == 2


def test_ra_publication_and_candidate_registration_are_one_transaction(tmp_path, monkeypatch):
    state, incidents, core, runtime = setup_evidence(tmp_path)
    _, reference = register_action(state)
    _, inv = ingest(incidents, monkeypatch)
    core.reconcile_due()
    propose(runtime, reference)
    before = step_rows(state, inv)
    with state.database.connect() as conn:
        conn.execute("CREATE TRIGGER reject_candidate BEFORE INSERT ON investigation_action_candidates BEGIN SELECT RAISE(ABORT,'candidate registration'); END")
    with pytest.raises(sqlite3.IntegrityError, match='candidate registration'):
        core.analysis(state.session(), inv, request_id='failed-publication')
    with state.database.connect() as conn:
        assert conn.execute('SELECT count(*) FROM recommended_actions').fetchone()[0] == 0
        assert conn.execute('SELECT count(*) FROM investigation_judgments').fetchone()[0] == 0
        assert receipt(state, inv)['projected'] == 0
        conn.execute('DROP TRIGGER reject_candidate')
    assert core.analysis(state.session(), inv, request_id='retry')['result_projected']
    assert page(state, core)['items'][0]['state'] == 'unavailable'
    assert step_rows(state, inv) == before and query_count(state) == 2 and len(runtime.inputs) == 1


@pytest.mark.parametrize('fail_first', [False, True])
def test_real92_predecessor93_backfill_rollback_and_reopen_preserve_history(tmp_path, monkeypatch, fail_first):
    # Minimal historical projection of 577619d's public v2 producer: one
    # published input, two referenced RAs and null guidance. Volatile IDs are
    # normalized; acquisition payloads are outside migration93's input. This
    # fixture establishes backfill/history behavior, never Gate eligibility.
    through93 = {v: sql for v, sql in gateway_db._MIGRATIONS.items() if v <= 93}
    monkeypatch.setattr(gateway_db, '_MIGRATIONS', through93)
    with monkeypatch.context() as prior:
        prior.setattr(gateway_db, '_MIGRATIONS', {v: sql for v, sql in through93.items() if v <= 92})
        state, incidents, _, runtime = setup_evidence(tmp_path)
        _, inv = ingest(incidents, monkeypatch)
        input_id = 'historical92-input'
        reference = {'action_revision': 'x1_restart@1', 'arguments': {}}
        with state.database.connect() as conn:
            conn.execute("""INSERT INTO dsh_investigation_inputs
                (input_id,investigation_id,idempotency_key,request_hash,actor_id,action,admission,
                 process_epoch,created_at,capacity_class,projected,publication,
                 expected_result_schema,evidence_generation,producer_digest)
                VALUES (?,?,'automatic:first',?,'system:alert_automation','start','submitted',
                        'gateway-epoch-1',?,'alert',1,'published','investigation.v2','gateway_attempt_v1',
                        'd00ad9ca18c39bf79cd82ca36ea34b98a9f2262294462e319ac99942be92e73c')""",
                (input_id, inv, '8e39a32b137f311654c7b3f2dcb876655cdc69d1cd240c1db6f105f4986c655c', state.now[0]))
            target = evidence_decisions.evidence_target_in(conn, inv)
            for index, action_reference in enumerate((reference, reference, None), 1):
                frozen = dict(summary=f'Historical proposal {index}', change_intent='controlled_restart',
                    target=target, evidence_step_ids=[], safeguards=['Explicit approval'],
                    action_reference=action_reference)
                conn.execute("""INSERT INTO recommended_actions
                    (id,investigation_id,version,summary,change_intent,target_json,evidence_step_ids_json,
                     safeguards_json,gate_status,gate_reasons_json,action_hash,created_at,action_reference_json)
                    VALUES (?,?,1,?,'controlled_restart',?,'[]',?,'incomplete',?,?,?,?)""",
                    (f'{input_id}:action:{index}', inv, frozen['summary'], canonical_json(target).decode(),
                     canonical_json(frozen['safeguards']).decode(), '["Missing three-source Evidence"]',
                     hashlib.sha256(canonical_json(frozen)).hexdigest(), state.now[0],
                     canonical_json(action_reference).decode() if action_reference is not None else None))
            before = business_rows(conn)
            schema = [tuple(r) for r in conn.execute('SELECT type,name,sql FROM sqlite_schema ORDER BY name')]
            versions = [r[0] for r in conn.execute('SELECT version FROM schema_migrations ORDER BY version')]
            assert conn.execute('SELECT max(version) FROM schema_migrations').fetchone()[0] == 92
            assert conn.execute("SELECT count(*) FROM sqlite_schema WHERE name IN "
                "('investigation_action_candidates','investigation_action_preflights')").fetchone()[0] == 0
            assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
    if fail_first:
        with monkeypatch.context() as broken:
            broken.setitem(gateway_db._MIGRATIONS, 93, gateway_db._MIGRATIONS[93] + '\nINVALID CANDIDATE MIGRATION;')
            with pytest.raises(sqlite3.Error):
                state.database.connect()
        with sqlite3.connect(state.database.db_path) as conn:
            assert list(conn.execute('SELECT type,name,sql FROM sqlite_schema ORDER BY name')) == schema
            assert business_rows(conn) == before
            assert [r[0] for r in conn.execute('SELECT version FROM schema_migrations ORDER BY version')] == versions
    for database in (state.database, gateway_db.GatewayDatabase(state.database.db_path),
                     gateway_db.GatewayDatabase(state.database.db_path)):
        with database.connect() as conn:
            assert business_rows(conn) == before
            assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
            assert [r[0] for r in conn.execute('SELECT version FROM schema_migrations ORDER BY version')] == versions + [93]
            actual = [tuple(r) for r in conn.execute("""SELECT action_id,input_id,action_hash,action_reference_json,
                gate_revision,state FROM investigation_action_candidates ORDER BY action_id""")]
            expected = [(r['id'], input_id, r['action_hash'], r['action_reference_json'], 0, None)
                for r in conn.execute('SELECT * FROM recommended_actions WHERE action_reference_json IS NOT NULL ORDER BY id')]
            assert len(actual) == 2 and actual == expected
            assert conn.execute('SELECT count(*) FROM investigation_candidate_changes').fetchone()[0] == 0
            assert conn.execute("SELECT count(*) FROM sqlite_schema WHERE name='investigation_action_preflights'").fetchone()[0] == 0
    assert query_count(state) == 0 and runtime.inputs == []


def test_candidate_requests_require_transaction_and_bounded_valid_cursor(tmp_path, monkeypatch):
    state, _, core, _, _, _, _, inv, actions = published(tmp_path, monkeypatch)
    with state.database.connect() as conn:
        with pytest.raises(CandidateError, match='transaction_required'):
            core.candidate_in(conn, inv, actions[0]['id'], 1, now=state.now[0])
        conn.execute('BEGIN IMMEDIATE')
        for after, limit, now in [(-1, 1, 1), (True, 1, 1), (0, 0, 1), (0, 101, 1), (0, 1, float('nan'))]:
            with pytest.raises(CandidateError, match='invalid_request'):
                core.list_candidates_in(conn, after, limit, now)
        with pytest.raises(CandidateError, match='invalid_cursor'):
            core.list_candidates_in(conn, 1, 1, state.now[0])
        assert core.candidate_in(conn, inv, 'absent', 1, now=state.now[0]) is None
