"""Strict producer admission through real SQLite and Investigation consumers."""

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from aiops.contracts.dsh import canonical_json
from aiops.contracts.dsh_investigation import OUTPUT_INSTRUCTION
from apps.aiops_k8s_gateway import dsh_producer_version_schema as schema
from apps.aiops_k8s_gateway import gateway_db
from apps.aiops_k8s_gateway.dsh_investigation_producers import (
    D00_DIGEST,
    TEXT_DIGEST,
    ProducerVersionError,
    known_descriptor,
    model_fact_refs,
)
from apps.aiops_k8s_gateway.dsh_producer_versions import active_in, require_receipt_in


@pytest.fixture
def registry_105(monkeypatch):
    """Retain original strict-registry tests at their explicit pre-switch stage."""
    monkeypatch.setattr(schema, "MIGRATIONS", tuple(m for m in schema.MIGRATIONS if m[0] <= 105))
    monkeypatch.delitem(gateway_db._MIGRATIONS, 106, raising=False)


def receipt():
    return {"producer_digest": D00_DIGEST, "expected_result_schema": "investigation.v2",
            "evidence_generation": "gateway_attempt_v1"}


def answer():
    return {"schema_version": "investigation.v2", "summary": "判断", "fact_refs": ["a"],
            "findings": [], "recommendations": [], "next_verification": []}


def test_descriptor_keeps_legacy_algorithm_full_closure_and_strict_parser(tmp_path, registry_105):
    descriptor = known_descriptor(D00_DIGEST)
    assert descriptor["prompt"].encode() == OUTPUT_INSTRUCTION.encode()
    assert hashlib.sha256(descriptor["prompt"].encode()).hexdigest() == D00_DIGEST
    assert hashlib.sha256(canonical_json(descriptor)).hexdigest() != D00_DIGEST
    assert set(descriptor["schemas"]) == {"DshInvestigationResult", "DshActionReference"}
    assert descriptor["transport"] == "final_text" and descriptor["repair"] == {"max_attempts": 0}
    descriptor["prompt"] = "changed"
    assert known_descriptor(D00_DIGEST)["prompt"] == OUTPUT_INSTRUCTION
    with gateway_db.GatewayDatabase(tmp_path / "gateway.db").connect() as conn:
        digest, producer = active_in(conn)
        assert digest == D00_DIGEST and require_receipt_in(conn, receipt(), "parse") == producer
        value, refs = model_fact_refs({"text": json.dumps(answer())}, producer=producer)
        assert value == answer() and refs == ["a"]
        for text in ('```json\n'+json.dumps(answer())+'\n```', '{"summary":"a","summary":"b"}',
                     json.dumps({**answer(), "fact_refs": []}), json.dumps({**answer(), "approval": True})):
            with pytest.raises(ValueError):
                model_fact_refs({"text": text}, producer=producer)


def test_cold_database_first_then_assembled_and_reopen_stays_narrow(tmp_path):
    script = """
import sys
from pathlib import Path
from apps.aiops_k8s_gateway.gateway_db import GatewayDatabase, _MIGRATIONS
root=Path(sys.argv[1])
db=GatewayDatabase(root/'bare.db')
with db.connect() as c:
    assert 106 in _MIGRATIONS and 103 in _MIGRATIONS and 98 not in _MIGRATIONS and 93 not in _MIGRATIONS
    assert c.execute('PRAGMA foreign_key_check').fetchall()==[]
from apps.aiops_k8s_gateway.dsh_investigations import DshInvestigations
other=GatewayDatabase(root/'assembled.db')
for owner in (other,db,other):
    with owner.connect() as c:
        assert c.execute('PRAGMA foreign_key_check').fetchall()==[]
        assert c.execute('SELECT count(*) FROM dsh_producer_versions').fetchone()[0]==2
        assert c.execute('SELECT count(*) FROM schema_migrations WHERE version=106').fetchone()[0]==1
        assert [tuple(r) for r in c.execute('SELECT digest,state FROM dsh_producer_versions ORDER BY state')]==[('f16ada7abfee4c4138726b756129328dfc750ec08fd8deb91d0e87ef90a5daf0','active'),('d00ad9ca18c39bf79cd82ca36ea34b98a9f2262294462e319ac99942be92e73c','draining')]
"""
    result = subprocess.run([sys.executable, "-c", script, str(tmp_path)],
                            env=dict(os.environ), capture_output=True, text=True, timeout=20, check=False)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("changed", ["prompt", "schema", "non_json_schema"])
