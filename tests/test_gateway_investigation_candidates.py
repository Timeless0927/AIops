"""X1 proposals and cutover through public owners; A6 feed is not implemented."""
import copy
import hashlib
import json
import sqlite3

import pytest

from aiops.contracts.dsh import canonical_json
from aiops.contracts.dsh_investigation import PRODUCER_DIGEST
from apps.aiops_k8s_gateway import gateway_db, remediation_policy_schema  # noqa: F401
from apps.aiops_k8s_gateway.dsh_investigations import DshInvestigations
from apps.aiops_k8s_gateway.dsh_producer_versions import active_in, require_receipt_in
from apps.aiops_k8s_gateway.governed_action_adapters import GovernedAdapterDescription
from apps.aiops_k8s_gateway.resource_types import ResourceTypes
from apps.aiops_k8s_gateway.tool_registry import ToolRegistry
from dsh_investigation_fixtures import Runtime, ingest, current_view, query_count
from test_gateway_dsh_investigation_cutover import setup_evidence, receipt, step_rows, old_input
from test_gateway_tool_display_spec import output_schema, display


def register_action(state, *, version=1, resource_type="k8s.deployment@1", lifecycle="enabled"):
    """Actual Registry lifecycle, pure descriptions, no mutation implementation."""
    if resource_type != "k8s.deployment@1":
        from test_gateway_resource_type_registration import enable
        enable(ResourceTypes(state.database, clock=lambda: state.now[0]))
    descriptors = {
        ("fixture.restart", 1): GovernedAdapterDescription("mutate", (resource_type,),
            preflight="server_dry_run", post_check="annotation_and_rollout"),
        ("fixture.outcome", 1): GovernedAdapterDescription("read", (resource_type,),
            outcome_for=("fixture.restart", 1)),
    }
    registry = ToolRegistry(state.database, adapters=descriptors, mcp=None, clock=lambda: state.now[0])
    session = state.session("admin")
    def context():
        state.now[0] += .01
        state.sessions.mark_fresh(session.token)
        return dict(session=session, reason="offline X1 registration", request_id="x1-registration")
    base = dict(version=version, provider_kind="builtin", resource_types=[resource_type],
        input_schema={"type": "object", "properties": {}, "required": [], "additionalProperties": False},
        input_limits=None, output_schema=output_schema(), max_result_bytes=65536, timeout_seconds=12,
        description="Offline action contract", display=display(), action_display=None)
    outcome = registry.register(specification={**base, "tool_id": "x1_outcome", "risk": "read",
        "provider_ref": {"adapter": "fixture.outcome", "adapter_version": 1}}, **context())
    registry.transition(outcome["tool_revision"], state="approved", expected_seq=1, **context())
    action = registry.register(specification={**base, "tool_id": "x1_restart", "risk": "mutate",
        "provider_ref": {"adapter": "fixture.restart", "adapter_version": 1},
        "action_display": {"label": "Restart", "description": "Offline proposal", "argument_fields": [],
                           "impact_template": "Restart"},
        "governed_action": {"idempotency": "execution_id", "outcome_query": outcome["tool_revision"],
            "preflight": "server_dry_run", "post_check": "annotation_and_rollout", "rollback": "none",
            "reversible": False, "execution_timeout_seconds": 300}}, **context())
    if lifecycle != "draft":
        action = registry.transition(action["tool_revision"], state="approved", expected_seq=1, **context())
    if lifecycle not in {"draft", "approved"}:
        action = registry.transition(action["tool_revision"], state="enabled", expected_seq=2, **context())
    if lifecycle in {"disabled", "revoked"}:
        action = registry.transition(action["tool_revision"], state=lifecycle, expected_seq=3, **context())
    return registry, {"action_revision": action["tool_revision"], "arguments": {}}


def propose(runtime, reference, *, extra=None):
    view = current_view(runtime)
    answer = json.loads(view["result"]["text"])
    answer["recommendations"][0]["action_reference"] = reference
    if extra:
        answer["recommendations"].append({**copy.deepcopy(answer["recommendations"][0]), **extra})
    view["result"]["text"] = json.dumps(answer)


