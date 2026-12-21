"""Policies-owned forward schema; immutable facts and one-way revocation."""
from .gateway_db import register_migrations

SCHEMA_VERSION = 83

_SCHEMA = """
CREATE TABLE remediation_policies (
    id TEXT PRIMARY KEY NOT NULL CHECK (length(trim(id)) > 0),
    created_by TEXT NOT NULL REFERENCES users(id),
    created_at TEXT NOT NULL
);
CREATE TABLE remediation_policy_revisions (
    policy_id TEXT NOT NULL REFERENCES remediation_policies(id),
    revision INTEGER NOT NULL CHECK (typeof(revision)='integer' AND revision >= 1),
    content_json TEXT NOT NULL CHECK (json_valid(content_json) AND json_type(content_json)='object'),
    content_hash TEXT NOT NULL CHECK (length(content_hash)=64 AND content_hash NOT GLOB '*[^0-9a-f]*'),
    created_by TEXT NOT NULL REFERENCES users(id),
    fresh_auth_ref TEXT NOT NULL CHECK (length(trim(fresh_auth_ref)) > 0),
    reason TEXT NOT NULL CHECK (length(trim(reason)) BETWEEN 1 AND 1000),
    created_at TEXT NOT NULL,
    PRIMARY KEY (policy_id, revision),
    UNIQUE (policy_id, revision, content_hash)
);
CREATE TABLE remediation_policy_events (
    policy_id TEXT NOT NULL REFERENCES remediation_policies(id),
    seq INTEGER NOT NULL CHECK (typeof(seq)='integer' AND seq >= 1),
    state TEXT NOT NULL CHECK (state IN ('draft','enabled','disabled','revoked')),
    revision INTEGER NOT NULL,
    actor_type TEXT NOT NULL CHECK (actor_type IN ('user','system')),
    actor_id TEXT REFERENCES users(id),
    fresh_auth_ref TEXT,
    reason TEXT NOT NULL CHECK (length(trim(reason)) BETWEEN 1 AND 1000),
    created_at TEXT NOT NULL,
    execution_id TEXT,
    PRIMARY KEY (policy_id, seq),
    FOREIGN KEY (policy_id, revision) REFERENCES remediation_policy_revisions(policy_id, revision),
    CHECK ((actor_type='user' AND actor_id IS NOT NULL AND length(trim(fresh_auth_ref)) > 0
            AND fresh_auth_ref IS NOT NULL AND execution_id IS NULL)
        OR (actor_type='system' AND actor_id IS NULL AND fresh_auth_ref IS NULL
            AND state='disabled' AND reason='failure_budget_exhausted'
            AND execution_id IS NOT NULL AND length(trim(execution_id)) > 0))
);
CREATE UNIQUE INDEX remediation_policy_failure_receipt
    ON remediation_policy_events(policy_id,execution_id) WHERE actor_type='system';
CREATE TABLE remediation_policy_approvals (
    id TEXT PRIMARY KEY NOT NULL CHECK (length(trim(id)) > 0),
    policy_id TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (typeof(revision)='integer' AND revision >= 1),
    content_hash TEXT NOT NULL,
    approver_id TEXT NOT NULL REFERENCES users(id),
    authority_ids_json TEXT NOT NULL CHECK (json_valid(authority_ids_json)
        AND json_type(authority_ids_json)='array' AND json_array_length(authority_ids_json)>0),
    fresh_auth_ref TEXT NOT NULL CHECK (length(trim(fresh_auth_ref))>0),
    idempotency_key TEXT NOT NULL CHECK (length(trim(idempotency_key))>0),
    reason TEXT NOT NULL CHECK (length(trim(reason)) BETWEEN 1 AND 1000),
    approved_at TEXT NOT NULL,
    valid_from TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    revoked_at TEXT,
    revoked_by TEXT REFERENCES users(id),
    revoke_reason TEXT,
    UNIQUE (approver_id,idempotency_key),
    FOREIGN KEY (policy_id,revision,content_hash)
        REFERENCES remediation_policy_revisions(policy_id,revision,content_hash),
    CHECK ((revoked_at IS NULL AND revoked_by IS NULL AND revoke_reason IS NULL)
        OR (revoked_at IS NOT NULL AND revoked_by IS NOT NULL
            AND revoke_reason IS NOT NULL AND length(trim(revoke_reason)) BETWEEN 1 AND 1000))
);
CREATE UNIQUE INDEX remediation_policy_one_approval
    ON remediation_policy_approvals(policy_id,revision) WHERE revoked_at IS NULL;
CREATE TRIGGER remediation_revision_sequence BEFORE INSERT ON remediation_policy_revisions
    WHEN NEW.revision != COALESCE((SELECT max(revision)+1 FROM remediation_policy_revisions
                                  WHERE policy_id=NEW.policy_id),1)
      OR EXISTS (SELECT 1 FROM remediation_policy_events WHERE policy_id=NEW.policy_id AND state='revoked')
    BEGIN SELECT RAISE(ABORT,'policy revision sequence or revoked'); END;
CREATE TRIGGER remediation_event_sequence BEFORE INSERT ON remediation_policy_events
    WHEN NEW.seq != COALESCE((SELECT max(seq)+1 FROM remediation_policy_events WHERE policy_id=NEW.policy_id),1)
      OR NEW.revision != (SELECT max(revision) FROM remediation_policy_revisions WHERE policy_id=NEW.policy_id)
      OR (NEW.seq=1 AND NEW.state!='draft')
      OR (NEW.state!='revoked' AND EXISTS (SELECT 1 FROM remediation_policy_events
                                          WHERE policy_id=NEW.policy_id AND state='revoked'))
    BEGIN SELECT RAISE(ABORT,'policy event sequence or revoked'); END;
CREATE TRIGGER remediation_approval_current BEFORE INSERT ON remediation_policy_approvals
    WHEN EXISTS (SELECT 1 FROM remediation_policy_events WHERE policy_id=NEW.policy_id AND state='revoked')
      OR NEW.revision != (SELECT max(revision) FROM remediation_policy_revisions WHERE policy_id=NEW.policy_id)
      OR NEW.revoked_at IS NOT NULL OR NEW.revoked_by IS NOT NULL OR NEW.revoke_reason IS NOT NULL
      OR NEW.fresh_auth_ref IS (SELECT fresh_auth_ref FROM remediation_policy_revisions
                               WHERE policy_id=NEW.policy_id AND revision=NEW.revision)
      OR NEW.valid_from IS NOT (SELECT json_extract(content_json,'$.valid_from') FROM remediation_policy_revisions
                               WHERE policy_id=NEW.policy_id AND revision=NEW.revision)
      OR NEW.expires_at IS NOT (SELECT json_extract(content_json,'$.expires_at') FROM remediation_policy_revisions
                               WHERE policy_id=NEW.policy_id AND revision=NEW.revision)
    BEGIN SELECT RAISE(ABORT,'policy approval requires current revision'); END;
CREATE TRIGGER remediation_approval_authority_ids BEFORE INSERT ON remediation_policy_approvals
    WHEN EXISTS (SELECT 1 FROM json_each(CASE WHEN json_valid(NEW.authority_ids_json)
                     THEN NEW.authority_ids_json ELSE '[]' END) WHERE type!='text' OR length(trim(value))=0)
    BEGIN SELECT RAISE(ABORT,'policy approval requires Authority references'); END;
CREATE TRIGGER remediation_approval_revoke_once BEFORE UPDATE ON remediation_policy_approvals
    WHEN OLD.revoked_at IS NOT NULL OR NEW.revoked_at IS NULL OR NEW.revoked_by IS NULL
      OR NEW.revoke_reason IS NULL
      OR NEW.id IS NOT OLD.id OR NEW.policy_id IS NOT OLD.policy_id OR NEW.revision IS NOT OLD.revision
      OR NEW.content_hash IS NOT OLD.content_hash OR NEW.approver_id IS NOT OLD.approver_id
      OR NEW.authority_ids_json IS NOT OLD.authority_ids_json OR NEW.fresh_auth_ref IS NOT OLD.fresh_auth_ref
      OR NEW.idempotency_key IS NOT OLD.idempotency_key OR NEW.reason IS NOT OLD.reason
      OR NEW.approved_at IS NOT OLD.approved_at OR NEW.valid_from IS NOT OLD.valid_from
      OR NEW.expires_at IS NOT OLD.expires_at
    BEGIN SELECT RAISE(ABORT,'immutable approval; revoke once'); END;
"""

