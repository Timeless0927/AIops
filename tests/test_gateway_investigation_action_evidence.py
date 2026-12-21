"""Input-bound preflight Evidence through real authorization, SQLite and Commands."""
import copy
import hashlib
import itertools
import json
import sqlite3
from pathlib import Path

import pytest
import jsonschema

from aiops.contracts.dsh import canonical_json
from aiops.contracts.dsh_investigation import EXPECTED_RESULT_SCHEMA, EVIDENCE_GENERATION, PRODUCER_DIGEST
from aiops.contracts.governed_action import AUTOMATION_EXECUTION_AVAILABLE
from apps.aiops_k8s_gateway import gateway_db
from apps.aiops_k8s_gateway.dsh_investigations import DshInvestigations
from apps.aiops_k8s_gateway.gateway_db import token_hash
from apps.aiops_k8s_gateway.investigation_action_evidence import InvestigationActionEvidence
from apps.aiops_k8s_gateway.investigation_action_evidence_schema import MIGRATIONS
from apps.aiops_k8s_gateway.investigation_evidence import InvestigationEvidenceSink, gateway_evidence_steps_in
from apps.aiops_k8s_gateway.resource_authorization import ResourceReadError
from apps.aiops_k8s_gateway.resource_reads import ResourceReads
from dsh_gateway_fixtures import deployment
from dsh_investigation_fixtures import ingest, query_count
from test_gateway_dsh_investigation_cutover import receipt, setup_evidence


def live_deployment():
    value = deployment()
    value["spec"].update(paused=False, replicas=2)
    return value


def action_owner(state):
    return InvestigationActionEvidence(state.database, authorization=state.authorization,
        context_in=DshInvestigations.evidence_context_in, evidence_steps_in=gateway_evidence_steps_in,
        clock=lambda: state.now[0])


def reads_for(state, wait=None):
    ids = itertools.count()
    return ResourceReads(state.database, state.authorization, state.commands, clock=lambda: state.now[0],
        fact_id=lambda: f"g1-fact-{next(ids)}",
        wait_for_result=wait or (lambda command: state.finish_read(command, data=live_deployment())),
        acquisition_sink=InvestigationEvidenceSink(DshInvestigations.evidence_context_in))


@pytest.fixture
def acquisition(tmp_path, monkeypatch):
    state, incidents, core, runtime = setup_evidence(tmp_path)
    _, inv = ingest(incidents, monkeypatch)
    session = state.session()
    scope = state.authorization.authorize_resource_read(session, state.target_id, request_id="authorize-preflight")
    with state.database.connect() as conn:
        conn.execute("""INSERT INTO dsh_investigation_inputs
            (input_id,investigation_id,idempotency_key,request_hash,actor_id,action,admission,process_epoch,
             created_at,capacity_class,session_hash,expected_result_schema,evidence_generation,producer_digest)
             VALUES ('g1-input',?,'g1-key',?,?,'start','reserved','g1',?,'interactive',?,?,?,?)""",
            (inv, "a"*64, session.actor.actor_id, state.now[0], token_hash(session.token),
             EXPECTED_RESULT_SCHEMA, EVIDENCE_GENERATION, PRODUCER_DIGEST))
    return state, inv, scope, action_owner(state)


def collect(env, *, reads=None):
    state, inv, scope, owner = env
    return owner.collect_preflight(scope, reads=reads or reads_for(state), investigation_id=inv,
                                   input_id="g1-input", request_id="g1-input")


def accepted(env, *, scope=None, owner=None):
    state, inv, original, original_owner = env
    with state.database.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        return (owner or original_owner).accepted_preflight_in(conn, scope=scope or original,
            investigation_id=inv, input_id="g1-input", now=state.now[0])


def stored(env):
    state, inv, _, _ = env
    with state.database.connect() as conn:
        return ([dict(r) for r in conn.execute("SELECT * FROM investigation_action_preflights")],
                [dict(r) for r in conn.execute("SELECT * FROM evidence_steps WHERE investigation_id=?", (inv,))],
                [dict(r) for r in conn.execute("SELECT * FROM investigation_events WHERE investigation_id=?", (inv,))])


