"""Trusted Gateway classification and frozen receipt identity; no external I/O."""
import sqlite3

import pytest

from aiops.contracts.dsh import DshContractError, validate
from apps.aiops_k8s_gateway.change_requests import ChangeRequests
from apps.aiops_k8s_gateway.kubernetes_phase_approvals import KubernetesPhaseApprovals  # noqa: F401 - schema prerequisite
from apps.aiops_k8s_gateway.kubernetes_reconciliation import KubernetesReconciliations  # noqa: F401 - Command journal schema
from apps.aiops_k8s_gateway.dsh_investigations import DshInvestigations
from dsh_investigation_fixtures import setup, ingest, current_view
from test_gateway_dsh_chat import module, start
from dsh_gateway_fixtures import gateway_state


@pytest.mark.parametrize('field', ['capacity_class', 'execution_id', 'child_generation', 'actor_id', 'runtime_epoch'])
def test_public_inputs_reject_capacity_control_fields(field):
    chat = {'action': 'message', 'content': 'explain', 'idempotency_key': 'key', 'expected_cursor': None}
    investigation = {'action': 'continue', 'content': 'explain', 'idempotency_key': 'key', 'expected_cursor': 'cursor'}
    for schema, value in [('DshInput', chat), ('DshInvestigationInput', investigation)]:
        with pytest.raises(DshContractError):
            validate(schema, {**value, field: 'alert'})
    with pytest.raises(ValueError):
        ChangeRequests.validate_input('submit', {'desired_outcome': 'explain', 'context': '', 'idempotency_key': 'key', field: 'alert'})


def test_default_automatic_investigation_cannot_prompt_on_reconcile_or_get(tmp_path, monkeypatch):
    state, incidents, enabled_fixture, runtime = setup(tmp_path)
    _, investigation = ingest(incidents, monkeypatch)
    core = DshInvestigations(state.database, state.reads, runtime, lambda: runtime.digest,
        authorization=state.authorization, process_epoch='new-process', model_status=enabled_fixture.model_status,
        clock=lambda: state.now[0])
    for _ in range(3):
        assert core.reconcile_due() == 0
        core.analysis(state.session(), investigation, request_id='passive')
    assert runtime.inputs == []
    with state.database.connect() as conn:
        assert conn.execute('SELECT count(*) FROM dsh_investigation_inputs').fetchone()[0] == 0


def test_trusted_internal_alert_then_user_continue_freeze_different_classes(tmp_path, monkeypatch):
    state, incidents, core, runtime = setup(tmp_path)
    _, investigation = ingest(incidents, monkeypatch)
    assert core.reconcile_due() == 1  # Explicitly enabled synthetic Adapter only.
    view = core.analysis(state.session(), investigation, request_id='result')
    assert runtime.inputs[0]['capacity_class'] == 'alert' and runtime.inputs[0]['purpose'] == 'investigation'
    receipt, _ = core.submit_input(state.session(), investigation,
        {'action': 'continue', 'content': 'user explicit input', 'idempotency_key': 'continue', 'expected_cursor': view['cursor']},
        request_id='continue')
    assert runtime.inputs[-1]['capacity_class'] == 'interactive'
    with state.database.connect() as conn:
        rows = conn.execute('SELECT input_id,capacity_class,request_hash FROM dsh_investigation_inputs ORDER BY rowid').fetchall()
        assert [row['capacity_class'] for row in rows] == ['alert', 'interactive']
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE dsh_investigation_inputs SET capacity_class='alert' WHERE input_id=?", (receipt['input_id'],))


