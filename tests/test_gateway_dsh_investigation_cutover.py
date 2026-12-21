"""E producer and immutable cutover through public owners and isolated SQLite."""
import hashlib
import json
import sqlite3

import pytest

from aiops.contracts.dsh import canonical_json
from aiops.contracts.dsh_investigation import (
    EVIDENCE_GENERATION, EXPECTED_RESULT_SCHEMA, PRODUCER_DIGEST, LEGACY_OUTPUT_INSTRUCTION,
)
from apps.aiops_k8s_gateway import gateway_db
from apps.aiops_k8s_gateway.dsh_investigations import DshInvestigations, DshInvestigationError
from apps.aiops_k8s_gateway.investigation_evidence import InvestigationEvidenceSink
from apps.aiops_k8s_gateway.resource_reads import ResourceReads
from apps.aiops_k8s_gateway.incident import IncidentError
from dsh_investigation_fixtures import setup as original_setup, ingest, query_count, current_view, Runtime


def setup_evidence(tmp_path, **kwargs):
    state, incidents, core, runtime = original_setup(tmp_path, **kwargs)
    state.reads = ResourceReads(state.database, state.authorization, state.commands, clock=lambda: state.now[0],
        wait_for_result=state.finish_read, acquisition_sink=InvestigationEvidenceSink(DshInvestigations.evidence_context_in))
    core.reads = state.reads
    return state, incidents, core, runtime


def receipt(state, inv):
    with state.database.connect() as conn:
        return dict(conn.execute("SELECT * FROM dsh_investigation_inputs WHERE investigation_id=? ORDER BY rowid DESC LIMIT 1", (inv,)).fetchone())


def step_rows(state, inv):
    with state.database.connect() as conn:
        return [tuple(row) for row in conn.execute("SELECT * FROM evidence_steps WHERE investigation_id=? ORDER BY sequence", (inv,))]


def business_rows(conn):
    return {table: [tuple(row) for row in conn.execute(f'SELECT * FROM {table} ORDER BY rowid')]
        for table in ('investigations','dsh_investigations','dsh_investigation_inputs','dsh_input_cutovers',
                      'dsh_input_cutover_members','investigation_events','evidence_steps','recommended_actions',
                      'investigation_judgments','notification_requests','diagnosis_requests')}


def test_producer_records_fact_and_step_before_model_and_reuses_without_refresh(tmp_path, monkeypatch):
    state, incidents, core, runtime = setup_evidence(tmp_path)
    incident, inv = ingest(incidents, monkeypatch)
    def before_submit():
        row = receipt(state, inv)
        assert (row['expected_result_schema'], row['evidence_generation'], row['producer_digest']) == (
            EXPECTED_RESULT_SCHEMA, EVIDENCE_GENERATION, PRODUCER_DIGEST)
        assert len(json.loads(row['fact_json'])) == len(json.loads(row['evidence_refs_json'])) == 1
        assert step_rows(state, inv)[0][6] == 'succeeded'
    runtime.before_submit = before_submit
    assert core.reconcile_due() == 1
    original = step_rows(state, inv)
    first = core.analysis(state.session(), inv, request_id='first')
    assert first['result_projected'] and first['latest_submission']['publication'] == 'published'
    assert step_rows(state, inv) == original
    state.now[0] += 5
    core.submit_input(state.session(), inv, dict(action='continue', idempotency_key='reuse', content='解释快照',
        expected_cursor=first['cursor']), request_id='reuse')
    assert core.analysis(state.session(), inv, request_id='second')['result_projected']
    assert step_rows(state, inv) == original and len(runtime.inputs) == 2 and query_count(state) == 1