def test_code_material_self_check_is_a_configuration_error(monkeypatch, changed):
    from apps.aiops_k8s_gateway import dsh_investigation_producers as codec
    if changed == "prompt":
        monkeypatch.setattr(codec, "OUTPUT_INSTRUCTION", OUTPUT_INSTRUCTION+" ")
    else:
        value = {**codec.SCHEMAS["DshActionReference"], "description": float('nan') if changed == "non_json_schema" else "changed"}
        monkeypatch.setitem(codec.SCHEMAS, "DshActionReference", value)
    with pytest.raises(ProducerVersionError, match="producer_descriptor_mismatch"):
        known_descriptor(D00_DIGEST)


@pytest.mark.parametrize("statement", [
    "DELETE FROM dsh_producer_versions",
    "UPDATE dsh_producer_versions SET digest='"+"a"*64+"'",
    "UPDATE dsh_producer_versions SET descriptor_json='{}'",
    "UPDATE dsh_producer_versions SET created_at=created_at+1",
    "UPDATE dsh_producer_versions SET state='retired'",
    "INSERT OR REPLACE INTO dsh_producer_versions SELECT * FROM dsh_producer_versions",
    "INSERT OR REPLACE INTO dsh_producer_versions SELECT '"+"a"*64+"',descriptor_json,state,created_at,state_changed_at FROM dsh_producer_versions",
])
def test_database_rejects_identity_mutation_delete_replace_and_second_active(tmp_path, statement, registry_105):
    with gateway_db.GatewayDatabase(tmp_path / "gateway.db").connect() as conn:
        original = tuple(conn.execute("SELECT * FROM dsh_producer_versions").fetchone())
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(statement)
        assert tuple(conn.execute("SELECT * FROM dsh_producer_versions").fetchone()) == original


def test_lifecycle_retains_receipt_interpreter_but_closes_ordinary_inputs(tmp_path, registry_105):
    with gateway_db.GatewayDatabase(tmp_path / "gateway.db").connect() as conn:
        conn.execute("UPDATE dsh_producer_versions SET state='draining'")
        for purpose in ("dispatch", "tool", "parse", "publish"):
            assert require_receipt_in(conn, receipt(), purpose) == known_descriptor(D00_DIGEST)
        with pytest.raises(ProducerVersionError, match="producer_version_unknown"):
            active_in(conn)
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE dsh_producer_versions SET state='active'")
        conn.execute("UPDATE dsh_producer_versions SET state='retired'")
        with pytest.raises(ProducerVersionError, match="producer_version_retired"):
            require_receipt_in(conn, receipt(), "parse")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE dsh_producer_versions SET state='draining'")


@pytest.mark.parametrize("failure", ["unknown", "missing", "mismatch", "noncanonical"])
def test_registry_code_and_database_must_both_match_exactly(tmp_path, failure, registry_105):
    with gateway_db.GatewayDatabase(tmp_path / "gateway.db").connect() as conn:
        target = receipt()
        expected = "producer_version_unknown"
        if failure == "unknown":
            target["producer_digest"] = "f"*64
        elif failure == "missing":
            conn.execute("DROP TABLE dsh_producer_versions")
        else:
            conn.execute("DROP TRIGGER dsh_producer_immutable")
            material = "{}" if failure == "mismatch" else json.dumps(known_descriptor(D00_DIGEST), indent=2)
            conn.execute("UPDATE dsh_producer_versions SET descriptor_json=?", (material,))
            expected = "producer_descriptor_mismatch"
        with pytest.raises(ProducerVersionError) as error:
            require_receipt_in(conn, target, "parse")
        assert error.value.code == expected


def _pending(tmp_path, monkeypatch):
    from dsh_investigation_fixtures import ingest
    from test_gateway_dsh_investigation_cutover import setup_evidence
    state, incidents, core, runtime = setup_evidence(tmp_path)
    incident, investigation = ingest(incidents, monkeypatch)
    core.reconcile_due()
    with state.database.connect() as conn:
        row = dict(conn.execute("SELECT * FROM dsh_investigation_inputs WHERE investigation_id=?", (investigation,)).fetchone())
    return state, core, runtime, incident, investigation, row


def _corrupt(conn, failure):
    if failure == "unknown":
        conn.execute("UPDATE dsh_producer_versions SET state='draining'")
        conn.execute("INSERT INTO dsh_producer_versions SELECT ?,descriptor_json,'active',created_at,state_changed_at FROM dsh_producer_versions",
                     ("f"*64,))
    else:
        conn.execute("DROP TRIGGER dsh_producer_immutable")
        conn.execute("UPDATE dsh_producer_versions SET descriptor_json='{}'")


