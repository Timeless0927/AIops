"""Actions-owned migration: retained facts, deferred identity links, one-way projections.

Shared DTOs supply primitive column constraints; live authority and verified
cessation are deliberately not inferred by this schema.
"""
from aiops.contracts.governed_action import SCHEMAS
from .gateway_db import register_migrations

SCHEMA_VERSION = 85
_TABLES = {
    'governed_approvals': 'GovernedApproval',
    'governed_executions': 'GovernedExecution',
    'governed_execution_grants': 'GovernedGrant',
    'governed_execution_events': 'GovernedEvent',
    'governed_resource_freezes': 'ResourceFreeze',
    'governed_outcome_checks': 'OutcomeCheck',
    'governed_dispositions': 'OutcomeDisposition',
    'governed_manual_gates': 'ManualDispositionGate',
}
_KEYS = {table: [('id',)] for table in _TABLES}
_KEYS['governed_execution_events'] = [('execution_id', 'seq'), ('execution_id', 'seq', 'after_status')]
_KEYS['governed_approvals'] += [('execution_id',), ('trigger_key',), ('execution_id', 'id')]
_KEYS['governed_executions'] += [('approval_id',), ('command_id',), ('id', 'approval_id'),
                                ('id', 'approval_id', 'action_hash', 'connector_id')]
_KEYS['governed_execution_grants'] += [('execution_id',), ('execution_id', 'approval_id', 'action_hash', 'connector_id')]
_KEYS['governed_outcome_checks'] += [('id', 'execution_id', 'content_hash')]
_KEYS['governed_dispositions'] += [('execution_id',), ('actor_id', 'idempotency_key'), ('id', 'execution_id')]
_KEYS['governed_manual_gates'] += [('failed_execution_id',)]
_MUTABLE = {
    'governed_executions': ('command_id', 'status', 'seq', 'dispatched_at', 'started_at',
        'execution_expires_at', 'quota_anchor_at', 'slot_released_at', 'disposition_id'),
    'governed_execution_grants': ('consumed_at', 'revoked_at', 'revoke_reason'),
    'governed_resource_freezes': ('released_at', 'released_by', 'fresh_auth_ref', 'release_reason', 'idempotency_key'),
    'governed_manual_gates': ('resolved_at', 'resolved_by', 'fresh_auth_ref', 'authority_ids_json',
        'current_environment', 'new_approval_ref', 'completed_disposition_ref', 'immutable_refs_hash',
        'resolution_reason', 'idempotency_key'),
}
_USER_COLUMNS = {'approver_id', 'initiator_user_id', 'actor_id', 'checked_by', 'released_by', 'resolved_by'}

def _literal(value):
    return "'" + str(value).replace("'", "''") + "'"


def _column(name, schema):
    nullable = 'oneOf' in schema
    schema = schema.get('oneOf', [schema])[0]
    kind = schema.get('type', 'string')
    sqltype = 'INTEGER' if kind == 'integer' else 'TEXT'
    rules = []
    if kind == 'integer':
        rules += [f"typeof({name})='integer'", f"{name} BETWEEN {schema['minimum']} AND {schema['maximum']}"]
    elif kind in ('object', 'array'):
        rules += [f"json_valid({name})", f"json_type(CASE WHEN json_valid({name}) THEN {name} ELSE 'null' END)={_literal(kind)}"]
        if kind == 'array':
            rules += [f"json_array_length({name}) BETWEEN {schema.get('minItems', 0)} AND {schema['maxItems']}"]
    else:
        rules += [f"typeof({name})='text'", f"length(trim({name})) BETWEEN 1 AND {schema.get('maxLength', 200)}"]
        if schema.get('pattern') == '^[0-9a-f]{64}$':
            rules += [f"length({name})=64", f"{name} NOT GLOB '*[^0-9a-f]*'"]
        if schema.get('format') == 'date-time':
            rules += [f"substr({name},11,1)='T'", f"strftime('%s',substr({name},1,19)||'Z') IS NOT NULL",
                      f"(substr({name},-1)='Z' OR substr({name},-6) IN ('+00:00','-00:00'))"]
    if 'const' in schema:
        rules += [f"{name}={_literal(schema['const'])}"]
    if 'enum' in schema:
        rules += [f"{name} IN ({','.join(_literal(v) for v in schema['enum'])})"]
    condition = ' AND '.join(rules)
    if nullable:
        condition = f'{name} IS NULL OR ({condition})'
    fk = ' REFERENCES users(id)' if name in _USER_COLUMNS else ''
    return f"{name} {sqltype}{'' if nullable else ' NOT NULL'}{fk} CHECK ({condition})"


