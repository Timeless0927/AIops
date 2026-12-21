"""Forward migration for immutable resource types and generic target storage."""

from .gateway_db import register_migrations


SCHEMA_VERSION = 70

_SCHEMA = """
CREATE TABLE resource_types (
    type_revision TEXT PRIMARY KEY NOT NULL,
    type_id TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (version > 0),
    location TEXT NOT NULL CHECK (location IN ('cluster', 'provider')),
    discovery TEXT NOT NULL CHECK (discovery IN ('connector', 'provider', 'manual')),
    environment_source TEXT NOT NULL CHECK (environment_source IN ('cluster', 'binding')),
    identity_schema_json TEXT NOT NULL CHECK (json_valid(identity_schema_json)),
    identity_key_json TEXT NOT NULL CHECK (json_valid(identity_key_json)),
    fingerprint_projection TEXT NOT NULL CHECK (fingerprint_projection IN ('legacy_k8s_v1', 'baseline_v1')),
    fingerprint_fields_json TEXT NOT NULL CHECK (fingerprint_fields_json = '[]'),
    instance_anchor TEXT,
    display_json TEXT NOT NULL CHECK (json_valid(display_json)),
    created_by TEXT NOT NULL,
    created_at REAL NOT NULL,
    CHECK ((location='cluster') = (environment_source='cluster')),
    UNIQUE (type_id, version)
);
CREATE TRIGGER resource_types_frozen BEFORE UPDATE ON resource_types
    BEGIN SELECT RAISE(ABORT, 'immutable resource type'); END;
CREATE TRIGGER resource_types_no_delete BEFORE DELETE ON resource_types
    BEGIN SELECT RAISE(ABORT, 'retained resource type'); END;

CREATE TABLE resource_type_events (
    type_revision TEXT NOT NULL REFERENCES resource_types(type_revision),
    seq INTEGER NOT NULL CHECK (seq > 0),
    state TEXT NOT NULL CHECK (state IN ('draft', 'approved', 'enabled', 'disabled', 'revoked')),
    actor_id TEXT NOT NULL,
    fresh_auth_ref TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (type_revision, seq)
);
CREATE TRIGGER resource_type_events_frozen BEFORE UPDATE ON resource_type_events
    BEGIN SELECT RAISE(ABORT, 'immutable resource type event'); END;
CREATE TRIGGER resource_type_events_no_delete BEFORE DELETE ON resource_type_events
    BEGIN SELECT RAISE(ABORT, 'retained resource type event'); END;
CREATE TRIGGER resource_type_events_no_revive BEFORE INSERT ON resource_type_events
    WHEN (SELECT state FROM resource_type_events WHERE type_revision=NEW.type_revision
          ORDER BY seq DESC LIMIT 1) = 'revoked'
    BEGIN SELECT RAISE(ABORT, 'revoked resource type'); END;

INSERT INTO resource_types VALUES (
    'k8s.deployment@1', 'k8s.deployment', 1, 'cluster', 'connector', 'cluster',
    '{"type":"object","additionalProperties":false,"properties":{"cluster_id":{"type":"string","minLength":1},"namespace":{"type":"string","minLength":1},"workload_kind":{"type":"string","const":"Deployment","minLength":1},"workload_name":{"type":"string","minLength":1}},"required":["cluster_id","namespace","workload_kind","workload_name"]}',
    '["cluster_id","namespace","workload_kind","workload_name"]',
    'legacy_k8s_v1', '[]', 'metadata.uid',
    '{"label":"Deployment","icon":"server","category":"Kubernetes","title":"{cluster_name} / {identity.namespace} / {identity.workload_kind} / {identity.workload_name}","subtitle":"{team_name} / {service_name} / {environment}","list_fields":[{"field":"identity.namespace","label":"Namespace","format":"mono"},{"field":"identity.workload_name","label":"Name","format":"mono"}],"detail_fields":[{"field":"identity.cluster_id","label":"Cluster","format":"mono"},{"field":"identity.namespace","label":"Namespace","format":"mono"},{"field":"identity.workload_kind","label":"Kind","format":"text"},{"field":"identity.workload_name","label":"Name","format":"mono"}]}',
    'system:migration', CAST(strftime('%s','now') AS REAL)
);
INSERT INTO resource_type_events
    SELECT type_revision, 1, 'draft', 'system:migration', 'migration:70',
           'Seed existing K8s Deployment type', created_at FROM resource_types;
INSERT INTO resource_type_events
    SELECT type_revision, 2, 'approved', 'system:migration', 'migration:70',
           'Approve existing K8s Deployment contract', created_at FROM resource_types;
INSERT INTO resource_type_events
    SELECT type_revision, 3, 'enabled', 'system:migration', 'migration:70',
           'Preserve existing K8s Deployment availability', created_at FROM resource_types;

CREATE TABLE deployment_targets_new (
    id TEXT PRIMARY KEY,
    resource_type TEXT NOT NULL REFERENCES resource_types(type_revision),
    candidate_id TEXT UNIQUE REFERENCES discovery_candidates(id),
    cluster_id TEXT REFERENCES clusters(cluster_id),
    namespace TEXT, workload_kind TEXT, workload_name TEXT,
    service_identity TEXT,
    identity_json TEXT CHECK (identity_json IS NULL OR json_valid(identity_json)),
    identity_key TEXT CHECK (identity_key IS NULL OR length(identity_key) = 64),
    environment TEXT CHECK (environment IS NULL OR environment IN ('prod','staging','dev','test')),
    retired_at REAL,
    created_at REAL NOT NULL,
    UNIQUE (cluster_id, namespace, workload_kind, workload_name),
    CHECK (
        (candidate_id IS NOT NULL AND cluster_id IS NOT NULL AND namespace IS NOT NULL
         AND workload_kind IS NOT NULL AND workload_name IS NOT NULL
         AND identity_json IS NULL AND identity_key IS NULL AND environment IS NULL)
        OR
        (identity_json IS NOT NULL AND identity_key IS NOT NULL AND environment IS NOT NULL
         AND candidate_id IS NULL AND cluster_id IS NULL AND namespace IS NULL
         AND workload_kind IS NULL AND workload_name IS NULL AND service_identity IS NULL)
    )
);
INSERT INTO deployment_targets_new
    (id,resource_type,candidate_id,cluster_id,namespace,workload_kind,workload_name,service_identity,created_at)
    SELECT id,'k8s.deployment@1',candidate_id,cluster_id,namespace,workload_kind,workload_name,service_identity,created_at
    FROM deployment_targets;
DROP TABLE deployment_targets;
ALTER TABLE deployment_targets_new RENAME TO deployment_targets;
CREATE UNIQUE INDEX deployment_targets_identity ON deployment_targets(resource_type, identity_key)
    WHERE identity_key IS NOT NULL;

CREATE TRIGGER deployment_targets_form BEFORE INSERT ON deployment_targets
    WHEN NOT EXISTS (
        SELECT 1 FROM resource_types WHERE type_revision=NEW.resource_type AND (
            (location='cluster' AND NEW.candidate_id IS NOT NULL AND NEW.identity_json IS NULL)
            OR (location='provider' AND NEW.candidate_id IS NULL AND NEW.identity_json IS NOT NULL)
        )
    ) BEGIN SELECT RAISE(ABORT, 'resource type target form mismatch'); END;
CREATE TRIGGER deployment_targets_frozen BEFORE UPDATE ON deployment_targets
    WHEN NOT (
        OLD.retired_at IS NULL AND NEW.retired_at IS NOT NULL
        AND NEW.id IS OLD.id AND NEW.resource_type IS OLD.resource_type
        AND NEW.candidate_id IS OLD.candidate_id AND NEW.cluster_id IS OLD.cluster_id
        AND NEW.namespace IS OLD.namespace AND NEW.workload_kind IS OLD.workload_kind
        AND NEW.workload_name IS OLD.workload_name AND NEW.service_identity IS OLD.service_identity
        AND NEW.identity_json IS OLD.identity_json AND NEW.identity_key IS OLD.identity_key
        AND NEW.environment IS OLD.environment AND NEW.created_at IS OLD.created_at
    ) BEGIN SELECT RAISE(ABORT, 'immutable resource target'); END;
"""

register_migrations(((SCHEMA_VERSION, _SCHEMA),), fk_off=True)