@pytest.mark.parametrize("failure", ["unknown", "mismatch"])
def test_bad_configuration_refuses_new_input_before_receipt_and_preserves_pending(tmp_path, monkeypatch, failure, registry_105):
    from dsh_investigation_fixtures import ingest
    from test_gateway_dsh_investigation_cutover import setup_evidence
    state, incidents, core, runtime = setup_evidence(tmp_path)
    _, investigation = ingest(incidents, monkeypatch)
    with state.database.connect() as conn:
        _corrupt(conn, failure)
        before = [tuple(row) for row in conn.execute("SELECT * FROM investigation_events")]
    with pytest.raises(ProducerVersionError) as error:
        core.submit_input(state.session(), investigation, {"action": "confirm_query", "content": "query",
            "idempotency_key": "new", "expected_cursor": None}, request_id="new")
    assert error.value.code == "producer_"+("version_unknown" if failure == "unknown" else "descriptor_mismatch")
    with state.database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM dsh_investigation_inputs").fetchone()[0] == 0
        assert [tuple(row) for row in conn.execute("SELECT * FROM investigation_events")] == before
    assert runtime.inputs == []


def test_pending_uses_its_draining_version_without_upgrading_to_unknown_active(tmp_path, monkeypatch, registry_105):
    state, core, runtime, _, investigation, row = _pending(tmp_path, monkeypatch)
    with state.database.connect() as conn:
        _corrupt(conn, "unknown")
    view = core.analysis(state.session(), investigation, request_id="read")
    assert view["result_projected"] and view["latest_submission"]["producer_digest"] == D00_DIGEST
    assert len(runtime.inputs) == 1 and runtime.inputs[0]["content"].startswith(OUTPUT_INSTRUCTION)
    with state.database.connect() as conn:
        assert conn.execute("SELECT producer_digest FROM dsh_investigation_inputs WHERE input_id=?", (row["input_id"],)).fetchone()[0] == D00_DIGEST


@pytest.mark.parametrize("failure", ["mismatch", "receipt_unknown", "missing"])
def test_configuration_stops_preparse_and_projection_without_invalid_output_or_events(tmp_path, monkeypatch, failure, registry_105):
    from apps.aiops_k8s_gateway.dsh_investigation_results import project_model_result
    state, core, runtime, _, investigation, row = _pending(tmp_path, monkeypatch)
    session = state.session()
    with state.database.connect() as conn:
        if failure == "mismatch":
            _corrupt(conn, "mismatch")
        elif failure == "missing":
            conn.execute("DROP TABLE dsh_producer_versions")
        else:
            conn.execute("DROP TRIGGER dsh_receipt_contract_immutable")
            conn.execute("UPDATE dsh_investigation_inputs SET producer_digest=?", ("f"*64,))
            row["producer_digest"] = "f"*64
        code = "producer_descriptor_mismatch" if failure == "mismatch" else "producer_version_unknown"
        before = [tuple(event) for event in conn.execute("SELECT * FROM investigation_events")]
        with pytest.raises(ProducerVersionError, match=code):
            project_model_result(None, conn=conn, receipt=row, link={}, incident_id="unused", evidence_steps=[])
    def forbidden(*args, **kwargs):
        raise AssertionError("registry must stop before Runtime I/O")
    monkeypatch.setattr(runtime, "view", forbidden)
    monkeypatch.setattr(runtime, "health", forbidden)
    with pytest.raises(ProducerVersionError, match=code):
        core.analysis(session, investigation, request_id="read")
    with state.database.connect() as conn:
        saved = conn.execute("SELECT error_code,projected FROM dsh_investigation_inputs WHERE input_id=?", (row["input_id"],)).fetchone()
        assert tuple(saved) == (None, 0)
        assert [tuple(event) for event in conn.execute("SELECT * FROM investigation_events")] == before


@pytest.mark.parametrize("invalid", [False, True])
def test_retired_stored_history_is_read_without_reinterpreting_or_republishing(tmp_path, monkeypatch, invalid, registry_105):
    state, core, runtime, _, investigation, row = _pending(tmp_path, monkeypatch)
    if invalid:
        next(iter(runtime.views.values()))["result"]["text"] = "invalid JSON"
    session = state.session()
    original = core.analysis(session, investigation, request_id="settle")
    with state.database.connect() as conn:
        saved = tuple(conn.execute("SELECT * FROM dsh_investigation_inputs WHERE input_id=?", (row["input_id"],)).fetchone())
        events = [tuple(event) for event in conn.execute("SELECT * FROM investigation_events")]
        conn.execute("UPDATE dsh_producer_versions SET state='draining'")
        conn.execute("UPDATE dsh_producer_versions SET state='retired'")
    again = core.analysis(session, investigation, request_id="history")
    assert again["result_projected"] == original["result_projected"]
    assert again["error_code"] == original["error_code"]
    with state.database.connect() as conn:
        assert tuple(conn.execute("SELECT * FROM dsh_investigation_inputs WHERE input_id=?", (row["input_id"],)).fetchone()) == saved
        assert [tuple(event) for event in conn.execute("SELECT * FROM investigation_events")] == events
    assert len(runtime.inputs) == 1