def old_input(tmp_path, monkeypatch, *, admission='submitted', proven=True, projected=0, error=None):
    with monkeypatch.context() as before89:
        before89.delitem(gateway_db._MIGRATIONS, 89)
        before89.delitem(gateway_db._MIGRATIONS, 92)
        before89.delitem(gateway_db._MIGRATIONS, 93)
        state, incidents, core, runtime = original_setup(tmp_path, runtime=Runtime(result_schema="investigation.v1"))
        incident, inv = ingest(incidents, monkeypatch)
        target_scope = state.authorization.authorize_alert_read(inv, request_id='old-prefetch')
        fact = state.reads.read_deployment_status(target_scope, 'old-prefetch')
        with state.database.connect() as conn:
            native = conn.execute('SELECT native_id FROM dsh_investigations WHERE investigation_id=?', (inv,)).fetchone()[0]
            outbound = dict(operation_id='old-input', action='start', capacity_class='alert', purpose='investigation',
                content=(LEGACY_OUTPUT_INSTRUCTION if proven else 'Unproven producer. ')+ '旧告警', facts=[fact],
                expected_cursor=None, runtime_epoch=runtime.epoch, profile_digest=runtime.digest, model_revision=runtime.revision)
            conn.execute("""INSERT INTO dsh_investigation_inputs
                (input_id,investigation_id,idempotency_key,request_hash,actor_id,action,admission,process_epoch,created_at,
                 input_json,fact_json,capacity_class,runtime_epoch,model_revision,profile_digest,projected,error_code)
                VALUES ('old-input',?,'old-key',?,'system:alert_automation','start',?,'dead-process',?,?,?,?,?,?,?,?,?)""",
                (inv,'a'*64,admission,state.now[0],canonical_json({'runtime_input':outbound}).decode(),canonical_json([fact]).decode(),
                 'alert',runtime.epoch,runtime.revision,runtime.digest,projected,error))
            conn.execute("UPDATE dsh_investigations SET execution=?,profile_digest=?,error_code=? WHERE investigation_id=?",
                ('completed' if projected else 'failed' if error else 'unknown',runtime.digest,error,inv))
            conn.execute("UPDATE investigations SET status=? WHERE id=?", ('completed' if projected else 'failed',inv))
            if projected:
                from apps.aiops_k8s_gateway.investigation_results import record_result_in
                observed = state.now[0]
                record_result_in(conn, dict(request_id='old-input',incident_id=incident,investigation_id=inv,
                    provider_revision=runtime.revision,status='partial',diagnosis={'summary':'原已发布判断'},
                    evidence_steps=[dict(id='old-step',purpose='历史取证',source='k8s',state='succeeded',
                        scope={key:getattr(target_scope,key) for key in ('cluster_id','namespace','workload_kind','workload_name')},
                        result='历史已接受事实',impact='原始影响',evidence_references=[fact['fact_id']],missing_guidance=None,
                        observed_at=observed,expires_at=observed+300)]),created_at=observed)
        runtime.submit(native, outbound)
    return state, incidents, core, runtime, incident, inv


@pytest.mark.parametrize('admission', ['submitted','uncertain','reserved'])
@pytest.mark.parametrize('execution', ['completed','failed','interrupted'])
def test_fixed_old_input_set_reconciles_exact_terminal_read_only_and_stays_fixed(tmp_path, monkeypatch, admission, execution):
    state, incidents, core, runtime, incident, inv = old_input(tmp_path, monkeypatch, admission=admission)
    current_view(runtime)['execution'] = execution
    with state.database.connect() as conn:
        frozen = tuple(conn.execute('SELECT * FROM dsh_input_cutovers').fetchone())
        member = dict(conn.execute('SELECT * FROM dsh_input_cutover_members').fetchone())
        assert member['expected_result_schema'] == 'investigation.v1'
        assert hashlib.sha256(member['snapshot_json'].encode()).hexdigest() == member['snapshot_digest']
        before = conn.execute("SELECT count(*) FROM investigation_events WHERE event_type='diagnosis.output'").fetchone()[0]
    view = core.analysis(state.session(), inv, request_id='legacy-read')
    assert not view['result_projected'] and view['allowed_actions'] == []
    legacy = view['legacy_terminal']
    assert legacy['execution'] == execution and legacy['publication'] == 'withheld_legacy_cutover'
    assert legacy['result_text'] == current_view(runtime)['result']['text'] and legacy['proof_digest']
    assert receipt(state,inv)['terminal_reconciled'] == 1 and receipt(state,inv)['projected'] == 0
    with state.database.connect() as conn:
        after = business_rows(conn)
        assert conn.execute("SELECT count(*) FROM investigation_events WHERE event_type='diagnosis.output'").fetchone()[0] == before
        assert conn.execute('SELECT count(*) FROM investigation_judgments').fetchone()[0] == 0
        assert conn.execute('SELECT count(*) FROM recommended_actions').fetchone()[0] == 0
        assert conn.execute('SELECT outcome FROM diagnosis_requests WHERE investigation_id=?',(inv,)).fetchone()[0] is None
    for _ in range(2):
        assert core.reconcile_due() == 0
        assert core.analysis(state.session(), inv, request_id='again')['legacy_terminal'] == legacy
    with state.database.connect() as conn:
        assert business_rows(conn) == after
        assert tuple(conn.execute('SELECT * FROM dsh_input_cutovers').fetchone()) == frozen
    assert step_rows(state,inv) == [] and len(runtime.inputs) == query_count(state) == 1
    with pytest.raises(DshInvestigationError) as denied:
        core.submit_input(state.session(), inv, dict(action='continue',content='不能继续旧轮',idempotency_key='old-continue',expected_cursor=view['cursor']),request_id='no')
    assert denied.value.code == 'dsh_operation_not_supported'
    new = incidents.reinvestigate(incident, session=state.session(), idempotency_key='explicit-new')
    assert new['sequence'] == 2
    with state.database.connect() as conn:
        assert tuple(conn.execute('SELECT * FROM dsh_input_cutovers').fetchone()) == frozen
        assert conn.execute("SELECT count(*) FROM dsh_input_cutover_members WHERE cutover_id='e_gateway_attempt_v1'").fetchone()[0] == 1


