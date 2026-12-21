"""Historical schema for Gateway-owned Change Request planning."""

from .gateway_db import register_migrations


_SCHEMA_VERSION = 16
_SCHEMA = """
CREATE TABLE change_requests (
    id TEXT PRIMARY KEY,
    incident_id TEXT NOT NULL REFERENCES incidents(id),
    actor_id TEXT NOT NULL,
    desired_outcome TEXT NOT NULL,
    context TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(actor_id, idempotency_key)
);
CREATE INDEX change_requests_by_incident ON change_requests(incident_id, created_at, id);

CREATE TABLE change_plan_phases (
    id TEXT PRIMARY KEY,
    change_request_id TEXT NOT NULL REFERENCES change_requests(id) ON DELETE CASCADE,
    sequence INTEGER NOT NULL CHECK (sequence > 0),
    status TEXT NOT NULL CHECK (status IN ('planning', 'needs_input', 'validating')),
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(change_request_id, sequence)
);

CREATE TABLE change_plan_revisions (
    id TEXT PRIMARY KEY,
    change_request_id TEXT NOT NULL REFERENCES change_requests(id) ON DELETE CASCADE,
    phase_id TEXT NOT NULL REFERENCES change_plan_phases(id) ON DELETE CASCADE,
    revision INTEGER NOT NULL CHECK (revision > 0),
    status TEXT NOT NULL CHECK (status IN ('needs_input', 'validating', 'superseded')),
    question TEXT,
    plan_json TEXT,
    created_at REAL NOT NULL,
    superseded_at REAL,
    UNIQUE(change_request_id, revision)
);

CREATE TABLE change_request_inputs (
    id TEXT PRIMARY KEY,
    change_request_id TEXT NOT NULL REFERENCES change_requests(id) ON DELETE CASCADE,
    actor_id TEXT NOT NULL,
    question TEXT NOT NULL,
    content TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    created_at REAL NOT NULL,
    UNIQUE(change_request_id, idempotency_key)
);

CREATE TABLE change_request_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    change_request_id TEXT NOT NULL REFERENCES change_requests(id) ON DELETE CASCADE,
    type TEXT NOT NULL,
    actor_id TEXT,
    payload_json TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX change_request_events_by_request ON change_request_events(change_request_id, event_id);
"""
register_migrations(((_SCHEMA_VERSION, _SCHEMA),))

_RETRY_SCHEMA_VERSION = 17
_RETRY_SCHEMA = """
CREATE TABLE change_planning_retries (
    id TEXT PRIMARY KEY,
    change_request_id TEXT NOT NULL REFERENCES change_requests(id) ON DELETE CASCADE,
    actor_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    created_at REAL NOT NULL,
    UNIQUE(change_request_id, idempotency_key)
);
"""
register_migrations(((_RETRY_SCHEMA_VERSION, _RETRY_SCHEMA),))

_VALIDATION_PHASE_SCHEMA_VERSION = 20
_VALIDATION_PHASE_SCHEMA = """
ALTER TABLE change_plan_revisions RENAME TO change_plan_revisions_v17;
ALTER TABLE change_plan_phases RENAME TO change_plan_phases_v16;

CREATE TABLE change_plan_phases (
    id TEXT PRIMARY KEY,
    change_request_id TEXT NOT NULL REFERENCES change_requests(id) ON DELETE CASCADE,
    sequence INTEGER NOT NULL CHECK (sequence > 0),
    status TEXT NOT NULL CHECK (status IN ('planning', 'needs_input', 'validating', 'awaiting_approval')),
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(change_request_id, sequence)
);
INSERT INTO change_plan_phases SELECT * FROM change_plan_phases_v16;

CREATE TABLE change_plan_revisions (
    id TEXT PRIMARY KEY,
    change_request_id TEXT NOT NULL REFERENCES change_requests(id) ON DELETE CASCADE,
    phase_id TEXT NOT NULL REFERENCES change_plan_phases(id) ON DELETE CASCADE,
    revision INTEGER NOT NULL CHECK (revision > 0),
    status TEXT NOT NULL CHECK (status IN ('needs_input', 'validating', 'superseded')),
    question TEXT,
    plan_json TEXT,
    created_at REAL NOT NULL,
    superseded_at REAL,
    UNIQUE(change_request_id, revision)
);
INSERT INTO change_plan_revisions SELECT * FROM change_plan_revisions_v17;
DROP TABLE change_plan_revisions_v17;
DROP TABLE change_plan_phases_v16;
"""
register_migrations(((_VALIDATION_PHASE_SCHEMA_VERSION, _VALIDATION_PHASE_SCHEMA),))