def test_tool_context_checks_receipt_registry_without_masking_configuration_error(tmp_path, monkeypatch, registry_105):
    from apps.aiops_k8s_gateway.dsh_investigations import DshInvestigations
    from apps.aiops_k8s_gateway.tool_access import ToolContext, ToolPrincipal
    state, _, _, _, investigation, row = _pending(tmp_path, monkeypatch)
    scope = state.authorization.authorize_alert_read(investigation, request_id="context")
    with state.database.connect() as conn:
        native_id = conn.execute("SELECT native_id FROM dsh_investigations WHERE investigation_id=?", (investigation,)).fetchone()[0]
        actor_id = conn.execute("SELECT principal_id FROM investigation_principals WHERE investigation_id=?", (investigation,)).fetchone()[0]
        principal = ToolPrincipal("alert", actor_id, alert_investigation_id=investigation)
        context = ToolContext("investigation", investigation, native_id, actor_id,
                              scope.deployment_target_id, scope.binding_fingerprint, row["input_id"], principal)
        assert DshInvestigations.check_tool_context_in(conn, context).principal_kind == "alert"
        _corrupt(conn, "mismatch")
        with pytest.raises(ProducerVersionError, match="producer_descriptor_mismatch"):
            DshInvestigations.check_tool_context_in(conn, context)


@pytest.mark.parametrize("state", ["active", "draining", "retired"])
def test_insert_and_publication_have_distinct_digest_lifecycle_gates(tmp_path, monkeypatch, state, registry_105):
    owner, _, _, _, _, row = _pending(tmp_path, monkeypatch)
    with owner.database.connect() as conn:
        if state != "active":
            conn.execute("UPDATE dsh_producer_versions SET state='draining'")
        if state == "retired":
            conn.execute("UPDATE dsh_producer_versions SET state='retired'")
        fields = list(row)
        values = {**row, "input_id": "ordinary-new", "idempotency_key": "ordinary-new"}
        if state != "active":
            values["input_json"] = '{"reason":"format_repair","retry_of":"parent"}'
        insert = 'INSERT INTO dsh_investigation_inputs ('+','.join(fields)+') VALUES ('+','.join('?' for _ in fields)+')'
        if state == "active":
            conn.execute(insert, [values[key] for key in fields])
        else:
            with pytest.raises(sqlite3.IntegrityError, match="v2 input contract required"):
                conn.execute(insert, [values[key] for key in fields])
        update = "UPDATE dsh_investigation_inputs SET projected=1,publication='published' WHERE input_id=?"
        if state == "retired":
            with pytest.raises(sqlite3.IntegrityError, match="frozen input cannot publish"):
                conn.execute(update, (row["input_id"],))
        else:
            conn.execute(update, (row["input_id"],))


@pytest.mark.parametrize("bad", ["schema", "generation", "digest", "publication", "cutover"])
def test_publication_keeps_original_gates(tmp_path, monkeypatch, bad, registry_105):
    owner, _, _, _, _, row = _pending(tmp_path, monkeypatch)
    with owner.database.connect() as conn:
        if bad in {"schema", "generation", "digest"}:
            conn.execute("DROP TRIGGER dsh_receipt_contract_immutable")
            column = {"schema": "expected_result_schema", "generation": "evidence_generation", "digest": "producer_digest"}[bad]
            conn.execute(f"UPDATE dsh_investigation_inputs SET {column}=?", ("f"*64 if bad == "digest" else "other",))
        if bad == "cutover":
            conn.execute("DROP TRIGGER dsh_cutover_members_no_add")
            conn.execute("INSERT INTO dsh_input_cutover_members VALUES (?,'x_investigation_v2',NULL,'withheld_legacy_cutover','{}',?)",
                         (row["input_id"], "a"*64))
        publication = "pending" if bad == "publication" else "published"
        with pytest.raises(sqlite3.IntegrityError, match="frozen input cannot publish"):
            conn.execute("UPDATE dsh_investigation_inputs SET projected=1,publication=? WHERE input_id=?", (publication, row["input_id"]))


