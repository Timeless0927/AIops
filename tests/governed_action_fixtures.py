"""Owned public-user/policy/catalog setup; executions are synthetic historical SQL.

No fixture claims that a Recommended Action, receipt, cessation or automatic
reservation was really produced. Shared by Module and in-memory HTTP tests.
"""
from contextlib import closing
from copy import deepcopy
import hashlib
import json
from types import SimpleNamespace

from aiops.contracts.governed_action import action_hash
from apps.aiops_k8s_gateway import incident, evidence_decisions  # noqa: F401 - real parent schemas
from apps.aiops_k8s_gateway.gateway_sessions import GatewaySessions
from apps.aiops_k8s_gateway.identity_administration import IdentityAdministration
from apps.aiops_k8s_gateway.governed_actions import GovernedActions
from apps.aiops_k8s_gateway.resource_authorization import ResourceAuthorization
from apps.aiops_k8s_gateway.resource_catalog import DiscoveryObservation
from remediation_policy_fixtures import scene
from test_governed_action_contract import samples

TABLES = {
    'GovernedApproval': 'governed_approvals', 'GovernedExecution': 'governed_executions',
    'GovernedGrant': 'governed_execution_grants', 'GovernedEvent': 'governed_execution_events',
    'ResourceFreeze': 'governed_resource_freezes', 'OutcomeCheck': 'governed_outcome_checks',
    'OutcomeDisposition': 'governed_dispositions', 'ManualDispositionGate': 'governed_manual_gates',
}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def insert(conn, table, value, verb='INSERT'):
    keys = list(value)
    values = [json.dumps(v, sort_keys=True, separators=(',', ':')) if isinstance(v, (dict, list)) else v for v in value.values()]
    conn.execute(f'{verb} INTO {table} ({",".join(keys)}) VALUES ({",".join("?" for _ in keys)})', values)


def state(tmp_path):
    policy_state = scene(tmp_path)
    team = policy_state.mutate('teams', {'name': 'Payments', 'description': ''})
    membership = policy_state.mutate('team-memberships', {'user_id': policy_state.users['other'], 'team_id': team['id']})
    role = policy_state.mutate('role-bindings', {'user_id': policy_state.users['other'], 'role': 'sre',
                                               'scope_type': 'team', 'scope_id': team['id']})
    # No sessions are forged: other is the authorized reader; approver/admin lack read membership.
    candidate = policy_state.catalog.refresh_discovery('cluster', [DiscoveryObservation(
        namespace='payments', workload_kind='Deployment', workload_name='checkout')])[0]
    service = policy_state.catalog.create_service(team_id=team['id'], name='Checkout', description='',
        actor_id=policy_state.users['admin'], reason='owned setup', request_id='service')
    binding = policy_state.catalog.confirm_binding(candidate_id=candidate['id'], service_id=service['id'],
        actor_id=policy_state.users['admin'], reason='owned setup', request_id='binding')
    policy = policy_state.create()
    approval = policy_state.approve(policy)
    authorization = ResourceAuthorization(policy_state.database, policy_state.catalog,
        policy_state.enrollments, clock=lambda: policy_state.now[0])
    owner = GovernedActions(policy_state.database, authorize_resource_read_in=authorization.authorize_resource_read_in,
        session_is_current_in=GatewaySessions.is_current_in, user_active_in=IdentityAdministration.user_active_in,
        clock=lambda: policy_state.now[0])
    return SimpleNamespace(**vars(policy_state), actions=owner, authorization=authorization, policy=policy,
        policy_approval=approval, target_id=binding['deployment_target_id'], team=team, membership=membership,
        role=role, service=service)


def records(state, *, suffix='1', target_id=None, identity=None):
    values = deepcopy(samples())
    frozen = values['GovernedFrozenAction']
    frozen['execution_id'] = 'gx-'+suffix
    frozen['target']['target_id'] = target_id or state.target_id
    frozen['target']['identity'] = identity or {'cluster_id': 'cluster', 'namespace': 'payments',
                                              'workload_kind': 'Deployment', 'workload_name': 'checkout'}
    hash_value = action_hash(frozen)
    policy_ref = {'policy_id': state.policy['id'], 'policy_revision': 1, 'policy_approval_id': state.policy_approval['id']}
    for name in ('GovernedApproval', 'GovernedExecution'):
        values[name].update(policy_ref)
    a, e, g, event = [values[name] for name in ('GovernedApproval', 'GovernedExecution', 'GovernedGrant', 'GovernedEvent')]
    a.update(id='approval-'+suffix, execution_id=frozen['execution_id'], action_hash=hash_value,
             approver_id=state.users['approver'], policy_content_hash=state.policy_approval['content_hash'],
             approver_authority_ids_json=state.policy_approval['authority_ids_json'], trigger_key=digest(['trigger', suffix]))
    e.update(id=frozen['execution_id'], approval_id=a['id'], target_id=frozen['target']['target_id'],
             connector_id='connector', incident_id='incident-'+suffix, investigation_id='investigation-'+suffix,
             frozen_action_json=frozen, action_hash=hash_value,
             resource_key=digest({'resource_type': 'k8s.deployment', 'identity': frozen['target']['identity']}))
    g.update(id='grant-'+suffix, execution_id=e['id'], approval_id=a['id'], connector_id='connector',
             cluster_id='cluster', action_hash=hash_value)
    event.update(execution_id=e['id'])
    event['refs_json'].update(policy_ref, grant_id=g['id'], action_hash=hash_value)
    for name, key in [('ResourceFreeze', 'execution_id'), ('ManualDispositionGate', 'failed_execution_id')]:
        values[name].update(id=('freeze-' if name == 'ResourceFreeze' else 'gate-')+suffix,
                            resource_key=e['resource_key'], **{key: e['id']})
    return values


