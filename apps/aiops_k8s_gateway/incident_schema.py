"""Pure Incident and initial Investigation migration data; registration stays with callers."""

_SCHEMA_VERSION = 5

_SCHEMA = """
ALTER TABLE incidents ADD COLUMN cluster_id TEXT REFERENCES clusters(cluster_id);
ALTER TABLE incidents ADD COLUMN namespace TEXT;
ALTER TABLE incidents ADD COLUMN alertname TEXT;
ALTER TABLE incidents ADD COLUMN binding_status TEXT CHECK (binding_status IN ('bound', 'unbound'));
ALTER TABLE incidents ADD COLUMN correlation_key TEXT;
ALTER TABLE incidents ADD COLUMN deployment_target_id TEXT REFERENCES deployment_targets(id);
ALTER TABLE incidents ADD COLUMN resource_binding_id TEXT REFERENCES resource_bindings(id);
ALTER TABLE incidents ADD COLUMN binding_revision INTEGER;
ALTER TABLE incidents ADD COLUMN service_id TEXT REFERENCES services(id);
ALTER TABLE incidents ADD COLUMN team_id TEXT REFERENCES teams(id);
ALTER TABLE incidents ADD COLUMN workload_kind TEXT;
ALTER TABLE incidents ADD COLUMN workload_name TEXT;
ALTER TABLE incidents ADD COLUMN revision INTEGER NOT NULL DEFAULT 1 CHECK (revision > 0);

CREATE UNIQUE INDEX incidents_active_correlation
    ON incidents(correlation_key) WHERE status = 'active' AND correlation_key IS NOT NULL;
CREATE INDEX incidents_visible_by_team ON incidents(team_id, status, updated_at DESC);

CREATE TABLE alert_signals (
    id TEXT PRIMARY KEY,
    incident_id TEXT NOT NULL,
    cluster_id TEXT NOT NULL,
    fingerprint TEXT NOT NULL CHECK (length(fingerprint) > 0),
    alertname TEXT NOT NULL CHECK (length(alertname) > 0),
    status TEXT NOT NULL CHECK (status IN ('firing', 'recovered')),
    severity TEXT NOT NULL CHECK (severity IN ('critical', 'high', 'medium', 'low')),
    summary TEXT NOT NULL DEFAULT '',
    workload_kind TEXT,
    workload_name TEXT,
    started_at TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE (cluster_id, fingerprint),
    FOREIGN KEY (incident_id) REFERENCES incidents(id),
    FOREIGN KEY (cluster_id) REFERENCES clusters(cluster_id)
);
CREATE INDEX alert_signals_by_incident ON alert_signals(incident_id, created_at, id);

CREATE TABLE investigations (
    id TEXT PRIMARY KEY,
    incident_id TEXT NOT NULL,
    sequence INTEGER NOT NULL CHECK (sequence > 0),
    status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'paused', 'human_led', 'completed', 'failed', 'terminated')),
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE (incident_id, sequence),
    FOREIGN KEY (incident_id) REFERENCES incidents(id)
);
CREATE UNIQUE INDEX investigations_one_active
    ON investigations(incident_id)
    WHERE status IN ('queued', 'running', 'paused', 'human_led');
"""

_LIFECYCLE_SCHEMA_VERSION = 6

_LIFECYCLE_SCHEMA = """
ALTER TABLE incidents ADD COLUMN lifecycle_state TEXT NOT NULL DEFAULT 'firing'
    CHECK (lifecycle_state IN ('firing', 'stabilizing', 'resolved', 'reopened'));
ALTER TABLE incidents ADD COLUMN resolved_at REAL;
ALTER TABLE incidents ADD COLUMN reopened_at REAL;
ALTER TABLE incidents ADD COLUMN evidence_revision INTEGER NOT NULL DEFAULT 0 CHECK (evidence_revision >= 0);

ALTER TABLE alert_signals RENAME TO alert_signals_v5;
CREATE TABLE alert_signals (
    id TEXT PRIMARY KEY,
    incident_id TEXT NOT NULL,
    cluster_id TEXT NOT NULL,
    fingerprint TEXT NOT NULL CHECK (length(fingerprint) > 0),
    alertname TEXT NOT NULL CHECK (length(alertname) > 0),
    status TEXT NOT NULL CHECK (status IN ('firing', 'recovered')),
    severity TEXT NOT NULL CHECK (severity IN ('critical', 'high', 'medium', 'low')),
    summary TEXT NOT NULL DEFAULT '',
    workload_kind TEXT,
    workload_name TEXT,
    started_at TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    FOREIGN KEY (incident_id) REFERENCES incidents(id),
    FOREIGN KEY (cluster_id) REFERENCES clusters(cluster_id)
);
INSERT INTO alert_signals SELECT * FROM alert_signals_v5;
DROP TABLE alert_signals_v5;
CREATE INDEX alert_signals_by_incident ON alert_signals(incident_id, created_at, id);
CREATE INDEX alert_signals_latest_fingerprint ON alert_signals(cluster_id, fingerprint, created_at DESC);

CREATE TABLE recovery_observations (
    id TEXT PRIMARY KEY,
    incident_id TEXT NOT NULL,
    evidence_revision INTEGER NOT NULL CHECK (evidence_revision > 0),
    observed_at REAL NOT NULL,
    stabilizes_at REAL NOT NULL CHECK (stabilizes_at >= observed_at),
    cancelled_at REAL,
    resolved_at REAL,
    CHECK (cancelled_at IS NULL OR resolved_at IS NULL),
    FOREIGN KEY (incident_id) REFERENCES incidents(id)
);
CREATE UNIQUE INDEX recovery_observations_one_active
    ON recovery_observations(incident_id) WHERE cancelled_at IS NULL AND resolved_at IS NULL;
CREATE INDEX recovery_observations_latest ON recovery_observations(incident_id, observed_at DESC, id DESC);
"""

MIGRATIONS = (
    (_SCHEMA_VERSION, _SCHEMA),
    (_LIFECYCLE_SCHEMA_VERSION, _LIFECYCLE_SCHEMA),
    (43, "ALTER TABLE alert_signals ADD COLUMN firing_webhook_request_id TEXT; ALTER TABLE alert_signals ADD COLUMN recovered_webhook_request_id TEXT;"),
    (44, "ALTER TABLE recovery_observations ADD COLUMN resolved_webhook_request_id TEXT;"),
    (47, "ALTER TABLE incidents ADD COLUMN origin TEXT NOT NULL DEFAULT 'alert' CHECK (origin IN ('alert', 'user'));"),
)