def test_insert_retains_schema_generation_and_known_digest_gates(tmp_path, monkeypatch, registry_105):
    owner, _, _, _, _, row = _pending(tmp_path, monkeypatch)
    with owner.database.connect() as conn:
        for index, fields in enumerate(({"expected_result_schema": "investigation.v1"},
                                        {"evidence_generation": "legacy_cutover"}, {"producer_digest": "f"*64})):
            values = {**row, **fields, "input_id": f"bad-{index}", "idempotency_key": f"bad-{index}"}
            columns = list(values)
            with pytest.raises(sqlite3.IntegrityError, match="v2 input contract required"):
                conn.execute('INSERT INTO dsh_investigation_inputs ('+','.join(columns)+') VALUES ('+','.join('?' for _ in columns)+')',
                             [values[key] for key in columns])


def test_migration_is_atomic_and_preserves_cutovers_on_retry(tmp_path, monkeypatch, registry_105):
    from dsh_investigation_fixtures import ingest
    from test_gateway_dsh_investigation_cutover import setup_evidence
    database = gateway_db.GatewayDatabase(tmp_path / "upgrade.db")
    with monkeypatch.context() as before:
        before.setattr(schema, "MIGRATIONS", ())
        before.delitem(gateway_db._MIGRATIONS, 103, raising=False)
        owner, incidents, _, _ = setup_evidence(tmp_path / "fixture")
        database = owner.database
        _, investigation = ingest(incidents, monkeypatch)
        with database.connect() as conn:
            conn.execute("""INSERT INTO dsh_investigation_inputs
                (input_id,investigation_id,idempotency_key,request_hash,actor_id,action,admission,process_epoch,
                 created_at,capacity_class,expected_result_schema,evidence_generation,producer_digest,input_json,fact_json)
                VALUES ('pre103',?,'pre103',?,'system:alert_automation','start','submitted','original',
                        1,'alert','investigation.v2','gateway_attempt_v1',?,'{"frozen":"original"}','[]')""",
                (investigation, "a"*64, D00_DIGEST))
            original_receipts = [tuple(row) for row in conn.execute("SELECT * FROM dsh_investigation_inputs")]
            cutovers = [tuple(row) for row in conn.execute("SELECT * FROM dsh_input_cutovers ORDER BY cutover_id")]
            triggers = [tuple(row) for row in conn.execute("SELECT name,sql FROM sqlite_master WHERE name IN ('dsh_v2_input_contract','dsh_v2_publication_contract') ORDER BY name")]
    with monkeypatch.context() as broken:
        broken.delitem(gateway_db._MIGRATIONS, 103, raising=False)
        broken.setattr(schema, "MIGRATIONS", ((103, schema.MIGRATIONS[0][1]+"SELECT * FROM missing_registry_fixture;"),))
        with pytest.raises(sqlite3.OperationalError, match="missing_registry_fixture"):
            database.connect()
        with sqlite3.connect(database.db_path) as conn:
            assert conn.execute("SELECT name FROM sqlite_master WHERE name='dsh_producer_versions'").fetchone() is None
            assert conn.execute("SELECT name,sql FROM sqlite_master WHERE name IN ('dsh_v2_input_contract','dsh_v2_publication_contract') ORDER BY name").fetchall() == triggers
            assert conn.execute("SELECT version FROM schema_migrations WHERE version=103").fetchone() is None
    with database.connect() as conn:
        assert [tuple(row) for row in conn.execute("SELECT * FROM dsh_investigation_inputs")] == original_receipts
        assert [tuple(row) for row in conn.execute("SELECT * FROM dsh_input_cutovers ORDER BY cutover_id")] == cutovers
        assert conn.execute("SELECT count(*) FROM dsh_input_cutover_members").fetchone()[0] == 0
        assert conn.execute("SELECT state FROM dsh_producer_versions").fetchone()[0] == "active"


@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize("code", ["producer_version_unknown", "producer_descriptor_mismatch", "producer_version_retired"])
def test_http_maps_named_registry_failures_to_503(method, code):
    from apps.aiops_k8s_gateway.dsh_investigation_http import (
        DshInvestigationHTTPAdapter,
    )
    def fail(*args, **kwargs):
        raise ProducerVersionError(code)
    responses = []
    path = "/api/v1/investigations/inv/analysis"+("/inputs" if method == "POST" else "")
    handler = SimpleNamespace(command=method, path=path, headers={"Content-Length": "2"},
                              read_json_body=dict, write_json=lambda status, value: responses.append((status, value)))
    adapter = DshInvestigationHTTPAdapter(SimpleNamespace(analysis=fail, submit_input=fail),
        lambda _: (SimpleNamespace(token="session"), "cookie"), lambda *_: True, lambda _: "req",
        lambda error, message, request: {"error": {"code": error}})
    assert adapter.dispatch(handler, path)
    assert responses == [(503, {"error": {"code": code}})]


