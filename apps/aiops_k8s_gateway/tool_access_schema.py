"""Forward-only migrations for Gateway-owned tool authorization and audit."""
from .gateway_db import register_migrations

SCHEMA_VERSION = 69

_SCHEMA = """
CREATE TABLE tool_registrations (
    tool_revision TEXT PRIMARY KEY NOT NULL,
    tool_id TEXT NOT NULL CHECK (length(tool_id) BETWEEN 1 AND 64
        AND substr(tool_id,1,1) GLOB '[a-z]' AND tool_id NOT GLOB '*[^a-z0-9_]*'),
    version INTEGER NOT NULL CHECK (version > 0),
    provider_kind TEXT NOT NULL CHECK (provider_kind IN ('builtin', 'mcp')),
    provider_ref_json TEXT NOT NULL CHECK (json_valid(provider_ref_json)),
    input_schema_json TEXT NOT NULL CHECK (json_valid(input_schema_json)),
    input_limits_json TEXT CHECK (input_limits_json IS NULL OR json_valid(input_limits_json)),
    output_schema_json TEXT NOT NULL CHECK (json_valid(output_schema_json)),
    risk TEXT NOT NULL CHECK (risk IN ('read', 'mutate')),
    resource_types_json TEXT NOT NULL CHECK (json_valid(resource_types_json)
        AND json_type(resource_types_json) = 'array' AND json_array_length(resource_types_json) > 0),
    max_result_bytes INTEGER NOT NULL CHECK (max_result_bytes BETWEEN 1 AND 65536),
    timeout_seconds REAL NOT NULL CHECK (timeout_seconds > 0 AND timeout_seconds <= 12),
    description TEXT NOT NULL CHECK (length(description) <= 512),
    display_json TEXT NOT NULL CHECK (json_valid(display_json)),
    action_display_json TEXT CHECK (action_display_json IS NULL OR json_valid(action_display_json)),
    created_by TEXT NOT NULL, created_at REAL NOT NULL,
    CHECK (tool_revision = tool_id || '@' || version),
    CHECK ((risk = 'mutate') = (action_display_json IS NOT NULL)),
    UNIQUE (tool_id, version)
);
CREATE TRIGGER tool_registrations_frozen BEFORE UPDATE ON tool_registrations
    BEGIN SELECT RAISE(ABORT, 'immutable tool registration'); END;
CREATE TRIGGER tool_registrations_no_delete BEFORE DELETE ON tool_registrations
    BEGIN SELECT RAISE(ABORT, 'retained tool registration'); END;

CREATE TABLE tool_registration_events (
    tool_revision TEXT NOT NULL REFERENCES tool_registrations(tool_revision),
    seq INTEGER NOT NULL CHECK (seq > 0),
    state TEXT NOT NULL CHECK (state IN ('draft', 'approved', 'enabled', 'disabled', 'revoked')),
    actor_id TEXT NOT NULL, fresh_auth_ref TEXT NOT NULL, reason TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (tool_revision, seq)
);
CREATE TRIGGER tool_registration_events_frozen BEFORE UPDATE ON tool_registration_events
    BEGIN SELECT RAISE(ABORT, 'immutable tool registration event'); END;
CREATE TRIGGER tool_registration_events_no_delete BEFORE DELETE ON tool_registration_events
    BEGIN SELECT RAISE(ABORT, 'retained tool registration event'); END;
CREATE TRIGGER tool_registration_events_no_revive BEFORE INSERT ON tool_registration_events
    WHEN (SELECT state FROM tool_registration_events WHERE tool_revision=NEW.tool_revision
          ORDER BY seq DESC LIMIT 1) = 'revoked'
    BEGIN SELECT RAISE(ABORT, 'revoked tool registration'); END;

INSERT INTO tool_registrations (
    tool_revision,tool_id,version,provider_kind,provider_ref_json,input_schema_json,
    output_schema_json,risk,resource_types_json,max_result_bytes,timeout_seconds,
    description,display_json,created_by,created_at
) VALUES (
    'k8s_deployment_status@1', 'k8s_deployment_status', 1, 'builtin',
    '{"adapter":"k8s.deployment_status","adapter_version":1}',
    '{"type":"object","additionalProperties":false,"properties":{}}',
    '{"type":"object","additionalProperties":false,"properties":{"uid":{"type":"string"},"resource_version":{"type":"string"},"generation":{"oneOf":[{"type":"integer"},{"type":"null"}]},"observed_generation":{"oneOf":[{"type":"integer"},{"type":"null"}]},"replicas":{"oneOf":[{"type":"integer"},{"type":"null"}]},"updated_replicas":{"oneOf":[{"type":"integer"},{"type":"null"}]},"ready_replicas":{"oneOf":[{"type":"integer"},{"type":"null"}]},"available_replicas":{"oneOf":[{"type":"integer"},{"type":"null"}]},"unavailable_replicas":{"oneOf":[{"type":"integer"},{"type":"null"}]},"conditions":{"type":"array","items":{"type":"object","additionalProperties":false,"properties":{"type":{"type":"string"},"reason":{"type":"string"},"message":{"type":"string"},"status":{"type":"string","enum":["True","False","Unknown"]},"last_transition_time":{"oneOf":[{"type":"string"},{"type":"null"}]}},"required":["type","reason","message","status","last_transition_time"]}}},"required":["uid","resource_version","generation","observed_generation","replicas","updated_replicas","ready_replicas","available_replicas","unavailable_replicas","conditions"]}', 'read', '["k8s.deployment@1"]', 32768, 12,
    'Read the status of the bound Deployment',
    '{"title":"Deployment status","sections":[{"type":"kv","fields":[{"path":"data.ready_replicas","label":"Ready replicas","format":"number"},{"path":"data.available_replicas","label":"Available replicas","format":"number"}]}]}',
    'system:migration', CAST(strftime('%s','now') AS REAL)
);
INSERT INTO tool_registration_events
    SELECT tool_revision,1,'enabled','system:migration','migration:69',
           'Preserve existing Deployment status availability',created_at FROM tool_registrations;

CREATE TABLE tool_sessions (
    id TEXT PRIMARY KEY,
    context_kind TEXT NOT NULL CHECK (context_kind IN ('chat', 'investigation')),
    context_id TEXT NOT NULL, native_id TEXT NOT NULL UNIQUE,
    principal_kind TEXT NOT NULL CHECK (principal_kind IN ('user', 'alert')),
    actor_id TEXT NOT NULL,
    alert_investigation_id TEXT CHECK ((principal_kind = 'alert') = (alert_investigation_id IS NOT NULL)),
    deployment_target_id TEXT NOT NULL,
    binding_fingerprint TEXT NOT NULL CHECK (length(binding_fingerprint) = 64),
    resource_type_revision TEXT NOT NULL,
    environment TEXT NOT NULL CHECK (environment IN ('prod', 'staging', 'dev', 'test')),
    created_at REAL NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('active', 'revoked')),
    revoked_at REAL, revoke_reason TEXT CHECK (revoke_reason IN ('context_ended', 'principal_changed', 'scope_changed')),
    CHECK ((state = 'revoked') = (revoked_at IS NOT NULL AND revoke_reason IS NOT NULL)),
    UNIQUE (context_kind, context_id)
);
CREATE TRIGGER tool_sessions_frozen BEFORE UPDATE OF context_kind, context_id, native_id,
    principal_kind, actor_id, alert_investigation_id, deployment_target_id, binding_fingerprint,
    resource_type_revision, environment, created_at
    ON tool_sessions BEGIN SELECT RAISE(ABORT, 'immutable tool session binding'); END;
CREATE TRIGGER tool_sessions_no_revive BEFORE UPDATE OF state ON tool_sessions
    WHEN OLD.state = 'revoked' BEGIN SELECT RAISE(ABORT, 'revoked tool session'); END;
CREATE TRIGGER tool_sessions_revocation_frozen BEFORE UPDATE OF revoked_at, revoke_reason ON tool_sessions
    WHEN OLD.state = 'revoked' BEGIN SELECT RAISE(ABORT, 'immutable tool session revocation'); END;
CREATE TRIGGER tool_sessions_no_delete BEFORE DELETE ON tool_sessions
    BEGIN SELECT RAISE(ABORT, 'retained tool session'); END;

CREATE TABLE tool_grants (
    id TEXT PRIMARY KEY,
    tool_session_id TEXT NOT NULL REFERENCES tool_sessions(id),
    handle_sha256 TEXT NOT NULL UNIQUE CHECK (length(handle_sha256) = 64),
    issuing_input_id TEXT NOT NULL, session_hash TEXT,
    authorizing_binding_ids_json TEXT NOT NULL,
    runtime_epoch TEXT NOT NULL,
    profile_digest TEXT NOT NULL CHECK (length(profile_digest) = 64),
    tool_revisions_json TEXT NOT NULL,
    provider_bindings_json TEXT NOT NULL CHECK (json_valid(provider_bindings_json)),
    skill_set_json TEXT NOT NULL CHECK (json_valid(skill_set_json)),
    max_session_result_bytes INTEGER CHECK (max_session_result_bytes IS NULL OR max_session_result_bytes > 0),
    max_calls INTEGER NOT NULL CHECK (max_calls > 0),
    max_result_bytes INTEGER NOT NULL CHECK (max_result_bytes > 0),
    calls_used INTEGER NOT NULL DEFAULT 0 CHECK (calls_used BETWEEN 0 AND max_calls),
    result_bytes_used INTEGER NOT NULL DEFAULT 0 CHECK (result_bytes_used BETWEEN 0 AND max_result_bytes),
    issued_at REAL NOT NULL, expires_at REAL NOT NULL CHECK (expires_at > issued_at),
    state TEXT NOT NULL CHECK (state IN ('active', 'revoked')),
    revoked_at REAL, revoke_reason TEXT CHECK (revoke_reason IN ('superseded', 'dispatch_rejected',
        'session_revoked', 'principal_revoked', 'admission_revoked', 'runtime_epoch_changed')),
    CHECK ((state = 'revoked') = (revoked_at IS NOT NULL AND revoke_reason IS NOT NULL))
);
CREATE UNIQUE INDEX tool_grants_one_active ON tool_grants(tool_session_id) WHERE state = 'active';
CREATE TRIGGER tool_grants_frozen BEFORE UPDATE OF id, tool_session_id, handle_sha256,
    issuing_input_id, session_hash, authorizing_binding_ids_json, runtime_epoch, profile_digest,
    tool_revisions_json, provider_bindings_json, skill_set_json, max_session_result_bytes,
    max_calls, max_result_bytes, issued_at, expires_at ON tool_grants
    BEGIN SELECT RAISE(ABORT, 'immutable tool grant'); END;
CREATE TRIGGER tool_grants_no_revive BEFORE UPDATE OF state ON tool_grants
    WHEN OLD.state = 'revoked' BEGIN SELECT RAISE(ABORT, 'revoked tool grant'); END;
CREATE TRIGGER tool_grants_revocation_frozen BEFORE UPDATE OF revoked_at, revoke_reason ON tool_grants
    WHEN OLD.state = 'revoked' BEGIN SELECT RAISE(ABORT, 'immutable tool grant revocation'); END;
CREATE TRIGGER tool_grants_no_delete BEFORE DELETE ON tool_grants
    BEGIN SELECT RAISE(ABORT, 'retained tool grant'); END;

CREATE TABLE tool_calls (
    id TEXT PRIMARY KEY,
    tool_grant_id TEXT NOT NULL REFERENCES tool_grants(id),
    request_id TEXT NOT NULL UNIQUE,
    tool_call_id TEXT NOT NULL,
    tool_revision TEXT NOT NULL REFERENCES tool_registrations(tool_revision),
    arguments_sha256 TEXT NOT NULL CHECK (length(arguments_sha256) = 64),
    transport_key_id TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('admitted', 'fetched', 'failed', 'withheld', 'pending')),
    error_code TEXT, command_ref TEXT REFERENCES connector_commands(id),
    fact_id TEXT UNIQUE, result_bytes INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL, updated_at REAL NOT NULL
);
CREATE INDEX tool_calls_by_grant ON tool_calls(tool_grant_id, created_at);
CREATE TRIGGER tool_calls_frozen BEFORE UPDATE OF tool_grant_id, request_id, tool_call_id,
    tool_revision, arguments_sha256, transport_key_id, created_at ON tool_calls
    BEGIN SELECT RAISE(ABORT, 'immutable tool call binding'); END;
CREATE TRIGGER tool_calls_terminal BEFORE UPDATE ON tool_calls
    WHEN OLD.state IN ('fetched', 'failed', 'withheld')
    BEGIN SELECT RAISE(ABORT, 'immutable terminal tool call'); END;
CREATE TRIGGER tool_calls_no_delete BEFORE DELETE ON tool_calls
    BEGIN SELECT RAISE(ABORT, 'retained tool call'); END;

CREATE TABLE tool_session_anchors (
    tool_session_id TEXT PRIMARY KEY NOT NULL REFERENCES tool_sessions(id),
    anchor_json TEXT NOT NULL CHECK (json_valid(anchor_json)),
    source_tool_call_id TEXT NOT NULL REFERENCES tool_calls(id),
    pinned_at REAL NOT NULL
);
CREATE TRIGGER tool_session_anchors_frozen BEFORE UPDATE ON tool_session_anchors
    BEGIN SELECT RAISE(ABORT, 'immutable tool session anchor'); END;
CREATE TRIGGER tool_session_anchors_no_delete BEFORE DELETE ON tool_session_anchors
    BEGIN SELECT RAISE(ABORT, 'retained tool session anchor'); END;

CREATE TABLE tool_fact_payloads (
    fact_id TEXT PRIMARY KEY NOT NULL,
    tool_call_id TEXT NOT NULL UNIQUE REFERENCES tool_calls(id),
    chat_id TEXT REFERENCES chat_sessions(id) ON DELETE CASCADE,
    chat_expires_at REAL,
    investigation_id TEXT REFERENCES investigations(id) ON DELETE CASCADE,
    tool_revision TEXT NOT NULL REFERENCES tool_registrations(tool_revision),
    payload_json TEXT NOT NULL CHECK (json_valid(payload_json)
        AND length(CAST(payload_json AS BLOB)) <= 65536),
    created_at REAL NOT NULL,
    CHECK ((chat_id IS NOT NULL) + (investigation_id IS NOT NULL) = 1),
    CHECK ((chat_expires_at IS NULL) = (chat_id IS NULL))
);
CREATE INDEX tool_fact_payloads_chat_expiry ON tool_fact_payloads(chat_expires_at)
    WHERE chat_id IS NOT NULL;
CREATE TRIGGER tool_fact_payloads_frozen BEFORE UPDATE ON tool_fact_payloads
    BEGIN SELECT RAISE(ABORT, 'immutable tool fact payload'); END;
"""