def parents(conn, values):
    e = values['GovernedExecution']
    conn.execute('INSERT INTO incidents(id,title,severity,status,created_at,updated_at) VALUES (?,?,?,?,?,?)',
                 (e['incident_id'], 'Synthetic historical case', 'high', 'active', 1, 1))
    conn.execute('INSERT INTO investigations(id,incident_id,sequence,status,created_at,updated_at) VALUES (?,?,?,?,?,?)',
                 (e['investigation_id'], e['incident_id'], 1, 'completed', 1, 1))
    conn.execute('INSERT INTO recommended_actions(id,investigation_id,version,summary,change_intent,target_json,'
                 'evidence_step_ids_json,safeguards_json,gate_status,gate_reasons_json,action_hash,created_at) '
                 'VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                 (e['recommended_action_id'], e['investigation_id'], 1, 'Synthetic RA', 'controlled_restart', '{}',
                  '[]', '{}', 'complete', '[]', e['action_hash'], 1))


def historical(state, values=None, *, children=True, parent_values=None):
    values = values or records(state)
    with closing(state.database.connect()) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        parents(conn, parent_values or values)
        for name in ('GovernedApproval', 'GovernedExecution', 'GovernedGrant', 'GovernedEvent'):
            insert(conn, TABLES[name], values[name])
        if children:
            for name in ('ResourceFreeze', 'ManualDispositionGate'):
                insert(conn, TABLES[name], values[name])
    return values


def snapshot(state):
    with closing(state.database.connect()) as conn:
        names = list(TABLES.values()) + ['connector_commands', 'change_requests', 'kubernetes_phase_approvals']
        existing = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        return {name: [tuple(row) for row in conn.execute(f'SELECT * FROM {name} ORDER BY rowid')]
                for name in names if name in existing}


def corrupt(state, table, assignments, args=(), *, where='1=1'):
    # Explicit disk-corruption fixture, never a production migration/write API.
    with closing(state.database.connect()) as conn, conn:
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name=?", (table,)).fetchall():
            conn.execute('DROP TRIGGER '+row[0])
        conn.execute('PRAGMA foreign_keys=OFF')
        conn.execute('PRAGMA ignore_check_constraints=ON')
        conn.execute(f'UPDATE {table} SET {assignments} WHERE {where}', args)


def observed_history(state, *, proven=True, disposition=True):
    """Synthetic history with a real queued READ command; no executor/receipt ran."""
    from apps.aiops_k8s_gateway.connector_commands import ConnectorCommands
    # scene.register already queued a read-verification command through its
    # public owner. Reuse that unexecuted READ as a synthetic FK identity only.
    with closing(state.database.connect()) as conn:
        command_id = conn.execute("SELECT id FROM connector_commands WHERE action='get_resource' ORDER BY id LIMIT 1").fetchone()[0]
    command = ConnectorCommands(state.database).get(command_id)
    values = historical(state)
    e, check, result = (values[n] for n in ('GovernedExecution', 'OutcomeCheck', 'OutcomeDisposition'))
    with closing(state.database.connect()) as conn, conn:
        for seq, status in ((2, 'dispatched'), (3, 'started'), (4, 'unknown_outcome')):
            previous = e['status']
            e.update(seq=seq, status=status, command_id=command['id'], dispatched_at='2026-11-02T00:00:01Z',
                     quota_anchor_at='2026-11-02T00:05:01Z')
            if seq >= 3:
                e.update(started_at='2026-11-02T00:00:01Z', execution_expires_at='2026-11-02T00:05:01Z')
            event = deepcopy(values['GovernedEvent'])
            event.update(seq=seq, event_type='synthetic_history', before_status=previous, after_status=status)
            event['refs_json']['command_id'] = command['id']
            insert(conn, TABLES['GovernedEvent'], event)
            conn.execute('UPDATE governed_executions SET '+','.join(k+'=?' for k in
                ('seq','status','command_id','dispatched_at','quota_anchor_at','started_at','execution_expires_at'))+' WHERE id=?',
                tuple(e[k] for k in ('seq','status','command_id','dispatched_at','quota_anchor_at','started_at','execution_expires_at'))+(e['id'],))
        check.update(command_id=command['id'], action_hash=e['action_hash'], checked_by=state.users['other'])
        cessation = check['cessation_json']
        cessation.update(command_id=command['id'], action_hash=e['action_hash'], grant_id=values['GovernedGrant']['id'])
        if proven:
            check['command_receipt_ref'] = 'synthetic-receipt-metadata'
            cessation.update(status='proven', basis='durable_terminal', verified_at=check['observed_at'],
                             proof_refs=['synthetic-proof-metadata'])
        check['content_hash'] = digest({k:v for k,v in check.items() if k!='content_hash'})
        insert(conn, TABLES['OutcomeCheck'], check)
        if disposition:
            result.update(actor_id=state.users['other'], outcome_check_hash=check['content_hash'],
                          cessation_proof_refs_json=cessation['proof_refs'])
            insert(conn, TABLES['OutcomeDisposition'], result)
            event = deepcopy(values['GovernedEvent'])
            event.update(seq=5, event_type='synthetic_history', before_status='unknown_outcome', after_status='unknown_outcome')
            event['refs_json'].update(command_id=command['id'], disposition_ref=result['id'])
            insert(conn, TABLES['GovernedEvent'], event)
            conn.execute("UPDATE governed_executions SET seq=5,disposition_id=?,slot_released_at='2026-11-02T00:05:00Z' WHERE id=?", (result['id'],e['id']))
    return values