def _scene_105(tmp_path, monkeypatch, disposition='pending'):
    from dsh_investigation_fixtures import current_view, ingest
    from test_gateway_dsh_investigation_cutover import setup_evidence
    with monkeypatch.context() as parent:
        parent.setattr(schema, 'MIGRATIONS', tuple(m for m in schema.MIGRATIONS if m[0] <= 105))
        parent.delitem(gateway_db._MIGRATIONS, 106, raising=False)
        state, incidents, core, runtime = setup_evidence(tmp_path)
        incident, inv = ingest(incidents, monkeypatch)
        core.reconcile_due()
        if disposition in {'invalid', 'pending_fenced'}:
            view = current_view(runtime)
            view['result']['text'] = '```json\n'+view['result']['text']+'\n```'
        if disposition in {'published', 'invalid'}:
            core.analysis(state.session(), inv, request_id='parent105')
        with state.database.connect() as conn:
            assert conn.execute('SELECT max(version) FROM schema_migrations').fetchone()[0] == 105
            assert active_in(conn)[0] == D00_DIGEST
    return state, incidents, core, runtime, incident, inv


def test_text_switch_frozen_descriptor_and_reopen_match_code_exactly(tmp_path):
    database = gateway_db.GatewayDatabase(tmp_path/'switch.db')
    previous = None
    for _ in range(2):
        with database.connect() as conn:
            rows = [tuple(r) for r in conn.execute('SELECT * FROM dsh_producer_versions ORDER BY digest')]
            assert previous is None or rows == previous
            previous = rows
            assert {r[0]: r[2] for r in rows} == {D00_DIGEST:'draining', TEXT_DIGEST:'active'}
            assert active_in(conn) == (TEXT_DIGEST, known_descriptor(TEXT_DIGEST))
            for row in rows:
                assert row[1] == canonical_json(known_descriptor(row[0])).decode()
                assert row[4] >= row[3]
            assert known_descriptor(TEXT_DIGEST)['repair'] == {'mode':'none', 'max_new_inputs':0}
            assert hashlib.sha256(canonical_json(known_descriptor(TEXT_DIGEST))).hexdigest() == TEXT_DIGEST
            assert conn.execute('SELECT count(*) FROM schema_migrations WHERE version=106').fetchone()[0] == 1
            assert conn.execute('PRAGMA foreign_key_check').fetchall() == []


@pytest.mark.parametrize('disposition', ['pending', 'pending_fenced', 'published', 'invalid'])
def test_text_switch_preserves_real_105_history_and_draining_completion(tmp_path, monkeypatch, disposition):
    from dsh_investigation_fixtures import query_count
    from test_gateway_dsh_investigation_cutover import business_rows
    from test_gateway_dsh_investigation_text import checks, reopen
    state, _, core, runtime, _, inv = _scene_105(tmp_path, monkeypatch, disposition)
    with sqlite3.connect(state.database.db_path) as conn:
        before = business_rows(conn)
    with state.database.connect() as conn:
        assert business_rows(conn) == before
        assert active_in(conn)[0] == TEXT_DIGEST
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
    first = core.analysis(state.session(), inv, request_id='after106')
    assert first['result_projected'] is (disposition in {'pending', 'published'})
    assert first['latest_submission']['producer_digest'] == D00_DIGEST
    assert 'output_unwrapped' not in first['latest_submission'] and checks(state) == []
    with state.database.connect() as conn:
        after = business_rows(conn)
        if disposition in {'published', 'invalid'}:
            assert after == before
    core = reopen(state, core, runtime)
    for _ in range(2):
        assert core.analysis(state.session(), inv, request_id='reopen106') == first
        assert core.reconcile_due() == 0
    with state.database.connect() as conn:
        assert business_rows(conn) == after
    assert len(runtime.inputs) == 1 and query_count(state) == 2
    if disposition == 'pending':
        core.submit_input(state.session(), inv, {'action':'continue', 'content':'解释原快照',
            'idempotency_key':'new-active', 'expected_cursor':first['cursor']}, request_id='ordinary106')
        new = core.analysis(state.session(), inv, request_id='new106')
        assert new['result_projected'] and new['latest_submission']['producer_digest'] == TEXT_DIGEST
        with state.database.connect() as conn:
            assert tuple(conn.execute('SELECT * FROM dsh_investigation_inputs ORDER BY rowid LIMIT 1').fetchone()) == after['dsh_investigation_inputs'][0]
        assert len(runtime.inputs) == 2 and len(checks(state)) == 1 and query_count(state) == 2