def test_preflight_is_durable_before_model_and_reopen_reads_original_fact_without_io(acquisition):
    state, inv, scope, owner = acquisition
    def wait(command):
        records, steps, _ = stored(acquisition)
        assert records == [] and len(steps) == 1 and steps[0]["state"] == "running"
        assert steps[0]["observed_at"] is None and steps[0]["evidence_references_json"] == "[]"
        # A separate writer succeeds while the Adapter runs outside the transaction.
        with state.database.connect() as conn:
            conn.execute("UPDATE clusters SET display_name='read-in-progress'")
        return state.finish_read(command, data=live_deployment())
    fact = collect(acquisition, reads=reads_for(state, wait))
    original = stored(acquisition)
    assert len(original[0]) == 1 and original[1][0]["state"] == "succeeded"
    row = original[0][0]
    assert row["command_ref"] == fact["command_ref"] and row["step_id"] == "preflight:g1-input"
    assert row["fact_digest"] == hashlib.sha256(canonical_json(fact)).hexdigest()
    state.now[0] += 4
    result = accepted(acquisition, owner=action_owner(state))
    assert result["fact"] == fact and result["expires_at"] == original[1][0]["expires_at"]
    assert accepted(acquisition) == result and stored(acquisition) == original and query_count(state) == 1
    with state.database.connect() as conn:
        row = conn.execute("SELECT command_ref,fact_json FROM dsh_investigation_inputs WHERE input_id='g1-input'").fetchone()
        assert tuple(row) == (None, None)  # Independent fact never replaces ordinary model snapshot.
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        for sql in ("UPDATE investigation_action_preflights SET fact_json='{}'", "DELETE FROM investigation_action_preflights"):
            with pytest.raises(sqlite3.IntegrityError, match="Investigation preflight"):
                conn.execute(sql)
    assert all(secret not in json.dumps(result) for secret in ("env-secret", "annotation-secret", "connector-test-secret"))
    assert AUTOMATION_EXECUTION_AVAILABLE is False


@pytest.mark.parametrize("failure", ["fact", "step", "audit"])
def test_delivery_failure_rolls_back_fact_terminal_and_success_events(acquisition, monkeypatch, failure):
    state, _, _, owner = acquisition
    def wait(command):
        result = state.finish_read(command, data=live_deployment())
        with state.database.connect() as conn:
            if failure == "fact":
                conn.execute("""CREATE TRIGGER reject_preflight BEFORE INSERT ON investigation_action_preflights
                    BEGIN SELECT RAISE(ABORT,'injected delivery failure'); END""")
            elif failure == "step":
                conn.execute("""CREATE TRIGGER reject_terminal BEFORE UPDATE ON evidence_steps
                    WHEN NEW.state='succeeded' BEGIN SELECT RAISE(ABORT,'injected delivery failure'); END""")
        if failure == "audit":
            original = state.authorization.audit_authorized_in
            def audit(conn, scope, request, action, *args):
                if action == "resource_read_deliver":
                    raise RuntimeError("injected delivery failure")
                return original(conn, scope, request, action, *args)
            monkeypatch.setattr(state.authorization, "audit_authorized_in", audit)
        return result
    with pytest.raises((sqlite3.IntegrityError, RuntimeError), match="injected delivery failure"):
        collect(acquisition, reads=reads_for(state, wait))
    records, steps, events = stored(acquisition)
    assert records == [] and [s["state"] for s in steps] == ["running"]
    assert steps[0]["observed_at"] is None
    assert not any(json.loads(e["payload_json"]).get("state") == "succeeded" for e in events)
    assert accepted(acquisition) is None