@pytest.mark.parametrize('mismatch', ['format','operation','model','epoch','profile','class','sequence'])
def test_unproven_old_material_or_inexact_terminal_remains_unknown_without_new_round(tmp_path, monkeypatch, mismatch):
    state, incidents, core, runtime, incident, inv = old_input(tmp_path, monkeypatch, proven=mismatch!='format')
    view = current_view(runtime)
    if mismatch != 'format':
        key = {'operation':'input_operation_id','model':'model_revision','epoch':'input_runtime_epoch',
               'profile':'input_profile_digest','class':'capacity_class','sequence':'turn_end_seq'}[mismatch]
        view[key] = -1 if mismatch == 'sequence' else 'other'
    with state.database.connect() as conn:
        conn.execute("UPDATE investigations SET status='failed' WHERE id=?",(inv,))
    analysis = core.analysis(state.session(), inv, request_id='unknown')
    assert analysis['legacy_terminal']['execution'] == 'unknown'
    assert analysis['legacy_terminal']['result_text'] is None and analysis['allowed_actions'] == []
    assert not receipt(state,inv)['terminal_reconciled'] and step_rows(state,inv) == []
    with pytest.raises(IncidentError) as error:
        incidents.reinvestigate(incident, session=state.session(),idempotency_key='blocked')
    assert error.value.code == 'diagnosis_outcome_unknown'
    assert len(runtime.inputs) == query_count(state) == 1


def test_legacy_raw_text_requires_same_terminal_digest_current_authority_and_bounded_safe_view(tmp_path, monkeypatch):
    state, _, core, runtime, _, inv = old_input(tmp_path, monkeypatch)
    session = state.session()
    initial = core.analysis(session, inv, request_id='initial')['legacy_terminal']
    assert initial['result_text']
    current_view(runtime)['result']['text'] = 'different answer'
    changed = core.analysis(session, inv, request_id='changed')['legacy_terminal']
    assert changed['result_text'] is None and changed['text_unavailable_reason'] == 'text_digest_changed'
    runtime.available = False
    original_view = runtime.view
    from apps.aiops_k8s_gateway.dsh_runtime_client import DshRuntimeError
    def offline(*args, **kwargs):
        raise DshRuntimeError('runtime_unavailable','Controlled offline')
    runtime.view = offline
    unavailable = core.analysis(session, inv, request_id='offline')['legacy_terminal']
    assert unavailable['result_text'] is None and unavailable['text_unavailable_reason'] == 'runtime_unavailable'
    runtime.view = original_view
    state.sessions.revoke(session.token)
    with pytest.raises(DshInvestigationError):
        core.analysis(session, inv, request_id='revoked')
    assert receipt(state,inv)['terminal_proof_digest'] == initial['proof_digest']


