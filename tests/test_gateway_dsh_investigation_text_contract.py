"""Output-check schema, cold boot and optional DTO through real owned Gateway adapters."""
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from dsh_investigation_fixtures import current_view, ingest, query_count
from test_gateway_dsh_investigation_cutover import setup_evidence
from test_gateway_dsh_investigation_text import checks, scene
from test_gateway_dsh_producer_versions import registry_105  # noqa: F401 - explicit historical stage fixture

from aiops.contracts.dsh import SCHEMAS, canonical_json, validate
from apps.aiops_k8s_gateway import gateway_db
from apps.aiops_k8s_gateway.dsh_investigation_http import DshInvestigationHTTPAdapter
from apps.aiops_k8s_gateway.dsh_investigation_producers import D00_DIGEST, TEXT_DIGEST
from apps.aiops_k8s_gateway.dsh_investigation_text_schema import MIGRATIONS
from apps.aiops_k8s_gateway.dsh_producer_versions import active_in


def test_cold_database_boot_and_reopen_retains_105_check_with_106_switch(tmp_path):
    code = '''
import sys
from pathlib import Path
from apps.aiops_k8s_gateway.gateway_db import GatewayDatabase
from apps.aiops_k8s_gateway.dsh_investigation_producers import D00_DIGEST, TEXT_DIGEST
root=Path(sys.argv[1])
order=sys.argv[2]
if order=="investigation-first":
    from apps.aiops_k8s_gateway.dsh_investigations import DshInvestigations
db=GatewayDatabase(root/(order+".db"))
for _ in range(2):
    with db.connect() as c:
        assert c.execute("SELECT count(*) FROM schema_migrations WHERE version=105").fetchone()[0]==1
        assert c.execute("SELECT count(*) FROM schema_migrations WHERE version=106").fetchone()[0]==1
        assert c.execute("SELECT count(*) FROM dsh_investigation_output_checks").fetchone()[0]==0
        assert c.execute("SELECT count(*) FROM dsh_producer_versions").fetchone()[0]==2
        assert [tuple(r) for r in c.execute("SELECT digest,state FROM dsh_producer_versions ORDER BY state")]==[(TEXT_DIGEST,"active"),(D00_DIGEST,"draining")]
        assert c.execute("PRAGMA foreign_key_check").fetchall()==[]
'''
    for order in ('database-first', 'investigation-first'):
        result = subprocess.run([sys.executable, '-c', code, str(tmp_path), order], env=dict(os.environ),
                                capture_output=True, text=True, timeout=30, check=False)
        assert result.returncode == 0, result.stderr
    with gateway_db.GatewayDatabase(tmp_path/'fresh.db').connect() as conn:
        assert active_in(conn)[0] == TEXT_DIGEST


@pytest.mark.usefixtures("registry_105")
def test_schema_105_failure_is_atomic_and_retry_does_not_switch_version(tmp_path, monkeypatch):
    database = gateway_db.GatewayDatabase(tmp_path/'upgrade.db')
    register = gateway_db.register_migrations
    register(MIGRATIONS)  # Preserve the real105 owner when fault injection is restored.
    def without_105(migrations, **kwargs):
        register(tuple((v, sql) for v, sql in migrations if v != 105), **kwargs)
    with monkeypatch.context() as before:
        before.delitem(gateway_db._MIGRATIONS, 105, raising=False)
        before.setattr(gateway_db, 'register_migrations', without_105)
        database.connect().close()
    original = MIGRATIONS[0][1]
    def broken_105(migrations, **kwargs):
        register(tuple((v, sql+'\nTHIS IS INVALID SQL;' if v == 105 else sql) for v, sql in migrations), **kwargs)
    with monkeypatch.context() as failing:
        failing.delitem(gateway_db._MIGRATIONS, 105, raising=False)
        failing.setattr(gateway_db, 'register_migrations', broken_105)
        with pytest.raises(sqlite3.Error):
            database.connect()
    with sqlite3.connect(database.db_path) as conn:
        assert conn.execute("SELECT count(*) FROM sqlite_master WHERE name='dsh_investigation_output_checks'").fetchone()[0] == 0
        assert conn.execute('SELECT count(*) FROM schema_migrations WHERE version=105').fetchone()[0] == 0
    monkeypatch.setitem(gateway_db._MIGRATIONS, 105, original)
    with database.connect() as conn:
        assert conn.execute('SELECT count(*) FROM schema_migrations WHERE version=105').fetchone()[0] == 1
        assert active_in(conn)[0] == D00_DIGEST
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []


@pytest.mark.parametrize('operation', ['update', 'delete', 'replace', 'wrong_input', 'wrong_digest', 'wrong_terminal'])
def test_output_check_is_exactly_bound_and_append_only(tmp_path, monkeypatch, operation):
    state, _, core, runtime, _, inv = scene(tmp_path, monkeypatch)
    current_view(runtime)['result']['text'] = '```json\n'+current_view(runtime)['result']['text']+'\n```'
    assert core.analysis(state.session(), inv, request_id='complete')['result_projected']
    record = checks(state)[0]
    with state.database.connect() as conn:
        if operation == 'update':
            sql, args = 'UPDATE dsh_investigation_output_checks SET output_unwrapped=0', ()
        elif operation == 'delete':
            sql, args = 'DELETE FROM dsh_investigation_output_checks', ()
        else:
            values = list(record.values())
            if operation == 'wrong_input': values[0] = 'other-input'
            if operation == 'wrong_digest': values[1] = D00_DIGEST
            if operation == 'wrong_terminal':
                terminal = json.loads(values[2]); terminal['input_operation_id']='other-input'
                values[2]=canonical_json(terminal).decode()
            sql = 'INSERT OR REPLACE INTO dsh_investigation_output_checks VALUES (?,?,?,?,?,?,?,?)'
            args = values
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(sql, args)
    assert checks(state) == [record]