register_migrations(((SCHEMA_VERSION, _SCHEMA),))

ANCHOR_CREATED_SCHEMA_VERSION = 75
_ANCHOR_CREATED_SCHEMA = """
ALTER TABLE tool_session_anchors ADD COLUMN deployment_created_at TEXT;
"""
register_migrations(((ANCHOR_CREATED_SCHEMA_VERSION, _ANCHOR_CREATED_SCHEMA),))

# The context principal remains immutable on tool_sessions. An investigation's
# input may have a different real reader, bound by its owner on each operation.
INPUT_PRINCIPAL_SCHEMA_VERSION = 91
_INPUT_PRINCIPAL_SCHEMA = """
CREATE TABLE tool_grant_authorizations (
    grant_id TEXT PRIMARY KEY NOT NULL REFERENCES tool_grants(id),
    principal_kind TEXT NOT NULL CHECK (principal_kind IN ('user','alert')),
    actor_id TEXT NOT NULL CHECK (length(actor_id)>0),
    alert_investigation_id TEXT,
    input_bound INTEGER NOT NULL CHECK (input_bound IN (0,1)),
    CHECK ((principal_kind='alert' AND length(alert_investigation_id)>0)
        OR (principal_kind='user' AND alert_investigation_id IS NULL)),
    CHECK ((principal_kind='alert') = (alert_investigation_id IS NOT NULL))
);
INSERT INTO tool_grant_authorizations
    SELECT g.id,s.principal_kind,s.actor_id,s.alert_investigation_id,0
    FROM tool_grants g JOIN tool_sessions s ON s.id=g.tool_session_id;
CREATE TRIGGER tool_grant_authorizations_frozen BEFORE UPDATE ON tool_grant_authorizations
    BEGIN SELECT RAISE(ABORT,'immutable tool input authorization'); END;
CREATE TRIGGER tool_grant_authorizations_no_delete BEFORE DELETE ON tool_grant_authorizations
    BEGIN SELECT RAISE(ABORT,'retained tool input authorization'); END;
CREATE TRIGGER tool_grant_authorizations_context BEFORE INSERT ON tool_grant_authorizations
    WHEN NOT EXISTS (
        SELECT 1 FROM tool_grants g JOIN tool_sessions s ON s.id=g.tool_session_id
        WHERE g.id=NEW.grant_id AND (
            NEW.input_bound=1 AND s.context_kind='investigation'
            OR NEW.input_bound=0 AND s.principal_kind=NEW.principal_kind
                AND s.actor_id=NEW.actor_id AND s.alert_investigation_id IS NEW.alert_investigation_id)
        AND ((NEW.principal_kind='user' AND length(g.session_hash)=64
                AND g.session_hash NOT GLOB '*[^a-f0-9]*')
            OR (NEW.principal_kind='alert' AND g.session_hash IS NULL)))
    BEGIN SELECT RAISE(ABORT,'invalid tool input authorization'); END;
CREATE TRIGGER tool_grant_authorizations_input_identity BEFORE INSERT ON tool_grant_authorizations
    WHEN NEW.input_bound=1 AND EXISTS (
        SELECT 1 FROM tool_grants current JOIN tool_grants prior
            ON prior.tool_session_id=current.tool_session_id AND prior.issuing_input_id=current.issuing_input_id
        JOIN tool_grant_authorizations a ON a.grant_id=prior.id
        WHERE current.id=NEW.grant_id AND (a.principal_kind<>NEW.principal_kind
            OR a.actor_id<>NEW.actor_id OR a.alert_investigation_id IS NOT NEW.alert_investigation_id
            OR prior.session_hash IS NOT current.session_hash))
    BEGIN SELECT RAISE(ABORT,'immutable tool input identity'); END;
"""
register_migrations(((INPUT_PRINCIPAL_SCHEMA_VERSION, _INPUT_PRINCIPAL_SCHEMA),))