def test_freeze_closes_membership_and_digests_and_new_producer_does_not_expand_set(tmp_path, monkeypatch):
    state, incidents, core, runtime, incident, inv = old_input(tmp_path, monkeypatch)
    assert core.analysis(state.session(), inv, request_id='known')['legacy_terminal']['execution'] == 'completed'
    with state.database.connect() as conn:
        cutover = dict(conn.execute('SELECT * FROM dsh_input_cutovers').fetchone())
        member = dict(conn.execute('SELECT * FROM dsh_input_cutover_members').fetchone())
        material = [{'snapshot': json.loads(member['snapshot_json']), 'expected_result_schema': member['expected_result_schema'],
                     'publication': member['publication']}]
        expected = hashlib.sha256(json.dumps(material,separators=(',', ':'),ensure_ascii=False).encode()).hexdigest()
        assert cutover['receipt_set_digest'] == expected and cutover['receipt_count'] == 1
        assert conn.execute("SELECT sha256('中文'),sha256(X'616263'),sha256(NULL)").fetchone()[:] == (
            hashlib.sha256('中文'.encode()).hexdigest(),hashlib.sha256(b'abc').hexdigest(),None)
        for sql in ("UPDATE dsh_input_cutover_members SET snapshot_digest='"+'0'*64+"'",
                    "DELETE FROM dsh_input_cutover_members", "UPDATE dsh_input_cutovers SET receipt_count=0",
                    "INSERT INTO dsh_input_cutover_members SELECT * FROM dsh_input_cutover_members",
                    "UPDATE dsh_investigation_inputs SET input_json='{}' WHERE input_id='old-input'"):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(sql)
    new = incidents.reinvestigate(incident,session=state.session(),idempotency_key='new')
    runtime.result_schema = EXPECTED_RESULT_SCHEMA
    core.reads = ResourceReads(state.database,state.authorization,state.commands,clock=lambda:state.now[0],
        wait_for_result=state.finish_read,acquisition_sink=InvestigationEvidenceSink(DshInvestigations.evidence_context_in))
    core.submit_input(state.session(),new['id'],dict(action='confirm_query',content='重新取证',expected_cursor=None,idempotency_key='new'),request_id='new')
    assert core.analysis(state.session(),new['id'],request_id='new-done')['result_projected']
    with state.database.connect() as conn:
        assert dict(conn.execute('SELECT * FROM dsh_input_cutovers').fetchone()) == cutover
        assert [dict(r) for r in conn.execute("SELECT * FROM dsh_input_cutover_members WHERE cutover_id='e_gateway_attempt_v1'")] == [member]


def test_published_history_and_rejected_error_are_not_rewritten_or_republished(tmp_path, monkeypatch):
    state, incidents, core, runtime, incident, inv = old_input(tmp_path, monkeypatch, projected=1)
    with state.database.connect() as conn:
        before = business_rows(conn)
    assert core.analysis(state.session(),inv,request_id='history')['legacy_terminal'] is None
    with state.database.connect() as conn:
        assert business_rows(conn) == before
        assert receipt(state,inv)['publication'] == 'published_history'
    assert len(step_rows(state,inv)) == 1 and len(runtime.inputs) == query_count(state) == 1


def test_original_invalid_output_preserved_while_exact_native_terminal_is_read_only(tmp_path, monkeypatch):
    state, _, core, runtime, _, inv = old_input(tmp_path,monkeypatch,error='invalid_output')
    view = core.analysis(state.session(),inv,request_id='rejected')
    assert view['error_code'] == 'invalid_output'
    assert view['latest_submission']['error_code'] == 'invalid_output'
    assert view['legacy_terminal']['publication'] == 'rejected_history' and not view['result_projected']
    assert view['legacy_terminal']['execution'] == 'completed' and view['allowed_actions'] == []
    assert receipt(state,inv)['terminal_reconciled'] and receipt(state,inv)['projected'] == 0
    assert step_rows(state,inv) == []


def test_terminal_storage_failure_rolls_back_proof_lifecycle_event_audit_and_notification(tmp_path,monkeypatch):
    state, _, core, _, _, inv = old_input(tmp_path,monkeypatch)
    with state.database.connect() as conn:
        before = business_rows(conn)
        conn.execute("CREATE TRIGGER abort_legacy BEFORE INSERT ON admin_audit WHEN NEW.action='legacy_terminal_reconciled' BEGIN SELECT RAISE(ABORT,'legacy storage failure'); END")
    with pytest.raises(sqlite3.IntegrityError,match='legacy storage failure'):
        core.analysis(state.session(),inv,request_id='fault')
    with state.database.connect() as conn:
        assert business_rows(conn) == before
        conn.execute('DROP TRIGGER abort_legacy')
    assert core.analysis(state.session(),inv,request_id='retry-read')['legacy_terminal']['execution'] == 'completed'
    assert query_count(state) == 1