def _fk(columns, parent, targets, *, deferred=False):
    return (f"FOREIGN KEY ({columns}) REFERENCES {parent}({targets})"
            + (' DEFERRABLE INITIALLY DEFERRED' if deferred else ''))


_EXTRA = {
    'governed_approvals': [
        _fk('policy_id', 'remediation_policies', 'id'),
        _fk('policy_id,policy_revision,policy_content_hash', 'remediation_policy_revisions', 'policy_id,revision,content_hash'),
        _fk('policy_approval_id', 'remediation_policy_approvals', 'id'),
        _fk('execution_id,id', 'governed_executions', 'id,approval_id', deferred=True),
        "CHECK ((initiator_type='user')=(initiator_user_id IS NOT NULL))",
        "CHECK (initiator_type!='user' OR initiator_id=initiator_user_id)",
    ],
    'governed_executions': [
        _fk('id,approval_id', 'governed_approvals', 'execution_id,id', deferred=True),
        _fk('id,approval_id,action_hash,connector_id', 'governed_execution_grants', 'execution_id,approval_id,action_hash,connector_id', deferred=True),
        _fk('id,seq,status', 'governed_execution_events', 'execution_id,seq,after_status', deferred=True),
        _fk('disposition_id,id', 'governed_dispositions', 'id,execution_id', deferred=True),
        _fk('target_id', 'deployment_targets', 'id'), _fk('incident_id', 'incidents', 'id'),
        _fk('investigation_id', 'investigations', 'id'),
        _fk('investigation_id,recommended_action_id,recommended_action_version', 'recommended_actions', 'investigation_id,id,version'),
        _fk('connector_id', 'connector_enrollments', 'connector_id'),
        _fk('command_id', 'connector_commands', 'id'),
        _fk('policy_id,policy_revision', 'remediation_policy_revisions', 'policy_id,revision'),
        _fk('policy_approval_id', 'remediation_policy_approvals', 'id'),
        'CHECK ((command_id IS NULL)=(dispatched_at IS NULL))',
        'CHECK ((started_at IS NULL)=(execution_expires_at IS NULL))',
        'CHECK (started_at IS NULL OR dispatched_at IS NOT NULL)',
        "CHECK (status NOT IN ('dispatched','started','succeeded','post_check_failed','unknown_outcome','effect_observed') OR dispatched_at IS NOT NULL)",
        "CHECK (status NOT IN ('started','succeeded','post_check_failed','unknown_outcome','effect_observed') OR started_at IS NOT NULL)",
        "CHECK (status NOT IN ('reserved','revoked','cancelled','expired') OR (dispatched_at IS NULL AND started_at IS NULL))",
        'CHECK (disposition_id IS NULL OR slot_released_at IS NOT NULL)',
        "CHECK (slot_released_at IS NULL OR (status NOT IN ('reserved','dispatched','started') AND (status NOT IN ('unknown_outcome','effect_observed') OR disposition_id IS NOT NULL)))",
    ],
    'governed_execution_grants': [
        _fk('execution_id,approval_id,action_hash,connector_id', 'governed_executions', 'id,approval_id,action_hash,connector_id', deferred=True),
        _fk('approval_id', 'governed_approvals', 'id', deferred=True),
        _fk('cluster_id', 'clusters', 'cluster_id'),
        'CHECK (consumed_at IS NULL OR revoked_at IS NULL)',
        'CHECK ((revoked_at IS NULL)=(revoke_reason IS NULL))',
    ],
    'governed_execution_events': [
        _fk('execution_id', 'governed_executions', 'id', deferred=True),
        "CHECK ((actor_type='user')=(actor_id IS NOT NULL))",
        "CHECK (event_type NOT IN ('approved','outcome_accepted','freeze_released','manual_gate_resolved') OR actor_type='user')",
    ],
    'governed_resource_freezes': [_fk('execution_id', 'governed_executions', 'id')],
    'governed_outcome_checks': [
        _fk('execution_id', 'governed_executions', 'id'), _fk('command_id', 'connector_commands', 'id'),
        "CHECK (effect!='observed' OR json_array_length(fact_refs_json)>0)",
    ],
    'governed_dispositions': [
        _fk('execution_id', 'governed_executions', 'id', deferred=True),
        _fk('outcome_check_id,execution_id,outcome_check_hash', 'governed_outcome_checks', 'id,execution_id,content_hash'),
    ],
    'governed_manual_gates': [_fk('failed_execution_id', 'governed_executions', 'id'),
        'CHECK (new_approval_ref IS NULL OR new_approval_ref!=completed_disposition_ref)'],
}


