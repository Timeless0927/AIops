"""Owned, offline public-owner fixture for the Policies Module only."""
from contextlib import closing
from itertools import count
from types import SimpleNamespace

from aiops.domain.identity import SQLiteIdentityStore
from apps.aiops_k8s_gateway.connector_commands import ConnectorCommands
from apps.aiops_k8s_gateway.connector_enrollments import ConnectorEnrollments
from apps.aiops_k8s_gateway.gateway_audit import GatewayAudit
from apps.aiops_k8s_gateway.gateway_db import GatewayDatabase
from apps.aiops_k8s_gateway.gateway_sessions import GatewaySessions
from apps.aiops_k8s_gateway.governed_action_adapters import GOVERNED_ACTION_ADAPTERS
from apps.aiops_k8s_gateway.identity_administration import IdentityAdministration
from apps.aiops_k8s_gateway.kubernetes_change_authorities import KubernetesChangeAuthorities
from apps.aiops_k8s_gateway.remediation_policies import RemediationPolicies
from apps.aiops_k8s_gateway.resource_catalog import ResourceCatalog
from apps.aiops_k8s_gateway.resource_types import ResourceTypes
from apps.aiops_k8s_gateway.tool_builtin_adapters import BUILTIN_ADAPTERS
from apps.aiops_k8s_gateway.tool_registry import ToolRegistry


def content():
    return {
        'action': {'tool_revision': 'k8s_deployment_restart@1', 'arguments': {}},
        'target_selector': {'resource_type': 'k8s.deployment@1', 'environment': 'test',
                            'match': {'cluster_id': 'cluster', 'namespace': 'payments'}},
        'trigger': {'alert_sources': [{'source_id': 'source', 'auth_revision': 1}], 'alertnames': ['Unavailable']},
        'conditions': [{'evidence': {'tool_revision': 'k8s_deployment_status@1', 'arguments': {}},
                        'path': 'data.ready_replicas', 'op': 'lt', 'value': 2}],
        'evidence_max_age_seconds': 60,
        'limits': {'per_resource': {'max': 1, 'window_seconds': 1800},
                   'per_policy': {'max': 3, 'window_seconds': 3600}, 'failure_budget': 1},
        'valid_from': '2026-11-02T00:00:00Z', 'expires_at': '2026-11-03T00:00:00Z',
    }


def candidate():
    return {'request_id': 'match-request', 'resource_type': 'k8s.deployment@1',
            'environment': 'test', 'identity': {'cluster_id': 'cluster', 'namespace': 'payments',
            'workload_kind': 'Deployment', 'workload_name': 'checkout'}, 'service_id': None,
            'alert_source': {'source_id': 'source', 'auth_revision': 1}, 'alertname': 'Unavailable',
            'action': {'tool_revision': 'k8s_deployment_restart@1', 'arguments': {}}}