def test_cutover_rollback_has_no_partial_set_and_retry_freezes_only_once(tmp_path,monkeypatch):
    state, _, _, _, _, inv = old_input(tmp_path,monkeypatch)
    sql = gateway_db._MIGRATIONS[89]
    with monkeypatch.context() as faulty:
        faulty.setitem(gateway_db._MIGRATIONS,89,sql+"\nINSERT INTO no_cutover_table VALUES (1);")
        with pytest.raises(sqlite3.OperationalError,match='no_cutover_table'):
            state.database.connect()
    with sqlite3.connect(state.database.db_path) as conn:
        assert conn.execute('SELECT count(*) FROM schema_migrations WHERE version=89').fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM sqlite_master WHERE name IN ('dsh_input_cutovers','dsh_input_cutover_members','investigation_evidence_attempts')").fetchone()[0] == 0
        assert conn.execute('SELECT projected,admission,error_code FROM dsh_investigation_inputs').fetchone() == (0,'submitted',None)
    with state.database.connect() as conn:
        frozen = [tuple(r) for r in conn.execute('SELECT * FROM dsh_input_cutover_members')]
        assert len(frozen) == 2 and conn.execute('PRAGMA foreign_key_check').fetchall() == []
    with state.database.connect() as conn:
        assert [tuple(r) for r in conn.execute('SELECT * FROM dsh_input_cutover_members')] == frozen


def test_new_receipt_contract_rejects_implicit_or_other_generation_without_v1_fallback(tmp_path,monkeypatch):
    from apps.aiops_k8s_gateway.dsh_investigation_producers import ProducerVersionError
    from apps.aiops_k8s_gateway.dsh_investigation_results import project_model_result
    from apps.aiops_k8s_gateway.investigation_evidence import receipt_evidence_in
    state, incidents, core, runtime = setup_evidence(tmp_path)
    _, inv = ingest(incidents,monkeypatch)
    core.reconcile_due()
    row = receipt(state,inv)
    with state.database.connect() as conn:
        link = dict(conn.execute('SELECT * FROM dsh_investigations WHERE investigation_id=?',(inv,)).fetchone())
        steps = receipt_evidence_in(conn,inv,row,now=state.now[0])
        for fields in ({'expected_result_schema':None},{'expected_result_schema':'investigation.v1'},
                       {'evidence_generation':None},{'producer_digest':'0'*64}):
            with pytest.raises(ProducerVersionError) as error:
                project_model_result(current_view(runtime)['result'],conn=conn,receipt={**row,**fields},link=link,incident_id='unused',evidence_steps=steps)
            assert error.value.code == ('producer_version_unknown' if 'producer_digest' in fields else 'producer_descriptor_mismatch')
        with pytest.raises(sqlite3.IntegrityError,match='immutable input contract'):
            conn.execute("UPDATE dsh_investigation_inputs SET expected_result_schema='investigation.v1'")


def test_legacy_terminal_over_16k_never_returns_or_stores_duplicate_answer(tmp_path,monkeypatch):
    state, _, core, runtime, _, inv = old_input(tmp_path,monkeypatch)
    current_view(runtime)['result']['text'] = '文'*6000  # Encoded bytes exceed the accepted safe-view bound.
    view = core.analysis(state.session(),inv,request_id='bounded')['legacy_terminal']
    assert view['execution'] == 'completed' and view['result_text'] is None
    assert view['text_unavailable_reason'] == 'text_unavailable'
    row = receipt(state,inv)
    assert row['terminal_text_digest'] is None and '文'*10 not in row['terminal_record_json']


def test_invalid_model_json_preserves_real_prefetch_and_has_no_business_projection(tmp_path,monkeypatch):
    state, incidents, core, runtime = setup_evidence(tmp_path)
    incident, inv = ingest(incidents,monkeypatch)
    core.reconcile_due()
    before = step_rows(state,inv)
    current_view(runtime)['result']['text'] = '{not JSON'
    first = core.analysis(state.session(),inv,request_id='invalid')
    assert first['error_code'] == 'invalid_output' and not first['result_projected']
    assert step_rows(state,inv) == before
    snapshot = incidents.workbench(incident,team_ids=None,actor_capabilities=[])
    assert snapshot['judgment'] is None and snapshot['recommended_actions'] == []
    assert snapshot['evidence_steps'][0]['observed_at'] == state.now[0]
    with state.database.connect() as conn:
        after = business_rows(conn)
    core.reconcile_due()
    core.analysis(state.session(),inv,request_id='repeat')
    with state.database.connect() as conn:
        assert business_rows(conn) == after
    assert len(runtime.inputs) == query_count(state) == 1