for _table in ("remediation_policies", "remediation_policy_revisions", "remediation_policy_events"):
    _SCHEMA += f"""
CREATE TRIGGER {_table}_frozen BEFORE UPDATE ON {_table}
    BEGIN SELECT RAISE(ABORT,'immutable policy fact'); END;
CREATE TRIGGER {_table}_no_delete BEFORE DELETE ON {_table}
    BEGIN SELECT RAISE(ABORT,'retained policy fact'); END;
"""

for _table, _keys in (
    ("remediation_policies", ("id",)),
    ("remediation_policy_revisions", ("policy_id", "revision")),
    ("remediation_policy_events", ("policy_id", "seq")),
    ("remediation_policy_approvals", ("id",)),
):
    _where = " AND ".join(f"{key}=NEW.{key}" for key in _keys)
    if _table == "remediation_policy_approvals":
        _where += " OR (approver_id=NEW.approver_id AND idempotency_key=NEW.idempotency_key)"
        _where += " OR (revoked_at IS NULL AND NEW.revoked_at IS NULL AND policy_id=NEW.policy_id AND revision=NEW.revision)"
    if _table == "remediation_policy_events":
        _where += " OR (NEW.execution_id IS NOT NULL AND policy_id=NEW.policy_id AND execution_id=NEW.execution_id)"
    _SCHEMA += f"""
CREATE TRIGGER {_table}_no_replace BEFORE INSERT ON {_table}
    WHEN EXISTS (SELECT 1 FROM {_table} WHERE {_where})
    BEGIN SELECT RAISE(ABORT,'retained policy identity'); END;
"""

