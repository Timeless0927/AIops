"""Pure content rules inside the Remediation Policies Module."""
from __future__ import annotations

import json
import math
from datetime import datetime, timedelta
from fractions import Fraction

from aiops.contracts.dsh import DshContractError, canonical_json, validate_json_value
from aiops.contracts.governed_action import validate
from .resource_types import ResourceTypes
from .tool_registry import validate_arguments


class RemediationPolicyError(ValueError):
    def __init__(self, code, message="Policy operation denied"):
        super().__init__(message)
        self.code = code


def _require(condition, code="invalid_policy_content"):
    if not condition:
        raise RemediationPolicyError(code)


def _instant(value):
    """Exact epoch seconds after the shared DTO checked a zero-offset RFC3339."""
    text = value[:-1] if value.endswith('Z') else value[:-6]
    whole, _, digits = text.partition('.')
    at = datetime.fromisoformat(whole)
    seconds = (at - datetime(1970, 1, 1)).days * 86400 + at.hour * 3600 + at.minute * 60 + at.second
    return seconds + Fraction(int(digits or '0'), 10 ** len(digits))


def _now(value):
    """Clock samples are finite epoch values; never round policy timestamps."""
    _require(type(value) in {int, float} and math.isfinite(value), 'invalid_request')
    result = Fraction(str(value))
    seconds = result.numerator // result.denominator
    whole = (datetime(1970, 1, 1) + timedelta(seconds=seconds)).isoformat(timespec='seconds')
    rest = result - seconds
    digits = ''
    while rest:
        rest *= 10
        digit = rest.numerator // rest.denominator
        digits += str(digit)
        rest -= digit
    return result, whole + ('.' + digits if digits else '') + 'Z'


def _variants(schema):
    if 'oneOf' in schema:
        return [branch for item in schema['oneOf'] for branch in _variants(item)]
    return [schema]


def _condition_schema(output_schema, path):
    nodes = [output_schema]
    for key in path.split('.')[1:]:
        found = []
        for node in nodes:
            for branch in _variants(node):
                if branch.get('type') == 'null':
                    continue
                _require(branch.get('type') == 'object' and key in branch.get('properties', {}))
                found.extend(_variants(branch['properties'][key]))
        _require(bool(found))
        nodes = found
    return nodes[0] if len(nodes) == 1 else {'oneOf': nodes}


def _condition(condition, registration):
    validate_arguments(registration, condition['evidence']['arguments'])
    schema = _condition_schema(registration['output_schema'], condition['path'])
    op, value = condition['op'], condition['value']
    if op in {'gt', 'lt'}:
        kinds = {branch.get('type') for branch in _variants(schema)} - {'null'}
        _require(bool(kinds) and kinds <= {'integer', 'number'} and type(value) in {int, float})
    values = value if op == 'in' else [value]
    for item in values:
        # Projection of distinct object branches is a union, even when two
        # branches expose identical leaf schemas.
        for branch in _variants(schema):
            try:
                validate_json_value(branch, item)
                break
            except DshContractError:
                continue
        else:
            raise RemediationPolicyError('invalid_policy_content')


def validate_policy_content(content, *, resource_type, action_registration,
                            evidence_registrations, evidence_readers):
    """Validate normalized content with current, caller-supplied owner metadata."""
    try:
        # Validate JSON before copying, so tuples/objects are never silently coerced.
        def json_types(value):
            _require(type(value) in {dict, list, str, int, float, bool, type(None)})
            if type(value) is dict:
                _require(all(type(key) is str for key in value))
                for child in value.values():
                    json_types(child)
            elif type(value) is list:
                for child in value:
                    json_types(child)
        json_types(content)
        value = json.loads(canonical_json(content))
        selector = value['target_selector']
        match = selector['match']
        if set(match) == {'cluster_id', 'namespace'}:
            selector['match'] = {**match, 'workload_kind': 'Deployment', 'workload_name': None}
        validate('RemediationPolicyContent', value)
        _require(resource_type['type_revision'] == selector['resource_type']
                 and resource_type['state'] == 'enabled' and resource_type['location'] == 'cluster')
        ResourceTypes.validate_match(resource_type, selector['match'])
        action = action_registration
        _require(action['tool_revision'] == value['action']['tool_revision']
                 and action['risk'] == 'mutate' and action['provider_kind'] == 'builtin'
                 and action['state'] in {'approved', 'enabled'}
                 and selector['resource_type'] in action['resource_types']
                 and action['provider_ref'] == {'adapter': 'k8s.deployment_restart', 'adapter_version': 1})
        spec = action.get('governed_action', {})
        _require(set(spec) == {'idempotency', 'outcome_query', 'preflight', 'post_check', 'rollback',
                               'reversible', 'execution_timeout_seconds'}
                 and spec['idempotency'] == 'execution_id' and spec['outcome_query'] == 'k8s_restart_outcome@1'
                 and spec['preflight'] == 'server_dry_run' and spec['post_check'] == 'annotation_and_rollout'
                 and spec['rollback'] == 'none' and spec['reversible'] is False
                 and type(spec['execution_timeout_seconds']) is int
                 and 300 <= spec['execution_timeout_seconds'] <= 1800)
        outcome = evidence_registrations[spec['outcome_query']]
        _require(outcome['provider_kind'] == 'builtin' and outcome['risk'] == 'read'
                 and outcome['state'] == 'approved'
                 and outcome['provider_ref'] == {'adapter': 'k8s.restart_outcome', 'adapter_version': 1}
                 and set(outcome['resource_types']) == set(action['resource_types']))
        validate_arguments(action, value['action']['arguments'])
        for condition in value['conditions']:
            registration = evidence_registrations[condition['evidence']['tool_revision']]
            ref = registration['provider_ref']
            _require(registration['risk'] == 'read' and registration['provider_kind'] == 'builtin'
                     and registration['state'] in {'approved', 'enabled'}
                     and selector['resource_type'] in registration['resource_types']
                     and (ref['adapter'], ref['adapter_version']) in evidence_readers)
            _condition(condition, registration)
        return value
    except RemediationPolicyError:
        raise
    except (DshContractError, KeyError, TypeError, ValueError, RecursionError, OverflowError) as exc:
        raise RemediationPolicyError('invalid_policy_content') from exc