@pytest.mark.parametrize('kind', ['raw', 'fenced', 'format', 'semantic'])
def test_text_switch_new_ordinary_inputs_use_only_active_without_repair(tmp_path, monkeypatch, kind):
    from dsh_investigation_fixtures import current_view, ingest, query_count
    from test_gateway_dsh_investigation_cutover import setup_evidence
    from test_gateway_dsh_investigation_text import checks, reopen
    state, incidents, core, runtime = setup_evidence(tmp_path)
    incident, inv = ingest(incidents, monkeypatch)
    core.reconcile_due()
    view = current_view(runtime)
    value = json.loads(view['result']['text'])
    if kind == 'format': value['unknowns'] = None
    if kind == 'semantic': value['fact_refs'] = ['not-delivered']
    text = json.dumps(value)
    view['result']['text'] = text if kind == 'raw' else '```json\n'+text+'\n```'
    first = core.analysis(state.session(), inv, request_id='active106')
    valid = kind in {'raw', 'fenced'}
    assert first['result_projected'] is valid
    assert first['latest_submission']['producer_digest'] == TEXT_DIGEST
    assert runtime.inputs[0]['content'].startswith(known_descriptor(TEXT_DIGEST)['prompt'])
    audit = checks(state)
    assert len(audit) == 1 and audit[0]['producer_digest'] == TEXT_DIGEST
    assert audit[0]['output_unwrapped'] == (kind != 'raw')
    assert audit[0]['output_sha256'] == hashlib.sha256(view['result']['text'].encode()).hexdigest()
    assert audit[0]['error_category'] == {'format':'additional_property', 'semantic':'invalid_reference'}.get(kind)
    with state.database.connect() as conn:
        row = dict(conn.execute('SELECT * FROM dsh_investigation_inputs').fetchone())
        assert row['terminal_record_json'] == audit[0]['terminal_record_json']
        assert row['input_id'] == audit[0]['input_id'] and 'retry_of' not in row
    assert (incidents.workbench(incident, team_ids=None, actor_capabilities=[])['judgment'] is not None) is valid
    core = reopen(state, core, runtime)
    assert core.analysis(state.session(), inv, request_id='repeat106') == first
    assert core.reconcile_due() == 0 and checks(state) == audit
    assert len(runtime.inputs) == 1 and query_count(state) == 2


@pytest.mark.parametrize('bad', ['schema', 'generation', 'digest', 'publication', 'cutover'])
def test_text_switch_draining_keeps_original_sql_publication_and_insert_gates(tmp_path, monkeypatch, bad):
    owner, _, _, _, _, _ = _scene_105(tmp_path, monkeypatch)
    with owner.database.connect() as conn:
        row = dict(conn.execute('SELECT * FROM dsh_investigation_inputs').fetchone())
        assert row['producer_digest'] == D00_DIGEST and active_in(conn)[0] == TEXT_DIGEST
        values = {**row, 'input_id':'ordinary-old', 'idempotency_key':'ordinary-old',
                  'input_json':'{"reason":"format_repair","retry_of":"parent"}'}
        with pytest.raises(sqlite3.IntegrityError, match='v2 input contract required'):
            conn.execute('INSERT INTO dsh_investigation_inputs ('+','.join(values)+') VALUES ('+','.join('?' for _ in values)+')', list(values.values()))
        if bad in {'schema', 'generation', 'digest'}:
            conn.execute('DROP TRIGGER dsh_receipt_contract_immutable')
            column = {'schema':'expected_result_schema', 'generation':'evidence_generation', 'digest':'producer_digest'}[bad]
            conn.execute(f'UPDATE dsh_investigation_inputs SET {column}=?', ('f'*64 if bad == 'digest' else 'other',))
        if bad == 'cutover':
            conn.execute('DROP TRIGGER dsh_cutover_members_no_add')
            conn.execute("INSERT INTO dsh_input_cutover_members VALUES (?,'x_investigation_v2',NULL,'withheld_legacy_cutover','{}',?)", (row['input_id'], 'a'*64))
        with pytest.raises(sqlite3.IntegrityError, match='frozen input cannot publish'):
            conn.execute('UPDATE dsh_investigation_inputs SET projected=1,publication=?', ('pending' if bad == 'publication' else 'published',))


