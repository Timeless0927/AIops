"""Public pure Policy content and its direct Registry/schema constraints."""
import copy
import hashlib

import pytest

from aiops.contracts.dsh import canonical_json
from apps.aiops_k8s_gateway.remediation_policies import RemediationPolicyError, validate_policy_content
from apps.aiops_k8s_gateway.resource_types import ResourceTypes
from apps.aiops_k8s_gateway.tool_builtin_adapters import BUILTIN_ADAPTERS
from remediation_policy_fixtures import content, scene


@pytest.fixture
def metadata(tmp_path):
    state = scene(tmp_path)
    return {'resource_type': ResourceTypes(state.database).get('k8s.deployment@1'),
        'action_registration': state.registry.get('k8s_deployment_restart@1'),
        'evidence_registrations': {key: state.registry.get(key) for key in
            ('k8s_restart_outcome@1', 'k8s_deployment_status@1')}, 'evidence_readers': frozenset(BUILTIN_ADAPTERS)}


def test_selector_normalizes_only_exact_shorthand_before_content_hash(metadata):
    value = content()
    normalized = validate_policy_content(value, **metadata)
    assert value == content()
    assert normalized['target_selector']['match'] == {
        'cluster_id': 'cluster', 'namespace': 'payments', 'workload_kind': 'Deployment', 'workload_name': None}
    expanded = validate_policy_content(normalized, **metadata)
    assert canonical_json(expanded) == canonical_json(normalized)
    reversed_keys = dict(reversed(list(normalized.items())))
    assert hashlib.sha256(canonical_json(reversed_keys)).digest() == hashlib.sha256(canonical_json(normalized)).digest()
    assert 'service_ids' not in normalized['trigger']


@pytest.mark.parametrize('patch', [
    {'cluster_id': 'cluster'}, {'cluster_id': 'cluster', 'namespace': 'payments', 'name': None},
    {'cluster_id': '*', 'namespace': 'payments'}, {'cluster_id': None, 'namespace': 'payments'},
    {'cluster_id': 'cluster', 'namespace': 'kube-system'},
    {'cluster_id': 'cluster', 'namespace': 'kube-public'},
    {'cluster_id': 'cluster', 'namespace': 'kube-node-lease'},
    {'cluster_id': 'cluster', 'namespace': 'payments', 'workload_kind': 'Deployment'},
    {'cluster_id': 'cluster', 'namespace': 'payments', 'workload_kind': None, 'workload_name': None},
    {'cluster_id': 'cluster', 'namespace': 'payments', 'workload_kind': 'Deployment', 'workload_name': 'checkout'},
])
def test_selector_rejects_incomplete_or_broader_identity(metadata, patch):
    value = content()
    value['target_selector']['match'] = patch
    with pytest.raises(RemediationPolicyError):
        validate_policy_content(value, **metadata)


@pytest.mark.parametrize('field,value', [
    ('evidence_max_age_seconds', True), ('evidence_max_age_seconds', 301),
    ('conditions', []), ('extra', 'ignored'),
    ('valid_from', '2026-11-03T00:00:00Z'), ('expires_at', '2026-12-02T00:00:00.0000000000001Z'),
])
def test_content_rejects_closed_numeric_and_deadline_boundaries(metadata, field, value):
    original = content()
    original[field] = value
    with pytest.raises(RemediationPolicyError):
        validate_policy_content(original, **metadata)


def test_deadline_retains_fractional_precision_and_optional_field_hash(metadata):
    value = content()
    value.update(valid_from='2026-11-02T00:00:00.0000000000001Z', expires_at='2026-12-02T00:00:00.0000000000001Z')
    result = validate_policy_content(value, **metadata)
    assert result['valid_from'] == value['valid_from']
    before = canonical_json(result)
    result['trigger']['service_ids'] = []
    assert canonical_json(validate_policy_content(result, **metadata)) != before


@pytest.mark.parametrize('path,op,value', [
    ('data.absent', 'eq', 1), ('data.conditions[].status', 'eq', 'True'),
    ('data.uid', 'gt', 1), ('data.ready_replicas', 'eq', True),
    ('data.ready_replicas', 'in', []), ('data.ready_replicas', 'in', ['bad']),
    ('data.ready_replicas', 'eval', 1), ('data.ready_replicas.__class__', 'eq', 1),
])
def test_evidence_path_operator_and_value_must_fit_actual_schema(metadata, path, op, value):
    original = content()
    original['conditions'][0].update(path=path, op=op, value=value)
    with pytest.raises(RemediationPolicyError):
        validate_policy_content(original, **metadata)


@pytest.mark.parametrize('point', ['reader', 'risk', 'provider', 'state', 'type', 'arguments', 'outcome'])
def test_evidence_requires_real_reader_and_current_registration(metadata, point):
    value = content()
    values = copy.deepcopy(metadata)
    registration = values['evidence_registrations']['k8s_deployment_status@1']
    if point == 'reader':
        values['evidence_readers'] = frozenset()
    elif point == 'arguments':
        value['conditions'][0]['evidence']['arguments'] = {'extra': 1}
    elif point == 'outcome':
        value['conditions'][0]['evidence']['tool_revision'] = 'k8s_restart_outcome@1'
        value['conditions'][0].update(path='data.done', op='eq', value=True)
    else:
        registration[{'provider': 'provider_kind', 'type': 'resource_types'}.get(point, point)] = {
            'risk': 'mutate', 'provider': 'mcp', 'state': 'revoked', 'type': ['other.type@1']}[point]
    with pytest.raises(RemediationPolicyError):
        validate_policy_content(value, **values)


@pytest.mark.parametrize('point', ['action', 'type', 'outcome', 'spec'])
def test_content_does_not_accept_stale_action_or_type_metadata(metadata, point):
    values = copy.deepcopy(metadata)
    if point == 'action':
        values['action_registration']['state'] = 'revoked'
    elif point == 'type':
        values['resource_type']['state'] = 'disabled'
    elif point == 'outcome':
        values['evidence_registrations']['k8s_restart_outcome@1']['state'] = 'enabled'
    else:
        values['action_registration']['governed_action']['execution_timeout_seconds'] = True
    with pytest.raises(RemediationPolicyError):
        validate_policy_content(content(), **values)


@pytest.mark.parametrize('change', ['resource_limit', 'policy_limit', 'failure_budget', 'source_revision', 'tuple'])
def test_content_hard_limits_and_json_representations(metadata, change):
    value = content()
    if change == 'resource_limit':
        value['limits']['per_resource']['window_seconds'] = 1799
    elif change == 'policy_limit':
        value['limits']['per_policy']['max'] = 4
    elif change == 'failure_budget':
        value['limits']['failure_budget'] = 2
    elif change == 'source_revision':
        value['trigger']['alert_sources'][0]['auth_revision'] = 1.0
    else:
        value['trigger']['alertnames'] = ('Unavailable',)
    with pytest.raises(RemediationPolicyError):
        validate_policy_content(value, **metadata)
