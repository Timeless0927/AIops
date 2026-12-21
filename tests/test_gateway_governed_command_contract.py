"""Command HTTP contracts with explicit callback cases and real owner consumers.

The accepted_evidence selector uses S4 and new owner facts; no worker runs.
"""

import json
import sqlite3
import threading
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import jsonschema
import pytest
from governed_action_fixtures import historical, state
from test_gateway_automation_execution import gate_workflow, s4_scene, wiring  # noqa: F401
from test_gateway_v1_governed_action_contract import (  # noqa: F401
    production_request,
    production_wiring,
)

from aiops.contracts.connector_journal import terminal_journal_evidence
from apps.aiops_k8s_gateway import (
    connector_command_http,
    connector_commands,
    gateway_db,
    main,
)
from apps.aiops_k8s_gateway.connector_command_governed_schema import SCHEMA_VERSION
from apps.aiops_k8s_gateway.connector_commands import (
    ConnectorCommandError,
    ConnectorCommands,
)
from apps.aiops_k8s_gateway.connector_identity import ConnectorIdentity

SPEC = json.loads((Path(__file__).parents[1] / 'api/openapi/gateway-v1.json').read_text())


def validate_schema(name, value):
    jsonschema.Draft202012Validator(
        {**SPEC, '$ref': '#/components/schemas/'+name},
    ).validate(value)


@pytest.fixture
def scene(tmp_path):
    setup = state(tmp_path)
    values = historical(setup, children=False)
    enrollments = setup.enrollments
    commands = ConnectorCommands(
        setup.database, clock=lambda: setup.now[0],
        available_connector_in=enrollments.require_available_connector_in,
        lease_identity_matches_in=enrollments.lease_identity_matches_in,
    )
    with setup.database.connect() as conn:
        # Synthetic owner side effect used only to check transaction rollback/routing.
        conn.execute('CREATE TABLE transport_callback_probe (stage TEXT, command_id TEXT)')
    enrollments.heartbeat('owned-credential', 'connector', 'cluster', status='online',
                          failure_summary='', request_id='transport-heartbeat')
    verification = commands.poll('connector', 'cluster', 0)
    commands.start(verification['id'], 'connector', 'cluster', verification['lease_id'])
    commands.submit_result(verification['id'], 'connector', 'cluster', verification['lease_id'],
        {'status': 'succeeded', 'stdout': '{"apiVersion":"v1","kind":"PodList","items":[]}',
         'stderr': '', 'exit_code': 0, 'truncated': False, 'error_code': None, 'error_message': None},
        request_id='transport-verification', result_handler=enrollments.record_verification_result_in)
    return SimpleNamespace(setup=setup, database=setup.database, commands=commands,
                           now=setup.now, values=values, fail=None, deadline=None, owner_calls=[])


def lease(scene, *, command_id='governed-1', grant_id=None, action='execute_governed_action'):
    frozen = scene.values['GovernedFrozenAction']
    grant = scene.values['GovernedGrant']
    with scene.database.connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        return scene.commands.lease_mutation_in(
            conn, command_id=command_id, connector_id='connector', cluster_id='cluster',
            namespace='payments', action=action,
            parameters={'action': frozen, 'grant': {'id': grant_id or grant['id'],
                'execution_id': frozen['execution_id'], 'action_hash': grant['action_hash']}},
            grant_id=grant_id or grant['id'], grant_expires_at=scene.now[0]+20,
            action_hash=grant['action_hash'], now=scene.now[0],
        )


def owner_start(scene, conn, command_id, now):
    conn.execute('INSERT INTO transport_callback_probe VALUES (?,?)', ('start', command_id))
    scene.owner_calls.append('start')
    if scene.fail == 'start':
        raise ValueError('synthetic owner start rejected')
    return scene.deadline if scene.deadline is not None else now+300


def owner_result(scene, conn, command_id, _result, _now):
    conn.execute('INSERT INTO transport_callback_probe VALUES (?,?)', ('result', command_id))
    scene.owner_calls.append('result')
    if scene.fail == 'result':
        raise ValueError('synthetic owner result rejected')