PREFETCH_ANCHOR_SCHEMA_VERSION = 107
_PREFETCH_ANCHOR_SCHEMA = """
CREATE TABLE tool_session_anchors_next (
    tool_session_id TEXT PRIMARY KEY NOT NULL REFERENCES tool_sessions(id),
    anchor_json TEXT NOT NULL CHECK (json_valid(anchor_json)),
    source_tool_call_id TEXT REFERENCES tool_calls(id),
    pinned_at REAL NOT NULL,
    deployment_created_at TEXT,
    source_input_id TEXT REFERENCES dsh_investigation_inputs(input_id),
    source_prefetch_attempt_id TEXT REFERENCES investigation_evidence_attempts(attempt_id),
    source_fact_id TEXT,
    source_command_ref TEXT REFERENCES connector_commands(id),
    CHECK (
        (source_tool_call_id IS NOT NULL AND source_input_id IS NULL
            AND source_prefetch_attempt_id IS NULL AND source_fact_id IS NULL AND source_command_ref IS NULL)
        OR (source_tool_call_id IS NULL AND source_input_id IS NOT NULL
            AND source_prefetch_attempt_id IS NOT NULL AND source_fact_id IS NOT NULL
            AND length(source_fact_id)>0 AND source_command_ref IS NOT NULL
            AND source_prefetch_attempt_id='prefetch:' || source_input_id
            AND deployment_created_at IS NOT NULL)
    )
);
INSERT INTO tool_session_anchors_next
    (tool_session_id,anchor_json,source_tool_call_id,pinned_at,deployment_created_at)
    SELECT tool_session_id,anchor_json,source_tool_call_id,pinned_at,deployment_created_at
    FROM tool_session_anchors;
DROP TABLE tool_session_anchors;
ALTER TABLE tool_session_anchors_next RENAME TO tool_session_anchors;
CREATE TRIGGER tool_session_anchors_frozen BEFORE UPDATE ON tool_session_anchors
    BEGIN SELECT RAISE(ABORT, 'immutable tool session anchor'); END;
CREATE TRIGGER tool_session_anchors_no_delete BEFORE DELETE ON tool_session_anchors
    BEGIN SELECT RAISE(ABORT, 'retained tool session anchor'); END;
"""
register_migrations(((PREFETCH_ANCHOR_SCHEMA_VERSION, _PREFETCH_ANCHOR_SCHEMA),))