@pytest.mark.parametrize('field,bad', [('capacity_class', 'alert'), ('input_runtime_epoch', 'other'), ('input_profile_digest', 'b' * 64)])
def test_chat_rejects_wrong_frozen_view_identity(tmp_path, field, bad):
    state = gateway_state(tmp_path)
    core, chats, runtime = module(state)
    chat = chats.create(state.session().actor.actor_id, idempotency_key='capacity-chat', engine='dsh')
    receipt, _ = core.submit_input(state.session(), chat['id'], start(state.target_id), request_id='start')
    native_id = next(iter(runtime.states))
    runtime.states[native_id][field] = bad
    output = core.analysis(state.session(), chat['id'], request_id='read')
    assert output['execution'] == 'unknown' and 'result' not in output
    with state.database.connect() as conn:
        row = conn.execute('SELECT * FROM dsh_chat_inputs WHERE input_id=?', (receipt['input_id'],)).fetchone()
        assert row['capacity_class'] == 'interactive' and row['input_profile_digest'] == runtime.digest
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE dsh_chat_inputs SET capacity_class='alert' WHERE input_id=?", (receipt['input_id'],))


@pytest.mark.parametrize('field,bad', [('capacity_class', 'interactive'), ('input_runtime_epoch', 'current-read-epoch'), ('input_profile_digest', 'b' * 64)])
def test_investigation_wrong_original_identity_never_projects_result(tmp_path, monkeypatch, field, bad):
    state, incidents, core, runtime = setup(tmp_path)
    _, investigation = ingest(incidents, monkeypatch)
    core.reconcile_due()
    current_view(runtime)[field] = bad
    result = core.analysis(state.session(), investigation, request_id='mismatch')
    assert not result['result_projected']
    with state.database.connect() as conn:
        assert conn.execute('SELECT count(*) FROM investigation_judgments').fetchone()[0] == 0


def test_planning_freezes_class_and_rejects_mismatched_cold_read(tmp_path, monkeypatch):
    from change_planning_fixtures import setup as planning_setup
    scene = planning_setup(tmp_path, monkeypatch)
    scene.runtime.running = True
    _, identifier, receipt = scene.submit()
    native_id, sent = scene.runtime.calls[0]
    assert sent['capacity_class'] == 'interactive'
    scene.runtime.finish(native_id, {'status': 'needs_input', 'question': 'Which target?'})
    scene.runtime.views[native_id]['capacity_class'] = 'alert'
    scene.core.reconcile(receipt['input_id'])
    with scene.state.database.connect() as conn:
        row = conn.execute('SELECT * FROM dsh_change_planning_inputs WHERE input_id=?', (receipt['input_id'],)).fetchone()
        assert row['capacity_class'] == 'interactive' and row['admission'] == 'uncertain' and row['projected'] == 0
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE dsh_change_planning_inputs SET capacity_class='alert' WHERE input_id=?", (receipt['input_id'],))


def test_forward_chat_identity_migration_preserves_legacy_unknown_without_replay(tmp_path):
    state = gateway_state(tmp_path)
    core, chats, runtime = module(state)
    session = state.session()
    chat = chats.create(session.actor.actor_id, engine='dsh', idempotency_key='legacy-upgrade')
    receipt, _ = core.submit_input(session, chat['id'], start(state.target_id), request_id='before-upgrade')
    with state.database.connect() as conn:
        before = dict(conn.execute('SELECT * FROM dsh_chat_inputs WHERE input_id=?', (receipt['input_id'],)).fetchone())
        # Controlled old DB: remove only the new forward schema, preserving its input.
        conn.execute('DROP TRIGGER dsh_chat_class_required')
        conn.execute('DROP TRIGGER dsh_chat_identity_immutable')
        conn.execute('ALTER TABLE dsh_chat_inputs DROP COLUMN capacity_class')
        conn.execute('ALTER TABLE dsh_chat_inputs DROP COLUMN input_profile_digest')
        conn.execute('DELETE FROM schema_migrations WHERE version=79')
    with state.database.connect() as conn:
        after = dict(conn.execute('SELECT * FROM dsh_chat_inputs WHERE input_id=?', (receipt['input_id'],)).fetchone())
        assert after['capacity_class'] is None and after['input_profile_digest'] is None
        assert {key: value for key, value in after.items() if key not in {'capacity_class', 'input_profile_digest'}} == {
            key: value for key, value in before.items() if key not in {'capacity_class', 'input_profile_digest'}}
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
    assert core.analysis(session, chat['id'], request_id='cold-legacy')['execution'] == 'unknown'
    assert len(runtime.calls) == 1