def terminal(status='succeeded'):
    return {'status': status, 'stdout': '', 'stderr': '', 'exit_code': 0, 'truncated': False,
            'error_code': None, 'error_message': None,
            'execution': {'operation': 'patch', 'target': {'exists': True, 'uid': 'uid-1', 'resource_version': '42'},
                          'post_checks': [{'type': 'annotation_and_rollout', 'status': 'succeeded'}]}}


def http(scene, route, *, body=None, credential='owned-credential', hooks=True):
    payload = {'connector_id': 'connector', 'cluster_id': 'cluster', **(body or {})}
    handler = SimpleNamespace(headers={'Authorization': 'Bearer '+credential}, command='POST',
                              read_json_body=lambda: payload, response=None)
    handler.write_json = lambda status, value: setattr(handler, 'response', (int(status), value))
    def dispatch_governed(_connector, _cluster, *, request_id):
        scene.owner_calls.append('dispatch')
        return lease(scene)
    assert connector_command_http.dispatch(
        handler, '/api/v1/connectors/commands/'+route, scene.commands, ConnectorIdentity(scene.database),
        None, lambda _handler: 'transport-test', lambda header: header.removeprefix('Bearer '),
        lambda code, message, request_id: {'code': code, 'message': message, 'request_id': request_id},
        verification_result_handler=lambda *_args: pytest.fail('governed result reached old owner'),
        execution=SimpleNamespace(dispatch_next=lambda *_args, **_kwargs: None,
                                  record_started_in=lambda *_args: pytest.fail('governed start reached Phase')),
        governed_dispatcher=dispatch_governed if hooks else None,
        governed_start_handler=(lambda *args: owner_start(scene, *args)) if hooks else None,
        governed_result_handler=(lambda *args: owner_result(scene, *args)) if hooks else None,
    )
    return handler.response


def start(scene, command):
    return scene.commands.start(command['id'], 'connector', 'cluster', command['lease_id'],
                                governed_start_handler=lambda *args: owner_start(scene, *args))


def test_closed_poll_and_lease_do_not_dispatch(scene):
    assert connector_commands.AUTOMATION_EXECUTION_AVAILABLE is False
    assert http(scene, 'poll', body={'wait_seconds': 0}) == (200, {'request_id': 'transport-test', 'command': None})
    assert scene.owner_calls == []
    with pytest.raises(ConnectorCommandError) as exc:
        lease(scene)
    assert exc.value.code == 'automation_unavailable'
    with scene.database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM connector_commands WHERE action='execute_governed_action'").fetchone()[0] == 0


def test_real_http_poll_start_result_and_idempotency(scene, monkeypatch):
    monkeypatch.setattr(connector_commands, 'AUTOMATION_EXECUTION_AVAILABLE', True)
    status, polled = http(scene, 'poll', body={'wait_seconds': 0})
    assert status == 200
    command = polled['command']
    validate_schema('ConnectorCommandPollResponse', polled)
    assert command == scene.commands.get(command['id'])
    assert command['action'] == 'execute_governed_action'
    assert command['execution_grant_id'] == scene.values['GovernedGrant']['id']
    assert command['lease_expires_at'] == scene.now[0]+20
    with scene.database.connect() as conn:
        row = conn.execute('SELECT * FROM connector_commands WHERE id=?', (command['id'],)).fetchone()
        assert row['kubernetes_execution_grant_id'] is None and row['governed_grant_id'] == command['execution_grant_id']
    body = {'lease_id': command['lease_id']}
    status, ack = http(scene, command['id']+'/start', body=body)
    assert status == 200
    validate_schema('ConnectorCommandStartResponse', ack)
    assert http(scene, command['id']+'/start', body=body) == (200, ack)
    with scene.database.connect() as conn:
        assert conn.execute('SELECT execution_expires_at FROM connector_commands WHERE id=?', (command['id'],)).fetchone()[0] == scene.now[0]+300
    result = terminal()
    body.update(result=result, journal_evidence=terminal_journal_evidence(command['id'], result, recorded_at=scene.now[0]))
    validate_schema('ConnectorCommandResultSubmitRequest', {'connector_id': 'connector', 'cluster_id': 'cluster', **body})
    status, accepted = http(scene, command['id']+'/result', body=body)
    assert status == 200 and not accepted['idempotent']
    validate_schema('ConnectorCommandResultResponse', accepted)
    assert http(scene, command['id']+'/result', body=body)[1]['idempotent'] is True
    assert scene.owner_calls == ['dispatch', 'start', 'result']