def test_text_switch_mismatched_new_descriptor_stops_before_ordinary_receipt(tmp_path, monkeypatch):
    from dsh_investigation_fixtures import ingest
    from test_gateway_dsh_investigation_cutover import setup_evidence
    state, incidents, core, runtime = setup_evidence(tmp_path)
    _, inv = ingest(incidents, monkeypatch)
    with state.database.connect() as conn:
        conn.execute('DROP TRIGGER dsh_producer_immutable')
        conn.execute("UPDATE dsh_producer_versions SET descriptor_json='{}' WHERE state='active'")
    with pytest.raises(ProducerVersionError, match='producer_descriptor_mismatch'):
        core.submit_input(state.session(), inv, {'action':'confirm_query', 'content':'query',
            'idempotency_key':'mismatch106', 'expected_cursor':None}, request_id='mismatch106')
    assert runtime.inputs == []
    with state.database.connect() as conn:
        assert conn.execute('SELECT count(*) FROM dsh_investigation_inputs').fetchone()[0] == 0
        assert conn.execute('SELECT count(*) FROM dsh_investigation_output_checks').fetchone()[0] == 0


@pytest.mark.parametrize('failure', ['insert', 'marker', 'interrupt'])
def test_text_switch_transaction_failure_or_interrupt_keeps_one_old_active_and_retries(tmp_path, monkeypatch, failure):
    state, _, _, _, _, _ = _scene_105(tmp_path, monkeypatch)
    database = state.database
    connect = sqlite3.connect
    with connect(database.db_path) as conn:
        before = conn.execute('SELECT * FROM dsh_producer_versions').fetchall()
        if failure == 'insert':
            conn.execute("CREATE TRIGGER reject_switch BEFORE INSERT ON dsh_producer_versions BEGIN SELECT RAISE(ABORT,'switch insert failed'); END")
    with monkeypatch.context() as broken:
        broken.delitem(gateway_db._MIGRATIONS, 106, raising=False)
        if failure == 'marker':
            broken.setattr(schema, 'MIGRATIONS', tuple((v, sql+'SELECT * FROM missing_switch_marker;' if v == 106 else sql) for v, sql in schema.MIGRATIONS))
        if failure == 'interrupt':
            def interrupting_connect(*args, **kwargs):
                conn = connect(*args, **kwargs)
                def trace(sql):
                    if sql.lstrip().startswith('INSERT INTO dsh_producer_versions\n'):
                        conn.set_progress_handler(lambda: 1, 1)
                conn.set_trace_callback(trace)
                return conn
            broken.setattr(sqlite3, 'connect', interrupting_connect)
        with pytest.raises(sqlite3.Error, match={'insert':'switch insert failed', 'marker':'missing_switch_marker', 'interrupt':'interrupted'}[failure]):
            database.connect()
    with connect(database.db_path) as conn:
        assert conn.execute('SELECT * FROM dsh_producer_versions').fetchall() == before
        assert conn.execute('SELECT version FROM schema_migrations WHERE version=106').fetchall() == []
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
        if failure == 'insert': conn.execute('DROP TRIGGER reject_switch')
    for _ in range(2):
        with database.connect() as conn:
            assert active_in(conn)[0] == TEXT_DIGEST
            assert [tuple(r) for r in conn.execute('SELECT digest,state FROM dsh_producer_versions ORDER BY state')] == [(TEXT_DIGEST,'active'), (D00_DIGEST,'draining')]
            assert conn.execute('SELECT count(*) FROM schema_migrations WHERE version=106').fetchone()[0] == 1


def test_text_switch_draining_completion_still_rechecks_current_binding(tmp_path, monkeypatch):
    from dsh_investigation_fixtures import query_count
    from test_gateway_dsh_investigation_text import checks
    state, _, core, runtime, _, inv = _scene_105(tmp_path, monkeypatch)
    with state.database.connect() as conn:
        assert active_in(conn)[0] == TEXT_DIGEST
    def revoke():
        runtime.before_view = None
        with state.database.connect() as conn:
            conn.execute('UPDATE resource_bindings SET revision=revision+1')
    runtime.before_view = revoke
    core.analysis(state.session(), inv, request_id='draining-binding')
    with state.database.connect() as conn:
        row = dict(conn.execute('SELECT * FROM dsh_investigation_inputs').fetchone())
        assert row['producer_digest'] == D00_DIGEST and not row['projected']
        assert conn.execute('SELECT error_code FROM dsh_investigations').fetchone()[0] == 'scope_changed'
        assert conn.execute('SELECT count(*) FROM investigation_judgments').fetchone()[0] == 0
    assert checks(state) == [] and len(runtime.inputs) == 1 and query_count(state) == 2