def _group(columns):
    return '(' + ' AND '.join(f'{c} IS NULL' for c in columns) + ') OR (' + ' AND '.join(f'{c} IS NOT NULL' for c in columns) + ')'


def _trigger(name, table, operation, bad):
    return (f"CREATE TRIGGER {name} BEFORE {operation} ON {table} WHEN {bad} "
            "BEGIN SELECT RAISE(ABORT,'invalid or retained governed record'); END;\n")


_SCHEMA = ''
for _table, _dto in _TABLES.items():
    _properties = SCHEMAS[_dto]['properties']
    _definitions = [_column(k, v) for k, v in _properties.items()]
    _definitions += ['PRIMARY KEY (' + ','.join(_KEYS[_table][0]) + ')']
    _definitions += ['UNIQUE (' + ','.join(k) + ')' for k in _KEYS[_table][1:]]
    _definitions += _EXTRA[_table]
    if _table in ('governed_resource_freezes', 'governed_manual_gates'):
        _definitions += ['CHECK (' + _group(_MUTABLE[_table]) + ')']
    _SCHEMA += f'CREATE TABLE {_table} (' + ',\n'.join(_definitions) + ');\n'
    _SCHEMA += _trigger(_table+'_no_delete', _table, 'DELETE', '1')
    _frozen = [c for c in _properties if c not in _MUTABLE.get(_table, ())]
    _SCHEMA += _trigger(_table+'_frozen', _table, 'UPDATE', (' OR '.join(f'NEW.{c} IS NOT OLD.{c}' for c in _frozen) if _table in _MUTABLE else '1'))
    _conflicts = ['('+' AND '.join(f'{c}=NEW.{c}' for c in key)+')' for key in _KEYS[_table]]
    _SCHEMA += _trigger(_table+'_no_replace', _table, 'INSERT', f"EXISTS (SELECT 1 FROM {_table} WHERE {' OR '.join(_conflicts)})")
    for _column_name, _spec in _properties.items():
        _spec = _spec.get('oneOf', [_spec])[0]
        if _spec.get('type') == 'array':
            _json = f"CASE WHEN json_valid(NEW.{_column_name}) THEN NEW.{_column_name} ELSE '[]' END"
            _bad = (f"EXISTS (SELECT 1 FROM json_each({_json}) WHERE type!='text' OR length(trim(value)) NOT BETWEEN 1 AND 200)"
                    f" OR (SELECT count(*) FROM json_each({_json}))!=(SELECT count(DISTINCT value) FROM json_each({_json}))")
            for _op in ('INSERT', 'UPDATE'):
                _SCHEMA += _trigger(_table+'_'+_column_name+'_'+_op, _table, _op, _bad)

# Historical Policy Approval identity, not current authorization.
_SCHEMA += _trigger('governed_approval_policy_identity', 'governed_approvals', 'INSERT', """
NOT EXISTS (SELECT 1 FROM remediation_policy_approvals p WHERE p.id=NEW.policy_approval_id
 AND p.policy_id=NEW.policy_id AND p.revision=NEW.policy_revision
 AND p.content_hash=NEW.policy_content_hash AND p.approver_id=NEW.approver_id)""")

# Both insertion orders are protected; deferred FK closes missing parents at COMMIT.
_pairs = [('policy_id', 'policy_id'), ('policy_revision', 'policy_revision'),
          ('policy_approval_id', 'policy_approval_id'), ('action_hash', 'action_hash'),
          ('recommended_action_id', 'recommended_action_id'), ('recommended_action_version', 'recommended_action_version'),
          ('evidence_gate_revision', 'evidence_gate_revision'), ('evidence_refs_json', 'evidence_refs_json')]
for _table, _parent, _where, _comparison in (
    ('governed_executions', 'governed_approvals', 'p.id=NEW.approval_id', _pairs),
    ('governed_approvals', 'governed_executions', 'p.approval_id=NEW.id', _pairs),
):
    _SCHEMA += _trigger(_table+'_approval_identity', _table, 'INSERT',
        f"EXISTS (SELECT 1 FROM {_parent} p WHERE {_where} AND (" + ' OR '.join(f'p.{b} IS NOT NEW.{a}' for a, b in _comparison) + '))')