@pytest.mark.parametrize('deadline', [True, float('nan'), 0, 1793577601.0])
def test_governed_start_deadline_and_callback_rollback(scene, monkeypatch, deadline):
    monkeypatch.setattr(connector_commands, 'AUTOMATION_EXECUTION_AVAILABLE', True)
    command = lease(scene)
    scene.deadline = deadline
    with pytest.raises(ConnectorCommandError) as exc:
        start(scene, command)
    assert exc.value.code == 'invalid_execution_deadline'
    assert scene.commands.get(command['id']) == command
    with scene.database.connect() as conn:
        assert conn.execute('SELECT count(*) FROM transport_callback_probe').fetchone()[0] == 0
        assert conn.execute('SELECT started_at FROM command_leases WHERE lease_id=?', (command['lease_id'],)).fetchone()[0] is None


def test_missing_owner_closed_start_auth_and_payload_cannot_select_owner(scene, monkeypatch):
    monkeypatch.setattr(connector_commands, 'AUTOMATION_EXECUTION_AVAILABLE', True)
    command = lease(scene)
    body = {'lease_id': command['lease_id']}
    assert http(scene, command['id']+'/start', body=body, credential='wrong')[0] == 401
    assert http(scene, command['id']+'/start', body={**body, 'owner': 'phase'})[0] == 400
    assert http(scene, command['id']+'/start', body=body, hooks=False)[0] == 409
    monkeypatch.setattr(connector_commands, 'AUTOMATION_EXECUTION_AVAILABLE', False)
    assert http(scene, command['id']+'/start', body=body)[0] == 409
    assert scene.commands.get(command['id']) == command
    assert scene.owner_calls == []


def test_callback_failure_rolls_back_start_and_result(scene, monkeypatch):
    monkeypatch.setattr(connector_commands, 'AUTOMATION_EXECUTION_AVAILABLE', True)
    command = lease(scene)
    scene.fail = 'start'
    with pytest.raises(ValueError, match='start rejected'):
        start(scene, command)
    assert scene.commands.get(command['id']) == command
    scene.fail = None
    start(scene, command)
    before = scene.commands.get(command['id'])
    scene.fail = 'result'
    result = terminal()
    with pytest.raises(ValueError, match='result rejected'):
        scene.commands.submit_result(command['id'], 'connector', 'cluster', command['lease_id'], result,
            journal_evidence=terminal_journal_evidence(command['id'], result, recorded_at=scene.now[0]),
            request_id='rollback', governed_result_handler=lambda *args: owner_result(scene, *args))
    assert scene.commands.get(command['id']) == before
    with scene.database.connect() as conn:
        assert [row[0] for row in conn.execute('SELECT stage FROM transport_callback_probe')] == ['start']


@pytest.mark.parametrize('change', ['missing', 'uid', 'operation', 'checks', 'status', 'post_check_status', 'journal'])
def test_governed_typed_result_and_journal_rejections(scene, monkeypatch, change):
    monkeypatch.setattr(connector_commands, 'AUTOMATION_EXECUTION_AVAILABLE', True)
    command = lease(scene)
    start(scene, command)
    before = scene.commands.get(command['id'])
    result = terminal()
    if change == 'missing':
        del result['execution']
    elif change == 'uid':
        result['execution']['target']['uid'] = 'other'
    elif change == 'operation':
        result['execution']['operation'] = 'delete'
    elif change == 'checks':
        result['execution']['post_checks'][0]['status'] = 'failed'
    elif change == 'status':
        result['status'] = 'post_check_failed'
    elif change == 'post_check_status':
        result.update(status='rejected', error_code='post_check_failed')
    evidence = terminal_journal_evidence(command['id'], result, recorded_at=scene.now[0])
    if change == 'journal':
        evidence['command_id'] = 'other'
    if change in {'missing', 'operation', 'checks', 'status', 'post_check_status'}:
        with pytest.raises(jsonschema.ValidationError):
            validate_schema('GovernedCommandTerminalResult', result)
    status, body = http(scene, command['id']+'/result', body={
        'lease_id': command['lease_id'], 'result': result, 'journal_evidence': evidence})
    assert status == 400
    assert body['code'] == ('untrusted_terminal_result' if change == 'journal' else 'invalid_command_result')
    assert scene.commands.get(command['id']) == before
    assert scene.owner_calls == ['start']