def test_reference_is_frozen_readable_and_hash_bound_without_authorizing_execution(tmp_path, monkeypatch):
    state, incidents, core, runtime = setup_evidence(tmp_path)
    _, reference = register_action(state)
    incident, inv = ingest(incidents, monkeypatch)
    core.reconcile_due()
    propose(runtime, reference)
    assert core.analysis(state.session(), inv, request_id="proposal")["result_projected"]
    action = incidents.workbench(incident, team_ids=None, actor_capabilities=[])["recommended_actions"][0]
    assert action["action_reference"] == reference and action["gate"]["status"] == "incomplete"
    frozen = {key: action[key] for key in ("summary", "change_intent", "target", "evidence_step_ids", "safeguards", "action_reference")}
    assert action["hash"] == hashlib.sha256(canonical_json(frozen)).hexdigest()
    with state.database.connect() as conn:
        assert conn.execute("SELECT action_reference_json FROM recommended_actions").fetchone()[0] == canonical_json(reference).decode()
        with pytest.raises(sqlite3.IntegrityError, match="immutable recommended action"):
            conn.execute("UPDATE recommended_actions SET action_reference_json=NULL")
    _, second_ref = register_action(state, version=2)
    cursor = core.analysis(state.session(), inv, request_id="cursor")["cursor"]
    core.submit_input(state.session(), inv, dict(action="continue", content="Explain", idempotency_key="second",
                                               expected_cursor=cursor), request_id="second")
    propose(runtime, second_ref)
    core.analysis(state.session(), inv, request_id="second-result")
    actions = incidents.workbench(incident, team_ids=None, actor_capabilities=[])["recommended_actions"]
    assert len(actions) == 2 and next(a for a in actions if a["id"] == action["id"])["stale"]
    assert {a["hash"] for a in actions} == {action["hash"], hashlib.sha256(canonical_json({**frozen, "action_reference": second_ref})).hexdigest()}
    assert query_count(state) == 2 and len(runtime.inputs) == 2


@pytest.mark.parametrize("failure", ["unknown", "draft", "approved", "disabled", "revoked", "read", "resource",
    "arguments", "target", "actor", "bare_revision", "extra_reference", "v1", "missing_reference"])
def test_reference_rejects_entire_result_and_preserves_acquired_steps(tmp_path, monkeypatch, failure):
    state, incidents, core, runtime = setup_evidence(tmp_path)
    _, reference = register_action(state, lifecycle=failure if failure in {"draft", "approved", "disabled", "revoked"} else "enabled",
        resource_type="synthetic.netdevice@1" if failure == "resource" else "k8s.deployment@1")
    incident, inv = ingest(incidents, monkeypatch)
    core.reconcile_due()
    before = step_rows(state, inv)
    bad = copy.deepcopy(reference)
    if failure == "unknown": bad["action_revision"] = "unknown@1"
    if failure == "read": bad["action_revision"] = "x1_outcome@1"
    if failure in {"arguments", "target", "actor"}: bad["arguments"] = {failure: "forged"}
    if failure == "bare_revision": bad["action_revision"] = "x1_restart"
    if failure == "extra_reference": bad["execute"] = True
    propose(runtime, None, extra={"action_reference": bad})
    if failure in {"v1", "missing_reference"}:
        answer = json.loads(current_view(runtime)["result"]["text"])
        if failure == "v1": answer["schema_version"] = "investigation.v1"
        else: del answer["recommendations"][1]["action_reference"]
        current_view(runtime)["result"]["text"] = json.dumps(answer)
    view = core.analysis(state.session(), inv, request_id="denied")
    assert not view["result_projected"] and view["error_code"] == "invalid_output"
    workbench = incidents.workbench(incident, team_ids=None, actor_capabilities=[])
    assert workbench["judgment"] is None and workbench["recommended_actions"] == []
    assert step_rows(state, inv) == before and query_count(state) == 2 and len(runtime.inputs) == 1
    assert core.reconcile_due() == 0


def test_null_reference_publishes_guidance_and_publish_failure_rolls_back_all_actions(tmp_path, monkeypatch):
    state, incidents, core, runtime = setup_evidence(tmp_path)
    _, reference = register_action(state)
    incident, inv = ingest(incidents, monkeypatch)
    core.reconcile_due()
    propose(runtime, reference)
    with state.database.connect() as conn:
        conn.execute("CREATE TRIGGER fail_x1 BEFORE INSERT ON recommended_actions BEGIN SELECT RAISE(ABORT,'x1 storage'); END")
    before = step_rows(state, inv)
    with pytest.raises(sqlite3.IntegrityError, match="x1 storage"):
        core.analysis(state.session(), inv, request_id="rollback")
    with state.database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM investigation_judgments").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM recommended_actions").fetchone()[0] == 0
        assert receipt(state, inv)["projected"] == 0
        conn.execute("DROP TRIGGER fail_x1")
    propose(runtime, None)
    assert core.analysis(state.session(), inv, request_id="guidance")["result_projected"]
    action = incidents.workbench(incident, team_ids=None, actor_capabilities=[])["recommended_actions"][0]
    assert action["action_reference"] is None and step_rows(state, inv) == before
    assert query_count(state) == 2 and len(runtime.inputs) == 1