def test_initial_evidence_audit_failure_prevents_any_command(acquisition):
    state, _, _, _ = acquisition
    with state.database.connect() as conn:
        conn.execute("""CREATE TRIGGER reject_start BEFORE INSERT ON admin_audit
            WHEN NEW.action='evidence_attempt' BEGIN SELECT RAISE(ABORT,'start audit failed'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="start audit failed"):
        collect(acquisition)
    assert query_count(state) == 0 and stored(acquisition)[0:2] == ([], [])


@pytest.mark.parametrize("phase", ["before_start", "before_delivery", "after_accept"])
def test_original_session_revocation_never_delivers_or_reclassifies_fact(acquisition, phase):
    state, inv, scope, owner = acquisition
    def revoke():
        state.sessions.revoke(scope._session.token)
    def wait(command):
        result = state.finish_read(command, data=live_deployment())
        revoke()
        return result
    if phase == "before_start":
        revoke()
    if phase != "after_accept":
        with pytest.raises(ResourceReadError):
            collect(acquisition, reads=reads_for(state, wait if phase == "before_delivery" else None))
        assert stored(acquisition)[0] == []
        assert query_count(state) == (phase == "before_delivery")
    else:
        collect(acquisition)
        revoke()
        with pytest.raises(ResourceReadError):
            accepted(acquisition)
    new_scope = state.authorization.authorize_resource_read(state.session(), state.target_id, request_id="new-login")
    with pytest.raises(ResourceReadError, match="input"):
        accepted(acquisition, scope=new_scope)
    assert query_count(state) == (phase != "before_start")


@pytest.mark.parametrize("change", ["binding", "environment", "expired", "future"])
def test_accepted_fact_requires_current_scope_and_original_observation(acquisition, change):
    state, _, scope, _ = acquisition
    collect(acquisition)
    original = stored(acquisition)
    if change in {"binding", "environment"}:
        with state.database.connect() as conn:
            conn.execute("UPDATE resource_bindings SET revision=revision+1" if change == "binding"
                         else "UPDATE clusters SET environment='test'")
    else:
        state.now[0] += 301 if change == "expired" else -1
    with pytest.raises(ResourceReadError):
        accepted(acquisition)
    assert stored(acquisition) == original and query_count(state) == 1


def test_replayed_attempt_never_reads_again_and_conflicting_fact_never_overwrites(acquisition):
    state, inv, scope, owner = acquisition
    fact = collect(acquisition)
    with pytest.raises(ResourceReadError) as replay:
        collect(acquisition)
    assert replay.value.code == "request_replayed" and query_count(state) == 1
    with state.database.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        owner.record_preflight_in(conn, scope=scope, investigation_id=inv, input_id="g1-input",
            step_id="preflight:g1-input", fact=fact, now=state.now[0])
        changed = copy.deepcopy(fact)
        changed["data"]["paused"] = True
        with pytest.raises(ResourceReadError):
            owner.record_preflight_in(conn, scope=scope, investigation_id=inv, input_id="g1-input",
                step_id="preflight:g1-input", fact=changed, now=state.now[0])
    assert accepted(acquisition)["fact"] == fact


@pytest.mark.parametrize("pending", [False, True])
def test_unavailable_preflight_preserves_unobserved_attempt_without_retry(acquisition, pending):
    state, _, _, _ = acquisition
    def wait(command):
        if pending:
            raise ResourceReadError("resource_read_failed", "controlled pending read")
        value = live_deployment()
        del value["spec"]["paused"]
        return state.finish_read(command, data=value)
    assert collect(acquisition, reads=reads_for(state, wait)) is None
    assert accepted(acquisition) is None and query_count(state) == 1
    records, steps, _ = stored(acquisition)
    assert records == [] and steps[0]["state"] == ("running" if pending else "failed")
    assert steps[0]["observed_at"] is None and steps[0]["result"] is None
    with state.database.connect() as conn:
        ref = conn.execute("SELECT command_or_call_ref FROM investigation_evidence_attempts WHERE attempt_id=?",
                           (steps[0]["id"],)).fetchone()[0]
        assert state.commands.get(ref)["status"] == ("queued" if pending else "succeeded")


@pytest.mark.parametrize("preflight_ok", [False, True])
def test_explicit_submission_keeps_model_snapshot_guidance_and_get_continue_read_only(tmp_path, monkeypatch, preflight_ok):
    state, incidents, core, runtime = setup_evidence(tmp_path)
    core.automatic_investigation_enabled = False
    incident, inv = ingest(incidents, monkeypatch)
    def wait(command):
        return state.finish_read(command, data=live_deployment() if preflight_ok else deployment())
    core.reads = reads_for(state, wait)
    session = state.session()
    payload = dict(action="confirm_query", content="Analyze", expected_cursor=None, idempotency_key="explicit-start")
    core.submit_input(session, inv, payload, request_id="explicit-start")
    first = receipt(state, inv)
    model = runtime.inputs[0]
    assert len(model["facts"]) == 1 and "spec" not in json.dumps(model)
    assert model["facts"][0]["query_type"] != "governed_preflight_fact.v1"
    assert query_count(state) == 2
    with state.database.connect() as conn:
        rows = conn.execute("SELECT * FROM investigation_action_preflights WHERE input_id=?", (first["input_id"],)).fetchall()
        assert len(rows) == int(preflight_ok)
        if rows:
            assert rows[0]["command_ref"] != first["command_ref"]
    before_reads, before_inputs = query_count(state), len(runtime.inputs)
    result = core.analysis(session, inv, request_id="read-result")
    assert result["result_projected"]
    # Exercise the direct HTTP consumer without a server or listener.
    from types import SimpleNamespace
    from apps.aiops_k8s_gateway.dsh_investigation_http import DshInvestigationHTTPAdapter
    responses = []
    path = f"/api/v1/investigations/{inv}/analysis"
    handler = SimpleNamespace(command="GET", headers={}, path=path,
        write_json=lambda status, body: responses.append((status, body)))
    adapter = DshInvestigationHTTPAdapter(core, lambda _:(session, "cookie"), lambda *_:True,
        lambda _:"g1-consumer", lambda code, message, request:{"error": {"code": code, "message": message}})
    assert adapter.dispatch(handler, path) and responses[-1][0] == 200
    spec = json.loads(Path("api/openapi/gateway-v1.json").read_text())
    jsonschema.Draft202012Validator(spec["components"]["schemas"]["DshInvestigationAnalysisResponse"],
        resolver=jsonschema.RefResolver.from_schema(spec)).validate(responses[-1][1])
    assert "governed_preflight_fact.v1" not in json.dumps(responses[-1][1])
    workbench = incidents.workbench(incident, team_ids=None, actor_capabilities=[])
    assert workbench["judgment"]["evidence_gate_status"] == "incomplete"
    assert workbench["recommended_actions"] and workbench["judgment"]["next_evidence_guidance"]
    core.analysis(session, inv, request_id="refresh")
    core.reconcile_due()
    core.submit_input(session, inv, payload, request_id="duplicate")
    assert (query_count(state), len(runtime.inputs)) == (before_reads, before_inputs)
    core.submit_input(session, inv, dict(action="continue", content="Explain", expected_cursor=result["cursor"],
        idempotency_key="continue"), request_id="continue")
    core.analysis(session, inv, request_id="continued-result")
    assert query_count(state) == before_reads and len(runtime.inputs) == before_inputs+1
    assert AUTOMATION_EXECUTION_AVAILABLE is False and core.automatic_investigation_enabled is False


def test_forward94_uses_real93_predecessor_and_rolls_back_then_retries(tmp_path, monkeypatch):
    sql = MIGRATIONS[0][1]
    with monkeypatch.context() as before:
        before.delitem(gateway_db._MIGRATIONS, 94)
        state, incidents, _, _ = setup_evidence(tmp_path)
        _, inv = ingest(incidents, monkeypatch)
        with state.database.connect() as conn:
            assert conn.execute("SELECT 1 FROM schema_migrations WHERE version=93").fetchone()
            original = {table: [tuple(r) for r in conn.execute(f"SELECT * FROM {table}")]
                for table in ("investigations", "dsh_investigation_inputs", "evidence_steps", "investigation_events")}
    monkeypatch.setitem(gateway_db._MIGRATIONS, 94, sql+"\nINSERT INTO missing_g1_migration VALUES (1);")
    with pytest.raises(sqlite3.OperationalError, match="missing_g1_migration"):
        state.database.connect()
    with sqlite3.connect(state.database.db_path) as conn:
        assert conn.execute("SELECT 1 FROM schema_migrations WHERE version=94").fetchone() is None
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='investigation_action_preflights'").fetchone() is None
        for table, rows in original.items():
            assert [tuple(r) for r in conn.execute(f"SELECT * FROM {table}")] == rows
    monkeypatch.setitem(gateway_db._MIGRATIONS, 94, sql)
    with state.database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM schema_migrations WHERE version=94").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM investigation_action_preflights").fetchone()[0] == 0
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        for table, rows in original.items():
            assert [tuple(r) for r in conn.execute(f"SELECT * FROM {table}")] == rows
    with state.database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM schema_migrations WHERE version=94").fetchone()[0] == 1