def test_governed_timeout_late_receipt_no_mutation_retry(scene, monkeypatch):
    monkeypatch.setattr(connector_commands, 'AUTOMATION_EXECUTION_AVAILABLE', True)
    command = lease(scene)
    start(scene, command)
    scene.now[0] += 301
    assert scene.commands.reconcile_unknown_outcomes() == 1
    assert scene.commands.get(command['id'])['status'] == 'unknown_outcome'
    scene.setup.enrollments.heartbeat('owned-credential', 'connector', 'cluster', status='online',
        failure_summary='', request_id='late-heartbeat')
    assert scene.commands.poll('connector', 'cluster', 0) is None
    with scene.database.connect() as conn:
        assert scene.commands.claim_transport_failures_in(conn, [(command['id'], 'started')], now=scene.now[0]) == [(command['id'], 'execution_outcome_unknown')]
    monkeypatch.setattr(connector_commands, 'AUTOMATION_EXECUTION_AVAILABLE', False)
    result = terminal()
    status, body = http(scene, command['id']+'/result', body={
        'lease_id': command['lease_id'], 'result': result,
        'journal_evidence': terminal_journal_evidence(command['id'], result, recorded_at=scene.now[0]-1)})
    assert status == 200 and body['late'] is True
    assert scene.commands.get(command['id'])['status'] == 'succeeded'


def test_governed_fk_exclusivity_and_grant_uniqueness(scene, monkeypatch):
    monkeypatch.setattr(connector_commands, 'AUTOMATION_EXECUTION_AVAILABLE', True)
    command = lease(scene)
    for command_id, grant_id in [('another-command', None), ('missing-grant-command', 'absent-grant')]:
        with pytest.raises(sqlite3.IntegrityError):
            lease(scene, command_id=command_id, grant_id=grant_id)
    with scene.database.connect() as conn:
        for assignments in ("action='get_resource'", "action='execute_kubernetes_change'", "governed_grant_id=NULL"):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute('UPDATE connector_commands SET '+assignments+' WHERE id=?', (command['id'],))
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []


@pytest.mark.parametrize('failure', [None, 'sql', 'version'])
def test_forward_migration_preserves_rows_leases_and_inbound_references(tmp_path, monkeypatch, failure):
    migration = gateway_db._MIGRATIONS[SCHEMA_VERSION]
    with monkeypatch.context() as registry:
        registry.delitem(gateway_db._MIGRATIONS, SCHEMA_VERSION)
        registry.delitem(gateway_db._MIGRATION_FK_OFF, SCHEMA_VERSION)
        setup = state(tmp_path)
        with setup.database.connect() as conn:
            conn.execute('CREATE TABLE transport_inbound_ref (command_id TEXT REFERENCES connector_commands(id))')
            command_id = conn.execute('SELECT id FROM connector_commands LIMIT 1').fetchone()[0]
            conn.execute('INSERT INTO transport_inbound_ref VALUES (?)', (command_id,))
            columns = [r[1] for r in conn.execute('PRAGMA table_info(connector_commands)')]
            before = [tuple(r) for r in conn.execute('SELECT * FROM connector_commands')]
            conn.execute("INSERT INTO command_leases VALUES ('retained-lease',?,'connector',1,2,NULL)", (command_id,))
    assert gateway_db._MIGRATIONS[96] == migration
    if failure == 'version':
        with sqlite3.connect(setup.database.db_path) as conn:
            conn.execute("CREATE TRIGGER reject_96 BEFORE INSERT ON schema_migrations WHEN NEW.version=96 BEGIN SELECT RAISE(ABORT,'synthetic version failure'); END")
    if failure:
        with monkeypatch.context() as broken:
            if failure == 'sql':
                broken.setitem(gateway_db._MIGRATIONS, 96, migration+';SELECT missing_column;')
            with pytest.raises(sqlite3.Error):
                setup.database.connect()
        with sqlite3.connect(setup.database.db_path) as conn:
            assert [r[1] for r in conn.execute('PRAGMA table_info(connector_commands)')] == columns
            assert conn.execute('SELECT version FROM schema_migrations WHERE version=96').fetchone() is None
            assert [tuple(r) for r in conn.execute('SELECT * FROM connector_commands')] == before
            assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
            if failure == 'version':
                conn.execute('DROP TRIGGER reject_96')
    with setup.database.connect() as conn:
        assert [tuple(r) for r in conn.execute('SELECT '+','.join(columns)+' FROM connector_commands')] == before
        assert conn.execute('SELECT command_id FROM command_leases').fetchone()[0] == command_id
        assert conn.execute('SELECT command_id FROM transport_inbound_ref').fetchone()[0] == command_id
        assert conn.execute('PRAGMA foreign_keys').fetchone()[0] == 1
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
        assert conn.execute('SELECT count(*) FROM schema_migrations WHERE version=96').fetchone()[0] == 1


def test_main_registers_migration_and_governed_owner_remains_closed():
    assert main.connector_command_governed_schema.SCHEMA_VERSION == 96
    assert connector_commands.AUTOMATION_EXECUTION_AVAILABLE is False
    assert callable(main.GovernedActions.dispatch_next)
    from aiops.contracts.governed_action import AUTOMATION_EXECUTION_AVAILABLE
    assert AUTOMATION_EXECUTION_AVAILABLE is False


def test_production_connector_hooks_bind_real_actions_and_reject_closed_dispatch(production_wiring, monkeypatch):  # noqa: F811
    from governed_action_fixtures import insert, parents, records

    from apps.aiops_k8s_gateway.governed_actions import GovernedActions

    s = production_wiring
    seen = []
    original = connector_command_http.dispatch
    def inspect_dispatch(*args, **kwargs):
        seen.append(kwargs)
        return original(*args, **kwargs)  # Observe assembly; never replace a result.
    monkeypatch.setattr(connector_command_http, 'dispatch', inspect_dispatch)
    status, body = production_request(s, '/api/v1/connectors/commands/poll',
        {'connector_id': 'connector', 'cluster_id': 'cluster', 'wait_seconds': 0}, connector=True)
    assert status == 200 and body['command'] is None
    hooks = seen[-1]
    owner = hooks['governed_dispatcher'].__self__
    assert isinstance(owner, GovernedActions)
    assert hooks['governed_start_handler'] == owner.record_started_in
    assert hooks['governed_result_handler'] == owner.record_result_in
    assert owner._commands is s.commands and owner._enrollments is s.enrollments
    # Explicit imported legacy reservation, not one created by automation.
    values = records(s, suffix='legacy')
    with s.database.connect() as conn:
        parents(conn, values)
        for name, table in [('GovernedApproval', 'governed_approvals'), ('GovernedExecution', 'governed_executions'),
                            ('GovernedGrant', 'governed_execution_grants'), ('GovernedEvent', 'governed_execution_events')]:
            insert(conn, table, values[name])
    assert owner.dispatch_next('connector', 'cluster', request_id='closed-production-dispatch') is None
    view = owner.get('gx-legacy', session=s.issued['other'])
    assert view['execution']['status'] == 'revoked'
    assert view['grant']['revoke_reason'] == 'automation_unavailable'
    assert view['grant']['consumed_at'] is None and view['execution']['command_id'] is None
    with s.database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM connector_commands WHERE action='execute_governed_action'").fetchone()[0] == 0