def predecessor_v1(tmp_path, monkeypatch, *, admission="submitted", material=True):
    """Keep the pre-92 requirement explicit; never relabel current receipts as v1."""
    with monkeypatch.context() as prior:
        prior.delitem(gateway_db._MIGRATIONS, 92)
        prior.delitem(gateway_db._MIGRATIONS, 93)
        state, incidents, core, runtime = setup_evidence(tmp_path, runtime=Runtime(result_schema="investigation.v1"))
        incident, inv = ingest(incidents, monkeypatch)
        with state.database.connect() as conn:
            digest, producer = active_in(conn)
        core.reconcile_due()
        with state.database.connect() as conn:
            current = conn.execute("SELECT * FROM dsh_investigation_inputs WHERE investigation_id=?", (inv,)).fetchone()
            assert current["producer_digest"] == digest
            assert require_receipt_in(conn, current, "dispatch") == producer
            assert {69, 89, 90, 91} <= {row[0] for row in conn.execute("SELECT version FROM schema_migrations")}
            assert conn.execute("SELECT count(*) FROM schema_migrations WHERE version=92").fetchone()[0] == 0
            conn.execute("UPDATE dsh_investigation_inputs SET admission=?,process_epoch='old-process' WHERE investigation_id=?", (admission, inv))
            if not material:
                conn.execute("UPDATE dsh_investigation_inputs SET input_json='{}' WHERE investigation_id=?", (inv,))
            conn.execute("UPDATE investigations SET status='failed' WHERE id=?", (inv,))
    return state, incidents, core, runtime, incident, inv


@pytest.mark.parametrize("admission", ["submitted", "uncertain", "reserved"])
@pytest.mark.parametrize("terminal", ["completed", "failed", "interrupted"])
def test_cutover_v1_keeps_real_steps_and_only_reconciles_exact_terminal_after_restart(tmp_path, monkeypatch, admission, terminal):
    state, incidents, core, runtime, _, inv = predecessor_v1(tmp_path, monkeypatch, admission=admission)
    # First connect performs 92 before any caller can start a v2 input.
    before = step_rows(state, inv)
    current_view(runtime)["execution"] = terminal
    restarted = DshInvestigations(state.database, state.reads, runtime, lambda: runtime.digest,
        authorization=state.authorization, process_epoch="new-process", model_status=core.model_status,
        clock=lambda: state.now[0], automatic_investigation_enabled=False)
    view = restarted.analysis(state.session(), inv, request_id="old-terminal")
    assert view["legacy_terminal"]["execution"] == terminal and view["legacy_terminal"]["result_text"]
    assert not view["result_projected"] and view["allowed_actions"] == []
    with state.database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM recommended_actions").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM investigation_judgments").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM investigation_events WHERE event_type='diagnosis.output'").fetchone()[0] == 0
        frozen = [tuple(row) for row in conn.execute("SELECT * FROM dsh_input_cutover_members")]
    assert receipt(state, inv)["projected"] == 0 and receipt(state, inv)["terminal_reconciled"] == 1
    for _ in range(2):
        assert restarted.reconcile_due() == 0
        assert restarted.analysis(state.session(), inv, request_id="again")["legacy_terminal"] == view["legacy_terminal"]
        with state.database.connect() as conn:
            assert [tuple(row) for row in conn.execute("SELECT * FROM dsh_input_cutover_members")] == frozen
    assert step_rows(state, inv) == before and query_count(state) == len(runtime.inputs) == 1


@pytest.mark.parametrize("failure", ["format", "operation", "sequence"])
def test_cutover_unknown_never_unlocks_or_replays(tmp_path, monkeypatch, failure):
    state, incidents, core, runtime, incident, inv = predecessor_v1(tmp_path, monkeypatch, material=failure != "format")
    if failure == "operation": current_view(runtime)["input_operation_id"] = "another-input"
    if failure == "sequence": current_view(runtime)["turn_end_seq"] = -1
    view = core.analysis(state.session(), inv, request_id="unknown")
    assert view["legacy_terminal"]["execution"] == "unknown" and view["legacy_terminal"]["result_text"] is None
    from apps.aiops_k8s_gateway.incident import IncidentError
    with pytest.raises(IncidentError) as denied:
        incidents.reinvestigate(incident, session=state.session(), idempotency_key="denied")
    assert denied.value.code == "diagnosis_outcome_unknown"
    assert receipt(state, inv)["terminal_reconciled"] == 0 and len(runtime.inputs) == query_count(state) == 1