for _op in ('INSERT', 'UPDATE'):
    _SCHEMA += _trigger('governed_execution_identity_'+_op, 'governed_executions', _op, """
NEW.id IS NOT json_extract(CASE WHEN json_valid(NEW.frozen_action_json) THEN NEW.frozen_action_json ELSE 'null' END,'$.execution_id')
 OR NEW.target_id IS NOT json_extract(CASE WHEN json_valid(NEW.frozen_action_json) THEN NEW.frozen_action_json ELSE 'null' END,'$.target.target_id')
 OR NOT EXISTS (SELECT 1 FROM investigations i WHERE i.id=NEW.investigation_id AND i.incident_id=NEW.incident_id)
 OR (NEW.command_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM connector_commands c
     WHERE c.id=NEW.command_id AND c.connector_id=NEW.connector_id
       AND c.cluster_id=json_extract(CASE WHEN json_valid(NEW.frozen_action_json) THEN NEW.frozen_action_json ELSE 'null' END,'$.target.identity.cluster_id')))
 OR EXISTS (SELECT 1 FROM governed_execution_grants g WHERE g.execution_id=NEW.id
     AND g.cluster_id IS NOT json_extract(CASE WHEN json_valid(NEW.frozen_action_json) THEN NEW.frozen_action_json ELSE 'null' END,'$.target.identity.cluster_id'))""")
    _SCHEMA += _trigger('governed_grant_cluster_'+_op, 'governed_execution_grants', _op, """
NOT EXISTS (SELECT 1 FROM clusters c WHERE c.cluster_id=NEW.cluster_id AND c.connector_id=NEW.connector_id)
 OR EXISTS (SELECT 1 FROM governed_executions e WHERE e.id=NEW.execution_id
 AND NEW.cluster_id IS NOT json_extract(e.frozen_action_json,'$.target.identity.cluster_id'))""")

for _table, _column_name in [('governed_resource_freezes', 'execution_id'), ('governed_manual_gates', 'failed_execution_id')]:
    _SCHEMA += _trigger(_table+'_resource_identity', _table, 'INSERT',
        f'NOT EXISTS (SELECT 1 FROM governed_executions e WHERE e.id=NEW.{_column_name} AND e.resource_key=NEW.resource_key)')
    _group_columns = _MUTABLE[_table]
    _SCHEMA += _trigger(_table+'_once', _table, 'UPDATE', f'OLD.{_group_columns[0]} IS NOT NULL OR NEW.{_group_columns[0]} IS NULL')

_SCHEMA += _trigger('governed_event_sequence', 'governed_execution_events', 'INSERT', """
NEW.seq!=COALESCE((SELECT max(seq)+1 FROM governed_execution_events WHERE execution_id=NEW.execution_id),1)
 OR (NEW.seq=1 AND (NEW.before_status IS NOT NULL OR NEW.after_status!='reserved'))
 OR (NEW.seq>1 AND NEW.before_status IS NOT (SELECT after_status FROM governed_execution_events
     WHERE execution_id=NEW.execution_id ORDER BY seq DESC LIMIT 1))""")
_SCHEMA += _trigger('governed_execution_cas', 'governed_executions', 'UPDATE', 'NEW.seq!=OLD.seq+1')
for _c in ('command_id', 'dispatched_at', 'started_at', 'execution_expires_at', 'slot_released_at', 'disposition_id'):
    _SCHEMA += _trigger('governed_execution_once_'+_c, 'governed_executions', 'UPDATE', f'OLD.{_c} IS NOT NULL AND NEW.{_c} IS NOT OLD.{_c}')
_SCHEMA += _trigger('governed_grant_once', 'governed_execution_grants', 'UPDATE',
    'OLD.consumed_at IS NOT NULL OR OLD.revoked_at IS NOT NULL OR (NEW.consumed_at IS NULL AND NEW.revoked_at IS NULL)')

# Integer whole-second and equal-width fractional keys preserve all accepted
# fractional digits (including zero-offset representations), without REAL.
def _instant(expression):
    end = f"CASE WHEN substr({expression},-1)='Z' THEN 1 ELSE 6 END"
    fraction = f"CASE WHEN substr({expression},20,1)='.' THEN substr({expression},21,length({expression})-20-({end})) ELSE '' END"
    return (f"CAST(strftime('%s',substr({expression},1,19)||'Z') AS INTEGER)",
            f"substr(({fraction})||'{43 * '0'}',1,43)")


def _ge(a, b, *, delta=0):
    sec_a, frac_a = _instant(a)
    sec_b, frac_b = _instant(b)
    return f'(({sec_a})>({sec_b})+{delta} OR (({sec_a})=({sec_b})+{delta} AND ({frac_a})>=({frac_b})))'