_SCHEMA += """
CREATE TRIGGER remediation_approval_no_delete BEFORE DELETE ON remediation_policy_approvals
    BEGIN SELECT RAISE(ABORT,'retained policy approval'); END;
"""

register_migrations(((SCHEMA_VERSION, _SCHEMA),))

# S6-6 is forward-only: the accepted migration83 bytes above stay frozen.
IDEMPOTENCY_SCHEMA_VERSION = 90
_IDEMPOTENCY_SCHEMA = """
CREATE TABLE remediation_policy_requests (
    actor_id TEXT NOT NULL REFERENCES users(id),
    idempotency_key TEXT NOT NULL CHECK (length(trim(idempotency_key)) BETWEEN 1 AND 512),
    operation TEXT NOT NULL CHECK (operation IN ('create','revise','transition','approve','revoke')),
    target_id TEXT,
    request_hash TEXT NOT NULL CHECK (length(request_hash)=64 AND request_hash NOT GLOB '*[^0-9a-f]*'),
    response_json TEXT NOT NULL CHECK (json_valid(response_json) AND json_type(response_json)='object'),
    PRIMARY KEY (actor_id,idempotency_key)
);
CREATE TRIGGER remediation_policy_requests_frozen BEFORE UPDATE ON remediation_policy_requests
    BEGIN SELECT RAISE(ABORT,'immutable policy request'); END;
CREATE TRIGGER remediation_policy_requests_no_delete BEFORE DELETE ON remediation_policy_requests
    BEGIN SELECT RAISE(ABORT,'retained policy request'); END;
CREATE TRIGGER remediation_policy_requests_no_replace BEFORE INSERT ON remediation_policy_requests
    WHEN EXISTS (SELECT 1 FROM remediation_policy_requests
                 WHERE actor_id=NEW.actor_id AND idempotency_key=NEW.idempotency_key)
    BEGIN SELECT RAISE(ABORT,'retained policy request identity'); END;
"""
register_migrations(((IDEMPOTENCY_SCHEMA_VERSION, _IDEMPOTENCY_SCHEMA),))