_APPROVAL_PHASE_SCHEMA_VERSION = 22
_APPROVAL_PHASE_SCHEMA = """
ALTER TABLE change_plan_phases ADD COLUMN approval_status TEXT
    CHECK (approval_status IS NULL OR approval_status IN ('approved', 'expired'));
"""
register_migrations(((_APPROVAL_PHASE_SCHEMA_VERSION, _APPROVAL_PHASE_SCHEMA),))

_PROPOSAL_AUDIT_SCHEMA_VERSION = 25
_PROPOSAL_AUDIT_SCHEMA = """
CREATE TABLE rejected_change_request_proposals (
    change_request_id TEXT PRIMARY KEY, incident_id TEXT NOT NULL, actor_id TEXT NOT NULL,
    desired_outcome TEXT NOT NULL,
    context TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_id TEXT NOT NULL,
    result TEXT NOT NULL, reason TEXT NOT NULL,
    created_at REAL NOT NULL
);
"""
register_migrations(((_PROPOSAL_AUDIT_SCHEMA_VERSION, _PROPOSAL_AUDIT_SCHEMA),))

register_migrations(((68, """
ALTER TABLE change_requests ADD COLUMN planning_engine TEXT NOT NULL DEFAULT 'legacy_v1'
    CHECK (planning_engine IN ('legacy_v1','dsh_change_plan_v1'));
CREATE TRIGGER change_planning_route_immutable BEFORE UPDATE OF planning_engine ON change_requests
WHEN NEW.planning_engine != OLD.planning_engine
BEGIN SELECT RAISE(ABORT,'immutable Change Request planning route'); END;
ALTER TABLE change_request_inputs ADD COLUMN question_revision_id TEXT;
CREATE TABLE dsh_change_planning_inputs (
    input_id TEXT PRIMARY KEY, change_request_id TEXT NOT NULL REFERENCES change_requests(id),
    phase_id TEXT NOT NULL REFERENCES change_plan_phases(id), base_revision_id TEXT,
    generation INTEGER NOT NULL, action TEXT NOT NULL CHECK(action IN ('submit','input','retry')),
    idempotency_key TEXT NOT NULL, request_hash TEXT NOT NULL, actor_id TEXT NOT NULL,
    session_hash TEXT NOT NULL, process_epoch TEXT NOT NULL, native_id TEXT NOT NULL UNIQUE,
    planning_json TEXT NOT NULL, input_digest TEXT NOT NULL,
    model_revision TEXT, profile_digest TEXT, runtime_epoch TEXT,
    admission TEXT NOT NULL CHECK(admission IN ('reserved','submitted','rejected','uncertain')),
    execution TEXT NOT NULL DEFAULT 'not_started', error_code TEXT,
    settled INTEGER NOT NULL DEFAULT 0 CHECK(settled IN (0,1)),
    projected INTEGER NOT NULL DEFAULT 0 CHECK(projected IN (0,1)),
    reconcile_order INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL,
    UNIQUE(change_request_id,idempotency_key), UNIQUE(change_request_id,generation)
);
CREATE UNIQUE INDEX dsh_change_planning_one_pending
    ON dsh_change_planning_inputs(change_request_id) WHERE settled=0;
"""),))

register_migrations(((78, """
ALTER TABLE dsh_change_planning_inputs ADD COLUMN capacity_class TEXT
    CHECK (capacity_class IN ('interactive','alert'));
CREATE TRIGGER dsh_planning_class_required BEFORE INSERT ON dsh_change_planning_inputs
WHEN NEW.capacity_class IS NULL
BEGIN SELECT RAISE(ABORT, 'missing input class'); END;
CREATE TRIGGER dsh_planning_class_immutable BEFORE UPDATE OF capacity_class ON dsh_change_planning_inputs
WHEN NEW.capacity_class IS NOT OLD.capacity_class
BEGIN SELECT RAISE(ABORT, 'immutable input class'); END;
"""),))