def scene(tmp_path, *, database=None):
    now = [1793577600.0]
    ids = count()
    next_id = lambda prefix: f'{prefix}-{next(ids)}'
    database = database or GatewayDatabase(tmp_path / 'policies.db')
    identity = IdentityAdministration(database, clock=lambda: now[0], id_factory=next_id)
    def mutate(collection, payload, target_id=None):
        return identity.mutate(collection=collection, target_id=target_id, payload=payload,
            actor_id='fixture', reason='owned fixture', action=collection, request_id='setup')[1]
    users = {name: mutate('users', {'username': name, 'display_name': name, 'password': 'test-password'})['id']
             for name in ('admin', 'approver', 'other', 'outsider')}
    mutate('role-bindings', {'user_id': users['admin'], 'role': 'platform_administrator', 'scope_type': 'platform'})
    def actor(name):
        store = SQLiteIdentityStore(database.db_path)
        try:
            return store.get_actor(name)
        finally:
            store.close()
    sessions = GatewaySessions(database, clock=lambda: now[0], token_factory=lambda: next_id('session'),
                               active_actor_lookup=actor)
    issued = {name: sessions.issue(actor(name)) for name in users}
    enrollments = ConnectorEnrollments(database, clock=lambda: now[0], id_factory=next_id,
                                       credential_factory=lambda: 'owned-credential')
    _, credential = enrollments.create(connector_id='connector', cluster_id='cluster', actor_id=users['admin'],
                                        reason='fixture', request_id='enroll')
    commands = ConnectorCommands(database, clock=lambda: now[0], id_factory=next_id)
    enrollments.register(credential, 'connector', 'cluster', namespace_scope=['payments'], capabilities=[],
                          commands=commands, request_id='register')
    def environment(value):
        return enrollments.update_cluster('cluster', payload={'environment': value, 'mutation_enabled': False},
                                           actor_id=users['admin'], reason='fixture', request_id='environment')
    environment('test')
    catalog = ResourceCatalog(database, clock=lambda: now[0], id_factory=next_id)
    authorities = KubernetesChangeAuthorities(database, user_active_in=identity.user_active_in,
        enrollments=enrollments, catalog=catalog, clock=lambda: now[0], id_factory=next_id)
    def grant(name='approver', scope_type='namespace', scope=None):
        return authorities.create(user_id=users[name], environment='test', scope_type=scope_type,
            scope=scope or {'cluster_id': 'cluster', 'namespace': 'payments'}, actor_id=users['admin'],
            reason='fixture', request_id='grant')
    authority = grant()
    audit = GatewayAudit(database, clock=lambda: now[0])
    registry = ToolRegistry(database, adapters={**BUILTIN_ADAPTERS, **GOVERNED_ACTION_ADAPTERS},
                            mcp=None, clock=lambda: now[0])
    def fresh(name='admin'):
        now[0] += 0.01
        sessions.mark_fresh(issued[name].token)
        return issued[name]
    empty = {'type': 'object', 'additionalProperties': False, 'properties': {}}
    def specification(tool_id, adapter, risk):
        return {'tool_id': tool_id, 'version': 1, 'provider_kind': 'builtin',
            'provider_ref': {'adapter': adapter, 'adapter_version': 1}, 'risk': risk,
            'resource_types': ['k8s.deployment@1'], 'input_schema': empty, 'input_limits': None,
            'output_schema': {'type': 'object', 'additionalProperties': False,
                              'properties': {'done': {'type': 'boolean'}}, 'required': ['done']},
            'description': 'Owned policy action', 'display': {'title': 'Outcome', 'sections': []},
            'action_display': None, 'max_result_bytes': 1000, 'timeout_seconds': 10}
    def register(spec):
        row = registry.register(specification=spec, session=fresh(), reason='draft', request_id='register')
        return registry.transition(row['tool_revision'], state='approved', expected_seq=1,
                                   session=fresh(), reason='approve', request_id='approve')
    register(specification('k8s_restart_outcome', 'k8s.restart_outcome', 'read'))
    action = specification('k8s_deployment_restart', 'k8s.deployment_restart', 'mutate')
    action['action_display'] = {'label': 'Restart', 'description': 'Restart deployment', 'argument_fields': [],
                               'impact_template': 'Restart selected deployment', 'post_check': 'Observe rollout'}
    action['governed_action'] = {'idempotency': 'execution_id', 'outcome_query': 'k8s_restart_outcome@1',
        'preflight': 'server_dry_run', 'post_check': 'annotation_and_rollout', 'rollback': 'none',
        'reversible': False, 'execution_timeout_seconds': 300}
    register(action)
    owner = RemediationPolicies(database, matching_namespace_ids_in=authorities.matching_namespace_ids_in,
        cluster_environment_in=enrollments.cluster_environment_in, tool_get_in=registry.get_in,
        type_get_in=ResourceTypes.get_in, evidence_readers=BUILTIN_ADAPTERS, audit=audit,
        clock=lambda: now[0], id_factory=next_id)
    def create(value=None):
        return owner.create(content=value or content(), session=fresh(), reason='draft policy', request_id='create')
    def approve(policy, name='approver', key='key', digest=None, revision=None):
        return owner.approve(policy['id'], revision or policy['revision'], digest or policy['revisions'][-1]['content_hash'],
            idempotency_key=key, session=fresh(name), reason='approve policy', request_id='approve-policy')
    def historical_enabled(policy):
        # Explicit synthetic historical state. This never calls or proves enable.
        current = owner.get(policy['id'])
        with closing(database.connect()) as conn, conn:
            ref = sessions.fresh_auth_reference_in(conn, issued['admin'], now=now[0])
            conn.execute('INSERT INTO remediation_policy_events VALUES (?,?,?,?,?,?,?,?,?,NULL)',
                (policy['id'], current['seq']+1, 'enabled', current['revision'], 'user', users['admin'],
                 ref, 'synthetic historical enabled fixture', current['events'][-1]['created_at']))
        return owner.get(policy['id'])
    return SimpleNamespace(database=database, now=now, users=users, sessions=sessions, issued=issued,
        identity=identity, mutate=mutate, enrollments=enrollments, environment=environment, catalog=catalog,
        authorities=authorities, authority=authority, grant=grant, registry=registry, audit=audit, owner=owner,
        fresh=fresh, create=create, approve=approve, historical_enabled=historical_enabled)


def snapshot(state):
    return state.owner.list()