def test_cutover92_rollback_then_retry_preserves_predecessor_and_closes_v1_writes(tmp_path, monkeypatch):
    state, _, _, runtime, _, inv = predecessor_v1(tmp_path, monkeypatch)
    with sqlite3.connect(state.database.db_path) as conn:
        before = {name: list(conn.execute(f'SELECT * FROM "{name}"')) for name, in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
    sql = gateway_db._MIGRATIONS[92]
    with monkeypatch.context() as broken:
        broken.setitem(gateway_db._MIGRATIONS, 92, sql + "\nINSERT INTO missing_x92 VALUES (1);")
        with pytest.raises(sqlite3.OperationalError, match="missing_x92"):
            state.database.connect()
    with sqlite3.connect(state.database.db_path) as conn:
        assert {name: list(conn.execute(f'SELECT * FROM "{name}"')) for name in before} == before
        assert "action_reference_json" not in {row[1] for row in conn.execute("PRAGMA table_info(recommended_actions)")}
        assert conn.execute("SELECT count(*) FROM sqlite_master WHERE name='dsh_v2_input_contract'").fetchone()[0] == 0
    with state.database.connect() as conn:
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("SELECT count(*) FROM schema_migrations WHERE version=92").fetchone()[0] == 1
        assert conn.execute("SELECT producer_digest FROM dsh_input_cutovers WHERE cutover_id='x_investigation_v2'").fetchone()[0] == PRODUCER_DIGEST
        allowed_changes = {"recommended_actions", "dsh_investigation_inputs", "dsh_input_cutovers", "dsh_input_cutover_members", "schema_migrations", "admin_audit"}
        for name, rows in before.items():
            if name not in allowed_changes:
                assert [tuple(row) for row in conn.execute(f'SELECT * FROM "{name}"')] == rows
        with pytest.raises(sqlite3.IntegrityError, match="v2 input contract"):
            conn.execute("INSERT INTO dsh_investigation_inputs SELECT * FROM dsh_investigation_inputs")
        with pytest.raises(sqlite3.IntegrityError, match="frozen input"):
            conn.execute("UPDATE dsh_investigation_inputs SET projected=1,publication='published'")
        frozen = [tuple(row) for row in conn.execute("SELECT * FROM dsh_input_cutover_members")]
    with state.database.connect() as conn:
        assert [tuple(row) for row in conn.execute("SELECT * FROM dsh_input_cutover_members")] == frozen
    assert query_count(state) == len(runtime.inputs) == 1


def test_cutover_retains_original_e_membership_and_terminal_proof(tmp_path, monkeypatch):
    state, _, core, runtime, _, inv = old_input(tmp_path, monkeypatch)
    with monkeypatch.context() as prior:
        prior.delitem(gateway_db._MIGRATIONS, 92)
        prior.delitem(gateway_db._MIGRATIONS, 93)
        assert core.analysis(state.session(), inv, request_id="e-terminal")["legacy_terminal"]["execution"] == "completed"
        original = receipt(state, inv)
        with state.database.connect() as conn:
            e_record = tuple(conn.execute("SELECT * FROM dsh_input_cutovers").fetchone())
            e_member = tuple(conn.execute("SELECT * FROM dsh_input_cutover_members").fetchone())
    with state.database.connect() as conn:
        assert tuple(conn.execute("SELECT * FROM dsh_input_cutovers WHERE cutover_id='e_gateway_attempt_v1'").fetchone()) == e_record
        assert tuple(conn.execute("SELECT * FROM dsh_input_cutover_members WHERE cutover_id='e_gateway_attempt_v1'").fetchone()) == e_member
        assert conn.execute("SELECT count(*) FROM dsh_input_cutover_members WHERE input_id='old-input'").fetchone()[0] == 2
    assert receipt(state, inv) == original
    assert core.analysis(state.session(), inv, request_id="retained")["legacy_terminal"]["proof_digest"] == original["terminal_proof_digest"]
    assert len(runtime.inputs) == query_count(state) == 1


def test_cutover_published_v1_action_keeps_original_hash_and_reads_null_reference(tmp_path, monkeypatch):
    from apps.aiops_k8s_gateway.evidence_decisions import evidence_target_in
    from apps.aiops_k8s_gateway.dsh_investigation_results import native_terminal
    state, incidents, core, runtime, incident, inv = predecessor_v1(tmp_path, monkeypatch)
    with monkeypatch.context() as prior:
        prior.delitem(gateway_db._MIGRATIONS, 92)
        prior.delitem(gateway_db._MIGRATIONS, 93)
        # Fixed pre-92 published fixture: the legacy RA has no reference column.
        with state.database.connect() as conn:
            target = evidence_target_in(conn, inv)
            step_id = conn.execute("SELECT id FROM evidence_steps WHERE investigation_id=?", (inv,)).fetchone()[0]
            frozen = dict(summary="Historical guidance", change_intent="controlled_restart", target=target,
                          evidence_step_ids=[step_id], safeguards=["Explicit approval"])
            old_hash = hashlib.sha256(canonical_json(frozen)).hexdigest()
            conn.execute("""INSERT INTO recommended_actions
                (id,investigation_id,version,summary,change_intent,target_json,evidence_step_ids_json,
                 safeguards_json,gate_status,gate_reasons_json,action_hash,created_at)
                VALUES ('published-v1',?,1,?,?,?,?,?,'incomplete','[]',?,?)""",
                (inv, frozen["summary"], frozen["change_intent"], canonical_json(target).decode(),
                 json.dumps([step_id]), json.dumps(frozen["safeguards"]), old_hash, state.now[0]))
            link = dict(conn.execute("SELECT * FROM dsh_investigations WHERE investigation_id=?", (inv,)).fetchone())
            row = dict(conn.execute("SELECT * FROM dsh_investigation_inputs WHERE investigation_id=?", (inv,)).fetchone())
            terminal = native_terminal(current_view(runtime), receipt=row, link=link, health=runtime.health())
            conn.execute("UPDATE dsh_investigation_inputs SET projected=1,publication='published',terminal_record_json=?",
                         (canonical_json(terminal).decode(),))
            conn.execute("UPDATE dsh_investigations SET execution='completed'")
            conn.execute("UPDATE investigations SET status='completed' WHERE id=?", (inv,))
            original = tuple(conn.execute("SELECT * FROM recommended_actions").fetchone())
    view = core.analysis(state.session(), inv, request_id="published-history")
    assert view["result_projected"] and view["legacy_terminal"] is None
    action = incidents.workbench(incident, team_ids=None, actor_capabilities=[])["recommended_actions"][0]
    assert action["action_reference"] is None and action["hash"] == old_hash
    for _ in range(2):
        with state.database.connect() as conn:
            migrated = tuple(conn.execute("SELECT * FROM recommended_actions").fetchone())
            assert migrated[:-1] == original and migrated[-1] is None
            assert conn.execute("SELECT publication FROM dsh_investigation_inputs").fetchone()[0] == "published_history"
        core.reconcile_due()
    assert query_count(state) == len(runtime.inputs) == 1


def test_cutover92_digest_covers_every_old_input_and_never_extends_on_reopen(tmp_path, monkeypatch):
    from test_gateway_dsh_investigation_reconcile import _batch
    state, incidents, core, runtime, _, _ = predecessor_v1(tmp_path, monkeypatch)
    with monkeypatch.context() as prior:
        prior.delitem(gateway_db._MIGRATIONS, 92)
        prior.delitem(gateway_db._MIGRATIONS, 93)
        other = _batch(incidents, monkeypatch, count=1)[0]
        core.submit_input(state.session(), other, dict(action="confirm_query", content="Inspect", idempotency_key="other",
                                                     expected_cursor=None), request_id="old-second")
        with state.database.connect() as conn:
            old_ids = {row[0] for row in conn.execute("SELECT input_id FROM dsh_investigation_inputs")}
    with state.database.connect() as conn:
        cutover = dict(conn.execute("SELECT * FROM dsh_input_cutovers WHERE cutover_id='x_investigation_v2'").fetchone())
        members = [dict(row) for row in conn.execute("SELECT * FROM dsh_input_cutover_members WHERE cutover_id='x_investigation_v2' ORDER BY input_id")]
        assert len(members) == cutover["receipt_count"] == 2
        assert {row["input_id"] for row in members} == old_ids
        material = [{"snapshot": json.loads(row["snapshot_json"]), "expected_result_schema": row["expected_result_schema"],
                     "publication": row["publication"]} for row in members]
        assert cutover["receipt_set_digest"] == hashlib.sha256(json.dumps(material, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
        assert all(row["expected_result_schema"] == "investigation.v1" for row in members)
    with state.database.connect() as conn:
        assert dict(conn.execute("SELECT * FROM dsh_input_cutovers WHERE cutover_id='x_investigation_v2'").fetchone()) == cutover
        assert [dict(row) for row in conn.execute("SELECT * FROM dsh_input_cutover_members WHERE cutover_id='x_investigation_v2' ORDER BY input_id")] == members
    assert len(runtime.inputs) == query_count(state) == 2