@pytest.mark.parametrize('change', ['hash', 'namespace', 'expired', 'envelope'])
def test_governed_lease_rejects_mismatched_envelope(scene, monkeypatch, change):
    monkeypatch.setattr(connector_commands, 'AUTOMATION_EXECUTION_AVAILABLE', True)
    frozen = deepcopy(scene.values['GovernedFrozenAction'])
    grant = scene.values['GovernedGrant']
    digest = '0'*64 if change == 'hash' else grant['action_hash']
    parameters = {'action': frozen, 'grant': {'id': grant['id'],
        'execution_id': frozen['execution_id'], 'action_hash': digest}}
    if change == 'envelope':
        parameters['owner'] = 'phase'
    with scene.database.connect() as conn:
        with pytest.raises(ConnectorCommandError) as exc:
            scene.commands.lease_mutation_in(conn, command_id='invalid', connector_id='connector',
                cluster_id='cluster', namespace='other' if change == 'namespace' else 'payments',
                parameters=parameters, grant_id=grant['id'],
                grant_expires_at=scene.now[0] if change == 'expired' else scene.now[0]+20,
                action_hash=digest, now=scene.now[0], action='execute_governed_action')
        assert exc.value.code == 'invalid_mutation_command'
        assert conn.execute("SELECT count(*) FROM connector_commands WHERE id='invalid'").fetchone()[0] == 0


@pytest.mark.parametrize('kind', ['failed', 'rejected', 'post_check_failed'])
def test_governed_failure_result_and_missing_callback(scene, monkeypatch, kind):
    monkeypatch.setattr(connector_commands, 'AUTOMATION_EXECUTION_AVAILABLE', True)
    command = lease(scene)
    start(scene, command)
    result = terminal('failed' if kind == 'post_check_failed' else kind)
    result['error_code'] = kind
    if kind == 'post_check_failed':
        result['execution']['post_checks'][0]['status'] = 'failed'
    elif kind == 'rejected':
        result['execution'] = None
    else:
        del result['execution']
    body = {'lease_id': command['lease_id'], 'result': result,
        'journal_evidence': terminal_journal_evidence(command['id'], result, recorded_at=scene.now[0])}
    assert http(scene, command['id']+'/result', body=body, hooks=False)[0] == 409
    assert scene.commands.get(command['id'])['status'] == 'started'
    status, accepted = http(scene, command['id']+'/result', body=body)
    assert status == 200 and accepted['status'] == result['status']
    assert scene.commands.get(command['id'])['result']['error_code'] == kind
    validate_schema('GovernedCommandTerminalResult', result)


def test_governed_unstarted_expiry_is_claimed_once_without_retry(scene, monkeypatch):
    monkeypatch.setattr(connector_commands, 'AUTOMATION_EXECUTION_AVAILABLE', True)
    command = lease(scene)
    scene.now[0] += 21
    assert scene.commands.poll('connector', 'cluster', 0) is None
    with scene.database.connect() as conn:
        assert scene.commands.claim_transport_failures_in(conn, [(command['id'], 'dispatched')],
            now=scene.now[0]) == [(command['id'], 'execution_delivery_expired')]
    with scene.database.connect() as conn:
        assert scene.commands.claim_transport_failures_in(conn, [(command['id'], 'dispatched')],
            now=scene.now[0]) == []
    assert scene.commands.get(command['id'])['status'] == 'rejected'
    assert scene.commands.get(command['id'])['attempt_count'] == 0


def test_same_governed_grant_concurrent_lease_is_unique(scene, monkeypatch):
    monkeypatch.setattr(connector_commands, 'AUTOMATION_EXECUTION_AVAILABLE', True)
    barrier = threading.Barrier(2)
    outcomes = []
    failures = []
    def attempt(command_id):
        try:
            barrier.wait(timeout=5)
            try:
                lease(scene, command_id=command_id)
                outcomes.append('leased')
            except sqlite3.IntegrityError:
                outcomes.append('duplicate')
        except (RuntimeError, sqlite3.Error) as exc:
            failures.append(exc)
    workers = [threading.Thread(target=attempt, args=(f'race-{index}',)) for index in range(2)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=10)
    assert all(not worker.is_alive() for worker in workers)
    assert failures == [] and sorted(outcomes) == ['duplicate', 'leased']
    with scene.database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM connector_commands WHERE action='execute_governed_action'").fetchone()[0] == 1
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []


def test_governed_terminal_receipt_wins_concurrent_timeout(scene, monkeypatch):
    monkeypatch.setattr(connector_commands, 'AUTOMATION_EXECUTION_AVAILABLE', True)
    command = lease(scene)
    start(scene, command)
    scene.now[0] += 301
    barrier = threading.Barrier(2)
    outcomes = []
    result = terminal()
    def timeout():
        barrier.wait(timeout=5)
        outcomes.append(scene.commands.reconcile_unknown_outcomes())
    def receipt():
        barrier.wait(timeout=5)
        outcomes.append(scene.commands.submit_result(command['id'], 'connector', 'cluster',
            command['lease_id'], result, request_id='race-receipt',
            journal_evidence=terminal_journal_evidence(command['id'], result, recorded_at=scene.now[0]-1),
            governed_result_handler=lambda *args: owner_result(scene, *args)))
    workers = [threading.Thread(target=timeout), threading.Thread(target=receipt)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=10)
    assert all(not worker.is_alive() for worker in workers)
    assert len(outcomes) == 2
    assert scene.commands.get(command['id'])['status'] == 'succeeded'
    with scene.database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM transport_callback_probe WHERE stage='result'").fetchone()[0] == 1
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []


def test_governed_late_receipt_audit_failure_rolls_back_owner_and_command(scene, monkeypatch):
    monkeypatch.setattr(connector_commands, 'AUTOMATION_EXECUTION_AVAILABLE', True)
    command = lease(scene)
    start(scene, command)
    scene.now[0] += 301
    scene.commands.reconcile_unknown_outcomes()
    before = scene.commands.get(command['id'])
    with scene.database.connect() as conn:
        conn.execute("""CREATE TRIGGER transport_reject_audit BEFORE INSERT ON admin_audit
            WHEN NEW.action='connector_command_late_result'
            BEGIN SELECT RAISE(ABORT, 'synthetic audit unavailable'); END""")
    result = terminal()
    with pytest.raises(sqlite3.IntegrityError, match='synthetic audit unavailable'):
        scene.commands.submit_result(command['id'], 'connector', 'cluster', command['lease_id'],
            result, request_id='audit-rollback',
            journal_evidence=terminal_journal_evidence(command['id'], result, recorded_at=scene.now[0]-1),
            governed_result_handler=lambda *args: owner_result(scene, *args))
    assert scene.commands.get(command['id']) == before
    with scene.database.connect() as conn:
        assert [r[0] for r in conn.execute('SELECT stage FROM transport_callback_probe')] == ['start']


def actions_http(scene, route, body=None, *, connector_id='connector', cluster_id='cluster',
                 credential='owned-credential'):
    """Formal HTTP Adapter with the actual Actions aggregate, no fake owner hook."""
    payload = {'connector_id': connector_id, 'cluster_id': cluster_id, **(body or {})}
    handler = SimpleNamespace(headers={'Authorization': 'Bearer '+credential}, command='POST',
                              read_json_body=lambda: payload, response=None)
    handler.write_json = lambda status, value: setattr(handler, 'response', (int(status), value))
    assert connector_command_http.dispatch(handler, '/api/v1/connectors/commands/'+route,
        scene.commands, ConnectorIdentity(scene.database), None, lambda _: 'real-actions-callback',
        lambda header: header.removeprefix('Bearer '),
        lambda code, message, request: {'code': code, 'message': message, 'request_id': request},
        governed_dispatcher=scene.actions.dispatch_next,
        governed_start_handler=scene.actions.record_started_in,
        governed_result_handler=scene.actions.record_result_in)
    return handler.response