@pytest.mark.parametrize('mutation', ['terminal', 'digest', 'sequence'])
def test_first_insert_requires_exact_binding_during_real_completion(tmp_path, monkeypatch, mutation):
    state, _, core, runtime, _, inv = scene(tmp_path, monkeypatch)
    terminal = "json_set(NEW.terminal_record_json,'$.input_operation_id','unrelated')" if mutation == 'terminal' else (
        "json_set(NEW.terminal_record_json,'$.turn_end_seq',0)" if mutation == 'sequence' else 'NEW.terminal_record_json')
    digest = "'"+D00_DIGEST+"'" if mutation == 'digest' else 'NEW.producer_digest'
    # Probe the first INSERT in the real completion transaction: no hand-filled
    # receipt, terminal or fetched marker, and no duplicate/publication gate mask.
    with state.database.connect() as conn:
        conn.execute(f'''CREATE TRIGGER probe_text_binding BEFORE INSERT ON dsh_investigation_output_checks
            WHEN NEW.terminal_record_json=(SELECT terminal_record_json FROM dsh_investigation_inputs WHERE input_id=NEW.input_id)
              AND NEW.producer_digest=(SELECT producer_digest FROM dsh_investigation_inputs WHERE input_id=NEW.input_id)
            BEGIN INSERT INTO dsh_investigation_output_checks VALUES
                (NEW.input_id,{digest},{terminal},NEW.output_unwrapped,NEW.output_sha256,
                 NEW.error_category,NEW.error_pointer,NEW.checked_at); END''')
    with pytest.raises(sqlite3.IntegrityError, match='output check requires exact completed input'):
        core.analysis(state.session(), inv, request_id='probe')
    assert checks(state) == []
    with state.database.connect() as conn:
        assert conn.execute('SELECT terminal_record_json FROM dsh_investigation_inputs').fetchone()[0] is None
        conn.execute('DROP TRIGGER probe_text_binding')
    assert core.analysis(state.session(), inv, request_id='retry')['result_projected']
    assert len(checks(state)) == 1 and len(runtime.inputs) == 1 and query_count(state) == 2


@pytest.mark.usefixtures("registry_105")
def test_d00_published_and_invalid_history_never_gain_metadata_or_reparse(tmp_path, monkeypatch):
    state, incidents, core, runtime = setup_evidence(tmp_path/'real')
    _, inv = ingest(incidents, monkeypatch)
    core.reconcile_due()
    first = core.analysis(state.session(), inv, request_id='d00')
    assert first['result_projected'] and 'output_unwrapped' not in first['latest_submission']
    cursor = first['cursor']
    core.submit_input(state.session(), inv, {'action':'continue', 'content':'解释', 'idempotency_key':'bad', 'expected_cursor':cursor}, request_id='bad')
    current_view(runtime)['result']['text'] = '```json\n'+current_view(runtime)['result']['text']+'\n```'
    invalid = core.analysis(state.session(), inv, request_id='strict')
    assert invalid['error_code'] == 'invalid_output' and 'output_unwrapped' not in invalid['latest_submission']
    current_view(runtime)['result']['text'] = '{}'
    for _ in range(2):
        assert core.analysis(state.session(), inv, request_id='history') == invalid
    assert checks(state) == [] and len(runtime.inputs) == 2 and query_count(state) == 2


def test_real_adapter_openapi_and_generated_type_expose_only_recorded_optional_flag(tmp_path, monkeypatch):
    state, _, core, runtime, _, inv = scene(tmp_path, monkeypatch)
    raw = current_view(runtime)['result']['text']
    value = json.loads(raw); value['unknowns']=None
    current_view(runtime)['result']['text'] = '```json\n'+json.dumps(value)+'\n```'
    session = state.session()
    replies = []
    path = f'/api/v1/investigations/{inv}/analysis'
    handler = SimpleNamespace(command='GET', path=path, headers={},
        write_json=lambda status, body: replies.append((status, body)))
    adapter = DshInvestigationHTTPAdapter(core, lambda h:(session, 'cookie'), lambda *_:True,
        lambda h:'text-http', lambda code,message,request:{'request_id':request,'error':{'code':code,'message':message}})
    assert adapter.dispatch(handler, path) and replies[-1][0] == 200
    validate('DshInvestigationAnalysisResponse', replies[-1][1])
    receipt = replies[-1][1]['analysis']['latest_submission']
    assert receipt['output_unwrapped'] is True and receipt['error_code'] == 'invalid_output'
    assert 'output_unwrapped' not in SCHEMAS['DshInvestigationSubmission']['required']
    for invalid in (None, 1, 'true'):
        with pytest.raises(ValueError):
            validate('DshInvestigationSubmission', {**receipt, 'output_unwrapped':invalid})
    spec = json.loads(Path('api/openapi/gateway-v1.json').read_text())
    assert spec['components']['schemas']['DshInvestigationSubmission'] == SCHEMAS['DshInvestigationSubmission']
    types = Path('apps/aiops_console_web/src/api/schema.d.ts').read_text()
    assert 'output_unwrapped?: boolean;' in types
    assert len(runtime.inputs) == 1 and query_count(state) == 2