_time_rules = {
    'governed_executions': [('quota_anchor_at', 'reserved_at'), ('dispatched_at', 'reserved_at'),
        ('started_at', 'dispatched_at'), ('quota_anchor_at', 'dispatched_at'), ('quota_anchor_at', 'started_at'),
        ('slot_released_at', 'reserved_at'), ('quota_anchor_at', 'slot_released_at')],
    'governed_execution_grants': [('consumed_at', 'issued_at'), ('revoked_at', 'issued_at')],
    'governed_resource_freezes': [('released_at', 'created_at')],
    'governed_manual_gates': [('resolved_at', 'opened_at')],
}
for _table, _pairs in _time_rules.items():
    for _op in ('INSERT', 'UPDATE'):
        _bad = ' OR '.join(f'(NEW.{a} IS NOT NULL AND NEW.{b} IS NOT NULL AND NOT {_ge("NEW."+a, "NEW."+b)})' for a, b in _pairs)
        _SCHEMA += _trigger(_table+'_time_'+_op, _table, _op, _bad)
_SCHEMA += _trigger('governed_quota_monotonic', 'governed_executions', 'UPDATE', 'NOT '+_ge('NEW.quota_anchor_at', 'OLD.quota_anchor_at'))
for _op in ('INSERT', 'UPDATE'):
    _a, _b = _instant('NEW.expires_at'), _instant('NEW.issued_at')
    _SCHEMA += _trigger('governed_grant_ttl_'+_op, 'governed_execution_grants', _op,
        f'({_a[0]})!=({_b[0]})+60 OR ({_a[1]})!=({_b[1]}) OR (NEW.consumed_at IS NOT NULL AND {_ge("NEW.consumed_at", "NEW.expires_at")})')
    _a, _b = _instant('NEW.execution_expires_at'), _instant('NEW.started_at')
    _SCHEMA += _trigger('governed_execution_deadline_'+_op, 'governed_executions', _op,
        f"NEW.started_at IS NOT NULL AND (({_a[0]})!=({_b[0]})+json_extract(CASE WHEN json_valid(NEW.frozen_action_json) THEN NEW.frozen_action_json ELSE 'null' END,'$.execution_timeout_seconds') OR ({_a[1]})!=({_b[1]}))")
_SCHEMA += _trigger('governed_check_identity', 'governed_outcome_checks', 'INSERT', """
NOT EXISTS (SELECT 1 FROM governed_executions e JOIN governed_execution_grants g ON g.execution_id=e.id
 WHERE e.id=NEW.execution_id AND e.action_hash=NEW.action_hash AND e.command_id=NEW.command_id
 AND json_extract(CASE WHEN json_valid(NEW.cessation_json) THEN NEW.cessation_json ELSE 'null' END,'$.execution_id')=e.id
 AND json_extract(CASE WHEN json_valid(NEW.cessation_json) THEN NEW.cessation_json ELSE 'null' END,'$.grant_id')=g.id
 AND json_extract(CASE WHEN json_valid(NEW.cessation_json) THEN NEW.cessation_json ELSE 'null' END,'$.command_id')=e.command_id
 AND json_extract(CASE WHEN json_valid(NEW.cessation_json) THEN NEW.cessation_json ELSE 'null' END,'$.action_hash')=e.action_hash)""")
_SCHEMA += _trigger('governed_disposition_check', 'governed_dispositions', 'INSERT', """
NOT EXISTS (SELECT 1 FROM governed_outcome_checks c WHERE c.id=NEW.outcome_check_id
 AND c.execution_id=NEW.execution_id AND c.content_hash=NEW.outcome_check_hash
 AND json_extract(CASE WHEN json_valid(c.cessation_json) THEN c.cessation_json ELSE 'null' END,'$.status')='proven'
 AND json(json_extract(CASE WHEN json_valid(c.cessation_json) THEN c.cessation_json ELSE 'null' END,'$.proof_refs'))=json(CASE WHEN json_valid(NEW.cessation_proof_refs_json) THEN NEW.cessation_proof_refs_json ELSE 'null' END))""")
_SCHEMA += """
CREATE INDEX governed_execution_incident ON governed_executions(incident_id,id);
CREATE INDEX governed_execution_policy ON governed_executions(policy_id,id);
CREATE INDEX governed_execution_quota ON governed_executions(resource_key,quota_anchor_at);
CREATE INDEX governed_freeze_active ON governed_resource_freezes(resource_key) WHERE released_at IS NULL;
CREATE INDEX governed_gate_active ON governed_manual_gates(resource_key) WHERE resolved_at IS NULL;
"""
register_migrations(((SCHEMA_VERSION, _SCHEMA),))