@pytest.mark.parametrize('status', ['succeeded', 'failed'])
def test_formal_http_uses_real_actions_reserve_dispatch_start_result(tmp_path, monkeypatch, status):
    from test_gateway_governed_actions import (
        action_scene,
        aggregate,
        reserve,
        result_value,
    )

    from apps.aiops_k8s_gateway import governed_actions
    monkeypatch.setattr(governed_actions, 'AUTOMATION_EXECUTION_AVAILABLE', True)
    monkeypatch.setattr(connector_commands, 'AUTOMATION_EXECUTION_AVAILABLE', True)
    scene = action_scene(tmp_path)
    reserve(scene)
    code, polled = actions_http(scene, 'poll', {'wait_seconds': 0})
    assert code == 200
    validate_schema('ConnectorCommandPollResponse', polled)
    command = polled['command']
    assert command['id'] == aggregate(scene)['execution']['command_id']
    body = {'lease_id': command['lease_id']}
    code, ack = actions_http(scene, command['id']+'/start', body)
    assert code == 200 and ack['acknowledged']
    assert aggregate(scene)['execution']['status'] == 'started'
    assert actions_http(scene, command['id']+'/start', body) == (code, ack)
    value = result_value(status, 'post_check_failed' if status == 'failed' else None)
    body.update(result=value, journal_evidence=terminal_journal_evidence(command['id'], value, recorded_at=scene.now[0]))
    code, accepted = actions_http(scene, command['id']+'/result', body)
    assert code == 200 and accepted['status'] == status
    view = aggregate(scene)
    assert view['execution']['status'] == ('post_check_failed' if status == 'failed' else 'succeeded')
    assert bool(view['manual_gates']) == (status == 'failed')
    assert actions_http(scene, command['id']+'/result', body)[1]['idempotent'] is True
    assert aggregate(scene) == view


@pytest.mark.parametrize('withdraw', [None, 'dispatch', 'start'])
def test_accepted_evidence_formal_command_consumes_current_owner_without_reacquiring(s4_scene, monkeypatch, withdraw):  # noqa: F811 - imported pytest fixture
    from test_gateway_automation_execution import outcome, rows, s4_counts
    from test_gateway_investigation_automation_evidence import invalidate

    s = s4_scene
    evaluation = outcome(s)
    assert evaluation['outcome']=='reserved'
    counts = s4_counts(s)
    monkeypatch.setattr(connector_commands, 'AUTOMATION_EXECUTION_AVAILABLE', True)
    def request(route, body=None):
        return actions_http(s, route, body, connector_id='connector-test', cluster_id='cluster-test',
                            credential='connector-test-secret')
    if withdraw=='dispatch':
        invalidate(s.f, 'integration')
    status, polled = request('poll', {'wait_seconds': 0})
    assert status==200
    if withdraw=='dispatch':
        assert polled['command'] is None
        assert rows(s, 'governed_executions')[0]['status']=='revoked'
    else:
        command = polled['command']
        validate_schema('ConnectorCommandPollResponse', polled)
        assert command['action']=='execute_governed_action'
        if withdraw=='start':
            invalidate(s.f, 'source')
        body = {'lease_id': command['lease_id']}
        status, ack = request(command['id']+'/start', body)
        if withdraw=='start':
            assert status!=200
            assert rows(s, 'governed_executions')[0]['status']=='dispatched'
        else:
            assert status==200 and ack['acknowledged']
            assert rows(s, 'governed_executions')[0]['status']=='started'
            assert request(command['id']+'/start', body)==(status, ack)
            # Formal in-memory result contract only; no Connector adapter ran.
            value = terminal()
            value['execution']['target']['uid'] = 'uid-checkout'
            body.update(result=value, journal_evidence=terminal_journal_evidence(command['id'], value,
                        recorded_at=s.now[0]))
            status, response = request(command['id']+'/result', body)
            assert status==200 and response['status']=='succeeded'
            assert rows(s, 'governed_executions')[0]['status']=='succeeded'
            assert request(command['id']+'/result', body)[1]['idempotent'] is True
    assert s4_counts(s)==counts and len(rows(s, 'governed_execution_grants'))==1
    with s.database.connect() as conn:
        assert conn.execute('PRAGMA foreign_key_check').fetchall()==[]
