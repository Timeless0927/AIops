"""Pure action freezing, condition rules and registration metadata; no external I/O."""
# These rules consume owner-accepted facts; they never establish acceptance.
import hashlib
import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from fractions import Fraction
from types import MappingProxyType

from aiops.contracts.dsh import canonical_json
from aiops.contracts.governed_action import validate, validate_frozen_action


@dataclass(frozen=True)
class GovernedAdapterDescription:
    risk: str
    resource_types: tuple[str, ...]
    outcome_for: tuple[str, int] | None = None
    preflight: str | None = None
    post_check: str | None = None


GOVERNED_ACTION_ADAPTERS = MappingProxyType({
    ("k8s.deployment_restart", 1): GovernedAdapterDescription(
        "mutate", ("k8s.deployment@1",), preflight="server_dry_run",
        post_check="annotation_and_rollout"),
    ("k8s.restart_outcome", 1): GovernedAdapterDescription(
        "read", ("k8s.deployment@1",), outcome_for=("k8s.deployment_restart", 1)),
})



def digest(value):
    return hashlib.sha256(canonical_json(value)).hexdigest()


def instant(value):
    text = value[:-1] if value.endswith('Z') else value[:-6]
    whole, _, fraction = text.partition('.')
    at = datetime.fromisoformat(whole)
    return ((at - datetime(1970, 1, 1)).days * 86400 + at.hour * 3600
            + at.minute * 60 + at.second + Fraction(int(fraction or '0'), 10 ** len(fraction)))


def timestamp(now):
    if type(now) not in (int, float) or not math.isfinite(now):
        raise ValueError('invalid_clock')
    value = Fraction(str(now))
    seconds = value.numerator // value.denominator
    stamp = (datetime(1970, 1, 1) + timedelta(seconds=seconds)).isoformat(timespec='seconds')
    rest, digits = value - seconds, ''
    while rest:
        rest *= 10
        digit = rest.numerator // rest.denominator
        digits += str(digit)
        rest -= digit
    return stamp + ('.'+digits if digits else '') + 'Z'


def resource_key(identity):
    return digest({'resource_type': 'k8s.deployment', 'identity': identity})


def freeze_action(*, execution_id, candidate, target, preflight, registration):
    """Freeze only exact accepted preflight data and Gateway-owned target fields."""
    validate('GovernedPreflightFact', preflight)
    data = preflight['data']
    desired = data['desired_replicas']
    if (preflight['gaps'] or data['paused'] or desired < 1
            or data['observed_generation'] < data['generation']
            or any(data[key] != desired for key in ('updated_replicas', 'ready_replicas', 'available_replicas'))
            or data['unavailable_replicas'] != 0
            or candidate['anchor']['metadata']['uid'] != data['uid']
            or preflight['target_id'] != target['target_id']
            or preflight['identity'] != target['identity']
            or preflight['environment'] != target['environment']
            or preflight['resource_type_revision'] != target['resource_type']
            or preflight['binding_fingerprint'] != candidate['binding_fingerprint']):
        raise ValueError('evidence_failed')
    return validate_frozen_action({
        'schema': 'governed_frozen_action.v1', 'execution_id': execution_id,
        'action_revision': candidate['action_reference']['action_revision'],
        'provider': {'kind': registration['provider_kind'], **registration['provider_ref']},
        'resource_type_revision': target['resource_type'],
        'target': {'target_id': target['target_id'], 'identity': target['identity'], 'anchor': candidate['anchor']},
        'binding_fingerprint': candidate['binding_fingerprint'], 'environment': target['environment'],
        'arguments': candidate['action_reference']['arguments'],
        'preconditions': {'uid': data['uid'], 'paused': False, 'min_replicas': desired, 'rollout_settled': True},
        'execution_timeout_seconds': registration['governed_action']['execution_timeout_seconds'],
    })


def conditions_met(conditions, facts, *, fingerprint, now, max_age):
    """Missing, ambiguous, gapped, stale and ill-typed observations deny."""
    for condition in conditions:
        selected = [item for item in facts if item['evidence'] == condition['evidence']]
        if len(selected) != 1:
            return False
        fact = selected[0]['fact']
        if (fact.get('gaps') or fact.get('binding_fingerprint') != fingerprint
                or not 0 <= Fraction(str(now)) - instant(fact['observed_at']) <= max_age):
            return False
        try:
            value = fact
            for key in condition['path'].split('.'):
                value = value[key]
            expected, op = condition['value'], condition['op']
            if op in ('gt', 'lt'):
                if type(value) not in (int, float) or type(expected) not in (int, float):
                    return False
                matched = value > expected if op == 'gt' else value < expected
            elif op == 'in':
                matched = any(type(value) is type(item) and value == item for item in expected)
            else:
                equal = type(value) is type(expected) and value == expected
                matched = equal if op == 'eq' else not equal if op == 'ne' else False
            if not matched:
                return False
        except (KeyError, TypeError, ValueError):
            return False
    return bool(conditions)
